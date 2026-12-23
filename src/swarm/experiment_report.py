"""What an experiment found: per strategy, and each strategy against the reference one.

Cost of an accepted result = everything the counted runs of a strategy cost, failed runs included,
divided by its runs accepted before the deadline. Costs come from the ledger (charges, and overruns the platform
absorbed); in a trial they are the subscription usage priced from the rate file: an estimate.

Comparisons are paired: only (task, repeat) pairs that both strategies have finished. Intervals are
95% percentile bootstraps that resample whole tasks, because runs of one task are not independent.
With few tasks such intervals are far too narrow (two equal tasks would give one of no width), so
below MIN_TASKS there is none and the verdict is "inconclusive"; before the experiment is done
there is no verdict at all.
"""
from __future__ import annotations

import math
import random
import statistics
from typing import Any

import psycopg

from swarm.detail import job_name
from swarm.experiments import TRIAL
from swarm.strategies import RESTARTED_SOLO

MIN_TASKS = 10
RESAMPLES = 4_000
SHARES = (0.25, 0.5, 0.75, 1.0)
INCONCLUSIVE, UNFINISHED = "inconclusive", "not finished"

_TRIES = """
WITH ends AS (
  SELECT (payload->>'job_id')::uuid AS job_id, max(created_at) AS at
  FROM outbox WHERE topic = 'job.closed' GROUP BY 1)
SELECT r.position, r.task_path, r.repeat, r.strategy, t.try, t.state, t.reason, t.job_id,
  j.state AS job_state, j.outcome, j.outcome_reason, j.cap_micros, j.created_at, ends.at AS ended_at,
  EXTRACT(EPOCH FROM ends.at - j.created_at)::float8 AS elapsed_s,
  (j.settings->>'ttl_s')::float8 AS ttl_s,
  COALESCE((SELECT sum(l.amount_micros) FROM ledger l WHERE l.job_id = j.id
            AND l.entry_type IN ('charge', 'platform_absorbed')), 0)::bigint AS real_micros,
  COALESCE((SELECT sum(u.cost_micros) FROM usage_events u JOIN attempts a ON a.id = u.attempt_id
            WHERE a.job_id = j.id AND u.shadow), 0)::bigint AS shadow_micros,
  (SELECT count(*) FROM attempts a JOIN tasks k ON k.id = a.task_id
   WHERE a.job_id = j.id AND k.kind = 'explore') AS sessions,
  (SELECT count(*) FROM attempts a JOIN tasks k ON k.id = a.task_id
   WHERE a.job_id = j.id AND k.kind = 'explore' AND NOT EXISTS (
     SELECT 1 FROM usage_events u WHERE u.attempt_id = a.id AND u.shadow AND u.cost_micros > 0)) AS unpriced,
  EXISTS (SELECT 1 FROM supplier_throttles s JOIN attempts a ON a.id = s.attempt_id
          WHERE a.job_id = j.id) AS rate_limited,
  EXISTS (SELECT 1 FROM jobs o LEFT JOIN ends oe ON oe.job_id = o.id
          WHERE o.id <> j.id AND o.created_at < COALESCE(ends.at, now())
            AND COALESCE(oe.at, now()) > j.created_at) AS shared
FROM experiment_runs r
LEFT JOIN experiment_tries t ON t.run_id = r.id
LEFT JOIN jobs j ON j.id = t.job_id
LEFT JOIN ends ON ends.job_id = j.id
WHERE r.experiment_id = %s ORDER BY r.position, t.try
"""


def tries(conn: psycopg.Connection, experiment: dict) -> list[dict]:
    """Every run with each of its tries (one row with try None if it was never started)."""
    trial = experiment["mode"] == TRIAL
    rows = conn.execute(_TRIES, (experiment["id"],)).fetchall()
    for r in rows:
        r["task"] = job_name(r["task_path"])
        r["cost_micros"] = int(r["real_micros"]) + (int(r["shadow_micros"]) if trial else 0)
        r["unpriced"] = r["unpriced"] if trial else 0
    return rows


def full(conn: psycopg.Connection, experiment: dict) -> dict[str, Any]:
    rows = tries(conn, experiment)
    report = analyse([r for r in rows if r["state"] == "counted"], experiment["strategies"],
                     finished=experiment["state"] == "done", trial=experiment["mode"] == TRIAL,
                     seed=experiment["order_seed"])
    report["repeated"] = [{"task": r["task"], "strategy": r["strategy"], "reason": r["reason"],
                           "cost_micros": r["cost_micros"]} for r in rows if r["state"] == "interrupted"]
    return brief(experiment, rows) | {"runs": _runs(rows), "report": report | {"notes": notes(report)}}


