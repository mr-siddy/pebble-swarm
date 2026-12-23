"""`swarm` CLI, driven through Typer's CliRunner against the real API app."""
from __future__ import annotations

import json
import re
import sys
import types
from uuid import UUID

import pytest
from typer.testing import CliRunner

from swarm import cli, jobs, receipts
from tests.test_api import close_with_bundle, home, make_client, rate_file, task  # noqa: F401 - fixtures

runner = CliRunner()


@pytest.fixture
def api(make_client, home, monkeypatch):  # noqa: F811
    """Point the CLI at a fresh TestClient over the app for every HTTP call. The client sends no
    token itself: the CLI must read it from $SWARM_HOME/api-token."""
    monkeypatch.setenv("SWARM_HOME", str(home))
    monkeypatch.setattr(cli, "http_client", lambda: make_client(authed=False))


def run(*args):
    return runner.invoke(cli.app, [str(a) for a in args])


def test_submit_status_cancel(api, db, task):  # noqa: F811
    r = run("submit", task.root, "--agent", "claude", "--cap", "2", "--ttl", "20m", "--key", "k1")
    assert r.exit_code == 0, r.output
    job_id = r.output.split()[1]
    assert UUID(job_id) and "submitted" in r.output
    assert jobs.get_job(db, job_id)["cap_micros"] == 2_000_000

    again = run("submit", task.root, "--agent", "claude", "--cap", "2", "--ttl", "20m", "--key", "k1")
    assert again.exit_code == 0 and "already exists" in again.output and job_id in again.output

    s = run("status", job_id)
    assert s.exit_code == 0, s.output
    assert "state    open" in s.output and "cap $2.000000" in s.output and "sessions 0 finished" in s.output

    c = run("cancel", job_id)
    assert c.exit_code == 0 and "cancel requested" in c.output
    assert "cancel requested" in run("status", job_id).output


def test_submit_timeouts_sessions_reserve(api, db, task):  # noqa: F811
    r = run("submit", task.root, "--agent", "claude", "--cap", "3", "--reserve", "0.4", "--ttl", "1h",
            "--session-timeout", "20m", "--idle-timeout", "5m", "--max-sessions", "4", "--max-turns", "50")
    assert r.exit_code == 0, r.output
    job = jobs.get_job(db, r.output.split()[1])
    assert (job["cap_micros"], job["grading_reserve_micros"]) == (3_000_000, 400_000)
    assert job["settings"] == {"ttl_s": 3600, "session_timeout_s": 1200, "idle_timeout_s": 300,
                               "max_sessions": 4, "max_turns": 50}
    help_text = re.sub(r"\x1b\[[0-9;]*m", "", run("submit", "--help").output)       # GitHub's terminal has colours
    for opt in ("--session-timeout", "--idle-timeout", "--max-sessions", "--max-turns", "--reserve"):
        assert opt in help_text


def test_cli_without_or_with_wrong_token_is_refused(api, db, task, home, tmp_path, monkeypatch):  # noqa: F811
    monkeypatch.setenv("SWARM_HOME", str(tmp_path / "not-swarmd-home"))     # no api-token there
    r = run("submit", task.root, "--agent", "claude")
    assert r.exit_code == 1 and "401" in r.output and "api-token" in r.output
    other = tmp_path / "other"
    other.mkdir()
    (other / "api-token").write_text("forged\n")
    monkeypatch.setenv("SWARM_HOME", str(other))
    assert run("status", "00000000-0000-0000-0000-000000000000").exit_code == 1
    assert db.execute("SELECT count(*) AS n FROM jobs").fetchone()["n"] == 0


def test_submit_relative_path_is_resolved(api, db, task, monkeypatch):  # noqa: F811
    monkeypatch.chdir(task.root.parent)
    r = run("submit", task.root.name, "--agent", "codex")
    assert r.exit_code == 0, r.output
    assert jobs.get_job(db, r.output.split()[1])["task_path"] == str(task.root.resolve())


def test_submit_validation_error_exits_1(api, db, task):  # noqa: F811
    r = run("submit", task.root, "--agent", "robot")
    assert r.exit_code == 1 and "error (400)" in r.output and "agent" in r.output


def test_unreachable_daemon_exits_2(monkeypatch):
    monkeypatch.setenv("SWARM_API_URL", "http://127.0.0.1:9")
    r = run("status", "00000000-0000-0000-0000-000000000000")
    assert r.exit_code == 2 and "cannot reach swarmd" in r.output and "pebble-swarm start" in r.output


def test_wait_prints_progress_and_exit_code(api, db, task, home, monkeypatch):  # noqa: F811
    calls = []

    def fake_sleep(_):
        calls.append(1)
        job_id = db.execute("SELECT id FROM jobs").fetchone()["id"]
        close_with_bundle(db, str(job_id), task, home)

    monkeypatch.setattr(cli, "sleep", fake_sleep)
    r = run("submit", task.root, "--agent", "claude", "--wait", "--poll", "0")
    assert r.exit_code == 1, r.output          # no_candidate is not accepted
    assert calls == [1]
    assert "[open] sessions 0" in r.output and "[closed]" in r.output
    assert "outcome  no_candidate (test)" in r.output and "bundle   " in r.output


