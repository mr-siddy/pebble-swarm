"""Strategy: pure decisions over a JobView. No database, no Docker."""
from __future__ import annotations

from dataclasses import replace
from datetime import datetime, timedelta, timezone
from uuid import UUID

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

from swarm import strategy
from swarm.strategy import (
    HANDOFF_MAX_BYTES,
    best_candidate,
    build_handoff,
    build_prompt,
    deadline_guard,
    decide,
    next_hold,
)
from swarm.views import BaselineRecord, Freeze, JobView, SessionRecord, Stop, Wait, WorkOrder

NOW = datetime(2026, 12, 21, 12, 0, tzinfo=timezone.utc)
USD = 1_000_000
MIN_HOLD = 50_000


def uid(n: int) -> UUID:
    return UUID(int=n)


def perf_metrics(ratio: float, lo: float | None = None, hi: float | None = None, outcome: str = "pass") -> dict:
    return {"gate": {"reason": None}, "visible": {"reason": None, "executed": 4, "failures": 0},
            "perf": {"outcome": outcome, "bench": "screen", "pairs": 5, "median_ratio": ratio,
                     "ci_low": ratio - 0.05 if lo is None else lo, "ci_high": ratio + 0.05 if hi is None else hi,
                     "mem_ratio": 1.0, "reason": "ok"}}


def sess(n: int, verdict: str | None = "rejected:correctness", *, patch: bool = True, lost: bool = False,
         metrics: dict | None = None, handoff: str = "", cost: int = 100_000, ended_by: str = "completed",
         parent: str | None = None) -> SessionRecord:
    return SessionRecord(
        attempt_id=uid(n), parent_digest=parent, patch_digest=f"p{n}" if patch else None, handoff=handoff,
        ended_by=ended_by, cli_ok=ended_by == "completed", cost_micros=cost, screen_verdict=verdict,
        screen_metrics=metrics or {}, lost=lost)


def view(*sessions: SessionRecord, **kw) -> JobView:
    base = dict(
        job_id=uid(999), kind="bugfix", prompt="Fix the off-by-one in parse().", perf_pairs=0,
        cap_micros=5 * USD, grading_reserve_micros=USD, committed_micros=USD,
        deadline=NOW + timedelta(minutes=30), now=NOW, max_sessions=6, session_timeout_s=600,
        baseline=BaselineRecord(ok=True, check_seconds=10.0, visible_tests=4), sessions=tuple(sessions),
        running_attempts=0, cancel_requested=False)
    base.update(kw)
    return JobView(**base)


PASS, INC, RPERF, RCOR, RBUILD, RGATE = (
    "pass", "inconclusive", "rejected:perf", "rejected:correctness", "rejected:build", "rejected:gate")


# --- decide: table of scenarios ---------------------------------------------------------------

