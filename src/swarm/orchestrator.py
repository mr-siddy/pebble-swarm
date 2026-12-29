"""The strategy `orchestrated`: a project's orchestrator reads each message and decides who does what. Pure, like
`swarm.strategies`: the plan is read from what the orchestrator said, so a restarted runner decides the same.

The orchestrator is an agent like the others. It sees the project, but its changes are thrown away; it ends with a
block that says one of

  answer    its words are the answer, and nobody else starts;
  work      as many agents as it wants, each with its own task, at the same time. One that is named goes on with its own
            conversation. Several results are put together (WorkOrder.join) and one more agent finishes the whole;
  compete   two or more agents try the same task: the rules of adaptive_swarm.

For each agent it may say which kind it should be, with which model and effort (swarm.crew). How many work at once is not
decided here: the runner says which ones have to wait for a login or for memory.

A result that fails its tests goes back to its maker, at most REPAIRS times. A block that cannot be read, or an
orchestrator that is lost twice: one new agent gets the message as it is. A message the person sent to one agent skips
the orchestrator.

Work sessions carry wave 1 and their part as lane; later ones a higher wave, and as lane what they are for.
"""
from __future__ import annotations

import json
import re
from dataclasses import dataclass, replace

from swarm.attached import clip as _clip, without
from swarm import crew
from swarm.crew import Kind, Want
from swarm.strategy import CANDIDATE_VERDICTS, best_candidate, deadline_guard, failure
from swarm.views import AgentView, Decision, Freeze, JobView, RoundView, SessionRecord, Stop, Wait, WorkOrder

ORCHESTRATED = "orchestrated"
REFUSED = "model_refused"         # ended_by where the login may not use the model that the person chose, or its own
TRIES = 2                        # at a turn; only a lost one is repeated
REPAIRS = 2
REPAIR, CHECK, JOIN = 0, 1, 2    # lanes of the waves after the first
ROUTE_TIMEOUT_S = 900
ROUTE_PERCENT, WORK_PERCENT, LATER_PERCENT = 15, 50, 25      # of the budget above the grading reserve
MAX_TASK = 20_000
ROUNDS_TOLD = 8                  # earlier rounds an agent hears of that did not see them
SAID_CHARS = 700
AGENTS_SHOWN = 30
OTHERS_CHARS, DONE_CHARS = 12_000, 36_000      # for the tasks of all others, and for all that was done, in one prompt


@dataclass(frozen=True)
class Part:
    task: str
    agent: AgentView | None = None      # None: a new one
    direct: bool = False                # the person's own words, not the orchestrator's
    want: Want = Want()


@dataclass(frozen=True)
class Plan:
    do: str                             # answer | work | compete
    parts: tuple[Part, ...] = ()        # to compete: the same task for each
    check: bool = False
    checker: Want = Want()


# ---------------------------------------------------------------- reading the plan

_BLOCK = re.compile(r"^[ \t]*(`{3,}|~{3,})[ \t]*(\w*)[^\n]*\n(.*?)^[ \t]*\1[ \t]*$", re.M | re.S)


def _found(said: str) -> tuple[dict, int, int] | None:
    """The last block that is a plan, and where it is."""
    for m in reversed(list(_BLOCK.finditer(said))):
        if m[2].lower() in ("swarm", "json", ""):
            try:
                plan = json.loads(m[3])
            except ValueError:
                continue
            if isinstance(plan, dict) and "do" in plan:
                return plan, m.start(), m.end()
    return None


def without_plan(said: str) -> str:
    """What the orchestrator said, for people."""
    found = _found(said)
    return (said[:found[1]] + said[found[2]:]).strip() if found else said


