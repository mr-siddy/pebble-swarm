"""The strategy `orchestrated`: a project's orchestrator reads each message and decides who does what. Pure, like
`swarm.strategies`: the plan is read from what the orchestrator said, so a restarted runner decides the same.

The orchestrator is an agent like the others. It sees the project, but its changes are thrown away; it ends with a
block (swarm.plans) that says one of

  answer    its words are the answer, and nobody else starts;
  ask       up to three questions to the person. The round is over, and their answer is the next message. Not twice in a row;
  work      as many agents as it wants, each with its own part, at the same time, or after the parts it needs. One that is
            named goes on with its own conversation, and can take over what others did before ("from"). Several results are
            put together (WorkOrder.join) and one more agent finishes the whole;
  compete   two or more agents try the same task: the rules of adaptive_swarm.

It takes the message apart into requirements, and code checks the plan (plans.problems). One that cannot be carried out goes
back once, with the reasons. A turn that is lost is repeated, at most TRIES times, before and after that. If there is still no
plan, or no time or money for one, one agent gets the message as it is. So does the agent the person wrote to, without the
orchestrator.

For each agent it may say which kind it should be, with which model and effort (swarm.crew). How many work at once is not
decided here: the runner says which ones have to wait for a login or for memory. If only model servers of the person work, all
is one part.

A part that is for a new agent goes to one that is there, if most of its files are that one's (`_owners`). An agent whose memory
is nearly full keeps its name and starts a new conversation, with what it left itself. This is decided once, when the plan is
taken: the runner stores it (swarm.requirements.keep), because what is known of agents can change while a round runs.

A part with `after` starts once those parts are over, from their work. "Over" means that they passed their tests, or that
nobody will try any more: a part that others wait for and that fails is repaired at once, not only at the end. If it still fails,
the others start from it as it is, and are told. **The patch of such a part holds the work it started from, too**, like every
patch it is the whole difference to the project; `starts` says what each one began with, so that putting them together takes
each change once (chats.merged_patch).

Who checks a result or puts parts together is one that is there, too, if one fits (`_helper`), else a new one.

A result that fails its tests goes back to its maker, at most REPAIRS times, the second time with a new conversation. If none
passes, the best that failed is frozen all the same: the round fails, but the person sees what there is and can take it.

Together with the builders starts one that builds nothing, role `proof`: it writes hidden tests of what the person asked for
(`_proof`; swarm.proof says what counts). It is no agent of the project, and everything else here is decided as if it were not
there. Only a `whole` result is held against them, and until they are there it counts as one that is still being made
(`held`). `proofs` says when nothing more will come: its turn was lost twice, or there is no money, time or login for it.

Work sessions carry wave 1 and their part as lane, also when they repair a part that others wait for; later ones a higher wave,
and as lane what they are for.

Agents can write to each other (swarm.talk). The names of new agents follow from the order of the parts (`_named`), so
everybody can be told them before those agents start. A question to an agent that does not work wakes it for a short
session of role `reply`. That is no part of the work: everything else here is decided as if there were none, except that
an agent has one turn at a time, so its work waits until it has answered.
"""
from __future__ import annotations

from dataclasses import replace
from uuid import UUID

from swarm import areas, plans, proof
from swarm.attached import without
from swarm.crew import Want
from swarm.names import agent_name
from swarm.plans import Part, Plan, questions, read, without_plan  # noqa: F401 - used through this module
from swarm.prompts import (_brief, _others, back_prompt, check_prompt, compete_prompt, join_prompt, proof_prompt, repair_prompt, reply_prompt,  # noqa: F401
                           route_prompt, task_prompt, with_conflicts, with_log)
from swarm.strategy import CANDIDATE_VERDICTS, best_candidate, best_failed, deadline_guard, failure
from swarm.views import AgentView, Decision, Freeze, JobView, ProofView, RunningSession, SessionRecord, Stop, Wait, WorkOrder