CASES = [
    # (id, view, expected decision type, expected payload or None)
    ("fresh job → work from base", view(), WorkOrder, None),
    ("cancel wins over everything", view(sess(1, PASS), cancel_requested=True, running_attempts=1),
     Stop, "cancelled"),
    ("cancel wins over missing baseline", view(baseline=None, cancel_requested=True), Stop, "cancelled"),
    ("running session → wait", view(sess(1, RCOR), running_attempts=1), Wait, None),
    ("running beats freeze", view(sess(1, PASS), running_attempts=1), Wait, None),
    ("baseline missing → wait", view(baseline=None), Wait, None),
    ("baseline broken → wait (runner ends job)", view(baseline=BaselineRecord(False, 3.0, None)), Wait, None),
    ("passing screen → freeze", view(sess(1, PASS)), Freeze, "p1"),
    ("passing screen beats exhausted budget", view(sess(1, PASS), committed_micros=5 * USD), Freeze, "p1"),
    ("one failing session → keep going", view(sess(1, RCOR)), WorkOrder, None),
    ("two failing, second improves → keep going", view(sess(1, RBUILD), sess(2, RCOR)), WorkOrder, None),
    ("first ranked session is an improvement over nothing", view(sess(1, RCOR), sess(2, RCOR)), WorkOrder, None),
    ("two with no improvement, no candidate → stop",
     view(sess(1, RCOR), sess(2, RCOR), sess(3, RBUILD)), Stop, "no_candidate"),
    ("two empty sessions → stop", view(sess(1, None, patch=False), sess(2, None, patch=False)),
     Stop, "no_candidate"),
    ("lost sessions do not count toward no-improvement",
     view(sess(1, RCOR), sess(2, None, patch=False, lost=True, ended_by="lease_lost")), WorkOrder, None),
    ("lost between two non-improvements still stalls",
     view(sess(1, RCOR), sess(2, RCOR), sess(3, None, patch=False, lost=True), sess(4, RCOR)),
     Stop, "no_candidate"),
    ("max_sessions reached, no candidate → stop",
     view(sess(1, RBUILD), sess(2, RCOR), max_sessions=2), Stop, "no_candidate"),
    ("lost sessions count toward max_sessions",
     view(sess(1, None, patch=False, lost=True), sess(2, None, patch=False, lost=True), max_sessions=2),
     Stop, "no_candidate"),
    ("max_sessions reached with candidate → freeze best",
     view(sess(1, INC, metrics=perf_metrics(0.9)), sess(2, INC, metrics=perf_metrics(0.85)),
          kind="perf", perf_pairs=20, max_sessions=2), Freeze, "p2"),
    ("budget exhausted, no candidate → stop", view(sess(1, RCOR), committed_micros=5 * USD), Stop, "no_candidate"),
    ("headroom below min hold → stop",
     view(sess(1, RCOR), committed_micros=5 * USD - MIN_HOLD + 1), Stop, "no_candidate"),
    ("over cap (negative headroom) → stop", view(committed_micros=6 * USD), Stop, "no_candidate"),
    ("budget exhausted with candidate → freeze",
     view(sess(1, INC, metrics=perf_metrics(0.85)), kind="perf", perf_pairs=20, committed_micros=5 * USD),
     Freeze, "p1"),
    ("deadline passed → stop", view(deadline=NOW - timedelta(seconds=1)), Stop, "no_candidate"),
    ("no time for another session → freeze best",
     view(sess(1, INC, metrics=perf_metrics(0.85)), kind="perf", perf_pairs=2,
          deadline=NOW + timedelta(seconds=600 + 120 + 30 - 1)), Freeze, "p1"),
    ("exactly enough time for another session → work",
     view(sess(1, INC, metrics=perf_metrics(0.85)), kind="perf", perf_pairs=2,
          deadline=NOW + timedelta(seconds=600 + 120 + 30)), WorkOrder, None),
    ("perf inconclusive improving → keep going",
     view(sess(1, INC, metrics=perf_metrics(0.9)), sess(2, INC, metrics=perf_metrics(0.85)),
          kind="perf", perf_pairs=20), WorkOrder, None),
    ("perf inconclusive equal ratio twice → stall → freeze earliest",
     view(sess(1, INC, metrics=perf_metrics(0.85)), sess(2, INC, metrics=perf_metrics(0.85)),
          sess(3, INC, metrics=perf_metrics(0.85)), kind="perf", perf_pairs=20), Freeze, "p1"),
    ("perf worse twice after best → stall → freeze best",
     view(sess(1, INC, metrics=perf_metrics(0.8)), sess(2, INC, metrics=perf_metrics(0.9)),
          sess(3, RCOR), kind="perf", perf_pairs=20), Freeze, "p1"),
    ("rejected:perf is a candidate (screen timing is advisory)",
     view(sess(1, RPERF, metrics=perf_metrics(1.1, outcome="slower than target")),
          sess(2, RCOR), sess(3, RGATE), kind="perf", perf_pairs=20), Freeze, "p1"),
    ("later pass beats earlier inconclusive",
     view(sess(1, INC, metrics=perf_metrics(0.7)), sess(2, PASS, metrics=perf_metrics(0.75)),
          kind="perf", perf_pairs=20), Freeze, "p2"),
    ("screened-baseline_failed is not a candidate",
     view(sess(1, "baseline_failed"), sess(2, "baseline_failed")), Stop, "no_candidate"),
    ("lost session with a passing screen never counts", view(sess(1, PASS, lost=True)), WorkOrder, None),
]


