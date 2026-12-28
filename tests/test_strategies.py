"""swarm.strategies: the swarm strategies' decisions (pure), and whole simulated jobs."""
from __future__ import annotations

from dataclasses import replace
from datetime import timedelta

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

from swarm import strategies
from swarm.strategies import (ADAPTIVE, INDEPENDENT, PLAN_TEMPLATE, PLANNING, STRATEGIES, decide,
                              default_max_sessions)
from swarm.strategy import HANDOFF_MAX_BYTES, best_candidate
from swarm.views import BaselineRecord, Freeze, RunningSession, Stop, Wait, WorkOrder
from tests.test_strategy import INC, NOW, PASS, RCOR, RPERF, USD, perf_metrics, sess, view

SWARMS = (INDEPENDENT, PLANNING, ADAPTIVE)


def s(n, verdict=RCOR, *, lane=0, wave=0, role="work", ratio=None, **kw):
    metrics = perf_metrics(ratio) if ratio is not None else None
    return replace(sess(n, verdict, metrics=metrics, **kw), lane=lane, wave=wave, role=role)


def plan(n, lane, text="Use a dict.", **kw):
    return s(n, None, patch=False, role="plan", lane=lane, handoff=text, **kw)


def v(name, *sessions, running=(), **kw):
    kw.setdefault("deadline", NOW + timedelta(hours=3))
    kw.setdefault("max_sessions", 8)
    return view(*sessions, strategy=name, running=tuple(running), running_attempts=len(running), **kw)


def start_all(view_, limit=20):
    """Every order the strategy gives before anything finishes."""
    orders = []
    while isinstance(d := decide(view_), WorkOrder):
        orders.append(d)
        assert len(orders) <= limit
        view_ = replace(view_, committed_micros=view_.committed_micros + d.hold_micros,
                        running=(*view_.running, RunningSession(d.role, d.lane, d.wave)),
                        running_attempts=view_.running_attempts + 1)
    assert isinstance(d, Wait)
    return orders


# --- shared rules ----------------------------------------------------------------------------

@pytest.mark.parametrize("name", SWARMS)
def test_shared_rules(name):
    r = [RunningSession(lane=1)]
    assert decide(v(name, s(1, PASS), running=r, cancel_requested=True)) == Stop("cancelled")
    assert decide(v(name, baseline=None)) == Wait()
    assert decide(v(name, baseline=BaselineRecord(False, 1.0, None))) == Wait()
    assert decide(v(name, committed_micros=5 * USD)) == Stop("no_candidate")
    assert decide(v(name, deadline=NOW)) == Stop("no_candidate")
    assert decide(v(name, committed_micros=5 * USD, running=r)) == Wait()   # never stop under a live session


@pytest.mark.parametrize("name", [INDEPENDENT, ADAPTIVE])
def test_a_passing_screen_wins_while_others_run(name):
    assert decide(v(name, s(1, PASS), running=[RunningSession(lane=1)])) == Freeze("p1")


def test_unknown_strategy_is_an_error():
    with pytest.raises(ValueError):
        decide(v("magic"))


def test_solo_is_unchanged():
    from swarm import strategy
    for x in (view(), view(sess(1)), view(sess(1, PASS)), view(sess(1), running_attempts=1)):
        assert decide(x) == strategy.decide(x)


# --- independent branches --------------------------------------------------------------------

def test_branches_start_together_equal_and_blind():
    orders = start_all(v(INDEPENDENT))
    assert [o.lane for o in orders] == [0, 1, 2, 3]
    assert {o.hold_micros for o in orders} == {USD}            # (5 - 1) / 4
    assert len({(o.prompt, o.handoff, o.parent_digest) for o in orders}) == 1
    assert orders[0].parent_digest is None


def test_a_late_branch_learns_nothing_about_finished_ones():
    first = decide(v(INDEPENDENT))
    late = decide(v(INDEPENDENT, s(1, INC, ratio=0.8, handoff="SECRET NOTES"), s(2, RCOR, lane=1),
                    committed_micros=USD + 200_000))
    assert late.lane == 2 and late.parent_digest is None
    assert (late.prompt, late.handoff, late.hold_micros) == (first.prompt, first.handoff, first.hold_micros)


def test_best_branch_is_frozen_when_all_are_done():
    done = [s(1, INC, ratio=0.9), s(2, INC, lane=1, ratio=0.7), s(3, RCOR, lane=2)]
    assert decide(v(INDEPENDENT, *done, running=[RunningSession(lane=3)])) == Wait()
    assert decide(v(INDEPENDENT, *done, s(4, RPERF, lane=3, ratio=1.0))) == Freeze("p2")