ORCHESTRATED = "orchestrated"
REFUSED = "model_refused"         # ended_by where the login may not use the model that the person chose, or its own
TRIES = 2                        # at a turn; only a lost one is repeated
REPAIRS = 2
REPAIR, CHECK, JOIN = 0, 1, 2    # lanes of the waves after the first
ROUTE_TIMEOUT_S, REPLY_TIMEOUT_S, PROOF_TIMEOUT_S = 900, 300, 600
# Of the budget above the grading reserve. Held while a turn runs, and what it did not use comes back. The orchestrator runs alone,
# so holding more for it takes nothing from others; with 10 percent of $3, Codex could not send its first long request
ROUTE_PERCENT, WORK_PERCENT, LATER_PERCENT, REPLY_PERCENT, PROOF_PERCENT = 15, 45, 25, 15, 10
NEARLY_FULL = 80                 # percent of an agent's memory: from here on it starts anew, and gets no work that anybody can do
MOST = 0.5                       # of a part's files: who has more owns them


def plan_of(view: JobView) -> Plan | None:
    """What was decided for this round; None while nothing is."""
    swarm = view.swarm
    if swarm.to is not None:
        return _as_it_is(view)
    if any(r.role == "route" for r in view.running):
        return None
    turns = [s for s in view.sessions if s.role == "route"]
    for s in reversed(turns):
        if (plan := _read(view, s)) and not _wrong(view, plan):
            return plans.whole(plan, without(swarm.message))
    # its first plan had to go back: what counts is what came after that
    back = next((n for n, s in enumerate(turns, 1) if _read(view, s)), 0)
    since = turns[back:]
    if len(since) >= TRIES or any(not s.lost and s.cli_ok for s in since) or any(x.role == "work" for x in (*view.sessions, *view.running)):
        return _as_it_is(view)
    return None


def agreed(view: JobView) -> Plan | None:
    """The plan with who does each part, once there is one that gives work."""
    plan = plan_of(view)
    return _team(view, plan) if plan is not None and plan.do in ("work", "compete") else None


def _as_it_is(view: JobView) -> Plan:
    swarm = view.swarm
    return plans.whole(Plan("work", (Part(swarm.message, swarm.to, direct=swarm.to is not None),)), without(swarm.message))


def _read(view: JobView, s: SessionRecord) -> Plan | None:
    plan = None if s.lost else read(s.said, view.swarm.agents, view.swarm.kinds)
    small = bool(view.swarm.kinds) and all(k.how == "endpoint" for k in view.swarm.kinds)
    return plans.alone(plan) if plan and small else plan


def _wrong(view: JobView, plan: Plan) -> tuple[str, ...]:
    """Why a plan goes back. What the person wrote is the message, what they told the orchestrator while it decided, and what
    this is the answer to or was left open before."""
    swarm = view.swarm
    if plan.do == "ask" and swarm.rounds and swarm.rounds[-1].questions:
        return ("The person has just answered your questions, so do not ask again. Decide with what you know, and say in \"assumed\" what you take for granted.",)
    said = [swarm.message, *(text for name, text in swarm.told if swarm.orchestrator and name == swarm.orchestrator.name), *(words for words, _ in swarm.unproven)]
    for r in reversed(swarm.rounds):
        if not r.questions:
            break
        said.append(r.text)
    return plans.problems(plan, "\n".join(said), swarm.agents)


def without_replies(view: JobView) -> JobView:
    """The round's own work."""
    return replace(_without(view, "reply"), answering=view.answering | {r.agent for r in view.running if r.role == "reply" and r.agent})


def _without(view: JobView, role: str) -> JobView:
    running = tuple(r for r in view.running if r.role != role)
    return replace(view, sessions=tuple(s for s in view.sessions if s.role != role), running=running,
                   running_attempts=view.running_attempts - len(view.running) + len(running))


def building(view: JobView) -> JobView:
    """Without those who only answer or write tests."""
    return _without(without_replies(view), "proof")