@pytest.mark.parametrize("name,v,kind,payload", CASES, ids=[c[0] for c in CASES])
def test_decide_table(name, v, kind, payload):
    d = decide(v, min_hold_micros=MIN_HOLD)
    assert isinstance(d, kind), d
    if kind is Freeze:
        assert d.digest == payload
    if kind is Stop:
        assert d.reason == payload


def test_work_order_starts_from_best_candidate_with_handoff_and_prompt():
    v = view(sess(1, INC, metrics=perf_metrics(0.9)), sess(2, INC, metrics=perf_metrics(0.85)),
             sess(3, RCOR, handoff="tried caching; broke test_x"), kind="perf", perf_pairs=20)
    d = decide(v)
    assert isinstance(d, WorkOrder)
    assert d.parent_digest == "p2"
    assert d.prompt == build_prompt(v)
    assert d.handoff == build_handoff(v)
    assert d.hold_micros == next_hold(v)


def test_work_order_does_not_start_from_a_failing_patch():
    d = decide(view(sess(1, RCOR)))
    assert isinstance(d, WorkOrder) and d.parent_digest is None


# --- ranking ---------------------------------------------------------------------------------

def test_best_candidate_none_without_screened_passing_correctness():
    assert best_candidate(view()) is None
    assert best_candidate(view(sess(1, RCOR), sess(2, RBUILD), sess(3, None), sess(4, PASS, patch=False))) is None


def test_best_candidate_ranks_pass_over_inconclusive_over_rejected_perf():
    v = view(sess(1, RPERF, metrics=perf_metrics(0.5)), sess(2, INC, metrics=perf_metrics(0.6)),
             sess(3, PASS, metrics=perf_metrics(0.79)), kind="perf", perf_pairs=20)
    assert best_candidate(v).attempt_id == uid(3)


def test_best_candidate_lowest_ratio_then_earliest():
    v = view(sess(1, PASS, metrics=perf_metrics(0.7)), sess(2, PASS, metrics=perf_metrics(0.6)),
             sess(3, PASS, metrics=perf_metrics(0.6)), kind="perf", perf_pairs=20)
    assert best_candidate(v).attempt_id == uid(2)


def test_bugfix_ties_go_to_earliest():
    assert best_candidate(view(sess(1, PASS), sess(2, PASS))).attempt_id == uid(1)


def test_missing_or_bad_ratio_ranks_after_measured_ratio():
    v = view(sess(1, PASS, metrics={"perf": {"skipped": "bench needs hidden data"}}),
             sess(2, PASS, metrics=perf_metrics(0.9)),
             sess(3, PASS, metrics={"perf": {"median_ratio": float("nan")}}), kind="perf", perf_pairs=20)
    assert best_candidate(v).attempt_id == uid(2)


def test_flat_screen_metrics_are_accepted():
    v = view(sess(1, INC, metrics={"median_ratio": 0.9}), sess(2, INC, metrics={"median_ratio": 0.8}),
             kind="perf", perf_pairs=20)
    assert best_candidate(v).attempt_id == uid(2)


# --- next_hold ------------------------------------------------------------------------------

def test_next_hold_splits_headroom_over_remaining_sessions():
    # headroom 4 USD, 6 sessions left
    assert next_hold(view()) == 4 * USD // 6
    # 2 done, 1 running → 3 left
    assert next_hold(view(sess(1), sess(2), running_attempts=1)) == 4 * USD // 3


def test_next_hold_floor_and_zero():
    v = view(committed_micros=5 * USD - 2 * MIN_HOLD)   # headroom 100k over 6 sessions → floor
    assert next_hold(v, min_hold_micros=MIN_HOLD) == MIN_HOLD
    assert next_hold(view(committed_micros=5 * USD - MIN_HOLD + 1), min_hold_micros=MIN_HOLD) == 0
    assert next_hold(view(sess(1), sess(2), max_sessions=2)) == 0


# --- deadline guard --------------------------------------------------------------------------