def test_lost_branch_is_retried_after_the_unstarted_ones():
    lost = s(1, None, patch=False, lost=True)
    assert [o.lane for o in start_all(v(INDEPENDENT, lost))] == [1, 2, 3, 0]
    assert [o.lane for o in start_all(v(INDEPENDENT, lost, max_sessions=4))] == [1, 2, 3]


# --- planning team ---------------------------------------------------------------------------

def test_planners_then_one_implementer():
    planners = start_all(v(PLANNING))
    assert [(o.role, o.lane) for o in planners] == [("plan", i) for i in range(4)]
    assert len({o.prompt for o in planners}) == 4 and all(o.session_timeout_s == 300 for o in planners)
    assert sum(o.hold_micros for o in planners) == 4 * USD * 40 // 100
    plans = [plan(1, 0, "PLAN-A"), plan(2, 1, "PLAN-B"), plan(3, 2, PLAN_TEMPLATE), plan(4, 3, "PLAN-D", lost=True)]
    assert decide(v(PLANNING, *plans[:3], running=[RunningSession("plan", 3)])) == Wait()
    impl = start_all(v(PLANNING, *plans, committed_micros=USD + 400_000))
    assert len(impl) == 1 and impl[0].role == "work" and impl[0].session_timeout_s is None
    assert "PLAN-A" in impl[0].handoff and "PLAN-B" in impl[0].handoff
    assert "PLAN-D" not in impl[0].handoff and "Replace this file" not in impl[0].handoff


def test_implementer_restarts_like_solo_and_keeps_the_plans():
    plans = [plan(i + 1, i, f"PLAN-{i}") for i in range(4)]
    d = decide(v(PLANNING, *plans, s(5, INC, ratio=0.8, handoff="my notes")))
    assert d.parent_digest == "p5" and "PLAN-2" in d.handoff and "my notes" in d.handoff
    assert "Session 2 of at most 4" in d.handoff
    stalled = [s(5, INC, ratio=0.8), s(6, RCOR), s(7, RCOR)]
    assert decide(v(PLANNING, *plans, *stalled)) == Freeze("p5")


def test_planning_leaves_a_session_and_time_for_the_implementer():
    assert [o.role for o in start_all(v(PLANNING, max_sessions=2))] == ["plan"]
    # time for one session but not for planning as well: implement at once
    assert decide(v(PLANNING, deadline=NOW + timedelta(minutes=14))).role == "work"


def test_long_plans_are_cut_and_the_handoff_stays_bounded():
    d = decide(v(PLANNING, *[plan(i + 1, i, f"P{i} " + "é" * 50_000) for i in range(4)], s(5, RCOR, handoff="n" * 90_000)))
    assert len(d.handoff.encode()) <= HANDOFF_MAX_BYTES
    assert all(f"P{i} " in d.handoff for i in range(4)) and "plan truncated" in d.handoff


# --- adaptive swarm --------------------------------------------------------------------------

def test_first_wave_is_two_different_starts():
    a, b = start_all(v(ADAPTIVE))
    assert [(o.wave, o.lane, o.parent_digest) for o in (a, b)] == [(0, 0, None), (0, 1, None)]
    assert a.prompt != b.prompt


def test_next_wave_continues_the_best_and_tries_something_new():
    x = v(ADAPTIVE, s(1, INC, ratio=0.8, handoff="NOTE-ONE"), s(2, RCOR, lane=1, handoff="NOTE-TWO"))
    a, b = start_all(x)
    assert (a.wave, a.lane, a.parent_digest) == (1, 0, "p1")
    assert (b.wave, b.lane, b.parent_digest) == (1, 1, None)
    for o in (a, b):
        assert "NOTE-ONE" in o.handoff and "NOTE-TWO" in o.handoff
    assert "starts from session 1's patch" in a.handoff and "starts from the base commit, not" in b.handoff


def test_wave_waits_for_every_session():
    assert decide(v(ADAPTIVE, s(1, INC, ratio=0.8), running=[RunningSession(lane=1)])) == Wait()


def test_plateau_forks_the_runner_up_then_stops():
    w0 = [s(1, INC, ratio=0.7), s(2, INC, lane=1, ratio=0.8)]
    w1 = [s(3, RCOR, wave=1), s(4, RCOR, wave=1, lane=1)]
    d = decide(v(ADAPTIVE, *w0, *w1))
    assert (d.wave, d.parent_digest) == (2, "p2") and "starts from session 2's patch" in d.handoff
    w2 = [s(5, INC, wave=2, ratio=0.75), s(6, RCOR, wave=2, lane=1)]
    assert decide(v(ADAPTIVE, *w0, *w1, *w2)) == Freeze("p1")
    better = [s(5, INC, wave=2, ratio=0.6), s(6, RCOR, wave=2, lane=1)]
    assert decide(v(ADAPTIVE, *w0, *w1, *better)).parent_digest == "p5"      # a gain resets the count


