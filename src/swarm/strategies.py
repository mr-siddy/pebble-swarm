"""The exploration strategies a job can use. Pure and deterministic, like `swarm.strategy`.
The one a project's swarm normally uses, `orchestrated`, is in swarm.orchestrator.

`decide(view)` picks the rules by `view.strategy`. Every strategy shares the grader, the cap, the
deadline, the ranking and the candidate rule of `swarm.strategy`, so they differ only in how they
spend the budget:

  restarted_solo        one agent at a time, restarted with notes (swarm.strategy.decide).
  independent_branches  up to BRANCHES sessions, each from the base commit, each told nothing about
                        the others, each with the same share of the budget. Best one is frozen.
  planning_team         up to PLANNERS read-only sessions with different angles write plans (their
                        code changes are discarded); then one implementer, restarted like
                        restarted_solo, reads all the plans.
  adaptive_swarm        waves of WAVE sessions that share all evidence. Lane 0 continues from the
                        best tested patch (the runner-up after a wave without gain); lane 1 always
                        starts from the base with a new approach. Stops after STALLED_WAVES waves
                        without gain. An open task has no hidden tests, so there the first patch
                        that passes does not win at once: the wave ends (nobody waits long for a slow
                        agent), then one more session, of another kind of agent if there is one, starts
                        from the best patch, checks it against the request and finishes it.

Shared rules, first match wins: cancel requested -> Stop; baseline missing or broken -> Wait; a
candidate passes the screen -> Freeze it (the target is met: the runner stops the job's other
sessions; for adaptive_swarm on an open task, see above); an open task was answered without changing a file -> Stop("answered"); start another session if the strategy wants one and sessions, money and time allow;
sessions still running -> Wait; otherwise Freeze the best candidate, or Stop("no_candidate").

`decide` returns one session at a time; the runner calls it again after each start, so sessions
run in parallel up to its limit. A hold is committed before the next decision is taken, so the
sessions of one job can never hold more than its cap together.

Sessions carry `role` (work | plan), `lane` and `wave`: stored on the task, so a restarted runner
decides from the same facts.
"""
from __future__ import annotations

from dataclasses import replace

from swarm import orchestrator, strategy
from swarm.orchestrator import ORCHESTRATED
from swarm.strategy import GRADE_MARGIN_S, MIN_HOLD_MICROS, best_candidate, deadline_guard, next_hold
from swarm.views import Decision, Freeze, JobView, SessionRecord, Stop, Wait, WorkOrder

RESTARTED_SOLO = "restarted_solo"
INDEPENDENT = "independent_branches"
PLANNING = "planning_team"
ADAPTIVE = "adaptive_swarm"
STRATEGIES = (RESTARTED_SOLO, INDEPENDENT, PLANNING, ADAPTIVE)      # experiments compare these
ALL = STRATEGIES + (ORCHESTRATED,)      # that one needs a project's swarm (swarm.chats)

BRANCHES = 4
PLANNERS = 4
PLANNING_PERCENT = 40            # of the budget above the grading reserve, for all planners together
PLAN_MAX_BYTES = 2_500           # of each plan, in the implementer's handoff
WAVE = 2
STALLED_WAVES = 2
NO_LIMIT = 1_000_000
CHECKS = 2                       # tries at checking an open task's result; only a lost one is repeated
PATIENCE_S = 300                 # how long a slow agent may take when another's result passed already, or ...
PATIENCE = 3                     # ... this many times as long as that one took

START_BASE = "It is at the original (base) commit: no earlier result is applied."