def test_deadline_guard_bugfix_uses_one_and_a_half_check_time_plus_margin():
    # guard point = deadline - (1.5*10 + 120) = deadline - 135; session needs 600 more
    edge = view(deadline=NOW + timedelta(seconds=735))
    assert deadline_guard(edge, 120) is False
    assert deadline_guard(replace(edge, deadline=edge.deadline - timedelta(seconds=1)), 120) is True


def test_deadline_guard_perf_scales_by_pairs():
    v = view(kind="perf", perf_pairs=20, session_timeout_s=0, deadline=NOW + timedelta(seconds=1.5 * 10 * 20 + 61))
    assert deadline_guard(v, 60) is False
    assert deadline_guard(v, 61) is True


def test_deadline_guard_fires_after_guard_point_even_with_no_session_time():
    v = view(session_timeout_s=0, deadline=NOW + timedelta(seconds=100))
    assert deadline_guard(v, 120) is True


# --- handoff and prompt ----------------------------------------------------------------------

def test_handoff_lists_sessions_failures_and_best():
    v = view(
        sess(1, RBUILD, metrics={"build": {"reason": None, "exit_code": 2, "stderr_tail": "SyntaxError: bad"}},
             cost=120_000),
        sess(2, INC, metrics=perf_metrics(0.85, 0.7, 0.95, outcome="inconclusive"), cost=300_000),
        sess(3, None, patch=False, lost=True, ended_by="lease_lost"),
        sess(4, RCOR, metrics={"visible": {"reason": "1 test failed", "failures": 1, "executed": 4,
                                           "stdout_tail": "FAILED tests/test_x.py::test_edge"}},
             handoff="# my notes\nTried a cache in parse(); test_edge broke.\n"),
        kind="perf", perf_pairs=20)
    h = build_handoff(v)
    assert h.startswith("# HANDOFF")
    for needle in ("Session 5 of at most 6", "1.", "2.", "3.", "4.", "rejected:build", "SyntaxError: bad",
                   "0.85", "inconclusive", "lease_lost", "1 test failed", "test_edge", "$0.120000",
                   "Tried a cache in parse()", "session 2"):
        assert needle in h, needle
    assert "starts from" in h


def test_handoff_without_candidate_says_base():
    h = build_handoff(view(sess(1, RCOR)))
    assert "base commit" in h


def test_handoff_is_bounded_and_keeps_most_recent_notes():
    notes = "OLD-START\n" + "x" * 40_000 + "\nRECENT-END\n"
    sessions = [sess(i, RCOR, metrics={"visible": {"reason": "r" * 5000, "stdout_tail": "y" * 5000}})
                for i in range(1, 60)]
    sessions.append(sess(60, RCOR, handoff=notes))
    h = build_handoff(view(*sessions, max_sessions=100))
    assert len(h.encode()) <= HANDOFF_MAX_BYTES
    assert "RECENT-END" in h and "OLD-START" not in h


def test_handoff_bounded_with_multibyte_notes():
    h = build_handoff(view(sess(1, RCOR, handoff="é" * 20_000)))
    assert len(h.encode()) <= HANDOFF_MAX_BYTES
    h.encode()  # valid UTF-8


def test_handoff_uses_most_recent_non_empty_notes():
    v = view(sess(1, RCOR, handoff="notes one"), sess(2, RCOR, handoff="notes two"),
             sess(3, None, patch=False, lost=True, handoff="lost notes"))
    h = build_handoff(v)
    assert "notes two" in h and "notes one" not in h and "lost notes" not in h


def test_prompt_contains_task_and_instructions():
    p = build_prompt(view())
    assert p.startswith("Fix the off-by-one in parse().")
    for needle in ("HANDOFF.md", "protected", "test"):
        assert needle in p


def test_module_is_pure():
    src = open(strategy.__file__).read()
    for banned in ("psycopg", "docker", "datetime.now", "utcnow", "time.time", "import os", "random"):
        assert banned not in src, banned


# --- properties ------------------------------------------------------------------------------

VERDICTS = [PASS, INC, RPERF, RCOR, RBUILD, RGATE, "rejected:apply", "baseline_failed", None]