def test_result_and_verify(api, db, task, home, monkeypatch):  # noqa: F811
    job_id = run("submit", task.root, "--agent", "claude").output.split()[1]
    pending = run("result", job_id)
    assert pending.exit_code == 1 and "no result yet" in pending.output
    close_with_bundle(db, job_id, task, home)
    r = run("result", job_id)
    assert r.exit_code == 0 and "outcome  no_candidate" in r.output
    bundle = home / "results" / job_id
    assert f"bundle   {bundle}" in r.output
    as_json = json.loads(run("result", job_id, "--json").output)
    assert as_json["receipt"]["payload"]["job_id"] == job_id

    monkeypatch.setenv("SWARM_HOME", str(home))
    ok = run("verify", bundle)
    assert ok.exit_code == 0 and ok.output.startswith("OK")
    (bundle / "bill.json").write_text("{}")
    bad = run("verify", bundle)
    assert bad.exit_code == 1 and "FAIL bill.json" in bad.output


def test_verify_checks_job_id_of_a_bundle_under_home_results(api, db, task, home, monkeypatch):  # noqa: F811
    """M6: job A's (valid) bundle swapped into results/<job B> fails `swarm verify`."""
    a = run("submit", task.root, "--agent", "claude").output.split()[1]
    b = run("submit", task.root, "--agent", "claude").output.split()[1]
    close_with_bundle(db, a, task, home)
    monkeypatch.setenv("SWARM_HOME", str(home))
    import shutil
    shutil.copytree(home / "results" / a, home / "results" / b)
    r = run("verify", home / "results" / b)
    assert r.exit_code == 1 and "job" in r.output and a in r.output, r.output
    elsewhere = home.parent / "copied" / b      # outside <home>/results: no job id is inferred
    shutil.copytree(home / "results" / a, elsewhere)
    assert run("verify", elsewhere).exit_code == 0
    assert run("verify", home / "results" / a).exit_code == 0


def test_verify_with_untrusted_key(api, db, task, home, tmp_path, monkeypatch):  # noqa: F811
    job_id = run("submit", task.root, "--agent", "claude").output.split()[1]
    close_with_bundle(db, job_id, task, home)
    monkeypatch.setenv("SWARM_HOME", str(tmp_path / "other-home"))    # a different machine's key
    r = run("verify", home / "results" / job_id)
    assert r.exit_code == 1 and "untrusted public key" in r.output
    pub = receipts.public_key_b64(receipts.load_or_create_key(home))
    assert run("verify", home / "results" / job_id, "--public-key", pub).exit_code == 0


def test_rates_seed(db, monkeypatch):
    from tests.conftest import TEST_DATABASE_URL
    monkeypatch.setenv("SWARM_DATABASE_URL", TEST_DATABASE_URL)
    r = run("rates", "seed")
    assert r.exit_code == 0, r.output
    assert "seeded 4 rates as version 2026-12-23.2" in r.output and "check these" in r.output
    assert db.execute("SELECT count(*) AS n FROM rate_cards").fetchone()["n"] == 4


def test_rates_seed_refuses_repricing(db, monkeypatch, tmp_path):
    from tests.conftest import TEST_DATABASE_URL
    monkeypatch.setenv("SWARM_DATABASE_URL", TEST_DATABASE_URL)
    f = tmp_path / "r.toml"
    f.write_text('version = "v9"\n[[rates]]\nsupplier = "openai"\nmodel = "m"\n'
                 'input_usd_per_mtok = "1.5"\noutput_usd_per_mtok = 3\n')
    assert run("rates", "seed", "--file", f).exit_code == 0
    f.write_text(f.read_text().replace('"1.5"', '"0.5"'))
    r = run("rates", "seed", "--file", f)
    assert r.exit_code == 1 and "new version" in r.output


def test_tasks_seed(monkeypatch, tmp_path):
    seen = []
    fake = types.ModuleType("swarm.seedtasks")
    fake.materialize_all = lambda root: seen.append(root) or [root / "a" / "repo"]
    monkeypatch.setitem(sys.modules, "swarm.seedtasks", fake)
    r = run("tasks", "seed", "--root", tmp_path)
    assert r.exit_code == 0 and f"ready {tmp_path / 'a' / 'repo'}" in r.output and seen == [tmp_path]


def test_tasks_seed_without_the_suite(monkeypatch):
    monkeypatch.setitem(sys.modules, "swarm.seedtasks", None)    # import raises ImportError
    r = run("tasks", "seed")
    assert r.exit_code == 1 and "not installed" in r.output


def test_submit_strategy_and_status_labels(api, db, task):  # noqa: F811
    r = run("submit", task.root, "--agent", "claude", "--strategy", "adaptive_swarm")
    assert r.exit_code == 0, r.output
    assert "strategy adaptive_swarm" in run("status", r.output.split()[1]).output
    x = {"role": "work", "lane": 1, "wave": 2}
    assert [cli._label(n, x) for n in ("restarted_solo", "independent_branches", "planning_team", "adaptive_swarm")] \
        == ["session", "branch 2", "implementer", "wave 3.2"]
    assert cli._label("planning_team", {"role": "plan", "lane": 0}) == "planner 1"


def test_ui_prints_a_one_time_link(monkeypatch):
    import httpx
    from typer.testing import CliRunner

    from swarm import cli

    calls = []
    monkeypatch.setattr(cli, "_call", lambda m, p, **kw: calls.append((m, p)) or httpx.Response(200, json={"code": "abc"}))
    monkeypatch.setattr(cli.typer, "launch", lambda url: calls.append(url))
    r = CliRunner().invoke(cli.app, ["ui", "--no-open"])
    assert r.exit_code == 0 and r.stdout.strip().endswith(":8700/#connect=abc") and calls == [("POST", "/ui/codes")]
    r = CliRunner().invoke(cli.app, ["ui", "--url", "http://127.0.0.1:5190/"])
    assert calls[-1] == "http://127.0.0.1:5190/#connect=abc"
