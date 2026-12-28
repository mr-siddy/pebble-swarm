"""Read-only views shared by the strategy (pure) and the job runner.

The runner builds a `JobView` from the database; the strategy turns it into a `Decision`.
The strategy never touches money, containers or the database.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from typing import Any
from uuid import UUID


@dataclass(frozen=True)
class SessionRecord:
    """One finished explore attempt, oldest first in `JobView.sessions`."""
    attempt_id: UUID
    parent_digest: str | None        # None = started from the base commit
    patch_digest: str | None         # None if the session produced no usable patch
    handoff: str                     # HANDOFF.md text the session left ("" if none)
    ended_by: str                    # completed | timeout | idle | lease_lost | error
    cli_ok: bool
    cost_micros: int                 # charged to this attempt
    screen_verdict: str | None       # grader screen verdict, None if not screened
    screen_metrics: dict[str, Any] = field(default_factory=dict)   # public screen stage details
    lost: bool = False               # attempt fenced / lost (crash, lease expiry)
    role: str = "work"               # work | plan (a plan session's patch is never kept)
    lane: int = 0                    # branch / planner / position in the wave
    wave: int = 0                    # adaptive_swarm: which wave
    source: str | None = None        # the connected source it ran on (swarm.sources)
    duration_s: float = 0.0


@dataclass(frozen=True)
class RunningSession:
    role: str = "work"
    lane: int = 0
    wave: int = 0
    parent_digest: str | None = None
    started_at: datetime | None = None


@dataclass(frozen=True)
class BaselineRecord:
    ok: bool
    check_seconds: float             # wall time of build + visible tests on the base tree
    visible_tests: int | None
    detail: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class JobView:
    job_id: UUID
    kind: str                        # task kind: bugfix | perf | open
    prompt: str                      # task prompt.md
    perf_pairs: int                  # [perf].pairs, 0 for bugfix
    cap_micros: int
    grading_reserve_micros: int
    committed_micros: int            # ledger committed (holds - releases), includes the reserve
    deadline: datetime
    now: datetime
    max_sessions: int
    session_timeout_s: int
    baseline: BaselineRecord | None
    sessions: tuple[SessionRecord, ...]
    running_attempts: int            # explore attempts currently running
    cancel_requested: bool
    strategy: str = "restarted_solo"
    running: tuple[RunningSession, ...] = ()   # the running_attempts, one entry each


@dataclass(frozen=True)
class WorkOrder:
    parent_digest: str | None        # artifact digest of the patch to start from; None = base
    prompt: str
    handoff: str                     # HANDOFF.md content for the new session
    hold_micros: int
    role: str = "work"
    lane: int = 0
    wave: int = 0
    session_timeout_s: int | None = None       # None = the job's session timeout
    other_than: str | None = None    # a source whose work this checks: another kind of agent is better
    brief: str = ""                  # what it is asked to do, in a few words for people
    notes_from: tuple[UUID, ...] = ()          # the sessions whose notes are in `handoff`


@dataclass(frozen=True)
class Freeze:
    digest: str                      # patch artifact to grade in final mode


@dataclass(frozen=True)
class Stop:
    reason: str                      # no_candidate | cancelled


@dataclass(frozen=True)
class Wait:
    """Nothing to do now (e.g. a session is still running)."""


Decision = WorkOrder | Freeze | Stop | Wait
