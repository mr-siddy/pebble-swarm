"""The strategy `orchestrated`: a project's orchestrator reads each message and decides who does what. Pure, like
`swarm.strategies`: the plan is read from what the orchestrator said, so a restarted runner decides the same.

The orchestrator is an agent like the others. It sees the project, but of its changes only the documents of a design or a
plan are kept (`_with_documents`); it ends with a
block (swarm.plans) that says one of

  answer    its words are the answer, and nobody else starts;
  ask       up to three questions to the person. The round is over, and their answer is the next message. Not twice in a row,
            unless the two work out a design or a plan ("design": true; the skills of swarm.skills);
  work      as many agents as it wants, each with its own part, at the same time, or after the parts it needs. One that is
            named goes on with its own conversation, and can take over what others did before ("from"). Code puts the results
            together (Merge);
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

Once all parts are over, there is one whole result, and all that follows is about that (`_whole`):

  - where the parts do not fit together, the agent whose files these are settles it;
  - a part that left nothing is asked for once more, now on top of what the others did, unless others did all it was for
    (`_covered`). If still nothing comes of it, the card says so (`open_ends`);
  - what fails goes back to the agent whose files or whose requirement it is (`_owner`), at most REPAIRS times, the second time
    with a new conversation;
  - a checker looks at it if several parts were put together, a requirement is not proven, one failed twice, or the plan asks for
    it: at most CHECKS times. It is new each time, no agent of the project, and what it changes is thrown away. Only a test of
    it that fails sends the work back; the runner tries that, and then the result has failed like by any other test. Without
    money or time for a check, or if no login gets free for it (`given_up`), it goes on without, and the card says so, too;
  - if nobody settles what does not fit, the most parts that do fit are put together, so that there is something to look at
    (`_rest`). That is not what was asked, so the round has failed whatever the tests say.

If nothing is good in the end, the best that failed is frozen all the same: the round fails, but the person sees what there is and can take it.

Together with the builders starts one that builds nothing, role `proof`: it writes hidden tests of what the person asked for
(`_proof`; swarm.proof says what counts). It is no agent of the project, and everything else here is decided as if it were not
there. Only a `whole` result is held against them, and until they are there it counts as one that is still being made
(`held`). `proofs` says when nothing more will come: its turn was lost twice, or there is no money, time or login for it.

With a crew (`SwarmView.crew`) the person named the agents, and there are no others: a plan that gives work to somebody else goes
back like any other mistake, nobody competes, and several parts of one agent follow each other (plans.read). Without a plan the
first of them gets the message. The one that tests is who writes the hidden tests and checks: its kind, model and instructions
count then, and everything else is as without it.

Work sessions carry wave 1 and their part as lane, also when they repair a part that others wait for; later ones a higher wave,
and as lane what they are for. In rounds from before version 0.2 an agent put the parts together: role `work`, lane JOIN.

Agents can write to each other (swarm.talk). The names of new agents follow from the order of the parts (`_named`), so
everybody can be told them before those agents start. A question to an agent that does not work wakes it for a short
session of role `reply`. That is no part of the work: everything else here is decided as if there were none, except that
an agent has one turn at a time, so its work waits until it has answered.
"""
from __future__ import annotations

from collections import Counter
from dataclasses import replace
from typing import Any
from uuid import UUID

from swarm import areas, plans, proof
from swarm.attached import without
from swarm.crew import Want, tester
from swarm.names import agent_name
from swarm.plans import Part, Plan, designs, questions, read, without_plan  # noqa: F401 - used through this module
from swarm.prompts import (_brief, _others, back_prompt, before_answers, check_prompt, compete_prompt, finish_prompt, named_files, proof_prompt, repair_prompt, reply_prompt,
                           learned, manner, route_prompt, task_prompt, with_conflicts, with_log, with_start, wrong_with)
from swarm.strategy import CANDIDATE_VERDICTS, best_candidate, best_failed, deadline_guard, failure
from swarm.views import AgentView, Decision, Freeze, JobView, Merge, ProofView, RunningSession, SessionRecord, Stop, Wait, WorkOrder