PLAN_ANGLES = {
    "perf": (
        "Algorithmic complexity: repeated scans, nested loops, work that grows faster than the input.",
        "Data structures and lookups: the wrong container, linear searches, missing indexes.",
        "Allocation, copying, parsing and I/O: temporary objects, conversions, buffering.",
        "Repeated work: what can be computed once, cached, batched or skipped.",
    ),
    "bugfix": (
        "Reproduce the bug and trace it backwards from the wrong result to its cause.",
        "Boundary cases: empty input, first and last items, exact multiples, rounding, unusual values.",
        "The intended behaviour: compare the code with its documentation, names, tests and callers.",
        "The same mistake elsewhere: similar code paths a narrow fix would miss.",
    ),
    "open": (
        "What exactly is being asked for, what it leaves open, and the simplest thing that would satisfy it.",
        "How the existing files are organised, and where this belongs among them.",
        "What could go wrong: odd input, errors, and what already works and must keep working.",
        "How somebody would check that the result does what was asked: examples and tests.",
    ),
}
PLAN_TEMPLATE = "# Plan\n\n(Replace this file with your plan.)\n"
PLAN_ASSIGNMENT = """\
You are one of several planners. Another agent will do the implementation, using your plan.
- Investigate from this angle first: {angle}
- Do not implement the change: any code changes you make are thrown away. You may run code to measure or reproduce.
- Replace the contents of HANDOFF.md with your plan, at most 350 words: the cause you found and the evidence for it, the change to make (files and functions), how to check it, and the risks.
- Write the plan early and refine it. If the angle turns out to be irrelevant, say so and plan what you did find."""
IMPLEMENT_ASSIGNMENT = """\
You are the implementer. HANDOFF.md contains plans written by separate planners who could not see each other's work.
- They can be wrong or contradict each other: check a plan's claims against the code before you rely on it.
- Choose the best approach, or combine compatible ones, and implement it."""
WAVE_ASSIGNMENTS = {
    "direct": "Two agents are starting on this task at the same time. Take the most direct approach you "
              "can justify from the code.",
    "different": "Two agents are starting on this task at the same time, and the other one is taking the most "
                 "direct approach. Look for a different cause or a different kind of solution.",
    "continue": "Improve or repair the result you are starting from, using the evidence in HANDOFF.md.",
    "runner_up": "The last wave brought no gain, so you are starting from the second-best result instead of "
                 "the best one. Improve or repair it, using the evidence in HANDOFF.md.",
    "restart": "No result has passed the correctness checks yet. Use what HANDOFF.md says about the failures, "
               "and do not repeat them.",
    "check": "Other agents built the result you are starting from, and it passes its tests. Those tests were written by "
             "the same agent, so they prove little. Go through the request point by point: run the result and check that "
             "each part is there and works. Add what is missing, repair what is wrong, and leave alone what is right. The "
             "other agents' notes are in HANDOFF.md. The person sees only your final message, not theirs: describe the "
             "whole result, not only what you changed.",
    "new": "Try an approach that none of the earlier sessions in HANDOFF.md has tried.",
}

BRIEFS = {"direct": "do it the most direct way", "different": "do it a different way", "continue": "improve this result",
          "runner_up": "improve the second-best result", "restart": "try again, knowing what failed",
          "check": "check this result and finish it", "new": "try something new", "alone": "do it on your own",
          "plan": "only make a plan", "implement": "do it, using the plans"}        # for people


def min_sessions(name: str) -> int:
    """The fewest sessions with which a strategy is more than a single agent."""
    return 1 if name == RESTARTED_SOLO else 2


def default_max_sessions(name: str, task_default: int) -> int:
    """max_sessions when the requester gives none: a task's default is written for one agent."""
    if name == INDEPENDENT:
        return max(BRANCHES, task_default)
    if name == PLANNING:
        return PLANNERS + task_default
    if name == ADAPTIVE:
        return max(WAVE * (STALLED_WAVES + 2), task_default)
    if name == ORCHESTRATED:        # it decides how many; what each of them may repeat is limited there
        return NO_LIMIT
    return task_default


def decide(view: JobView, *, grade_margin_s: int = GRADE_MARGIN_S,
           min_hold_micros: int = MIN_HOLD_MICROS) -> Decision:
    work = orchestrator.without_replies(view)
    if work.running_attempts == 0 and any(s.ended_by == orchestrator.REFUSED for s in work.sessions) and not any(s.patch_digest for s in work.sessions):
        return Stop("cancelled" if view.cancel_requested else orchestrator.REFUSED)      # trying again would end the same way
    if view.strategy == ORCHESTRATED and view.swarm is not None:
        def compete(v: JobView) -> Decision:
            return decide(replace(v, strategy=ADAPTIVE), grade_margin_s=grade_margin_s, min_hold_micros=min_hold_micros)
        return orchestrator.decide(view, compete, grade_margin_s=grade_margin_s, min_hold_micros=min_hold_micros)
    if view.strategy in STRATEGIES and _answered(view):
        return Stop("answered")
    if view.strategy == RESTARTED_SOLO:
        return strategy.decide(view, grade_margin_s=grade_margin_s, min_hold_micros=min_hold_micros)
    if view.strategy not in STRATEGIES:
        raise ValueError(f"unknown strategy {view.strategy!r}")
    if view.cancel_requested:
        return Stop("cancelled")
    if view.baseline is None or not view.baseline.ok:
        return Wait()
    best = best_candidate(view)
    if best is not None and best.screen_verdict == "pass":
        if view.kind == "open" and view.strategy == ADAPTIVE:
            return _checked(view, best, grade_margin_s, min_hold_micros)
        return Freeze(best.patch_digest)
    if view.strategy == PLANNING:
        return _planning(view, grade_margin_s, min_hold_micros)
    order = (_independent if view.strategy == INDEPENDENT else _adaptive)(view, grade_margin_s, min_hold_micros)
    if order is not None:
        return order
    if view.running_attempts > 0:
        return Wait()
    return Freeze(best.patch_digest) if best is not None else Stop("no_candidate")