def decide(view: JobView, compete, *, grade_margin_s: int, min_hold_micros: int) -> Decision:
    """`compete(view)`: the rules for two agents on one task (swarm.strategies)."""
    order = _decide(without_replies(view), compete, grade_margin_s=grade_margin_s, min_hold_micros=min_hold_micros)
    return _reply(view, grade_margin_s, min_hold_micros) or order if isinstance(order, Wait) else order


def _reply(view: JobView, margin: int, least: int) -> WorkOrder | None:
    """Wake an agent for the oldest question that somebody who works still waits for."""
    at_work, sessions = {r.agent for r in view.running}, {r.attempt_id for r in view.running if r.role != "reply"}
    hold = _share(view, REPLY_PERCENT, 1, least)
    # held, not spent: less would not do for one request of some models. What puts the parts together has to stay possible
    if (not hold or view.cap_micros - view.committed_micros - hold < (view.cap_micros - view.grading_reserve_micros) * LATER_PERCENT // 100
            or deadline_guard(replace(view, session_timeout_s=min(REPLY_TIMEOUT_S, view.session_timeout_s)), margin)):
        return None
    for q in view.asked:
        if q.by in sessions and q.tries < TRIES and q.to.goes_on and q.to.id not in at_work | view.held:
            prompt = reply_prompt(view, q)
            return WorkOrder(parent_digest=None, prompt=prompt, again=prompt, handoff="", hold_micros=hold, role="reply",
                             lane=sum(x.role == "reply" for x in (*view.sessions, *view.running)), brief=f"answer {q.name}", agent=q.to.id,
                             session_timeout_s=min(REPLY_TIMEOUT_S, view.session_timeout_s), answers=q.id, asker=q.name, log="read")
    return None


def _decide(view: JobView, compete, *, grade_margin_s: int, min_hold_micros: int) -> Decision:
    if view.cancel_requested:
        return Stop("cancelled")
    margin, least = grade_margin_s, min_hold_micros
    plan = plan_of(view)
    if plan is None:
        if any(r.role == "route" for r in view.running):
            return Wait()
        order = _route(view, margin, least)
        if order is not None:
            return order
        plan = _as_it_is(view)
    if plan.do in ("answer", "ask"):
        return Stop("answered")
    if view.baseline is None or not view.baseline.ok:
        return Wait()
    plan = _team(view, plan)
    if order := _proof(view, plan, margin, least):
        return order
    view = _without(view, "proof")
    if plan.do == "compete":
        routes = sum(s.role == "route" for s in view.sessions)
        wide = len(plan.parts)
        order = compete(replace(view, sessions=tuple(s for s in view.sessions if s.role != "route"), width=wide,
                                max_sessions=min(max(2, view.max_sessions - routes), 4 * wide), prompt=compete_prompt(view, plan)))
        if isinstance(order, Stop) and order.reason == "no_candidate":
            return _best(view, [s for s in view.sessions if s.role == "work"])
        return replace(order, want=plan.parts[order.lane].want) if isinstance(order, WorkOrder) and order.wave == 0 else order
    order = _work(view, plan, margin, least)
    return with_log(view, plan.parts, replace(order, names=_others(view, plan.parts))) if isinstance(order, WorkOrder) else order


# ---------------------------------------------------------------- hidden tests (swarm.proof)

def whole(view: JobView, s: SessionRecord) -> bool:
    """Whether this is a result for all that was asked, and not for one part of it. `view` with all its sessions."""
    if s.role not in ("work", "merge") or not s.patch_digest:
        return False
    plan = plan_of(view)
    return s.wave > 1 or plan is not None and (plan.do == "compete" or len(plan.parts) == 1)