def test_a_wave_lost_entirely_is_not_a_plateau():
    lost = [s(1, None, patch=False, lost=True), s(2, None, patch=False, lost=True, lane=1),
            s(3, None, patch=False, lost=True, wave=1), s(4, None, patch=False, lost=True, wave=1, lane=1)]
    assert decide(v(ADAPTIVE, *lost)).wave == 2


def test_default_sessions():
    assert [default_max_sessions(n, 4) for n in STRATEGIES] == [4, 4, 8, 8]


# --- whole jobs, simulated -------------------------------------------------------------------

OUTCOMES = st.tuples(st.sampled_from([INC, RPERF, RCOR, PASS, None, "lost"]), st.floats(0.3, 1.5),
                     st.floats(0, 1), st.integers(0, 3))


@settings(max_examples=300, deadline=None)
@given(st.sampled_from(STRATEGIES), st.lists(OUTCOMES, min_size=1, max_size=12), st.integers(1, 10),
       st.integers(1, 4), st.integers(1_100_000, 6 * USD))
def test_simulated_jobs_end_within_budget(name, outcomes, max_sessions, slots, cap):
    """Run a job to its end with sessions finishing in any order: it always ends, holds never pass
    the cap, sessions never pass max_sessions, and only a real candidate is frozen."""
    if max_sessions < strategies.min_sessions(name):
        max_sessions = strategies.min_sessions(name)
    x = v(name, cap_micros=cap, max_sessions=max_sessions, deadline=NOW + timedelta(days=1))
    live, n = [], 0
    for _ in range(100):
        d = decide(x)
        assert d == decide(x)
        if isinstance(d, (Freeze, Stop)):
            break
        if isinstance(d, WorkOrder) and len(live) < slots:
            assert len(d.handoff.encode()) <= HANDOFF_MAX_BYTES and d.hold_micros >= 50_000
            if d.parent_digest is not None:
                assert d.parent_digest in {q.patch_digest for q in x.sessions if q.screen_verdict in (INC, RPERF)}
            live.append(d)
            x = replace(x, committed_micros=x.committed_micros + d.hold_micros)
        else:
            assert live, "waiting for nothing"
            verdict, ratio, spent, pick = outcomes[n % len(outcomes)]
            o = live.pop(pick % len(live))
            n += 1
            lost, is_plan = verdict == "lost", o.role == "plan"
            no_patch = lost or is_plan or verdict is None
            cost = int(o.hold_micros * spent)
            done = s(n, None if no_patch else verdict, patch=not no_patch, lost=lost, lane=o.lane, wave=o.wave,
                     role=o.role, ratio=None if no_patch else ratio, handoff=f"notes {n}", cost=cost)
            x = replace(x, sessions=(*x.sessions, done), committed_micros=x.committed_micros - o.hold_micros + cost)
        x = replace(x, running_attempts=len(live), running=tuple(RunningSession(o.role, o.lane, o.wave) for o in live))
        assert x.committed_micros <= cap
        assert len(x.sessions) + len(live) <= max_sessions
    else:
        raise AssertionError("job never ended")
    best = best_candidate(x)
    if isinstance(d, Freeze):
        assert best is not None and d.digest == best.patch_digest
    else:
        assert best is None and not live


# --- open tasks: a request can be a question ---------------------------------------------------

@pytest.mark.parametrize("name", STRATEGIES)
def test_an_answered_question_starts_no_more_agents(name):
    answer = s(1, None, patch=False)
    assert answer.ended_by == "completed" and answer.cli_ok
    assert decide(v(name, answer, kind="open")) == Stop("answered")
    assert decide(v(name, answer, kind="bugfix")) != Stop("answered")
    assert decide(v(name, answer, kind="open", cancel_requested=True)) == Stop("cancelled")
    # still running, failed, or a patch among them: not an answer yet
    assert decide(v(name, answer, kind="open", running=[RunningSession(lane=1)])) != Stop("answered")
    assert decide(v(name, replace(answer, cli_ok=False), kind="open")) != Stop("answered")
    assert decide(v(name, answer, s(2, RCOR, lane=1), kind="open")) != Stop("answered")
    d = decide(v(name, answer, s(2, PASS, lane=1), kind="open"))
    assert d.parent_digest == "p2" if name == ADAPTIVE else d == Freeze("p2")       # checked first


def test_open_tasks_get_their_own_instructions():
    from swarm.strategy import build_handoff
    order = decide(v(ADAPTIVE, kind="open"))
    assert "Your final message is shown" in order.prompt and "Do not modify the tests" not in order.prompt
    assert "```run\n" in order.prompt and "never tell the person that something is running" in order.prompt
    known = replace(s(1, INC), screen_metrics={"visible": {"tested": True, "executed": 3, "failures": 1,
                                                           "reason": "1 failed, as in the original code"}})
    note = build_handoff(v(ADAPTIVE, known, kind="open"))
    assert "as in the original code" in note and "speed target" not in note