def read(said: str, agents: tuple[AgentView, ...], kinds: tuple[Kind, ...] = ()) -> Plan | None:
    """The plan in the orchestrator's final message; None if there is none that can be followed."""
    found = _found(said)
    if found is None:
        return None
    plan = found[0]
    if plan["do"] == "answer":
        return Plan("answer") if without_plan(said) else None
    if plan["do"] == "compete":
        task = _task(plan.get("task"))
        who = plan.get("agents")
        wants = [crew.asked(g, kinds) for g in who if isinstance(g, dict)] if isinstance(who, list) else []
        return Plan("compete", tuple(Part(task, want=w) for w in [*wants, Want(), Want()][:max(2, len(wants))])) if task else None
    given = plan.get("agents")
    if plan["do"] != "work" or not isinstance(given, list) or not given:
        return None
    known, parts = {a.name.lower(): a for a in agents}, []
    for g in given:
        task = _task(g.get("task")) if isinstance(g, dict) else ""
        if not task:
            return None
        agent = known.pop(str(g.get("name", "")).strip().lower(), None)     # one agent, one task
        parts.append(Part(task, agent, want=crew.asked(g, kinds, agent.on if agent else "")))
    check = plan.get("check")
    return Plan("work", tuple(parts), check is True or isinstance(check, dict), crew.asked(check, kinds) if isinstance(check, dict) else Want())


def _task(text: object) -> str:
    return text.replace("\0", "").strip()[:MAX_TASK] if isinstance(text, str) else ""


# ---------------------------------------------------------------- deciding

def plan_of(view: JobView) -> Plan | None:
    """What was decided for this round; None while nothing is."""
    swarm = view.swarm
    if swarm.to is not None:
        return Plan("work", (Part(swarm.message, swarm.to, direct=True),))
    turns = [s for s in view.sessions if s.role == "route"]
    if any(r.role == "route" for r in view.running):
        return None
    for s in reversed(turns):
        if not s.lost and (plan := read(s.said, swarm.agents, swarm.kinds)):
            return plan
    if len(turns) >= TRIES or any(not s.lost and s.cli_ok for s in turns):
        return Plan("work", (Part(swarm.message),))
    return None


def decide(view: JobView, compete, *, grade_margin_s: int, min_hold_micros: int) -> Decision:
    """`compete(view)`: the rules for two agents on one task (swarm.strategies)."""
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
        plan = Plan("work", (Part(view.swarm.message),))
    if plan.do == "answer":
        return Stop("answered")
    if view.baseline is None or not view.baseline.ok:
        return Wait()
    if plan.do == "compete":
        routes = sum(s.role == "route" for s in view.sessions)
        wide = len(plan.parts)
        order = compete(replace(view, sessions=tuple(s for s in view.sessions if s.role != "route"), width=wide,
                                max_sessions=min(max(2, view.max_sessions - routes), 4 * wide), prompt=_asked(view, plan.parts[0])))
        return replace(order, want=plan.parts[order.lane].want) if isinstance(order, WorkOrder) and order.wave == 0 else order
    return _work(view, plan, margin, least)