def _proof(view: JobView, plan: Plan, margin: int, least: int) -> WorkOrder | None:
    """The next turn of the one who writes the tests, once somebody builds: it is better somebody of another kind."""
    asked = proof.testable(plan.requirements)
    builders = [x.source for x in (*view.running, *view.sessions) if x.role == "work"]
    if not asked or not builders and not view.waiting or view.writer or any(r.role == "proof" for r in view.running):
        return None
    lost, done = _written(view)
    if lost >= TRIES or len(done) >= 2 or _untried(view, done):
        return None
    wrong = dict(view.proof.wrong) if done and view.proof else {}
    if done and not wrong:
        return None
    hold, takes = _share(view, PROOF_PERCENT, 1, least), min(PROOF_TIMEOUT_S, view.session_timeout_s)
    if not hold or _full(replace(view, session_timeout_s=takes), margin):
        return None
    return WorkOrder(parent_digest=None, prompt=proof_prompt(view, plan, asked, wrong or None), handoff="", hold_micros=hold, role="proof", wave=1,
                     session_timeout_s=takes, other_than=next(filter(None, builders), None), requirements=tuple(r.id for r in asked),
                     brief="put the hidden tests right" if wrong else "write hidden tests of what was asked")


def writer(view: JobView, margin: int, least: int) -> WorkOrder | None:
    """Who would write the tests now, if there is a login for it."""
    plan = plan_of(view)
    if plan is None or plan.do not in ("work", "compete") or view.cancel_requested or view.baseline is None or not view.baseline.ok:
        return None
    return _proof(view, plan, margin, least)


def _written(view: JobView) -> tuple[int, list[SessionRecord]]:
    """(turns that came to nothing, those that ended). One that says there is nothing to test has ended, too."""
    turns = [s for s in view.sessions if s.role == "proof"]
    done = [s for s in turns if not s.lost and (s.proof_digest or s.cli_ok)]
    return len(turns) - len(done), done


def _untried(view: JobView, done: list[SessionRecord]) -> bool:
    newest = next((s.proof_digest for s in reversed(done) if s.proof_digest), None)
    return newest is not None and (view.proof is None or view.proof.digest != newest)


def proofs(view: JobView, margin: int, least: int) -> ProofView | None:
    """What can be proven in this round. None: that is not known yet, because somebody writes or tries the tests or will."""
    plan = plan_of(view)
    asked = proof.testable(plan.requirements) if plan is not None and plan.do in ("work", "compete") else ()
    if not asked:
        return ProofView(None)
    late = out_of_time(view, margin)
    lost, done = _written(view)
    if not late and view.writer != "blocked" and (any(r.role == "proof" for r in view.running) or _untried(view, done)
                                                  or view.writer or _proof(view, plan, margin, least)):
        return None
    if view.proof is not None:
        return view.proof
    why = (proof.LEFT_OUT if done and not _untried(view, done) else proof.NOBODY if lost >= TRIES else proof.NO_AGENT if view.writer == "blocked"
           else proof.NO_TIME if late or _full(replace(view, session_timeout_s=min(PROOF_TIMEOUT_S, view.session_timeout_s)), margin) else proof.NO_MONEY)
    return ProofView(None, {r.id: why for r in asked})


def out_of_time(view: JobView, margin: int) -> bool:
    """Nothing may wait for the tests any more: there is just enough time left for the final check, which runs them, too."""
    return deadline_guard(replace(view, session_timeout_s=0), margin)


def held(view: JobView, digests) -> JobView:
    """These results wait for the tests. Until then they count as still being made, so that nothing is built on them."""
    wait = [s for s in view.sessions if s.patch_digest in digests]
    return replace(view, sessions=tuple(s for s in view.sessions if s not in wait), running_attempts=view.running_attempts + len(wait), running=(
        *view.running, *(RunningSession(s.role, s.lane, s.wave, s.parent_digest, view.now, None, s.attempt_id, s.source) for s in wait)))


def agreed_on(view: JobView) -> str:
    """All that names something: the tests may use that, and nothing that somebody only guesses."""
    plan = plan_of(view)
    said = [r.text for r in view.swarm.rounds[-1:] if r.questions] + [view.swarm.message]
    if plan is not None:
        said += [x for r in plan.requirements for x in (r.words, r.expect)] + [x for i in plan.interfaces for x in (i.name, i.spec)] + [plan.start]
    return "\n".join(said)


