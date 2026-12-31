from __future__ import annotations

import os
from pathlib import Path
import re
from datetime import datetime, timedelta, timezone
from uuid import uuid4

import psycopg
import pytest
from psycopg import sql
from psycopg.conninfo import conninfo_to_dict, make_conninfo

from swarm.db import TABLES, apply_schema, connect
from swarm.jobs import JobSpec, create_job

TEST_DATABASE_URL = os.environ.get(
    "SWARM_TEST_DATABASE_URL", "postgresql://swarm:swarm@localhost:5435/swarm_test"
)
TEST_DATABASE_NAME = re.compile(r"_test(_|$)")


def assert_test_database_name(dbname: str) -> None:
    """The test session drops schema `public`, so only ever run it against a *_test database."""
    if not TEST_DATABASE_NAME.search(dbname or ""):
        pytest.exit(
            f"refusing to run: database {dbname!r} does not look like a test database "
            f"(name must match {TEST_DATABASE_NAME.pattern!r})",
            returncode=2,
        )


@pytest.fixture(scope="session")
def _test_conn():
    dbname = conninfo_to_dict(TEST_DATABASE_URL).get("dbname", "")
    assert_test_database_name(dbname)
    with psycopg.connect(make_conninfo(TEST_DATABASE_URL, dbname="postgres"), autocommit=True) as admin:
        exists = admin.execute("SELECT 1 FROM pg_database WHERE datname = %s", (dbname,)).fetchone()
        if not exists:
            admin.execute(sql.SQL("CREATE DATABASE {}").format(sql.Identifier(dbname)))
    conn = connect(TEST_DATABASE_URL)
    conn.execute("DROP SCHEMA public CASCADE; CREATE SCHEMA public;")
    apply_schema(conn)
    yield conn
    conn.close()


@pytest.fixture
def db(_test_conn):
    _test_conn.execute("TRUNCATE " + ", ".join(TABLES) + " RESTART IDENTITY CASCADE")
    return _test_conn


@pytest.fixture
def now():
    return datetime(2026, 12, 19, 12, 0, tzinfo=timezone.utc)


@pytest.fixture
def seed_job(db, now):
    """Insert a bare job row (no reserve hold, no tasks). Returns its id."""

    def _seed(cap=5_000_000, reserve=1_000_000):
        return db.execute(
            "INSERT INTO jobs (tenant, task_digest, agent, auth_mode, rate_card_version, cap_micros, "
            "grading_reserve_micros, deadline, idempotency_key, content_digest) "
            "VALUES ('t1', %s, 'claude', 'api', 'v1', %s, %s, %s, %s, 'c') RETURNING id",
            ("d" * 64, cap, reserve, now + timedelta(minutes=30), uuid4().hex),
        ).fetchone()["id"]

    return _seed


@pytest.fixture
def seed_attempt(db, now):
    """Insert an explore task plus a running attempt for a job. Returns the attempt id."""

    def _seed(job_id):
        task_id = db.execute(
            "INSERT INTO tasks (job_id, kind, epoch, state) VALUES (%s, 'explore', 1, 'leased') RETURNING id",
            (job_id,),
        ).fetchone()["id"]
        return db.execute(
            "INSERT INTO attempts (task_id, job_id, epoch, supplier, lease_token_hash, lease_expires_at, "
            "last_progress_at, hold_micros) VALUES (%s, %s, 1, 'claude', %s, %s, %s, 0) RETURNING id",
            (task_id, job_id, uuid4().hex, now + timedelta(seconds=90), now),
        ).fetchone()["id"]

    return _seed


@pytest.fixture
def make_job(db, now):
    """Create a real job via create_job (reserve held, baseline task queued). Returns its id."""

    def _make(cap=5_000_000, reserve=1_000_000, minutes=30):
        spec = JobSpec(
            tenant="local", task_digest="d" * 64, agent="claude", auth_mode="api",
            rate_card_version="v1", cap_micros=cap, grading_reserve_micros=reserve,
            deadline=now + timedelta(minutes=minutes), idempotency_key=uuid4().hex,
        )
        return create_job(db, spec, now)[0]

    return _make


TASK_IMAGE = "swarm-task-python:3"


@pytest.fixture(scope="session")
def sandbox():
    pytest.importorskip("docker")
    from swarm.sandbox import DockerSandbox

    try:
        sandbox = DockerSandbox()
        sandbox.client.ping()
    except Exception as e:  # noqa: BLE001 - any failure means "no Docker here"
        pytest.skip(f"Docker unavailable: {e}")
    return sandbox


@pytest.fixture(scope="session")
def task_image(sandbox):
    """Build the Python task image once per session (cached by Docker after the first build)."""
    root = Path(__file__).resolve().parent.parent / "images" / "task-python"
    sandbox.client.images.build(path=str(root), tag=TASK_IMAGE, rm=True)
    return TASK_IMAGE