# --- open tasks: agents build side by side, then another one checks ------------------------------

def built(n, lane, seconds=100.0, source="claude", **kw):
    return replace(s(n, PASS, lane=lane, **kw), duration_s=seconds, source=source)


def working(lane, minutes=1.0, wave=0, parent=None):
    return RunningSession(lane=lane, wave=wave, parent_digest=parent, started_at=NOW - timedelta(minutes=minutes))


def test_a_second_builder_is_not_stopped_by_the_first():
    assert decide(v(ADAPTIVE, built(1, 0), kind="open", running=[working(1)])) == Wait()


def test_another_agent_checks_the_first_result_that_passes():
    d = decide(v(ADAPTIVE, built(1, 0, handoff="I left the clock out."), s(2, RCOR, lane=1, handoff="Mine broke."), kind="open"))
    assert isinstance(d, WorkOrder) and (d.parent_digest, d.other_than, d.wave, d.lane) == ("p1", "claude", 1, 0)
    assert "point by point" in d.prompt and "I left the clock out." in d.handoff and "Mine broke." in d.handoff


def test_the_checked_result_counts_if_it_still_passes():
    first, check = built(1, 0), s(3, PASS, wave=1, parent="p1")
    assert decide(v(ADAPTIVE, first, check, kind="open")) == Freeze("p3")
    assert decide(v(ADAPTIVE, first, s(3, RCOR, wave=1, parent="p1"), kind="open")) == Freeze("p1")
    assert decide(v(ADAPTIVE, first, s(3, None, wave=1, parent="p1", patch=False), kind="open")) == Freeze("p1")
    assert decide(v(ADAPTIVE, first, kind="open", running=[working(0, wave=1, parent="p1")])) == Wait()


def test_a_lost_check_is_tried_once_more():
    first, lost = built(1, 0), s(3, None, wave=1, parent="p1", patch=False, lost=True)
    d = decide(v(ADAPTIVE, first, lost, kind="open"))
    assert isinstance(d, WorkOrder) and d.parent_digest == "p1"
    assert decide(v(ADAPTIVE, first, lost, replace(lost, wave=2), kind="open")) == Freeze("p1")


def test_nobody_waits_forever_for_a_slow_builder():
    def d(minutes, seconds=100.0):
        return decide(v(ADAPTIVE, built(1, 0, seconds), kind="open", running=[working(1, minutes)]))
    assert d(4) == Wait() and isinstance(d(6), WorkOrder)
    assert d(6, seconds=300) == Wait() and isinstance(d(16, seconds=300), WorkOrder)      # three times as long


def test_without_time_or_money_for_a_check_the_result_is_kept():
    for kw in ({"committed_micros": 5 * USD}, {"deadline": NOW}, {"max_sessions": 1}):
        assert decide(v(ADAPTIVE, built(1, 0), kind="open", **kw)) == Freeze("p1")


def test_only_the_adaptive_swarm_on_open_tasks_checks():
    assert decide(v(ADAPTIVE, built(1, 0))) == Freeze("p1")                 # hidden tests decide there
    assert decide(v(INDEPENDENT, built(1, 0), kind="open")) == Freeze("p1")


@settings(max_examples=200, deadline=None)
@given(st.lists(OUTCOMES, min_size=1, max_size=12), st.integers(2, 10), st.integers(1, 3))
def test_open_jobs_end_with_a_result_if_there_is_one(outcomes, max_sessions, slots):
    x, live, n = v(ADAPTIVE, kind="open", max_sessions=max_sessions, deadline=NOW + timedelta(days=1)), [], 0
    for _ in range(100):
        d = decide(x)
        if isinstance(d, (Freeze, Stop)):
            break
        if isinstance(d, WorkOrder) and len(live) < slots:
            live.append(d)
        else:
            assert live, "waiting for nothing"
            verdict, _, _, pick = outcomes[n % len(outcomes)]
            o, n = live.pop(pick % len(live)), n + 1
            none = verdict in ("lost", None)
            x = replace(x, sessions=(*x.sessions, s(n, None if none else verdict, patch=not none, lost=verdict == "lost",
                                                    lane=o.lane, wave=o.wave, parent=o.parent_digest)))
        x = replace(x, running_attempts=len(live), running=tuple(
            RunningSession(o.role, o.lane, o.wave, o.parent_digest, NOW) for o in live))
        assert len(x.sessions) + len(live) <= max_sessions
    else:
        raise AssertionError("job never ended")
    if any(q.screen_verdict == PASS for q in x.sessions):
        assert isinstance(d, Freeze) and d.digest in {q.patch_digest for q in x.sessions if q.screen_verdict == PASS}