def _share(view: JobView, percent: int, ways: int, least: int) -> int:
    """A share of the budget above the grading reserve; 0 if there is not that much left."""
    spendable = view.cap_micros - view.grading_reserve_micros
    hold = min(max(spendable * percent // 100 // ways, least), view.cap_micros - view.committed_micros)
    return hold if hold >= least else 0


def _full(view: JobView, margin: int) -> bool:
    return len(view.sessions) + view.running_attempts >= view.max_sessions or deadline_guard(view, margin)


def _route(view: JobView, margin: int, least: int) -> WorkOrder | None:
    hold, takes = _share(view, ROUTE_PERCENT, 1, least), min(ROUTE_TIMEOUT_S, view.session_timeout_s)
    if not hold or _full(view, margin):
        return None
    who = view.swarm.orchestrator
    order = WorkOrder(parent_digest=None, prompt=route_prompt(view, False), again=route_prompt(view, True), handoff="",
                      hold_micros=hold, role="route", session_timeout_s=takes,
                      brief="read the message and decide who does what", agent=who.id if who else None, log="write")
    bad = next(((s, plan) for s in reversed(view.sessions) if s.role == "route" and (plan := _read(view, s))), None)
    if bad is None:
        return order
    # a better plan is of no use if nothing is left to carry it out
    if (view.cap_micros - view.committed_micros - hold < least
            or deadline_guard(replace(view, session_timeout_s=takes + view.session_timeout_s), margin)):
        return None
    wrong = _wrong(view, bad[1])
    return replace(order, prompt=back_prompt(view, bad[0], wrong), again=back_prompt(view, bad[0], wrong, goes_on=True), brief="put the plan right")


def _helper(view: JobView, lane: int, made: list[SessionRecord], want: Want = Want()) -> UUID | None:
    """Who checks what was `made`, or puts it together: an agent that is there and free, remembers, has room in its memory
    and made nothing of it, best of another kind than the maker; None: a new one.

    A maker of one part does not put the parts together either: nobody looks at the whole after that, and it would judge
    its own work. If there is nobody else a new one comes, once; it is there for the next round.

    It has to be the same one whenever this is asked again. What is known of the agents is from before this round, and
    after a loss the one that had begun goes on. One that is answering another comes last, and then the work waits for it. Only if it cannot start now (`view.waiting`) a new one does it."""
    if any(place == lane and wave > 1 for wave, place in view.waiting):
        return None
    began = [s.agent for s in view.sessions if s.role == "work" and s.wave > 1 and s.lane == lane and s.agent]
    if began:
        return began[-1]
    swarm = view.swarm
    kinds = {k.id: k for k in swarm.kinds}
    maker = next((k for k in swarm.kinds if made[0].source in k.logins), None)
    out = {s.agent for s in view.sessions if s.lost or s.patch_digest} | {r.agent for r in view.running}

    def fits(a: AgentView) -> bool:
        if a.id in out or not a.goes_on or (a.full or 0) >= NEARLY_FULL or want.on not in ("", a.on):
            return False
        if not kinds:
            return True
        kind = kinds.get(a.on)          # None: its login is not one of this round's, so it would forget everything
        return kind is not None and not kind.blocked and (bool(want.on) or maker is None or kind.how in ("subscription", maker.how))     # like sources.choose
    found = [a for a in swarm.agents if fits(a)]
    return min(found, key=lambda a: (a.id in view.answering, maker is not None and a.cli == maker.cli, a.full or 0)).id if found else None


class _Parts:
    """How far each part is: its turns are those of wave 1, with its place as lane."""

    def __init__(self, view: JobView, parts: tuple[Part, ...]) -> None:
        self.parts, self.before = parts, plans.before(parts)
        self.turns = [[s for s in view.sessions if s.role == "work" and s.wave == 1 and s.lane == n] for n in range(len(parts))]
        self.busy = {r.lane for r in view.running if r.role == "work" and r.wave == 1} | {lane for wave, lane in view.waiting if wave == 1}
        self.needed = {n for p in parts for n in p.after}
        self.order = sorted(range(len(parts)), key=lambda n: len(self.before[n]))       # none before what it needs

    def made(self, n: int) -> SessionRecord | None:
        """What came of it: the last turn that left something, else the last that was not lost."""
        done = [s for s in self.turns[n] if not s.lost]
        return next((s for s in reversed(done) if s.patch_digest), done[-1] if done else None)

    def passed(self, n: int) -> bool:
        s = self.made(n)
        return s is not None and (s.screen_verdict in CANDIDATE_VERDICTS if s.patch_digest else s.cli_ok)

    def todo(self, n: int) -> str:
        """start | repair | "": there is nothing more to do for it."""
        turns, made = self.turns[n], self.made(n)
        if made is None:
            return "" if len(turns) >= TRIES or any(s.ended_by == REFUSED for s in turns) else "start"
        return "repair" if (n in self.needed and made.patch_digest and not self.passed(n) and all(map(self.passed, self.before[n]))
                            and len(self.repairs(n)) < REPAIRS) else ""

    def repairs(self, n: int) -> list[SessionRecord]:
        first = next(i for i, s in enumerate(self.turns[n]) if not s.lost)
        return self.turns[n][first + 1:]

    def ready(self, n: int) -> bool:
        return n not in self.busy and all(m not in self.busy and not self.todo(m) for m in self.before[n])

    def joined(self, some) -> list[tuple[str, str | None]]:
        """The patches of these parts, in an order in which they can be put together, each with what it started from."""
        out = {}
        for n in self.order:
            if n in some and (made := self.made(n)) and made.patch_digest:
                start = next(s for s in self.turns[n] if not s.lost).parent_digest
                if made.patch_digest != start:              # else it changed nothing of what it found
                    out.setdefault(made.patch_digest, start)
        return list(out.items())

    def ends(self, some) -> list[SessionRecord]:
        """The fewest results that hold the work of all of these."""
        some = [n for n in self.order if n in some and (m := self.made(n)) and m.patch_digest]
        return [self.made(n) for n in some if not any(n in self.before[m] for m in some)]


def _part(view: JobView, plan: Plan, at: _Parts, n: int, hold: int) -> WorkOrder:
    """The next turn of a part."""
    part, turns = plan.parts[n], at.turns[n]
    more = dict(handoff="", hold_micros=hold, lane=n, wave=1, area=part.area, requirements=part.requirements, after=part.after)
    if at.todo(n) == "repair":
        return _repair(view, plan, at.made(n), [s for s in turns if not s.lost], at.repairs(n), **more)
    needs = {m: at.made(m) for m in at.order if m in at.before[n]}
    ends, joined = at.ends(needs), at.joined(needs)
    start = {} if not ends else {"parent_digest": ends[0].patch_digest} if len(ends) == 1 else {
        "parent_digest": None, "join": tuple(d for d, _ in joined), "starts": tuple(s for _, s in joined)}
    found = {m: "" if at.passed(m) else "\n".join(failure(s)) if s and s.patch_digest else "It ended without a result." for m, s in needs.items()}
    # a new one that was lost goes on under the name the others know
    who = part.agent.id if part.agent else turns[-1].agent if turns else None
    prompt, again = task_prompt(view, plan, n, needs, found), task_prompt(view, plan, n, needs, found, goes_on=True)
    if needs and "join" not in start:                     # nothing is put together, so nothing can be in conflict
        prompt, again = with_conflicts(prompt, []), with_conflicts(again, [])
    return WorkOrder(**{"parent_digest": None, **start}, **more, prompt=prompt, again=again, brief=_brief(part.task),
                     task="" if part.direct else without(part.task), agent=who, want=part.want, nth=part.nth, fresh=part.fresh,
                     handed=tuple((a.id, a.tasks[-1] if a.tasks else "its earlier work") for a in part.given), why=part.why)


def _repair(view: JobView, plan: Plan, last: SessionRecord, made: list[SessionRecord], repairs: list[SessionRecord], **more) -> WorkOrder:
    """`made`: the results so far, `last` too; `repairs`: the turns that tried. The second one looks at it afresh."""
    tried = [s for s in made if s is not last]
    fresh = any(not s.lost for s in repairs)
    return WorkOrder(parent_digest=last.patch_digest, prompt=repair_prompt(view, plan, last, tried), again=repair_prompt(view, plan, last, tried, goes_on=True),
                     agent=last.agent, fresh=fresh and last.agent is not None, brief="repair it: " + failure(last)[0], **more)


def _work(view: JobView, plan: Plan, margin: int, least: int) -> Decision:
    work = [s for s in view.sessions if s.role == "work"]
    running = {(r.wave, r.lane) for r in view.running if r.role == "work"}
    parts, at = plan.parts, _Parts(view, plan.parts)
    answers_first = False
    together = any(wave > 1 for wave, _ in (*running, *((s.wave, s.lane) for s in work)))      # then no part starts any more
    for n, part in enumerate(parts):
        if together or not at.todo(n) or not at.ready(n):
            continue
        hold = _share(view, WORK_PERCENT, len(parts), least)
        order = _part(view, plan, at, n, hold)
        if order.agent in view.answering:
            answers_first = True
            continue
        if hold and not _full(view, margin):
            return order
    if running or answers_first or any(w <= 1 for w, _ in view.waiting):
        return Wait()
    later = [s for s in work if s.wave > 1]
    results = [at.made(n) for n in range(len(parts))]
    made = [s for s in results if s and s.patch_digest]
    if not made and not any(s.patch_digest for s in later if not s.lost):
        return Stop("answered" if any(s.ended_by == "completed" and s.cli_ok for s in work if not s.lost) else "no_candidate")
    wave = max(s.wave for s in work) + 1
    hold = 0 if _full(view, margin) else _share(view, LATER_PERCENT, 1, least)

    if len(parts) > 1 and not any(not s.lost and s.patch_digest for s in later):
        if hold and len(later) < TRIES and all(s.lost for s in later):
            who = _helper(view, JOIN, made)
            if who in view.answering:
                return Wait()
            joined = at.joined(range(len(parts)))
            return WorkOrder(parent_digest=None, join=tuple(d for d, _ in joined), starts=tuple(s for _, s in joined), handoff="",
                             prompt=join_prompt(view, parts, results), again=join_prompt(view, parts, results, _agent(view, who)),
                             hold_micros=hold, wave=wave, lane=JOIN, other_than=made[0].source, agent=who,
                             brief="put the parts together and check the whole")
        ends = at.ends(range(len(parts)))
        return _best(view, ends if len(ends) == 1 else [])       # one part alone is not what was asked, but all there is

    chain = [s for s in ([] if len(parts) > 1 else made) + later if not s.lost and s.patch_digest]
    last = chain[-1]
    if last.screen_verdict in CANDIDATE_VERDICTS:
        checks = [s for s in later if s.lane == CHECK]
        if plan.check and len(parts) == 1 and hold and len(checks) < TRIES and all(s.lost for s in checks):
            who = _helper(view, CHECK, [last], plan.checker)
            if who in view.answering:
                return Wait()
            return WorkOrder(parent_digest=last.patch_digest, prompt=check_prompt(view, parts[0], last),
                             again=check_prompt(view, parts[0], last, _agent(view, who)), handoff="", hold_micros=hold,
                             wave=wave, lane=CHECK, other_than=last.source, brief="check this result and finish it", want=plan.checker, agent=who)
        return Freeze(last.patch_digest)
    repairs = [s for s in later if s.lane == REPAIR]
    if hold and len(repairs) < REPAIRS:
        if last.agent in view.answering:
            return Wait()
        return _repair(view, plan, last, chain, repairs, handoff="", hold_micros=hold, wave=wave, lane=REPAIR)
    return _best(view, chain)


def _agent(view: JobView, who: UUID | None) -> AgentView | None:
    return next((a for a in view.swarm.agents if a.id == who), None)


def _best(view: JobView, sessions: list[SessionRecord]) -> Decision:
    """The best there is, also if it failed: the outcome is then a failure, but the person can look at it and take it."""
    best = best_candidate(replace(view, sessions=tuple(sessions))) or best_failed(sessions)
    return Freeze(best.patch_digest) if best is not None else Stop("no_candidate")


def _team(view: JobView, plan: Plan) -> Plan:
    """With who does each part."""
    return replace(plan, parts=_named(view, plan.parts if plan.do == "compete" else _owners(view, plan.parts)))


def _owners(view: JobView, parts: tuple[Part, ...]) -> tuple[Part, ...]:
    """Agents that are there, for parts that are for a new one but whose files are theirs: who remembers and has room, then who
    would have to start anew, and of these who owns most. Whom the plan or the person names does what they are named for."""
    swarm = view.swarm
    if swarm.owners is not None and len(swarm.owners) == len(parts):            # as it was decided
        there = {a.id: a for a in (*swarm.agents, *((swarm.orchestrator,) if swarm.orchestrator else ()), *((swarm.to,) if swarm.to else ()))}
        return tuple(_given_to(p, there.get(who), why, fresh) for p, (who, why, fresh) in zip(parts, swarm.owners))
    kinds, taken, chosen = {k.id: k for k in swarm.kinds}, {p.agent.id for p in parts if p.agent}, {}

    def can(a: AgentView, want: Want) -> bool:
        kind = kinds.get(a.on)              # None: its login is not one of this round's, so it would forget everything
        asked = kinds.get(want.on)
        return a.goes_on and a.id not in taken and (not kinds or kind is not None and not kind.blocked and (
            kind.how != "api" or asked is None or asked.how == "api"))          # nothing that costs money instead of what does not
    fits = sorted(((_nearly_full(a), -share, -close, a.full or 0, n, i) for n, p in enumerate(parts) if p.agent is None and p.area
                   for i, a in enumerate(swarm.agents) if can(a, p.want) for share, close in (areas.owned(p.area, a, swarm.agents),) if share > MOST))
    for *_, n, i in fits:
        a = swarm.agents[i]
        if n not in chosen and a.id not in taken:
            chosen[n] = a
            taken.add(a.id)
    out = []
    for n, p in enumerate(parts):
        a, why = p.agent or chosen.get(n), p.why
        if n in chosen:
            why = f"{a.name} has worked on these files" + (f' (the orchestrator wanted a new agent: "{p.why}")' if p.why else "")
        if full := a is not None and _nearly_full(a):
            why += "; " * bool(why) + f"its memory was {a.full}% full, so it starts with a new conversation"
        out.append(_given_to(p, a, why, full))
    return tuple(out)


def _nearly_full(a: AgentView) -> bool:
    return (a.full or 0) >= NEARLY_FULL


def _given_to(part: Part, a: AgentView | None, why: str, fresh: bool) -> Part:
    if a is None:
        return replace(part, agent=None, why=why)
    want = part.want if part.agent or part.want.on == a.on else Want()       # what was meant for another kind
    return replace(part, agent=a, why=why, fresh=fresh, want=want, given=tuple(g for g in part.given if g.id != a.id))


def _named(view: JobView, parts: tuple[Part, ...]) -> tuple[Part, ...]:
    """With what the agent of each part is called. New ones get their names in the order of the parts, whichever starts first."""
    out, nth = [], view.swarm.first_new
    for p in parts:
        out.append(replace(p, name=p.agent.name) if p.agent else replace(p, name=agent_name(nth), nth=nth))
        nth += p.agent is None
    return tuple(out)
