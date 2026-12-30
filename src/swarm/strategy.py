"""Restarted-solo exploration strategy (spec §6 step 3, §9.2, §9.6). Pure and deterministic.

The runner builds a `JobView` from the database and calls `decide`; the strategy never touches
money, containers, the database or the clock (`view.now` is the only time it knows).

`SessionRecord.screen_metrics` is read as ``{stage name: public stage detail}`` — what
``{s.name: s.detail for s in GradeResult.stages}`` gives for a screen grade — and, for
convenience, a flat perf detail (``{"median_ratio": ...}``) is accepted too.

Ranking (best first): screened, not lost, with a patch; tiers by verdict
``pass < inconclusive < rejected:proof < rejected:perf < rejected:correctness < rejected:build
< rejected:gate < rejected:apply < other rejected:*``; within a tier the lowest screen ``median_ratio`` (a missing
or non-finite ratio ranks after any measured one); ties go to the earliest session.
``baseline_failed`` and unscreened sessions are not ranked (they say nothing about the candidate).

Candidates (what may be frozen, and what the next session starts from) are ranked sessions whose
correctness screen passed: ``pass``, ``inconclusive`` or ``rejected:perf`` (screen timing is
advisory, §8.5; only the final grade decides perf). A patch that fails gate, build or visible
tests is never frozen and never used as a starting point.

Perf target: `JobView` has no target ratio. A screen verdict ``pass`` on a perf task already means
the screen CI upper bound is ≤ ``target_ratio`` (stricter than "ratio ≤ target"), so "the best
artifact passes the screen" is simply ``screen_verdict == "pass"``; ``inconclusive`` keeps
exploring until another stop rule fires.
"""
from __future__ import annotations

import math
from datetime import timedelta
from typing import Any

from swarm.money import format_micros
from swarm.views import Decision, Freeze, JobView, SessionRecord, Stop, Wait, WorkOrder

HANDOFF_MAX_BYTES = 16 * 1024
GRADE_MARGIN_S = 120
MIN_HOLD_MICROS = 50_000

_TIERS = {"pass": 0, "inconclusive": 1, "rejected:proof": 2, "rejected:perf": 3, "rejected:correctness": 4,
          "rejected:build": 5, "rejected:gate": 6, "rejected:apply": 7}
_OTHER_REJECTED_TIER = 8
CANDIDATE_VERDICTS = frozenset({"pass", "inconclusive", "rejected:perf"})

_REASON_CHARS = 300
_TAIL_CHARS = 400
_MIN_NOTES_BYTES = 256


# --- ranking ---------------------------------------------------------------------------------

def _perf_detail(metrics: dict[str, Any]) -> dict[str, Any]:
    perf = metrics.get("perf")
    if isinstance(perf, dict):
        return perf
    return metrics if "median_ratio" in metrics else {}


def _ratio(s: SessionRecord) -> float | None:
    r = _perf_detail(s.screen_metrics).get("median_ratio")
    if isinstance(r, bool) or not isinstance(r, (int, float)) or not math.isfinite(r):
        return None
    return float(r)


def _tier(verdict: str | None) -> int | None:
    if verdict in _TIERS:
        return _TIERS[verdict]
    if verdict is not None and verdict.startswith("rejected:"):
        return _OTHER_REJECTED_TIER
    return None


def rank_key(s: SessionRecord) -> tuple[int, float] | None:
    """Lower is better; None = not ranked."""
    if s.lost or s.patch_digest is None:
        return None
    tier = _tier(s.screen_verdict)
    if tier is None:
        return None
    ratio = _ratio(s)
    return tier, math.inf if ratio is None else ratio


def _best(sessions: tuple[SessionRecord, ...] | list[SessionRecord]) -> SessionRecord | None:
    best, best_key = None, None
    for s in sessions:
        key = rank_key(s)
        if key is not None and (best_key is None or key < best_key):   # strict: ties → earliest
            best, best_key = s, key
    return best