def _share(view: JobView, percent: int, ways: int, least: int) -> int:
    """A share of the budget above the grading reserve; 0 if there is not that much left."""
    spendable = view.cap_micros - view.grading_reserve_micros
    hold = min(max(spendable * percent // 100 // ways, least), view.cap_micros - view.committed_micros)
    return hold if hold >= least else 0


def _full(view: JobView, margin: int) -> bool:
    return len(view.sessions) + view.running_attempts >= view.max_sessions or deadline_guard(view, margin)


def _route(view: JobView, margin: int, least: int) -> WorkOrder | None:
    hold = _share(view, ROUTE_PERCENT, 1, least)
    if not hold or _full(view, margin):
        return None
    who = view.swarm.orchestrator
    return WorkOrder(parent_digest=None, prompt=route_prompt(view, False), again=route_prompt(view, True), handoff="",
                     hold_micros=hold, role="route", session_timeout_s=min(ROUTE_TIMEOUT_S, view.session_timeout_s),
                     brief="read the message and decide who does what", agent=who.id if who else None)


def _work(view: JobView, plan: Plan, margin: int, least: int) -> Decision:
    work = [s for s in view.sessions if s.role == "work"]
    running = {(r.wave, r.lane) for r in view.running if r.role == "work"}
    parts, first = plan.parts, [s for s in work if s.wave == 1]
    for lane, part in enumerate(parts):
        tries = [s for s in first if s.lane == lane]
        if (1, lane) in running | view.waiting or len(tries) >= TRIES or any(not s.lost or s.ended_by == REFUSED for s in tries):
            continue
        hold = _share(view, WORK_PERCENT, len(parts), least)
        if hold and not _full(view, margin):
            others = tuple(p for p in parts if p is not part)
            return WorkOrder(parent_digest=None, prompt=task_prompt(view, part, others), again=task_prompt(view, part, others, goes_on=True),
                             handoff="", hold_micros=hold, lane=lane, wave=1, brief=_brief(part.task),
                             task="" if part.direct else without(part.task), agent=part.agent.id if part.agent else None, want=part.want)
    if running or view.waiting:
        return Wait()
    later = [s for s in work if s.wave > 1]
    made = [s for s in first if not s.lost and s.patch_digest]
    if not made and not any(s.patch_digest for s in later if not s.lost):
        return Stop("answered" if any(s.ended_by == "completed" and s.cli_ok for s in work if not s.lost) else "no_candidate")
    wave = max(s.wave for s in work) + 1
    hold = 0 if _full(view, margin) else _share(view, LATER_PERCENT, 1, least)

    if len(parts) > 1 and not any(not s.lost for s in later):
        if hold and len(later) < TRIES:
            return WorkOrder(parent_digest=None, join=tuple(dict.fromkeys(s.patch_digest for s in made)), handoff="",
                             prompt=join_prompt(view, parts, first), hold_micros=hold, wave=wave, lane=JOIN, other_than=made[0].source,
                             brief="put the parts together and check the whole")
        return _best(view, made if len(made) == 1 else [])       # one part alone is not what was asked, but all there is

    chain = [s for s in ([] if len(parts) > 1 else made) + later if not s.lost and s.patch_digest]
    last = chain[-1]
    if last.screen_verdict in CANDIDATE_VERDICTS:
        checks = [s for s in later if s.lane == CHECK]
        if plan.check and len(parts) == 1 and hold and len(checks) < TRIES and all(s.lost for s in checks):
            return WorkOrder(parent_digest=last.patch_digest, prompt=check_prompt(view, parts[0], last), handoff="", hold_micros=hold,
                             wave=wave, lane=CHECK, other_than=last.source, brief="check this result and finish it", want=plan.checker)
        return Freeze(last.patch_digest)
    repairs = [s for s in later if s.lane == REPAIR]
    if hold and len(repairs) < REPAIRS:
        return WorkOrder(parent_digest=last.patch_digest, prompt=repair_prompt(view, last), again=repair_prompt(view, last, goes_on=True),
                         handoff="", hold_micros=hold, wave=wave, lane=REPAIR, agent=last.agent, brief="repair it: " + failure(last)[0])
    return _best(view, chain)


def _best(view: JobView, sessions: list[SessionRecord]) -> Decision:
    best = best_candidate(replace(view, sessions=tuple(sessions)))
    return Freeze(best.patch_digest) if best is not None else Stop("no_candidate")


def _request(view: JobView) -> str:
    """What the person wants, with all they wrote to agents since."""
    more = "".join(f"\n\nMeanwhile they wrote to {n}: {_clip(t, SAID_CHARS)}" for n, t in view.swarm.told)
    return view.swarm.message + more


def _brief(task: str) -> str:
    line = " ".join(without(task).split())
    return line if len(line) <= 200 else line[:199].rstrip() + "…"


# ---------------------------------------------------------------- what they are told

ROUTE = """\
You are the orchestrator of a swarm of coding agents. The swarm works on one project for one person. All that the \
person writes comes to you first, and you decide who does what. The agents do the work.

The project is in the current directory. Look into it as far as you need to decide well, but do not change it: your \
changes are thrown away. The person waits for you, so be quick.
"""

ROUTE_RULES = """\
How to decide:
- Is it a question, or can you answer from the project and from what you know about it? Then answer it yourself.
- Everything else is work for agents. You choose how many, and there is no limit. One is right for a change that hangs together. Take several when the work has parts that can be done at the same time in different files, and as many as there are such parts: it is done sooner. Each more uses the person's plan or money and has to be fitted to the rest, so start none without a real part of its own.
- You also choose what each agent is: its kind ("on"), and if the usual one does not fit the task, its "model" and "effort". Take a stronger model or more effort for what is hard, a faster one for what is simple. Leave out what does not matter. An agent that is there already keeps its kind.
- Use all the kinds you have. They are good at different things and make different mistakes, and each has a limit of its own: with several tasks give some to each kind, and with one task do not always take the same.
- An agent that worked on something before remembers it. Give it what continues its work. Write "new" for a new agent.
- An agent sees the project, its own earlier work and the task you write, but not this conversation. So write in the task everything it needs, with the person's own wishes, and how to see that it is done. Do not decide details for it that the person left open.
- "check": true lets a second agent, of another kind if there is one, test the result before the person gets it. Use it for large or risky work with one agent; the work of several is always put together and tested by one more. Instead of true you can say who: {"on": "codex"}.
- If it is not clear which way is right and trying is worth the cost, let two or more agents compete.
- If the person only wants the project started, let an agent look up how, or say it yourself if you know. Then the final message must end with one block like this: the command, and on the next line its address if it serves a page. Pebble Swarm offers to run it on the person's computer.
```run
python3 -m app 8000
http://localhost:8000
```

End your final message with one block in exactly one of these three forms:
```swarm
{"do": "answer"}
```
```swarm
{"do": "work", "agents": [{"name": "Flint", "task": "..."}, {"name": "new", "on": "codex", "task": "..."}, {"name": "new", "on": "claude", "model": "...", "effort": "high", "task": "..."}], "check": false}
```
```swarm
{"do": "compete", "task": "...", "agents": [{"on": "claude"}, {"on": "codex"}]}
```
What you write before the block is shown to the person: the whole answer, or one or two plain sentences on who does what. They never see the block.
"""

HOW = """\
How to work:
- Work in the project in the current directory. {start} It may be empty: then create what is needed.
- If you are asked a question, answer it in your final message and leave the files alone. Otherwise put the result in files: only files are kept.
- You may add tests, and change existing ones where the task calls for it. Your result is rejected if it runs fewer tests than the project does now, or if a test fails that passes now. Run them before you finish.
- It is checked in a container with Python 3.12, git and pytest, no network and no other packages. Tests you add must run there.
- The person gets the files you changed, put into their own folder. Do not mention git commits or paths like /work/repo to them.
- You work in a container that is deleted when you finish. A server you start here is only for your own checks: nobody else can open it. Stop it afterwards, and never tell the person that something is running or can be opened now.
- If they ask to start or run the project, or if what you made is something to start, say how at the end of your final message, in exactly this form: one line with the command, then, if it serves a page, one line with its address.
```run
cd frontend && npm install && npm run build && cd .. && python3 -m app 8000
http://localhost:8000
```
  Pebble Swarm shows them this command and, if they agree, runs it on their computer in the project's folder. So it has to work from there, install what the project needs inside the project, and say `python3`, not `python`.
- The person may write to you while you work. Do what they say.
- Your final message is shown to the person who asked: say in a few plain sentences what you made, how to use it, and anything that does not work.
"""

AGAIN = """\
The project in the current directory is as it is now, which can differ from what you remember: read a file again before \
you change it. You are in a new container, so nothing you started before is running. The rules are the same as before: only files are kept, \
the tests must pass, and your final message is for the person.
"""


def _missed(view: JobView, name: str) -> list[RoundView]:
    """The last round this agent worked in, whose end it does not know, and the ones after it."""
    rounds = view.swarm.rounds
    seen = [i for i, r in enumerate(rounds) if any(n == name for n, _ in r.work)]
    return list(rounds[seen[-1] if seen else 0:][-ROUNDS_TOLD:])


def _round(r: RoundView, reader: str) -> str:
    """One earlier round. `reader` knows its own words."""
    out = [f"- The person{f' to {r.to}' if r.to and r.to != reader else ' to you' if r.to else ''}: {_clip(r.text, SAID_CHARS)}"]
    out += [f"  The person to {'you' if n == reader else n}, meanwhile: {_clip(t, SAID_CHARS)}" for n, t in r.told]
    out += [f"  {n} said at the end: {_clip(t, SAID_CHARS)}" for n, t in r.work if n != reader and t.strip()]
    return "\n".join([*out, f"  {r.ended}"])


def _news(view: JobView, name: str) -> str:
    """What happened that this agent has not seen."""
    out, swarm = [], view.swarm
    if missed := _missed(view, name):
        out.append("What happened since you decided or worked last, oldest first:\n" + "\n".join(_round(r, name) for r in missed))
    return "\n\n".join([*out, *_folder(swarm)])


def _folder(swarm) -> list[str]:
    out = []
    if swarm.changed:
        out.append("The person changed these files themselves: " + ", ".join(swarm.changed) + ".")
    if swarm.set_aside:
        out.append("Earlier results did not fit to what the person changed, so the project is now as it is in the person's folder, without them.")
    return out


def _team(view: JobView) -> str:
    agents = view.swarm.agents[-AGENTS_SHOWN:]
    if not agents:
        return "There are no agents yet."
    last = {}
    for r in view.swarm.rounds:
        for name, said in r.work:
            last[name] = _clip(said, 200)
    return "Your agents:\n" + "\n".join(
        f"- {a.name} ({a.cli or 'agent'}){'' if a.goes_on else ', remembers nothing'}: {' '.join(last.get(a.name, 'has not finished anything yet').split())}"
        for a in agents)


def _kinds(view: JobView) -> str:
    swarm = view.swarm
    if not swarm.kinds:
        return ""
    room = "" if swarm.room is None else (f"\nThis computer has memory for about {swarm.room} more agent{'s' * (swarm.room != 1)} at the same time now. "
                                          "If you start more, they wait for their turn.")
    return "New agents can be:\n" + crew.told(swarm.kinds, swarm.picks) + room


def route_prompt(view: JobView, goes_on: bool) -> str:
    parts = [] if goes_on else [ROUTE]
    if goes_on:
        parts.append(_news(view, "Orchestrator"))
    elif view.swarm.rounds or view.swarm.changed:
        parts += ["What was before, oldest first:\n" + "\n".join(_round(r, "") for r in view.swarm.rounds[-ROUNDS_TOLD:]) if view.swarm.rounds else "",
                  *_folder(view.swarm)]
    parts += [_team(view), _kinds(view), f"The person writes now:\n\n{view.swarm.message}", "---\n\n" + ROUTE_RULES]
    return "\n\n".join(p.strip("\n") for p in parts if p) + "\n"


def _asked(view: JobView, part: Part) -> str:
    """The task of a new agent, with what it comes from."""
    swarm, parts = view.swarm, []
    if swarm.rounds:
        parts.append("You join a swarm of agents that works on this project for one person. What was before, oldest first:\n"
                     + "\n".join(_round(r, "") for r in swarm.rounds[-ROUNDS_TOLD:]))
    parts += _folder(swarm)
    if part.direct or part.task == swarm.message:
        parts.append(f"The person asks you:\n\n{part.task}{_request(view).removeprefix(swarm.message)}")
    else:
        parts.append(f"The person's message now, for all agents:\n\n{_clip(_request(view), 8_000)}\n\nYour task, from the swarm's orchestrator:\n\n{part.task}")
    return "\n\n".join(parts) + "\n"


def task_prompt(view: JobView, part: Part, others: tuple[Part, ...], goes_on: bool = False) -> str:
    if goes_on and part.agent:
        news = _news(view, part.agent.name)
        text = (news + "\n\n" if news else "") + (
            f"The person writes to you:\n\n{part.task}\n" if part.direct else
            f"The person wrote to the swarm:\n\n{_clip(_request(view), 8_000)}\n\nYour next task, from the orchestrator:\n\n{part.task}\n")
    else:
        text = _asked(view, part)
    if others:
        text += ("\nOther agents do the other parts at the same time, each in a copy of the project of its own. Leave these to them:\n"
                 + "\n".join(f"- {_clip(p.task, _each(OTHERS_CHARS, others, 600))}" for p in others) + "\n")
    return text + "\n---\n\n" + (AGAIN if goes_on else HOW.format(start="It is as the person has it."))


def _each(room: int, of, most: int) -> int:
    """Characters for each one, so that a prompt for many still fits."""
    return min(most, max(60, room // max(1, len(of))))


def join_prompt(view: JobView, parts: tuple[Part, ...], first: list[SessionRecord]) -> str:
    done, much = [], _each(DONE_CHARS, parts, 1_500 + SAID_CHARS)
    task, said = much * 2 // 3, min(SAID_CHARS, much // 3)
    for lane, p in enumerate(parts):
        s = next((s for s in first if s.lane == lane and not s.lost), None)
        what = ("it was not done: do it" if s is None or not s.cli_ok and not s.patch_digest else
                f"changes are in the project. The agent said: {_clip(s.said, said)}" if s.patch_digest else
                f"no file was changed. The agent said: {_clip(s.said, said)}")
        done.append(f"- {_clip(p.task, task)}\n  Now: {what}")
    return ("Several agents each did a part of one request, at the same time and without seeing each other's work. Their changes were "
            "put together, and that is what you find in the project.\n\n"
            f"The person's request:\n\n{_request(view)}\n\nThe parts:\n" + "\n".join(done) + "\n\n{conflicts}"
            "Your task: make one whole of it. Look for what does not fit together, run it and its tests, add what is missing for the "
            "request and repair what is wrong. The person sees only your final message: describe the whole result.\n\n---\n\n"
            + HOW.format(start="The parts are already in it."))


def with_conflicts(prompt: str, files: list[str]) -> str:
    """The runner knows them only once it has put the parts together."""
    return prompt.replace("{conflicts}", "" if not files else "In these files the parts changed the same lines. Both versions are there, between "
                          "<<<<<<< and >>>>>>>: settle each one.\n" + "\n".join(f"- {f}" for f in files) + "\n\n", 1)


def check_prompt(view: JobView, part: Part, last: SessionRecord) -> str:
    return (_asked(view, part) + "\nAnother agent has done this already, and its result is in the project. It passes its tests, but those were written "
            f"by the same agent, so they prove little. It said:\n\n{_clip(last.said, 2_000)}\n\nYour task: go through the request point by point. Run the "
            "result and see that each part is there and works. Add what is missing, repair what is wrong, and leave alone what is right. The person sees "
            "only your final message: describe the whole result, not only what you changed.\n\n---\n\n"
            + HOW.format(start="The other agent's result is already in it."))


def repair_prompt(view: JobView, last: SessionRecord, goes_on: bool = False) -> str:
    why = "\n".join(failure(last))
    text = f"Your result was tested and is not accepted yet:\n\n{why}\n\nRepair it. Your changes are in the project.\n\n---\n\n"
    if goes_on:
        return text + AGAIN
    return (f"The person's request:\n\n{_request(view)}\n\nAn agent worked on it, and its changes are in the project. They were tested and are not "
            f"accepted yet:\n\n{why}\n\nIt said:\n\n{_clip(last.said, 2_000)}\n\nYour task: repair the result.\n\n---\n\n"
            + HOW.format(start="The changes so far are already in it."))
