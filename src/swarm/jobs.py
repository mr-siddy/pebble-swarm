"""Job creation (idempotent) and task creation."""
from __future__ import annotations

import hashlib
import json
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from uuid import UUID

import psycopg
from psycopg.types.json import Jsonb

from swarm import ledger, outbox
from swarm.strategies import ALL

AGENTS = ("claude", "codex")
AUTH_MODES = ("api", "owner_subscription")
TASK_KINDS = ("baseline", "explore", "merge", "grade")


class InvalidJob(ValueError):
    pass


class IdempotencyConflict(Exception):
    pass


@dataclass(frozen=True)
class JobSpec:
    tenant: str
    task_digest: str
    agent: str
    auth_mode: str
    rate_card_version: str
    cap_micros: int
    grading_reserve_micros: int
    deadline: datetime
    idempotency_key: str
    strategy: str = "restarted_solo"
    task_path: str | None = None     # absolute task folder
    model: str | None = None
    settings: dict = field(default_factory=dict)
    # {"max_sessions", "session_timeout_s", "idle_timeout_s", "grade_micros_per_second", "sources"}

    def content_digest(self) -> str:
        """sha256 of everything but the idempotency key.

        task_path, model and settings are included only when set, so a spec without them
        hashes exactly as it did before they existed.
        """
        d = asdict(self)
        d.pop("idempotency_key")
        for optional in ("task_path", "model", "settings"):
            if not d[optional]:
                d.pop(optional)
        d["deadline"] = self.deadline.astimezone(timezone.utc).isoformat()
        return hashlib.sha256(json.dumps(d, sort_keys=True).encode()).hexdigest()

    def validate(self, now: datetime) -> None:
        mixed = ("mixed",) if self.settings.get("sources") else ()   # see swarm.sources
        if self.agent not in AGENTS + mixed:
            raise InvalidJob(f"agent must be one of {AGENTS}")
        if self.auth_mode not in AUTH_MODES + mixed:
            raise InvalidJob(f"auth_mode must be one of {AUTH_MODES}")
        if self.strategy not in ALL:
            raise InvalidJob(f"strategy must be one of {ALL}")
        if self.cap_micros <= 0:
            raise InvalidJob("cap must be positive")
        if not 0 < self.grading_reserve_micros < self.cap_micros:
            raise InvalidJob("grading reserve must be positive and below the cap")
        if self.deadline <= now:
            raise InvalidJob("deadline must be in the future")


def create_job(conn: psycopg.Connection, spec: JobSpec, now: datetime) -> tuple[UUID, bool]:
    """Create a job, hold its grading reserve and queue its baseline task, atomically.

    Returns (job_id, created). Same idempotency key + same content -> existing job, created=False.
    Same key + different content -> IdempotencyConflict.
    A retry of an existing job is answered without re-validating it (e.g. after its deadline).
    """
    digest = spec.content_digest()
    existing = _existing_job(conn, spec, digest)
    if existing is not None:
        return existing, False
    spec.validate(now)
    with conn.transaction():
        row = conn.execute(
            """
            INSERT INTO jobs (tenant, task_digest, agent, auth_mode, strategy, rate_card_version,
                              cap_micros, grading_reserve_micros, deadline, idempotency_key, content_digest,
                              task_path, model, settings)
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
            ON CONFLICT (tenant, idempotency_key) DO NOTHING
            RETURNING id
            """,
            (spec.tenant, spec.task_digest, spec.agent, spec.auth_mode, spec.strategy,
             spec.rate_card_version, spec.cap_micros, spec.grading_reserve_micros, spec.deadline,
             spec.idempotency_key, digest, spec.task_path, spec.model, Jsonb(dict(spec.settings))),
        ).fetchone()
        if row is None:  # lost a race with a concurrent create of the same key
            return _existing_job(conn, spec, digest), False
        job_id = row["id"]
        ledger.hold(conn, job_id, None, spec.grading_reserve_micros)
        add_task(conn, job_id, "baseline")
        outbox.emit(conn, "job.created", {"job_id": str(job_id)})
        return job_id, True


def _existing_job(conn: psycopg.Connection, spec: JobSpec, digest: str) -> UUID | None:
    """The job already created under spec's idempotency key, or None. Conflicting content raises."""
    row = conn.execute(
        "SELECT id, content_digest FROM jobs WHERE tenant = %s AND idempotency_key = %s",
        (spec.tenant, spec.idempotency_key),
    ).fetchone()
    if row is None:
        return None
    if row["content_digest"] != digest:
        raise IdempotencyConflict(spec.idempotency_key)
    return row["id"]


def add_task(
    conn: psycopg.Connection,
    job_id: UUID,
    kind: str,
    parent_digest: str | None = None,
    desired_capability: str = "any",
    role: str = "work",
    lane: int = 0,
    wave: int = 0,
    source: str | None = None,
    agent_id: UUID | None = None,
) -> UUID:
    if kind not in TASK_KINDS:
        raise ValueError(f"task kind must be one of {TASK_KINDS}")
    return conn.execute(
        "INSERT INTO tasks (job_id, kind, parent_digest, desired_capability, role, lane, wave, source, agent_id) "
        "VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s) RETURNING id",
        (job_id, kind, parent_digest, desired_capability, role, lane, wave, source, agent_id),
    ).fetchone()["id"]


def get_job(conn: psycopg.Connection, job_id: UUID) -> dict | None:
    return conn.execute("SELECT * FROM jobs WHERE id = %s", (job_id,)).fetchone()


def request_cancel(conn: psycopg.Connection, job_id: UUID, now: datetime) -> bool:
    """Ask the runner to cancel a job (spec §9.5); the runner does the fencing and settling.

    Sets cancel_requested_at the first time (a repeat keeps the first time) and emits
    `job.cancel_requested` once. Returns True if the job exists and is not closed.
    """
    with conn.transaction():
        job = conn.execute(
            "SELECT state, cancel_requested_at FROM jobs WHERE id = %s FOR NO KEY UPDATE", (job_id,)
        ).fetchone()
        if job is None or job["state"] == "closed":
            return False
        if job["cancel_requested_at"] is None:
            conn.execute("UPDATE jobs SET cancel_requested_at = %s WHERE id = %s", (now, job_id))
            outbox.emit(conn, "job.cancel_requested", {"job_id": str(job_id)})
        return True