def notes(report: dict[str, Any]) -> list[str]:
    """What a reader must know before believing the numbers."""
    def total(key: str) -> int:
        return sum(s[key] for s in report["strategies"])

    out = []
    if report["tasks"] < report["min_tasks"]:
        out.append(f"{_n(report['tasks'], 'task')} so far; no interval or verdict is given below {report['min_tasks']}, "
                   "whatever the numbers")
    if len(report["comparisons"]) > 1:
        out.append("each interval stands alone; with several comparisons one can miss by chance")
    if n := total("unpriced_sessions"):
        out.append(f"{_n(n, 'session')} reported no priced usage, so costs are too low")
    if n := total("late"):
        out.append(f"{_n(n, 'result')} accepted after the deadline: not counted as accepted")
    if n := total("rate_limited_runs"):
        out.append(f"{_n(n, 'run')} slowed by rate limits")
    if n := total("shared_runs"):
        out.append(f"{_n(n, 'run')} shared the machine with another job: unreliable times")
    if report["repeated"]:
        reasons = sorted({r["reason"] for r in report["repeated"]})
        out.append(f"{_n(len(report['repeated']), 'interrupted try', 'interrupted tries')} not counted "
                   f"({'; '.join(reasons)})")
    out.append("costs use the prices in the rate file, which may have changed since")
    return out


def _n(n: int, one: str, many: str | None = None) -> str:
    return f"{n} {one if n == 1 else many or one + 's'}"


def brief(e: dict, rows: list[dict]) -> dict[str, Any]:
    return {"id": str(e["id"]), "name": e["name"], "mode": e["mode"], "source": e["source"], "model": e["model"],
            "strategies": e["strategies"], "repeats": e["repeats"], "order_seed": e["order_seed"],
            "state": e["state"], "pause_reason": e["pause_reason"], "created_at": e["created_at"].isoformat(),
            "ended_at": e["ended_at"].isoformat() if e["ended_at"] else None,
            "total_runs": len({r["position"] for r in rows}),
            "counted_runs": sum(r["state"] == "counted" for r in rows),
            "cost_micros": sum(r["cost_micros"] for r in rows), "cost_is_estimate": e["mode"] == TRIAL}


def _runs(rows: list[dict]) -> list[dict]:
    out: dict[int, dict] = {}
    for r in rows:
        run = out.setdefault(r["position"], {
            "position": r["position"], "task": r["task"], "repeat": r["repeat"], "strategy": r["strategy"],
            "state": "waiting", "tries": []})
        if r["try"] is None:
            continue
        run["state"] = {"interrupted": "waiting"}.get(r["state"], r["state"])
        run["tries"].append({
            "job_id": str(r["job_id"]) if r["job_id"] else None, "state": r["state"], "reason": r["reason"],
            "outcome": r["outcome"], "outcome_reason": r["outcome_reason"], "sessions": r["sessions"],
            "cost_micros": r["cost_micros"], "elapsed_s": r["elapsed_s"], "shared_machine": r["shared"],
            "rate_limited": r["rate_limited"]})
    return list(out.values())


# ---------------------------------------------------------------- analysis (pure)

def _won(r: dict) -> bool:
    """Accepted, with the verdict in before the deadline."""
    return r["outcome"] == "accepted" and r["elapsed_s"] <= r["ttl_s"]


def analyse(runs: list[dict], strategies: list[str], *, finished: bool, trial: bool, seed: int) -> dict[str, Any]:
    reference = RESTARTED_SOLO if RESTARTED_SOLO in strategies else strategies[0]
    by = {s: [r for r in runs if r["strategy"] == s] for s in strategies}
    return {
        "reference": reference, "min_tasks": MIN_TASKS, "tasks": len({r["task_path"] for r in runs}),
        "strategies": [_summary(s, by[s]) for s in strategies],
        "comparisons": [compare(s, by[s], by[reference], finished=finished, trial=trial, seed=seed)
                        for s in strategies if s != reference],
    }