def best_candidate(view: JobView) -> SessionRecord | None:
    """The best screened session whose correctness screen passed, or None."""
    return _best([s for s in view.sessions if s.screen_verdict in CANDIDATE_VERDICTS])


def best_failed(sessions) -> SessionRecord | None:
    """The best one that did not pass but whose patch can be put into a folder: it applies and keeps to the rules."""
    return _best([s for s in sessions if s.screen_verdict in _TIERS and s.screen_verdict not in ("rejected:gate", "rejected:apply")])


def _improvements(view: JobView) -> list[bool]:
    """For each non-lost session in order: does it rank strictly better than every earlier one?"""
    out, best_key = [], None
    for s in view.sessions:
        if s.lost:
            continue
        key = rank_key(s)
        improved = key is not None and (best_key is None or key < best_key)
        if improved:
            best_key = key
        out.append(improved)
    return out


def _stalled(view: JobView) -> bool:
    imp = _improvements(view)
    return len(imp) >= 2 and not imp[-1] and not imp[-2]


# --- budget and time -------------------------------------------------------------------------

def _sessions_left(view: JobView) -> int:
    return view.max_sessions - len(view.sessions) - view.running_attempts


def next_hold(view: JobView, *, min_hold_micros: int = MIN_HOLD_MICROS) -> int:
    """Hold for the next session: headroom split over the sessions left, at least `min_hold_micros`;
    0 if no session is left or the headroom cannot cover `min_hold_micros`.
    `committed_micros` already includes the grading reserve and any active holds."""
    headroom = view.cap_micros - view.committed_micros
    left = _sessions_left(view)
    if left <= 0 or headroom < min_hold_micros:
        return 0
    return max(headroom // left, min_hold_micros)


def _grade_estimate_s(view: JobView) -> float:
    check = view.baseline.check_seconds if view.baseline is not None else 0.0
    return 1.5 * check * max(1, view.perf_pairs)


def deadline_guard(view: JobView, grade_margin_s: int = GRADE_MARGIN_S) -> bool:
    """True when no further session may start (§9.6): the guard point is
    deadline − (1.5 × baseline check time × max(1, pairs) + margin); it fires once `now` reaches
    it, or when a session started now (running up to `session_timeout_s`) would end after it."""
    guard = view.deadline - timedelta(seconds=_grade_estimate_s(view) + grade_margin_s)
    return view.now >= guard or view.now + timedelta(seconds=view.session_timeout_s) > guard


# --- decide ----------------------------------------------------------------------------------

def decide(view: JobView, *, grade_margin_s: int = GRADE_MARGIN_S,
           min_hold_micros: int = MIN_HOLD_MICROS) -> Decision:
    """Rules, first match wins:
    1. cancel requested → Stop("cancelled");
    2. an explore session is running → Wait (v1 runs one session at a time);
    3. baseline missing or broken → Wait (the runner records it / ends the job as baseline_failed);
    4. best candidate passes the screen → Freeze it;
    5. max_sessions reached, two consecutive non-lost sessions without improvement, the next hold
       does not fit, or the deadline guard fires → Freeze the best candidate, else
       Stop("no_candidate");
    6. otherwise WorkOrder from the best candidate (or the base) with a handoff and a hold."""
    if view.cancel_requested:
        return Stop("cancelled")
    if view.running_attempts > 0:
        return Wait()
    if view.baseline is None or not view.baseline.ok:
        return Wait()
    best = best_candidate(view)
    if best is not None and best.screen_verdict == "pass":
        return Freeze(best.patch_digest)
    hold = next_hold(view, min_hold_micros=min_hold_micros)
    if (_sessions_left(view) <= 0 or _stalled(view) or hold == 0
            or deadline_guard(view, grade_margin_s)):
        return Freeze(best.patch_digest) if best is not None else Stop("no_candidate")
    return WorkOrder(parent_digest=best.patch_digest if best is not None else None,
                     prompt=build_prompt(view), handoff=build_handoff(view), hold_micros=hold,
                     brief="go on from the best result" if best is not None else "try again" if view.sessions else "do it",
                     notes_from=ids(with_notes(view.sessions)[-1:]))


# --- prompt and handoff ----------------------------------------------------------------------

START_BEST = "The best earlier result (if any) is already applied."

PROMPT_INSTRUCTIONS = """\

---

How to work:
- Work in the repository in the current directory. {start}
- Read HANDOFF.md in the repository root first: it says what earlier sessions tried, what failed and why, and which result you are starting from.
- Keep HANDOFF.md updated as you go: what you tried, what worked, what did not, and what the next session should do. A later session starts from your notes, not from this conversation.
- Do not modify the tests or any other protected files (tests, build configuration); changes to them are rejected by the grader.
- Run the build and the visible tests yourself before you finish.
- Stop when the task is done or you cannot make further progress.
"""


OPEN_INSTRUCTIONS = """\

---

How to work:
- Work in the project in the current directory. {start} It may be empty: then create what is needed.
- Read HANDOFF.md in the project root first: it says what earlier sessions tried and which result you are starting from. Keep it updated as you go: a later session starts from your notes, not from this conversation.
- If the request is a question, answer it in your final message and leave the files alone. Otherwise put the result in files: only files are kept.
- You may add tests, and change existing ones where the request calls for it. Your result is rejected if it runs fewer tests than the project does now, or if a test fails that passes now.
- It is checked in a container with Python 3.12, git and pytest, no network and no other packages. Tests you add must run there.
- The person gets the files you changed, put into their own folder. They never see HANDOFF.md, git commits or paths like /work/repo: do not mention them.
- You work in a container that is deleted when you finish. A server you start here is only for your own checks: nobody else can open it. Stop it afterwards, and never tell the person that something is running or can be opened now.
- If they ask to start or run the project, or if what you made is something to start, say how at the end of your final message, in exactly this form: one line with the command, then, if it serves a page, one line with its address.
```run
cd frontend && npm install && npm run build && cd .. && python3 -m app 8000
http://localhost:8000
```
  Pebble Swarm shows them this command and, if they agree, runs it on their computer in the project's folder. So it has to work from there, install what the project needs inside the project, and say `python3`, not `python`. If starting it is all they ask, leave the files alone.
- Your final message is shown to the person who asked: say in a few plain sentences what you made, how to use it, and anything that does not work.
"""


def build_prompt(view: JobView, *, start: str = START_BEST, assignment: str = "") -> str:
    """The task prompt plus how to work; `assignment` is what this session in particular should do."""
    how = OPEN_INSTRUCTIONS if view.kind == "open" else PROMPT_INSTRUCTIONS
    text = view.prompt.rstrip("\n") + "\n" + how.format(start=start)
    return text + (f"\nYour assignment in this session:\n{assignment}\n" if assignment else "")


def _clip(text: Any, limit: int) -> str:
    text = str(text).strip()
    return text if len(text) <= limit else "…" + text[-limit:]


def _fence(text: str) -> str:
    return "~~~\n" + text.replace("~~~", "~ ~ ~") + "\n~~~"


def _key_metric(s: SessionRecord) -> str | None:
    perf = _perf_detail(s.screen_metrics)
    if (ratio := _ratio(s)) is not None:
        lo, hi = perf.get("ci_low"), perf.get("ci_high")
        ci = f" (95% CI {lo:.3f}–{hi:.3f})" if isinstance(lo, (int, float)) and isinstance(hi, (int, float)) else ""
        return f"screen runtime ratio {ratio:.3f}{ci}"
    vis = s.screen_metrics.get("visible")
    if isinstance(vis, dict) and isinstance(vis.get("executed"), int):
        bad = (vis.get("failures") or 0) + (vis.get("errors") or 0)
        return f"visible tests: {bad} failing of {vis['executed']}"
    return None


def _project_worse(m: dict[str, Any]) -> list[str]:
    """What a project had before the patch and has no more: its own checks, its start (swarm.grader), its packages."""
    out: list[str] = []
    tails: list[Any] = []
    env, checks, app = (m.get(k) if isinstance(m.get(k), dict) else {} for k in ("environment", "checks", "app"))
    if env.get("reason") and "build" not in m:      # the grade ended there
        out.append(f"reason: {_clip(env['reason'], _REASON_CHARS)}")
    for c in checks.get("list") or ():
        if c.get("before") and not c.get("ok") and not c.get("changed_by_patch"):
            at = "" if c.get("folder") in (None, ".") else f" (in {c['folder']})"
            out.append(f"reason: `{c['name']}`{at} worked before and fails now")
            tails.append(c.get("tail"))
    if app.get("before") and not app.get("started"):
        out.append(f"reason: the project started before and does not now (`{app.get('command')}`)")
        tails.append(app.get("tail"))
    return out + ["it printed:\n" + _fence(_clip(t, _TAIL_CHARS)) for t in tails if t]


def _why(s: SessionRecord) -> list[str]:
    """Why a session did not pass the screen, from its public screen details only."""
    if s.lost:
        return ["the session was lost (crash or lease expiry); its work was discarded"]
    if s.patch_digest is None:
        return [f"no changes were produced (ended by {s.ended_by})"]
    if s.screen_verdict is None:
        return ["the patch was not screened"]
    m = s.screen_metrics
    if s.screen_verdict == "rejected:proof":        # nothing else about a hidden test may get to whoever builds
        found = ((m.get("proof") or {}).get("requirements") or {}).items()
        return [f"Requirement {n} is not met: {_clip(x['why'], _REASON_CHARS)}" for n, x in found if x["state"] == "failed"]
    if (worse := _project_worse(m)) and s.screen_verdict in ("rejected:build", "rejected:correctness"):
        return worse
    stage = {"rejected:apply": "gate", "rejected:gate": "gate", "rejected:build": "build",
             "rejected:correctness": "visible", "rejected:perf": "perf", "inconclusive": "perf"
             }.get(s.screen_verdict)
    visible = m.get("visible")
    open_task = isinstance(visible, dict) and "tested" in visible
    if s.screen_verdict == "inconclusive" and open_task:
        stage = "visible"      # there is no speed target: tests that failed before still fail
    out: list[str] = []
    detail = m.get(stage) if stage else None
    if not isinstance(detail, dict):
        detail = _perf_detail(m) if stage == "perf" else {}
    if detail.get("outcome"):
        out.append(f"outcome: {_clip(detail['outcome'], _REASON_CHARS)}")
    if detail.get("reason"):
        out.append(f"reason: {_clip(detail['reason'], _REASON_CHARS)}")
    if s.screen_verdict == "inconclusive" and not open_task:
        out.append("the screen could not tell whether it meets the speed target")
    for key in ("stdout_tail", "stderr_tail"):
        if detail.get(key):
            out.append(f"{key.replace('_', ' ')}:\n" + _fence(_clip(detail[key], _TAIL_CHARS)))
    return out or [f"screen verdict {s.screen_verdict}"]


failure = _why


def _session_line(i: int, s: SessionRecord) -> str:
    parts = [f"ended by {s.ended_by}"]
    if s.lost:
        parts.append("lost")
    parts.append(f"screen: {s.screen_verdict or ('no patch' if s.patch_digest is None else 'not screened')}")
    if (metric := _key_metric(s)) is not None:
        parts.append(metric)
    parts.append(f"cost {format_micros(s.cost_micros)}")
    return f"{i}. Session {i}: " + "; ".join(parts)


def _failure_entry(i: int, s: SessionRecord) -> str:
    text = f"- Session {i} ({s.screen_verdict or s.ended_by}): " + "\n".join(_why(s))
    return text.replace("\n", "\n  ")


def _fits(text: str, budget: int) -> bool:
    return len(text.encode()) <= budget


def _tail_bytes(text: str, limit: int) -> str:
    data = text.encode()
    return text if len(data) <= limit else data[-limit:].decode("utf-8", "ignore")


def with_notes(sessions) -> list[SessionRecord]:
    return [s for s in sessions if s.handoff.strip() and not s.lost]


def ids(sessions) -> tuple:
    return tuple(s.attempt_id for s in sessions)


def build_handoff(view: JobView, *, from_base: bool = False, start: SessionRecord | None = None,
                  extra: str = "", notes_from: list[SessionRecord] | None = None) -> str:
    """HANDOFF.md for the next session (≤ HANDOFF_MAX_BYTES): task status, previous sessions,
    what failed and why, the current best, and the most recent session's own notes.

    The workspace starts from the best candidate unless `start` names another session or
    `from_base` is set. `extra` (Markdown, kept whole: callers bound it) follows the current best.
    `notes_from`: whose notes to include, sharing the space left (default: the latest notes)."""
    n = len(view.sessions)
    remaining_s = int((view.deadline - view.now).total_seconds())
    status = [
        "# HANDOFF",
        "",
        "## Task status",
        "",
        f"- Session {n + view.running_attempts + 1} of at most {view.max_sessions}.",
        f"- Budget: cap {format_micros(view.cap_micros)}, committed {format_micros(view.committed_micros)}"
        f" (includes the grading reserve {format_micros(view.grading_reserve_micros)}).",
        f"- Time to deadline: {max(remaining_s, 0) // 60} min.",
    ]
    best = best_candidate(view)
    if best is None:
        best_lines = ["No candidate passes the correctness screen yet. "
                      "Your workspace starts from the base commit."]
    else:
        i = view.sessions.index(best) + 1
        metric = _key_metric(best)
        best_lines = [f"The current best is session {i} (screen: {best.screen_verdict}"
                      + (f"; {metric}" if metric else "") + "). "
                      + ("Your workspace starts from the base commit, not from that patch." if from_base else
                         f"Your workspace starts from session {view.sessions.index(start or best) + 1}'s patch.")]
    if extra:
        best_lines += ["", extra.strip("\n")]

    entries = [_session_line(i, s) for i, s in enumerate(view.sessions, 1)]
    failures = [(i, _failure_entry(i, s)) for i, s in enumerate(view.sessions, 1)
                if s.lost or s.screen_verdict != "pass"]

    def assemble(skip: int, notes: str | None) -> str:
        parts = [*status, ""]
        if entries:
            parts += ["## Previous sessions", ""]
            if skip:
                parts.append(f"({skip} earlier session(s) omitted)")
            parts += entries[skip:]
            parts.append("")
            shown = [f for i, f in failures if i > skip]
            if shown:
                parts += ["## What failed and why", "", *shown, ""]
        parts += ["## Current best", "", *best_lines, ""]
        if notes:
            parts += [notes]
        return "\n".join(parts) + "\n"

    skip = 0
    while not _fits(assemble(skip, None), HANDOFF_MAX_BYTES - _MIN_NOTES_BYTES) and skip < n:
        skip += 1
    base = assemble(skip, None)

    if notes_from is None:
        notes_from = with_notes(view.sessions)[-1:]
    else:   # fenced output never counts (§9.3)
        notes_from = with_notes(notes_from)
    if not notes_from:
        return base   # fits: the loop above dropped old sessions until it did
    left = HANDOFF_MAX_BYTES - len(base.encode())
    sections = []
    for k, s in enumerate(notes_from):
        header = f"## Notes left by session {view.sessions.index(s) + 1}\n\n"
        budget = left // (len(notes_from) - k) - len(header.encode()) - 64
        if budget <= 0:
            continue
        body = s.handoff.strip("\n")
        if not _fits(body, budget):
            body = "(earlier notes truncated)\n…" + _tail_bytes(body, budget - 40)
        sections.append(header + body)
        left -= len((header + body).encode()) + 2
    return assemble(skip, "\n\n".join(sections))