ORCHESTRATED = "orchestrated"
REFUSED = "model_refused"         # ended_by where the login may not use the model that the person chose, or its own
TRIES = 2                        # at a turn; only a lost one is repeated
REPAIRS = 2
CHECKS = 2                       # in a round, also those that are lost
REPAIR, CHECK, JOIN, FINISH = 0, 1, 2, 3       # lanes of the waves after the first; from FINISH on: what a part left out, by its place
ROUTE_TIMEOUT_S, REPLY_TIMEOUT_S, CHECK_TIMEOUT_S, PROOF_TIMEOUT_S = 1800, 300, 900, 600       # of the first most is for a written plan
# Of the budget above the grading reserve. Held while a turn runs, and what it did not use comes back. The orchestrator runs alone,
# so holding more for it takes nothing from others; with 15 percent of $3, Codex could not go on with a talk about a design
ROUTE_PERCENT, WORK_PERCENT, CHECK_PERCENT, LATER_PERCENT, REPLY_PERCENT, PROOF_PERCENT = 30, 45, 10, 25, 15, 10
SETTLE = "settle what does not fit together"      # the brief of who gets two versions of a file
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
    who = swarm.to or (swarm.agents[0] if swarm.crew else None)
    return plans.whole(Plan("work", (Part(swarm.message, who, direct=swarm.to is not None),)), without(swarm.message))


def asked(reason: str | None, turns: list[tuple[str, str]]) -> tuple[str, ...]:
    """The questions to the person that a round ended with. `reason`: why it ended; `turns`: role and last words of its agents' turns, oldest first."""
    return questions(turns[-1][1]) if reason == "answered" and turns and turns[-1][0] == "route" else ()


def _read(view: JobView, s: SessionRecord) -> Plan | None:
    plan = None if s.lost else read(s.said, view.swarm.agents, view.swarm.kinds, bool(view.swarm.crew))
    return plans.alone(plan) if plan and _small(view) else plan


def _small(view: JobView) -> bool:
    """Only model servers of the person work."""
    return bool(view.swarm.kinds) and all(k.how == "endpoint" for k in view.swarm.kinds)


def _wrong(view: JobView, plan: Plan) -> tuple[str, ...]:
    """Why a plan goes back. What the person wrote is the message, what they told the orchestrator while it decided, and what
    this is the answer to or was left open before."""
    swarm = view.swarm
    if plan.do == "ask" and not plan.design and swarm.rounds and swarm.rounds[-1].questions:
        return ("The person has just answered your questions, so do not ask again. Decide with what you know, and say in \"assumed\" what you take for granted. "
                'Only while you work out a design or a plan with them you may go on asking, with "design": true.',)
    if plan.do == "compete" and swarm.crew:
        return ("The person named the agents, and they do not compete. Give each its own part, by name.",)
    said = [swarm.message, *(text for name, text in swarm.told if swarm.orchestrator and name == swarm.orchestrator.name), *(words for words, _ in swarm.unproven)]
    said += before_answers(swarm)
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
    order = _reply(view, grade_margin_s, min_hold_micros) or order if isinstance(order, Wait) else order
    order = _with_documents(view, order)
    return _of_crew(view, order) if view.swarm.crew and isinstance(order, WorkOrder) else order


def _documents(view: JobView) -> str | None:
    """The design and the plan that the orchestrator wrote down in this round."""
    return next((s.documents for s in reversed(view.sessions) if s.role == "route" and not s.lost and s.documents), None)


def _with_documents(view: JobView, order: Decision) -> Decision:
    """The work starts from them, so the agents can read them and they are in the result. Like all that a part started from, they have
    to come first when parts are put together."""
    left = _documents(view)
    if left is None:
        return order
    if isinstance(order, Merge):
        return replace(order, patches=(left, *order.patches), starts=(None, *(order.starts or (None,) * len(order.patches))))
    if not isinstance(order, WorkOrder) or order.role not in ("work", "route"):
        return order
    if order.join:
        return replace(order, join=(left, *order.join), starts=(None, *(order.starts or (None,) * len(order.join))))
    return order if order.parent_digest else replace(order, parent_digest=left)