def _summary(strategy: str, runs: list[dict]) -> dict[str, Any]:
    accepted = [r for r in runs if _won(r)]
    cost = sum(r["cost_micros"] for r in runs)
    outcomes: dict[str, int] = {}
    for r in runs:
        outcomes[r["outcome"]] = outcomes.get(r["outcome"], 0) + 1
    return {
        "strategy": strategy, "runs": len(runs), "accepted": len(accepted), "outcomes": outcomes,
        "cost_micros": cost, "cost_per_accepted_micros": round(cost / len(accepted)) if accepted else None,
        "median_s": statistics.median(r["elapsed_s"] for r in runs) if runs else None,
        "median_accepted_s": statistics.median(r["elapsed_s"] for r in accepted) if accepted else None,
        "sessions": sum(r["sessions"] for r in runs),
        # equal deadline / equal spend: accepted using at most this share of the time limit / cap
        "accepted_within": [{"share": x,
                             "time": sum(r["elapsed_s"] <= x * r["ttl_s"] for r in accepted),
                             "spend": sum(r["cost_micros"] <= x * r["cap_micros"] for r in accepted)} for x in SHARES],
        "late": sum(r["outcome"] == "accepted" and not _won(r) for r in runs),
        "over_cap": sum(r["cost_micros"] > r["cap_micros"] for r in accepted),
        "unpriced_sessions": sum(r["unpriced"] for r in runs),
        "rate_limited_runs": sum(r["rate_limited"] for r in runs),
        "shared_runs": sum(r["shared"] for r in runs),
    }


def compare(strategy: str, runs: list[dict], reference: list[dict], *, finished: bool, trial: bool,
            seed: int) -> dict[str, Any]:
    ref = {(r["task_path"], r["repeat"]): r for r in reference}
    pairs: dict[str, list[tuple[dict, dict]]] = {}
    for r in runs:
        other = ref.get((r["task_path"], r["repeat"]))
        if other is not None:
            pairs.setdefault(r["task_path"], []).append((r, other))
    # per task: pairs, accepted and cost of this strategy, accepted and cost of the reference
    tasks = [(len(p), sum(_won(a) for a, _ in p), sum(a["cost_micros"] for a, _ in p),
              sum(_won(b) for _, b in p), sum(b["cost_micros"] for _, b in p))
             for _, p in sorted(pairs.items())]
    out: dict[str, Any] = {"strategy": strategy, "tasks": len(tasks), "pairs": sum(t[0] for t in tasks)}
    if tasks:
        rng = random.Random(seed)
        draws = [rng.choices(tasks, k=len(tasks)) for _ in range(RESAMPLES)] if len(tasks) >= MIN_TASKS else []
        out["accepted_difference"] = _interval(_difference(tasks), [_difference(d) for d in draws])
        out["cost_ratio"] = _interval(_ratio(tasks), [_ratio(d) for d in draws])
    else:
        out["accepted_difference"] = out["cost_ratio"] = _interval(None, [])
    unpriced = trial and any(r["unpriced"] for p in pairs.values() for pair in p for r in pair)
    out["acceptance"] = _verdict(out["accepted_difference"], 0.0, "fewer accepted", "more accepted", len(tasks), finished)
    out["cost"] = (INCONCLUSIVE if unpriced and finished else
                   _verdict(out["cost_ratio"], 1.0, "cheaper", "dearer", len(tasks), finished))
    return out


def _difference(tasks) -> float:
    return sum(t[1] - t[3] for t in tasks) / sum(t[0] for t in tasks)


def _ratio(tasks) -> float | None:
    """Cost per accepted result, relative to the reference. None: undefined (neither has one)."""
    n, a, ca, b, cb = (sum(x) for x in zip(*tasks))
    if a == 0 or b == 0:
        return None if a == b else math.inf if a == 0 else 0.0
    if cb == 0:
        return None if ca == 0 else math.inf
    return (ca / a) / (cb / b)


def _interval(value: float | None, draws: list[float | None]) -> dict[str, float | None]:
    """An undefined draw could be anything, so it widens both ends. low/high None: no bound."""
    low = high = None
    if draws:
        k = int(0.025 * len(draws))
        lo = sorted(-math.inf if d is None else d for d in draws)[k]
        hi = sorted(math.inf if d is None else d for d in draws)[len(draws) - 1 - k]
        low, high = (x if math.isfinite(x) else None for x in (lo, hi))
    return {"value": value if value is not None and math.isfinite(value) else None, "low": low, "high": high}


def _verdict(x: dict, neutral: float, below: str, above: str, tasks: int, finished: bool) -> str:
    if not finished:
        return UNFINISHED
    if tasks < MIN_TASKS:
        return INCONCLUSIVE
    if x["high"] is not None and x["high"] < neutral:
        return below
    if x["low"] is not None and x["low"] > neutral:
        return above
    return INCONCLUSIVE