@st.composite
def session_records(draw, n: int):
    verdict = draw(st.sampled_from(VERDICTS))
    ratio = draw(st.one_of(st.none(), st.floats(0.1, 2.0)))
    metrics = {} if ratio is None else {"perf": {"median_ratio": ratio}}
    return sess(n, verdict, patch=draw(st.booleans()), lost=draw(st.booleans()), metrics=metrics,
                handoff=draw(st.text(max_size=50)), cost=draw(st.integers(0, 2 * USD)),
                ended_by=draw(st.sampled_from(["completed", "timeout", "idle", "lease_lost", "error"])))


@st.composite
def job_views(draw):
    count = draw(st.integers(0, 8))
    sessions = tuple(draw(session_records(i + 1)) for i in range(count))
    cap = draw(st.integers(0, 10 * USD))
    kind = draw(st.sampled_from(["bugfix", "perf"]))
    baseline = draw(st.one_of(st.none(), st.builds(BaselineRecord, ok=st.booleans(),
                                                     check_seconds=st.floats(0, 100), visible_tests=st.none())))
    return view(*sessions, kind=kind, perf_pairs=0 if kind == "bugfix" else draw(st.integers(2, 30)),
                cap_micros=cap, committed_micros=draw(st.integers(0, 12 * USD)),
                max_sessions=draw(st.integers(1, 8)), session_timeout_s=draw(st.integers(0, 1200)),
                deadline=NOW + timedelta(seconds=draw(st.integers(-600, 7200))),
                running_attempts=draw(st.integers(0, 1)) if draw(st.booleans()) else 0,
                cancel_requested=draw(st.booleans()) and draw(st.booleans()), baseline=baseline)


@settings(max_examples=400, deadline=None)
@given(job_views(), st.integers(1, 500_000))
def test_decide_properties(v, min_hold):
    d = decide(v, min_hold_micros=min_hold)
    assert d == decide(v, min_hold_micros=min_hold)                      # deterministic
    if isinstance(d, WorkOrder):
        headroom = v.cap_micros - v.committed_micros
        assert min_hold <= d.hold_micros <= headroom
        assert len(v.sessions) + v.running_attempts < v.max_sessions
        assert not v.cancel_requested and v.running_attempts == 0
        assert v.baseline is not None and v.baseline.ok
        assert len(d.handoff.encode()) <= HANDOFF_MAX_BYTES
        if d.parent_digest is not None:
            assert d.parent_digest in _screened_digests(v)
    if isinstance(d, Freeze):
        assert d.digest in _screened_digests(v)
    if isinstance(d, Stop):
        assert d.reason in ("cancelled", "no_candidate")


def _screened_digests(v: JobView) -> set[str]:
    return {s.patch_digest for s in v.sessions
            if s.patch_digest and not s.lost and s.screen_verdict in (PASS, INC, RPERF)}


def test_the_agent_hears_what_its_patch_broke_in_the_project():
    def why(verdict, **metrics):
        return strategy.failure(sess(1, verdict, metrics=metrics))
    ok = {"name": "npm test", "folder": ".", "ok": True, "before": True, "changed_by_patch": False, "tail": ""}
    broken = ok | {"name": "npm run build", "folder": "web", "ok": False, "tail": "Unexpected token"}
    passed = {"build": {"exit_code": 0}, "visible": {"tested": True, "executed": 1}}
    lines = why("rejected:build", **passed, checks={"list": [ok, broken, broken | {"before": False, "name": "x"}, broken | {"changed_by_patch": True, "name": "y"}]})
    assert lines == ["reason: `npm run build` (in web) worked before and fails now", "it printed:\n~~~\nUnexpected token\n~~~"]
    lines = why("rejected:correctness", **passed, app={"started": False, "before": True, "command": "python3 app.py", "tail": ""})
    assert lines == ["reason: the project started before and does not now (`python3 app.py`)"]
    assert why("rejected:build", environment={"key": "k", "ok": False, "reason": "No matching version"}) == ["reason: No matching version"]
    # packages that could not be installed before either are not why a Python file does not compile
    assert why("rejected:build", environment={"key": "k", "ok": False, "reason": "x"}, build={"reason": "SyntaxError"}) == ["reason: SyntaxError"]