def _of_crew(view: JobView, order: WorkOrder) -> WorkOrder:
    """For a member of the crew, with what the person says about how it works. Nobody new is started: what would be for one is for
    a member whose login may use its model, as far as that is known."""
    if order.role == "work" and order.agent is None:
        refused = {s.agent for s in view.sessions if s.ended_by == REFUSED}
        order = replace(order, agent=next((a.id for a in view.swarm.agents if a.id not in refused), view.swarm.agents[0].id), again="")
    how = manner(view.swarm, order)
    return replace(order, prompt=order.prompt + how, again=order.again and order.again + how)


def _reply(view: JobView, margin: int, least: int) -> WorkOrder | None:
    """Wake an agent for the oldest question that somebody who works still waits for."""
    at_work, sessions = {r.agent for r in view.running}, {r.attempt_id for r in view.running if r.role != "reply"}
    hold = _share(view, REPLY_PERCENT, 1, least)
    # held, not spent: less would not do for one request of some models. A repair has to stay possible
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
    if not isinstance(order, WorkOrder) or order.role == "check":        # that one writes to nobody, and nobody to it
        return order
    return with_log(view, plan.parts, replace(order, names=_others(view, plan.parts)))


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
    return WorkOrder(parent_digest=None, prompt=proof_prompt(view, plan, asked, wrong or None), handoff="", hold_micros=hold, role="proof", wave=1, want=_tests_as(view),
                     session_timeout_s=takes, other_than=next(filter(None, builders), None), requirements=tuple(r.id for r in asked),
                     brief="put the hidden tests right" if wrong else "write hidden tests of what was asked")


def _tests_as(view: JobView, otherwise: Want = Want()) -> Want:
    """Kind and model of who tests, if the person named somebody."""
    mate = tester(view.swarm.crew)
    return mate.want if mate else otherwise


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
    """These results wait for the tests, or these tests of a checker for their run. Until then they count as still being made, so
    that nothing is built on them."""
    wait = [s for s in view.sessions if (s.proof_digest if s.role == "check" else s.patch_digest) in digests]
    return replace(view, sessions=tuple(s for s in view.sessions if s not in wait), running=(
        *view.running, *(RunningSession(s.role, s.lane, s.wave, s.parent_digest, view.now, None, s.attempt_id, s.source) for s in wait)),
                   running_attempts=view.running_attempts + sum(s.role != "merge" for s in wait))        # that one is no session


def agreed_on(view: JobView) -> str:
    """All that names something: the tests may use that, and nothing that somebody only guesses."""
    plan = plan_of(view)
    said = [*before_answers(view.swarm), view.swarm.message]
    if plan is not None:
        said += [x for r in plan.requirements for x in (r.words, r.expect)] + [x for i in plan.interfaces for x in (i.name, i.spec)] + [plan.start]
    return "\n".join(said)