def _answered(view: JobView) -> bool:
    """An open task can be a question. Agents that finished normally and left every file alone have
    answered it, so no more are started; one that made a patch, or still runs, says otherwise."""
    work = [s for s in view.sessions if s.role == "work" and not s.lost]
    return (view.kind == "open" and not view.cancel_requested and view.running_attempts == 0
            and any(s.ended_by == "completed" and s.cli_ok for s in work)
            and all(s.patch_digest is None for s in work))


def _started(view: JobView) -> int:
    return len(view.sessions) + view.running_attempts


def _share(view: JobView, percent: int, ways: int, min_hold: int) -> int:
    """An equal share of the budget above the grading reserve; 0 if the headroom cannot cover it
    at `min_hold` or more."""
    spendable = view.cap_micros - view.grading_reserve_micros
    hold = min(max(spendable * percent // 100 // ways, min_hold), view.cap_micros - view.committed_micros)
    return hold if hold >= min_hold else 0


# --- independent branches --------------------------------------------------------------------

def _independent(view: JobView, margin: int, min_hold: int) -> WorkOrder | None:
    branches = min(BRANCHES, view.max_sessions)
    lost = {s.lane for s in view.sessions if s.lost}
    done = {s.lane for s in view.sessions if not s.lost} | {r.lane for r in view.running}
    todo = sorted((lane for lane in range(branches) if lane not in done), key=lambda lane: (lane in lost, lane))
    if not todo or _started(view) >= view.max_sessions or deadline_guard(view, margin):
        return None
    hold = _share(view, 100, branches, min_hold)
    if hold == 0:
        return None
    # Nothing about the other branches: this measures extra attempts without communication.
    alone = replace(view, sessions=(), running_attempts=0, running=(), max_sessions=1,
                    committed_micros=view.grading_reserve_micros)
    return WorkOrder(parent_digest=None, prompt=strategy.build_prompt(view, start=START_BASE),
                     handoff=strategy.build_handoff(alone), hold_micros=hold, lane=todo[0], brief=BRIEFS["alone"])


# --- planning team ---------------------------------------------------------------------------

def _planning(view: JobView, margin: int, min_hold: int) -> Decision:
    plans = tuple(s for s in view.sessions if s.role == "plan")
    work = tuple(s for s in view.sessions if s.role != "plan")
    planning = sum(1 for r in view.running if r.role == "plan")
    implementing = view.running_attempts - planning
    planners = min(PLANNERS, view.max_sessions - 1)
    started = len(plans) + planning          # a lost planner is not replaced
    if not work and not implementing:
        if started < planners:
            timeout = max(1, view.session_timeout_s // 2)
            both = replace(view, session_timeout_s=timeout + view.session_timeout_s)
            hold = _share(view, PLANNING_PERCENT, planners, min_hold)
            if hold and not deadline_guard(both, margin):   # else implement with the plans there are
                angles = PLAN_ANGLES.get(view.kind, PLAN_ANGLES["bugfix"])
                assignment = PLAN_ASSIGNMENT.format(angle=angles[started % len(angles)])
                return WorkOrder(parent_digest=None, handoff=PLAN_TEMPLATE, hold_micros=hold, role="plan",
                                 prompt=view.prompt.rstrip("\n") + "\n\n---\n\n" + assignment + "\n",
                                 lane=started, session_timeout_s=timeout, brief=BRIEFS["plan"])
        if planning:
            return Wait()
    solo = replace(view, sessions=work, running_attempts=implementing,
                   running=tuple(r for r in view.running if r.role != "plan"),
                   max_sessions=view.max_sessions - len(plans))
    d = strategy.decide(solo, grade_margin_s=margin, min_hold_micros=min_hold)
    extra = _plans(plans)
    if not isinstance(d, WorkOrder) or not extra:
        return d
    return replace(d, prompt=strategy.build_prompt(view, assignment=IMPLEMENT_ASSIGNMENT),
                   handoff=strategy.build_handoff(solo, extra=extra), brief=BRIEFS["implement"],
                   notes_from=strategy.ids(_planned(plans)) + d.notes_from)


def _planned(plans: tuple[SessionRecord, ...]) -> list[SessionRecord]:
    return [s for s in strategy.with_notes(plans) if s.handoff.strip() != PLAN_TEMPLATE.strip()]


def _plans(plans: tuple[SessionRecord, ...]) -> str:
    out = []
    for s in _planned(plans):
        text = s.handoff.strip()
        if len(text.encode()) > PLAN_MAX_BYTES:
            text = text.encode()[:PLAN_MAX_BYTES].decode("utf-8", "ignore") + "\n…(plan truncated)"
        out.append(f"### Plan {s.lane + 1}\n\n{text}")
    return "## Plans\n\n" + "\n\n".join(out) if out else ""


# --- adaptive swarm --------------------------------------------------------------------------

def _adaptive(view: JobView, margin: int, min_hold: int) -> WorkOrder | None:
    seen = [(x.wave, x.lane) for x in (*view.sessions, *view.running)] + sorted(view.waiting)
    wave = max((w for w, _ in seen), default=0)
    missing = [lane for lane in range(view.width) if (wave, lane) not in seen]
    if not missing:                          # the wave is fully started
        if view.running_attempts > 0 or view.waiting or _waves_without_gain(view) >= STALLED_WAVES:
            return None
        wave, missing = wave + 1, list(range(view.width))
    hold = next_hold(view, min_hold_micros=min_hold)
    if hold == 0 or deadline_guard(view, margin):
        return None
    lane = missing[0]
    start, task = _wave_start(view, wave, lane)
    recent = [s for s in view.sessions if s.wave >= wave - 1 or s is start]
    return WorkOrder(
        parent_digest=start.patch_digest if start is not None else None,
        prompt=strategy.build_prompt(view, assignment=WAVE_ASSIGNMENTS[task].replace("Two agents", "Two agents" if view.width == 2 else f"{view.width} agents"),
                                     start="An earlier result is already applied." if start is not None
                                     else START_BASE),
        handoff=strategy.build_handoff(view, from_base=start is None, start=start, notes_from=recent),
        hold_micros=hold, lane=lane, wave=wave, brief=BRIEFS[task], notes_from=strategy.ids(strategy.with_notes(recent)))


def _checked(view: JobView, best: SessionRecord, margin: int, min_hold: int) -> Decision:
    """`best` passes. Let the others finish, have it checked, and take what the check made of it.
    Only a check starts from a patch that passes, so that is how one is recognised."""
    passed = {s.patch_digest for s in view.sessions if s.screen_verdict == "pass" and not s.lost}
    checks = [s for s in view.sessions if s.parent_digest in passed]
    if any(r.parent_digest in passed for r in view.running):
        return Wait()
    if done := [s for s in checks if not s.lost]:
        good = [s for s in done if s.screen_verdict == "pass" and s.patch_digest]
        return Freeze((good[-1] if good else best).patch_digest)
    patience = max(PATIENCE_S, PATIENCE * min(s.duration_s for s in view.sessions if s.patch_digest in passed))
    if len(checks) < CHECKS and any(r.started_at is None or (view.now - r.started_at).total_seconds() < patience
                                    for r in view.running):
        return Wait()
    hold = next_hold(view, min_hold_micros=min_hold)
    if len(checks) >= CHECKS or hold == 0 or deadline_guard(view, margin):
        return Freeze(best.patch_digest)
    return WorkOrder(
        parent_digest=best.patch_digest,
        prompt=strategy.build_prompt(view, assignment=WAVE_ASSIGNMENTS["check"], start="An earlier result is already applied."),
        handoff=strategy.build_handoff(view, start=best, notes_from=list(view.sessions)),
        hold_micros=hold, wave=max(x.wave for x in (*view.sessions, *view.running)) + 1, other_than=best.source,
        brief=BRIEFS["check"], notes_from=strategy.ids(strategy.with_notes(view.sessions)))


def _wave_start(view: JobView, wave: int, lane: int) -> tuple[SessionRecord | None, str]:
    """(session to start from, None = the base commit; which assignment to give)."""
    if wave == 0:
        return None, "direct" if lane == 0 else "different"
    if lane != 0:
        return None, "new"
    best = best_candidate(view)
    if best is None:
        return None, "restart"
    if _waves_without_gain(view) > 0:
        rest = replace(view, sessions=tuple(s for s in view.sessions if s.patch_digest != best.patch_digest))
        second = best_candidate(rest)
        if second is not None:
            return second, "runner_up"
    return best, "continue"


def _waves_without_gain(view: JobView) -> int:
    """How many of the latest waves in a row ranked nothing strictly above every earlier wave.
    A wave whose sessions were all lost says nothing and is skipped."""
    best, count = None, 0
    for wave in sorted({s.wave for s in view.sessions}):
        live = [s for s in view.sessions if s.wave == wave and not s.lost]
        if not live:
            continue
        keys = [k for k in map(strategy.rank_key, live) if k is not None]
        if keys and (best is None or min(keys) < best):
            best, count = min(keys), 0
        else:
            count += 1
    return count
