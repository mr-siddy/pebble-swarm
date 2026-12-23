import psycopg
import pytest

from swarm.db import TABLES, apply_schema
from tests.conftest import assert_test_database_name


def test_schema_creates_all_tables(db):
    rows = db.execute(
        "SELECT table_name FROM information_schema.tables WHERE table_schema = 'public'"
    ).fetchall()
    assert {r["table_name"] for r in rows} == set(TABLES)


def test_apply_schema_is_idempotent(db):
    apply_schema(db)  # second application must not fail


@pytest.mark.parametrize("name", ["swarm_test", "swarm_test_fix", "x_test_1"])
def test_test_database_name_accepted(name):
    assert_test_database_name(name)


@pytest.mark.parametrize("name", ["swarm", "swarm_testing", "test", "postgres", ""])
def test_non_test_database_name_refused(name):
    with pytest.raises(pytest.exit.Exception):
        assert_test_database_name(name)


def _seed_ledger_row(db, seed_job):
    job = seed_job()
    db.execute(
        "INSERT INTO ledger (job_id, attempt_id, entry_type, amount_micros, ref) "
        "VALUES (%s, NULL, 'hold', 100, 'grading_reserve')",
        (job,),
    )
    return job


def test_ledger_rejects_update(db, seed_job):
    job = _seed_ledger_row(db, seed_job)
    with pytest.raises(psycopg.errors.RaiseException):
        db.execute("UPDATE ledger SET amount_micros = 0 WHERE job_id = %s", (job,))


def test_ledger_rejects_delete(db, seed_job):
    job = _seed_ledger_row(db, seed_job)
    with pytest.raises(psycopg.errors.RaiseException):
        db.execute("DELETE FROM ledger WHERE job_id = %s", (job,))


def test_attempt_job_must_match_task_job(db, seed_job, seed_attempt, now):
    job_a, job_b = seed_job(), seed_job()
    task_a = db.execute("SELECT task_id FROM attempts WHERE id = %s", (seed_attempt(job_a),)).fetchone()
    with pytest.raises(psycopg.errors.ForeignKeyViolation):
        db.execute(
            "INSERT INTO attempts (task_id, job_id, epoch, supplier, lease_token_hash, lease_expires_at, "
            "last_progress_at, hold_micros) VALUES (%s, %s, 2, 'claude', 'h', %s, %s, 0)",
            (task_a["task_id"], job_b, now, now),
        )


def test_ledger_attempt_job_must_match(db, seed_job, seed_attempt):
    job_a, job_b = seed_job(), seed_job()
    att = seed_attempt(job_a)
    with pytest.raises(psycopg.errors.ForeignKeyViolation):
        db.execute(
            "INSERT INTO ledger (job_id, attempt_id, entry_type, amount_micros, ref) "
            "VALUES (%s, %s, 'hold', 1, 'x')",
            (job_b, att),
        )


@pytest.mark.parametrize("state,outcome", [("closed", None), ("open", "accepted")])
def test_job_state_outcome_check(db, seed_job, state, outcome):
    job = seed_job()
    with pytest.raises(psycopg.errors.CheckViolation):
        db.execute("UPDATE jobs SET state = %s, outcome = %s WHERE id = %s", (state, outcome, job))


def test_job_closed_with_outcome_ok(db, seed_job):
    job = seed_job()
    db.execute("UPDATE jobs SET state = 'closed', outcome = 'cancelled' WHERE id = %s", (job,))


@pytest.mark.parametrize("col", ["input_tokens", "output_tokens", "cache_read_tokens", "cache_write_tokens"])
def test_usage_tokens_non_negative(db, seed_job, seed_attempt, col):
    att = seed_attempt(seed_job())
    with pytest.raises(psycopg.errors.CheckViolation):
        db.execute(
            f"INSERT INTO usage_events (attempt_id, provider_request_id, model, {col}, cost_micros) "
            "VALUES (%s, 'r', 'm', -1, 0)",
            (att,),
        )


def test_plan_1d_columns_exist(db):
    cols = {
        (r["table_name"], r["column_name"])
        for r in db.execute(
            "SELECT table_name, column_name FROM information_schema.columns WHERE table_schema = 'public'"
        ).fetchall()
    }
    for col in ("task_path", "model", "settings", "cancel_requested_at", "outcome_reason"):
        assert ("jobs", col) in cols
    assert ("attempts", "result") in cols
    for col in ("job_id", "ok", "check_seconds", "visible_tests", "detail", "created_at"):
        assert ("job_baselines", col) in cols


def test_job_settings_default_empty(db, seed_job):
    job = seed_job()
    assert db.execute("SELECT settings FROM jobs WHERE id = %s", (job,)).fetchone()["settings"] == {}


def test_one_receipt_per_job(db, seed_job):
    job = seed_job()
    insert = ("INSERT INTO receipts (job_id, candidate_digest, verdict, payload, signature) "
              "VALUES (%s, %s, 'cancelled', '{}', 's')")
    db.execute(insert, (job, None))  # candidate_digest is nullable (no candidate)
    with pytest.raises(psycopg.errors.UniqueViolation):
        db.execute(insert, (job, "a" * 64))


def test_receipts_migrates_from_1c_shape(db):
    """An existing dev database with the 1c receipts table is brought to one-row-per-job."""
    db.execute("DROP TABLE receipts")
    db.execute(
        "CREATE TABLE receipts (job_id UUID NOT NULL REFERENCES jobs(id), candidate_digest TEXT NOT NULL, "
        "verdict TEXT NOT NULL, payload JSONB NOT NULL, signature TEXT NOT NULL, "
        "created_at TIMESTAMPTZ NOT NULL DEFAULT now(), PRIMARY KEY (job_id, candidate_digest))"
    )
    apply_schema(db)
    pk = db.execute(
        "SELECT a.attname FROM pg_index i JOIN pg_attribute a ON a.attrelid = i.indrelid "
        "AND a.attnum = ANY(i.indkey) WHERE i.indrelid = 'receipts'::regclass AND i.indisprimary"
    ).fetchall()
    assert [r["attname"] for r in pk] == ["job_id"]
    nullable = db.execute(
        "SELECT is_nullable FROM information_schema.columns "
        "WHERE table_name = 'receipts' AND column_name = 'candidate_digest'"
    ).fetchone()["is_nullable"]
    assert nullable == "YES"