def _share(view: JobView, percent: int, ways: int, least: int) -> int:
    """A share of the budget above the grading reserve; 0 if there is not that much left."""
    spendable = view.cap_micros - view.grading_reserve_micros
    hold = min(max(spendable * percent // 100 // ways, least), view.cap_micros - view.committed_micros)
    return hold if hold >= least else 0


def _full(view: JobView, margin: int) -> bool:
    return sum(s.role != "merge" for s in view.sessions) + view.running_attempts >= view.max_sessions or deadline_guard(view, margin)


def _route(view: JobView, margin: int, least: int) -> WorkOrder | None:
    hold, takes = _share(view, ROUTE_PERCENT, 1, least), min(ROUTE_TIMEOUT_S, view.session_timeout_s)
    if not hold or _full(view, margin):
        return None
    who = view.swarm.orchestrator
    order = WorkOrder(parent_digest=None, prompt=route_prompt(view, False), again=route_prompt(view, True), handoff="",
                      hold_micros=hold, role="route", session_timeout_s=takes,
                      brief="read the message and decide who does what", agent=who.id if who else None, log="write", findings=tuple(f.id for f in learned(view)))
    bad = next(((s, plan) for s in reversed(view.sessions) if s.role == "route" and (plan := _read(view, s))), None)
    if bad is None:
        return order
    # a better plan is of no use if nothing is left to carry it out
    if (view.cap_micros - view.committed_micros - hold < least
            or deadline_guard(replace(view, session_timeout_s=takes + view.session_timeout_s), margin)):
        return None
    wrong = _wrong(view, bad[1])
    return replace(order, prompt=back_prompt(view, bad[0], wrong), again=back_prompt(view, bad[0], wrong, goes_on=True), brief="put the plan right")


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
            if n in some and self.left(n):
                out.setdefault(self.made(n).patch_digest, self.start(n))
        return list(out.items())

    def start(self, n: int) -> str | None:
        return next(s for s in self.turns[n] if not s.lost).parent_digest

    def left(self, n: int) -> bool:
        """Whether it changed something, beside what it found."""
        made = self.made(n)
        return made is not None and made.patch_digest is not None and made.patch_digest != self.start(n)

    def changed(self, n: int) -> set[str]:
        """The files that are different since it began."""
        made = self.made(n)
        return _paths(made) - {p for m in self.before[n] for p in _paths(self.made(m))}

    def agent(self, n: int) -> UUID | None:
        turns, part = self.turns[n], self.parts[n]
        return turns[-1].agent if turns else part.agent and part.agent.id

    def ends(self, some) -> list[SessionRecord]:
        """The fewest results that hold the work of all of these."""
        some = [n for n in self.order if n in some and (m := self.made(n)) and m.patch_digest]
        return [self.made(n) for n in some if not any(n in self.before[m] for m in some)]


def _part(view: JobView, plan: Plan, at: _Parts, n: int, hold: int) -> WorkOrder:
    """The next turn of a part."""
    part, turns = plan.parts[n], at.turns[n]
    more = dict(handoff="", hold_micros=hold, lane=n, wave=1, area=part.area, requirements=part.requirements, after=part.after)
    if at.todo(n) == "repair":
        return _repair(view, plan, at.made(n), [s for s in turns if not s.lost], at.repairs(n), who=at.made(n).agent, **more)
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


def _repair(view: JobView, plan: Plan, last: SessionRecord, made: list[SessionRecord], repairs: list[SessionRecord], *, who: UUID | None, **more) -> WorkOrder:
    """`made`: the results so far, `last` too; `repairs`: the turns that tried. The second one looks at it afresh."""
    tried = [s for s in made if s is not last]
    fresh = any(not s.lost for s in repairs)
    return WorkOrder(parent_digest=last.patch_digest, prompt=repair_prompt(view, plan, last, tried, who), again=repair_prompt(view, plan, last, tried, who, goes_on=True),
                     agent=who, fresh=fresh and who is not None, brief="repair it: " + wrong_with(plan, last)[0], **more)


def _work(view: JobView, plan: Plan, margin: int, least: int) -> Decision:
    work = [s for s in view.sessions if s.role in ("work", "merge", "check")]
    running = {(r.wave, r.lane) for r in view.running if r.role in ("work", "merge", "check")}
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
    if not any(s.patch_digest for s in work):
        return Stop("answered" if any(s.ended_by == "completed" and s.cli_ok for s in work if s.role == "work" and not s.lost) else "no_candidate")
    if len(parts) > 1 and not _results(later):
        if at.joined(range(len(parts))) and len(later) < TRIES:
            return _merge(plan, at, range(len(parts)), work)
        return _rest(view, plan, at, later, margin)
    return _whole(view, plan, at, later, margin, least)


def _merge(plan: Plan, at: _Parts, some, work: list[SessionRecord]) -> Merge:
    joined = at.joined(some)
    said = "\n\n".join(f"{plan.parts[n].name}: {m.said.strip()}" for n in range(len(plan.parts)) if n in some and (m := at.made(n)) and m.said.strip())
    return Merge(tuple(d for d, _ in joined), max(s.wave for s in work) + 1, JOIN, tuple(s for _, s in joined), said)


def _results(later: list[SessionRecord]) -> list[SessionRecord]:
    """The whole results, oldest first."""
    return [s for s in later if not s.lost and s.patch_digest and s.role != "check"]


def _chain(plan: Plan, at: _Parts, later: list[SessionRecord]) -> list[SessionRecord]:
    first = [m for m in [at.made(0)] if m and m.patch_digest] if len(plan.parts) == 1 else []
    return first + _results(later)


def _whole(view: JobView, plan: Plan, at: _Parts, later: list[SessionRecord], margin: int, least: int) -> Decision:
    """What is still to be done with the whole result; its turns are `later`."""
    chain, wave = _chain(plan, at, later), max(s.wave for s in (*at.turns[0], *later)) + 1
    if _again(later):
        return _rest(view, plan, at, later, margin)
    last, hold = chain[-1], 0 if _full(view, margin) else _share(view, LATER_PERCENT, 1, least)
    more = dict(handoff="", hold_micros=hold, wave=wave)
    if hold and not _conflicts(last) and (n := next(iter(_undone(plan, at, later, again=True)), None)) is not None:
        part = plan.parts[n]
        # one whose login may not use its model would end the same way
        who = None if any(s.ended_by == REFUSED for s in at.turns[n]) else at.agent(n)
        if who in view.answering:
            return Wait()
        return WorkOrder(parent_digest=last.patch_digest, prompt=finish_prompt(view, plan, n, at.made(n)), again=finish_prompt(view, plan, n, at.made(n), goes_on=True),
                         lane=FINISH + n, agent=who, task=without(part.task), brief="do what is still missing: " + _brief(part.task),
                         area=part.area, requirements=part.requirements, **more)
    good, checks = _good(last), [s for s in later if s.role == "check"]
    # turns count, also one that changed nothing: its maker then thinks that the work is right, and the test may be wrong
    tried = [s for s in chain if s.lane < FINISH or s.patch_digest != s.parent_digest]       # who did what was missing was not told of it
    twice = tuple(sorted(_failed(last) & {n for s in tried[:-1] for n in _failed(s)}))
    if (_wants_check(view, plan, at, last) if good else twice) and not _checked(last, checks) and len(checks) < CHECKS and (wave, CHECK) not in view.given_up:
        within = replace(view, session_timeout_s=min(CHECK_TIMEOUT_S, view.session_timeout_s))
        if not _full(within, margin) and (money := _share(view, CHECK_PERCENT, 1, least)):
            most = max(range(len(plan.parts)), key=lambda n: (len(at.changed(n)), -n))
            maker = last.source if last.role != "merge" else at.made(most) and at.made(most).source
            return WorkOrder(parent_digest=last.patch_digest, prompt=check_prompt(view, plan, last, twice), role="check", lane=CHECK, other_than=maker,
                             want=_tests_as(view, plan.checker), brief="check this result, without changing it", proofs=twice, session_timeout_s=within.session_timeout_s,
                             **{**more, "hold_micros": money})
    if good:
        return Freeze(last.patch_digest)
    repairs = [s for s in later if s.lane == REPAIR]
    if any(_conflicts(s) for s in later) and (first := next((s for s in repairs if not s.lost), None)):
        repairs.remove(first)                                   # it settled what did not fit: nothing had failed yet
    if hold and len(repairs) < REPAIRS:
        who = last.agent if len(plan.parts) == 1 else at.agent(_owner(plan, at, last))
        if who in view.answering:
            return Wait()
        order = _repair(view, plan, last, chain, repairs, lane=REPAIR, who=who, **more)
        return replace(order, brief=SETTLE) if _conflicts(last) and not repairs else order
    best = _best(view, chain)
    return _rest(view, plan, at, later, margin) if isinstance(best, Stop) and _conflicts(last) else best


# ---- if nobody settles what does not fit together

def _again(later: list[SessionRecord]) -> list[SessionRecord]:
    """The turns that put only some parts together, after all of them did not fit."""
    first = next((s for s in later if s.role == "merge" and not s.lost), None)
    return [s for s in later if first and s.role == "merge" and s.wave > first.wave]


def _fitting(at: _Parts, later: list[SessionRecord]) -> set[int]:
    """The most parts that changed none of the disputed files in different ways, each with what it is built on. One alone if
    that does not help."""
    torn, left = {f for s in _results(later) for f in _conflicts(s)}, [n for n in at.order if at.left(n)]
    files = {n: at.changed(n) & torn for n in left}

    def clash(n: int, m: int) -> bool:
        return n not in at.before[m] and m not in at.before[n] and bool(files[n] & files[m])
    kept: set[int] = set()
    for n in sorted(left, key=lambda n: (sum(clash(n, m) for m in left), -len(at.changed(n)), n)):
        more = kept | {n} | {m for m in at.before[n] if m in files}
        if not any(clash(a, b) for a in more for b in more if a < b):
            kept = more
    if kept != set(left):
        return kept
    n = max(left, key=lambda n: (at.passed(n), len(at.before[n]), len(at.changed(n)), -n))
    return {n} | {m for m in at.before[n] if m in files}


def _rest(view: JobView, plan: Plan, at: _Parts, later: list[SessionRecord], margin: int) -> Decision:
    """Something to look at where there is no whole: the parts that fit together, or one of them."""
    again, some = _again(later), _fitting(at, later) if any(at.left(n) for n in at.order) else set()
    if done := next((s for s in again if not s.lost), None):
        if best_failed([done]):
            return Freeze(done.patch_digest)
    elif _results(later) and len(at.ends(some)) > 1 and len(again) < TRIES and not out_of_time(view, margin):
        return _merge(plan, at, some, [s for s in view.sessions if s.role in ("work", "merge", "check")])
    alone = [at.made(n) for n in sorted(some, key=lambda n: (-len(at.before[n]), -len(at.changed(n)), n)) if at.left(n)]       # of equals the first
    ends = at.ends(some)
    return _best(view, ends if len(ends) == 1 and best_failed(ends) else alone)


def _part_of(plan: Plan, at: _Parts, later: list[SessionRecord], digest: str) -> set[int] | None:
    """The parts that are in this result if it is one of `_rest`; None if it is a whole one."""
    if len(plan.parts) == 1:
        return None
    if any(s.patch_digest == digest for s in _again(later)):
        return _fitting(at, later)
    if any(s.patch_digest == digest for s in _results(later)):
        return None
    n = next((n for n in reversed(at.order) if at.left(n) and at.made(n).patch_digest == digest), None)
    return None if n is None or {m for m in at.order if at.left(m)} <= {n, *at.before[n]} else {n} | {m for m in at.before[n] if at.left(m)}


def _conflicts(s: SessionRecord) -> tuple[str, ...]:
    """The files in which two versions wait for somebody to settle them."""
    return s.conflicts or tuple((s.screen_metrics.get("gate") or {}).get("conflicts") or ())


def _good(s: SessionRecord) -> bool:
    return s.screen_verdict in CANDIDATE_VERDICTS and not s.conflicts and not s.rebuild


def _states(s: SessionRecord) -> dict[int, str]:
    """What the hidden tests say of each requirement; {} if they say nothing."""
    found = (s.screen_metrics.get("proof") or {}).get("requirements") or {}
    return {int(n): x.get("state", "") for n, x in found.items()}


def _failed(s: SessionRecord) -> set[int]:
    return {n for n, state in _states(s).items() if state == "failed"}


def _undone(plan: Plan, at: _Parts, later: list[SessionRecord], again: bool = False) -> list[int]:
    """The parts of which nothing is in the whole. `again`: those that nobody was asked for again."""
    if len(plan.parts) == 1:
        return []
    turns = {n: [s for s in later if s.lane == FINISH + n] for n in at.order if not at.left(n)}
    if again:
        looks = {r.id for r in plan.requirements if r.proof == "look"}      # no test would show that it is missing, so better ask
        return [n for n, tried in turns.items() if len(tried) < TRIES and all(s.lost for s in tried)
                and (looks & set(plan.parts[n].requirements) or not _covered(plan, at, n, tried))]
    return [n for n, tried in turns.items() if not any(not s.lost and s.patch_digest and s.patch_digest != s.parent_digest for s in tried)
            and not _covered(plan, at, n, tried)]


def _covered(plan: Plan, at: _Parts, n: int, tried: list[SessionRecord]) -> bool:
    """Whether a part rightly changed nothing: its agent ended as it should, and others that did something have all its requirements."""
    mine, others = set(plan.parts[n].requirements), {i for m in at.order if at.left(m) for i in plan.parts[m].requirements}
    return bool(mine) and mine <= others and any(not s.lost and s.cli_ok and s.ended_by == "completed" for s in (*at.turns[n], *tried))


def _wants_check(view: JobView, plan: Plan, at: _Parts, last: SessionRecord) -> bool:
    if plan.check or len(at.joined(range(len(plan.parts)))) > 1:
        return True
    states = _states(last)
    return not _small(view) and any(r.proof != "look" and states.get(r.id) == "unproven" for r in plan.requirements)


def _checked(s: SessionRecord, checks: list[SessionRecord]) -> bool:
    return any(not c.lost and c.parent_digest == s.patch_digest for c in checks)


def _owner(plan: Plan, at: _Parts, last: SessionRecord) -> int:
    """The part whose agent repairs the whole: the one that has most of the files that do not fit together, else of the requirements
    that failed, else of the files that the failure names; else the one that changed most."""
    parts = range(len(plan.parts))
    changed = [at.changed(n) for n in parts]

    def of(files) -> Counter:
        out: Counter = Counter()
        for f in files:
            out.update([n for n in parts if any(areas.covers(p, f) for p in plan.parts[n].area)] or [n for n in parts if f in changed[n]])
        return out
    failed = _failed(last)
    for count in (of(_conflicts(last)), Counter(n for n in parts for i in plan.parts[n].requirements if i in failed),
                  of(named_files("\n".join(wrong_with(plan, last)), set().union(*changed)))):
        if count:
            return max(count, key=lambda n: (count[n], len(changed[n]), -n))
    return max(parts, key=lambda n: (len(changed[n]), -n))


def _paths(s: SessionRecord | None) -> set[str]:
    return {c["path"] for c in (s.screen_metrics.get("gate") or {}).get("changes") or ()} if s else set()


def open_ends(view: JobView, digest: str, margin: int) -> dict[str, list]:
    """What the card has to say of the result that is frozen, beside what was proven: `undone`, the requirements of parts that
    nobody did, `apart`, those of parts that are not in it because they do not fit, and `risks`. `failed`: the verdict that it
    gets even if its tests pass, because it is not the whole."""
    view = without_replies(view)
    plan = plan_of(view) if view.swarm is not None and view.strategy == ORCHESTRATED else None
    if plan is None or plan.do != "work":
        return {}
    at, later = _Parts(view, plan.parts), [s for s in view.sessions if s.wave > 1 and s.role in ("work", "merge", "check")]
    if (some := _part_of(plan, at, later, digest)) is not None:
        out = [n for n in range(len(plan.parts)) if at.left(n) and n not in some]
        there, files = {i for n in some for i in plan.parts[n].requirements}, sorted({f for s in _results(later) for f in _conflicts(s)})
        who = "; ".join(f"{plan.parts[n].name} ({_brief(plan.parts[n].task)})" for n in out[:5]) + "; …" * (len(out) > 5)
        why = (f"nobody settled what does not fit together in {', '.join(files[:5])}" + ", …" * (len(files) > 5)) if files else "the parts could not be put together"
        return {"failed": "rejected:parts", "apart": sorted({i for n in out for i in plan.parts[n].requirements} - there),
                "undone": sorted({i for n in _undone(plan, at, []) for i in plan.parts[n].requirements} - there),
                "risks": [f"This is only a part of the work, because {why}. Left out: {who}."]}
    if (last := next((s for s in reversed(_chain(plan, at, later)) if s.patch_digest == digest), None)) is None:
        return {}
    undone, risks = _undone(plan, at, later[:later.index(last) + 1] if last in later else []), []
    if last.conflicts:
        risks.append(f"Two agents changed these files in different ways, and nobody settled it: {', '.join(last.conflicts[:5])}.")
    if last.rebuild:
        risks.append("The project could not be built after the parts were put together, so what the build writes is from before.")
    checks = [s for s in later if s.role == "check"]
    if _good(last) and _wants_check(view, plan, at, last) and not _checked(last, checks):
        nobody = any(lane == CHECK for _, lane in view.given_up)
        late = deadline_guard(replace(view, session_timeout_s=min(CHECK_TIMEOUT_S, view.session_timeout_s)), margin)
        risks.append("What was changed after the last check was not checked again." if any(not c.lost for c in checks) else
                     "Nobody checked the whole result: " + ("the checks were cut off." if len(checks) >= CHECKS else "no agent was free for it." if nobody else
                                                            "there was no time left for it." if late else "there was no money left for it."))
    out: dict[str, Any] = {"undone": sorted({i for n in undone for i in plan.parts[n].requirements}), "risks": risks}
    return {k: v for k, v in out.items() if v}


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
        if full := a is not None and _nearly_full(a) and not any(parts[m].agent == a for m in p.after):       # once in a round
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
