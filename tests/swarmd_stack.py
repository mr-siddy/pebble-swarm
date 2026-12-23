"""A real swarmd (subprocess) against the fake provider, for the slow tests
(test_e2e_job, test_crash_matrix). Not a test module: fixtures and helpers only.

Layout (all names prefixed `swarm-1dx-test` or $SWARM_E2E_PREFIX, labels swarm=1 + swarm.test=1dx,
removed afterwards):

    fake provider container  --bridge `-bridge`--  gateway container (started BY swarmd)
                                                        |  internal network `-internal`, alias `gateway`
                                                    agent containers (swarm-agent:1, real `claude`)

swarmd runs as `python -m swarm.daemon` with its own database (`<test db>_e2e`, created here and
dropped at the end of the session), a temporary SWARM_HOME per test, a test rate card, dummy API
keys (never real ones: the environment is scrubbed of provider keys and owner tokens) and the
gateway's upstreams pointed at the fake. SWARM_SWEEP_LABELS restricts its startup sweep to this
module's containers, so other sessions' containers are never touched.

The `swarm` CLI is run through its installed console script (`.venv/bin/swarm`), i.e. the real
entrypoint, with SWARM_API_URL pointing at this swarmd and SWARM_HOME at its home (where swarmd
wrote the API token the CLI sends). Direct HTTP calls here send that token too.
"""
from __future__ import annotations

import json
import os
import shutil
import signal
import socket
import subprocess
import sys
import time
from dataclasses import dataclass, field
from pathlib import Path
from uuid import UUID

import httpx
import psycopg
import pytest
from psycopg import sql
from psycopg.conninfo import conninfo_to_dict, make_conninfo

from swarm import db as dbmod
from swarm import ledger, metering, receipts, seedtasks
from swarm.gateway import build_image
from swarm.network import remove_network
from tests.conftest import TEST_DATABASE_URL, assert_test_database_name

ROOT = Path(__file__).resolve().parents[1]
# SWARM_E2E_PREFIX: a distinct name/label for concurrent runs from different checkouts (default
# swarm-1dx-test); the test label value follows it so neither run sweeps the other's containers.
PREFIX = os.environ.get("SWARM_E2E_PREFIX", "swarm-1dx-test")
TEST_LABEL = ("swarm.test", "1dx" if PREFIX == "swarm-1dx-test" else PREFIX)
LABELS = {"swarm": "1", TEST_LABEL[0]: TEST_LABEL[1]}
GATEWAY_TAG = f"{PREFIX}-gateway:1"
GATEWAY = f"{PREFIX}-gateway"
INTERNAL = f"{PREFIX}-internal"
BRIDGE = f"{PREFIX}-bridge"
FAKE = f"{PREFIX}-fake"
AGENT_IMAGE = "swarm-agent:1"
MODEL = "claude-sonnet-5-5"
KEYS = {"ANTHROPIC_API_KEY": "sk-ant-1dx-DUMMY-not-a-real-key", "OPENAI_API_KEY": "sk-oai-1dx-DUMMY-not-a-real-key"}
# Variables never passed on to swarmd or the CLI (real keys/tokens of whoever runs the tests).
SCRUB_PREFIXES = ("ANTHROPIC_", "OPENAI_", "CLAUDE_", "CODEX_", "SWARM_")
RATE_VERSION = "1dx-test"
RATE_FILE = f"""version = "{RATE_VERSION}"

[default_models]
claude = "{MODEL}"
codex = "gpt-5.5"

[[rates]]
supplier = "anthropic"
model = "{MODEL}"
input_usd_per_mtok = "2.00"
output_usd_per_mtok = "10.00"
cache_read_usd_per_mtok = "0.10"
cache_write_usd_per_mtok = "2.50"

[[rates]]
supplier = "anthropic"
model = "claude-haiku-5-5"
input_usd_per_mtok = "0.50"
output_usd_per_mtok = "2.50"

[[rates]]
supplier = "openai"
model = "gpt-5.5"
input_usd_per_mtok = "10.00"
output_usd_per_mtok = "45.00"

[[rates]]
supplier = "openai"
model = "gpt-6.2-sol"
input_usd_per_mtok = "4.00"
output_usd_per_mtok = "15.00"
cache_read_usd_per_mtok = "0.20"
cache_write_usd_per_mtok = "5.00"
"""
STALE_AFTER_S = 5         # test-only: see RunnerConfig.stale_after_s
RUNNER_POLL_S = 0.5
START_TIMEOUT_S = 180.0   # first start builds the gateway image (cached afterwards)


def e2e_database_url() -> str:
    name = conninfo_to_dict(TEST_DATABASE_URL).get("dbname", "") + "_e2e"
    assert_test_database_name(name)
    return make_conninfo(TEST_DATABASE_URL, dbname=name)


def _admin():
    return psycopg.connect(make_conninfo(TEST_DATABASE_URL, dbname="postgres"), autocommit=True)


def create_database(url: str) -> None:
    name = conninfo_to_dict(url)["dbname"]
    with _admin() as admin:
        admin.execute(sql.SQL("DROP DATABASE IF EXISTS {} WITH (FORCE)").format(sql.Identifier(name)))
        admin.execute(sql.SQL("CREATE DATABASE {}").format(sql.Identifier(name)))
    with dbmod.connect(url) as conn:
        dbmod.apply_schema(conn)


def drop_database(url: str) -> None:
    name = conninfo_to_dict(url)["dbname"]
    with _admin() as admin:
        admin.execute(sql.SQL("DROP DATABASE IF EXISTS {} WITH (FORCE)").format(sql.Identifier(name)))


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def _host_port(container, port: int) -> str:
    for _ in range(100):
        container.reload()
        bound = (container.attrs["NetworkSettings"]["Ports"] or {}).get(f"{port}/tcp")
        if bound:
            return bound[0]["HostPort"]
        time.sleep(0.1)
    raise RuntimeError(f"{container.name} has no published port: {container.logs().decode()[-2000:]}")


def remove_test_containers(client) -> None:
    for c in client.containers.list(all=True, filters={"name": PREFIX}):
        c.remove(force=True)
    for c in client.containers.list(all=True, filters={"label": f"{TEST_LABEL[0]}={TEST_LABEL[1]}"}):
        c.remove(force=True)


def remove_attempt_containers(client, attempt_ids) -> None:
    """Agent containers of this test's attempts (named by swarm.runner.agent_container)."""
    from swarm.runner import agent_container

    for a in attempt_ids:
        for c in client.containers.list(all=True, filters={"name": agent_container(a)}):
            c.remove(force=True)


def scrubbed_env() -> dict[str, str]:
    return {k: v for k, v in os.environ.items() if not k.startswith(SCRUB_PREFIXES)}


# ---------------------------------------------------------------- the fake provider


@dataclass
class Fake:
    url: str

    def script(self, **values) -> None:
        r = httpx.put(f"{self.url}/_fake/script", json=values, timeout=10)
        assert r.status_code == 200, r.text
        assert httpx.delete(f"{self.url}/_fake/requests", timeout=10).status_code == 200

    def requests(self) -> list[dict]:
        return httpx.get(f"{self.url}/_fake/requests", timeout=10).json()


@pytest.fixture(scope="module")
def fake_stack(sandbox, task_image):
    """Gateway image, bridge network and the fake provider; swarmd starts the gateway itself."""
    client = sandbox.client
    remove_test_containers(client)
    remove_network(client, INTERNAL)
    remove_network(client, BRIDGE)
    build_image(client, GATEWAY_TAG)
    try:
        client.networks.create(BRIDGE, driver="bridge", labels=LABELS)
        fake = client.containers.run(
            GATEWAY_TAG, ["python", "-m", "swarm.fakeprovider", "--host", "0.0.0.0", "--port", "9999"],
            # NOT the test label: swarmd's startup sweep removes everything carrying it
            name=FAKE, labels={"swarm": "1"}, network=BRIDGE, detach=True, ports={"9999/tcp": ("127.0.0.1", None)})
        url = f"http://127.0.0.1:{_host_port(fake, 9999)}"
        for _ in range(150):
            try:
                if httpx.get(f"{url}/_fake/requests", timeout=1).status_code == 200:
                    break
            except httpx.TransportError:
                pass
            time.sleep(0.2)
        else:
            raise RuntimeError("fake provider did not start: " + fake.logs().decode()[-2000:])
        yield Fake(url)
    finally:
        remove_test_containers(client)
        remove_network(client, INTERNAL)
        remove_network(client, BRIDGE)
        try:
            client.images.remove(GATEWAY_TAG, force=True)
        except Exception:  # noqa: BLE001 - best effort
            pass


@pytest.fixture(scope="module")
def e2e_db(sandbox):
    """swarmd's own database for this module; dropped afterwards."""
    url = e2e_database_url()
    create_database(url)
    try:
        yield url
    finally:
        drop_database(url)


def reset_database(url: str) -> None:
    with dbmod.connect(url) as conn:
        conn.execute("TRUNCATE " + ", ".join(dbmod.TABLES) + " RESTART IDENTITY CASCADE")


# ---------------------------------------------------------------- seed task


def seed_task(tmp: Path, name: str = "invoice-rounding") -> tuple[Path, str, str]:
    """Copy tasks/<name> (without any repo) to `tmp`, materialize its repository and return
    (task folder, path of the file the reference fix changes, that file's fixed content)."""
    dest = tmp / name
    shutil.copytree(ROOT / "tasks" / name, dest,
                    ignore=shutil.ignore_patterns(seedtasks.REPO_DIR, ".repo-*", "__pycache__"))
    seedtasks.materialize(dest)
    patch = ROOT / "tests" / "fixtures" / "seed_solutions" / f"{name}.patch"
    work = tmp / f"{name}-fixed"
    subprocess.run(["git", "clone", "-q", str(dest / seedtasks.REPO_DIR), str(work)], check=True)
    subprocess.run(["git", "-C", str(work), "apply", str(patch)], check=True)
    changed = subprocess.run(["git", "-C", str(work), "diff", "--name-only"], check=True,
                             capture_output=True, text=True).stdout.split()
    assert len(changed) == 1, changed
    return dest, changed[0], (work / changed[0]).read_text()


def fix_turns(path: str, content: str) -> list[dict]:
    """A Claude Code conversation that reads the buggy file, writes the reference fix and stops."""
    full = f"/work/repo/{path}"
    return [
        {"tool_calls": [{"name": "Read", "input": {"file_path": full}}], "input_tokens": 1200, "output_tokens": 40},
        {"text": "Fixing the rounding.",
         "tool_calls": [{"name": "Write", "input": {"file_path": full, "content": content}}],
         "input_tokens": 900, "output_tokens": 400},
        {"text": "Fixed the rounding in the invoice code.", "input_tokens": 600, "output_tokens": 20},
    ]


# ---------------------------------------------------------------- swarmd


@dataclass
class Swarmd:
    database_url: str
    home: Path
    rate_file: Path
    logdir: Path
    port: int = field(default_factory=free_port)
    proc: subprocess.Popen | None = None
    runs: int = 0

    @property
    def api(self) -> str:
        return f"http://127.0.0.1:{self.port}"

    live: dict[str, str] | None = None   # tests/test_live.py: real keys/tokens; real providers

    def env(self, **extra: str) -> dict[str, str]:
        common = {
            "SWARM_DATABASE_URL": self.database_url, "SWARM_HOME": str(self.home),
            "SWARM_API_PORT": str(self.port), "SWARM_GATEWAY_CONTAINER": GATEWAY,
            "SWARM_GATEWAY_IMAGE": GATEWAY_TAG, "SWARM_INTERNAL_NETWORK": INTERNAL,
            "SWARM_SWEEP_LABELS": f"{TEST_LABEL[0]}={TEST_LABEL[1]}",
            "SWARM_AGENT_IMAGE": AGENT_IMAGE, "SWARM_RUNNER_POLL_S": str(RUNNER_POLL_S),
            "SWARM_RATE_FILE": str(self.rate_file), "PYTHONUNBUFFERED": "1",
        }
        if self.live is not None:   # the gateway talks to the real providers; default stale_after_s
            return {**scrubbed_env(), **self.live, **common, **extra}
        return {
            **scrubbed_env(), **KEYS, **common,
            "SWARM_UPSTREAM_ANTHROPIC": f"http://{FAKE}:9999", "SWARM_UPSTREAM_OPENAI": f"http://{FAKE}:9999",
            "SWARM_GATEWAY_NETWORKS": BRIDGE, "SWARM_STALE_AFTER_S": str(STALE_AFTER_S),
            **extra,
        }

    @property
    def log(self) -> Path:
        return self.logdir / f"swarmd-{self.runs}.log"

    def start(self, *, may_die: bool = False, **extra: str) -> None:
        """Start swarmd and wait for its API. may_die: a fault armed for this run may kill it
        (exit 137) before the API answers (e.g. recovery reaches the fault point at once)."""
        assert self.proc is None or self.proc.poll() is not None
        self.runs += 1
        out = open(self.log, "wb")
        self.proc = subprocess.Popen([sys.executable, "-m", "swarm.daemon"], cwd=ROOT, env=self.env(**extra),
                                     stdout=out, stderr=subprocess.STDOUT)
        out.close()
        deadline = time.monotonic() + START_TIMEOUT_S
        while time.monotonic() < deadline:
            if self.proc.poll() is not None:
                if may_die and self.proc.returncode == 137:
                    return
                raise AssertionError(f"swarmd exited {self.proc.returncode} at start:\n{self.tail()}")
            try:
                if httpx.get(f"{self.api}/healthz", timeout=1).status_code == 200:
                    return
            except httpx.TransportError:
                pass
            time.sleep(0.2)
        raise AssertionError(f"swarmd did not come up:\n{self.tail()}")

    def tail(self, n: int = 6000) -> str:
        return "\n".join(p.read_text(errors="replace")[-n:] for p in sorted(self.logdir.glob("swarmd-*.log")))

    def alive(self) -> bool:
        return self.proc is not None and self.proc.poll() is None

    def stop(self, timeout: float = 90.0) -> int | None:
        if self.proc is None:
            return None
        if self.proc.poll() is None:
            self.proc.send_signal(signal.SIGTERM)
            try:
                self.proc.wait(timeout)
            except subprocess.TimeoutExpired:
                self.proc.kill()
                self.proc.wait(10)
        return self.proc.returncode

    # ---- API ----

    @property
    def headers(self) -> dict[str, str]:
        """swarmd's bearer token, from the api-token file it wrote to its home."""
        return {"Authorization": f"Bearer {(self.home / 'api-token').read_text().strip()}"}

    def status(self, job_id: str) -> dict:
        r = httpx.get(f"{self.api}/jobs/{job_id}", headers=self.headers, timeout=10)
        r.raise_for_status()
        return r.json()

    def submit(self, task: Path, **body) -> str:
        r = httpx.post(f"{self.api}/jobs", json={"task_path": str(task), "agent": "claude", "auth_mode": "api",
                                                  **body}, headers=self.headers, timeout=30)
        assert r.status_code == 200, r.text
        return r.json()["job_id"]

    def wait_closed(self, job_id: str, timeout: float) -> dict:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if not self.alive():
                raise AssertionError(f"swarmd died (exit {self.proc.returncode}):\n{self.tail()}")
            s = self.status(job_id)
            if s["state"] == "closed":
                return s
            time.sleep(0.5)
        raise AssertionError(f"job {job_id} not closed after {timeout}s: {self.status(job_id)}\n{self.tail()}")

    def dump(self, job_id: str) -> str:
        """Debug text for assertion messages: the job, its attempts' results, the log tail."""
        with dbmod.connect(self.database_url) as conn:
            job = conn.execute("SELECT state, outcome, outcome_reason FROM jobs WHERE id = %s",
                               (UUID(job_id),)).fetchone()
            rows = conn.execute(
                "SELECT t.kind, a.state, a.epoch, a.result FROM attempts a JOIN tasks t ON t.id = a.task_id "
                "WHERE a.job_id = %s ORDER BY a.created_at", (UUID(job_id),)).fetchall()
            base = conn.execute("SELECT * FROM job_baselines WHERE job_id = %s", (UUID(job_id),)).fetchone()
        return "\n".join([repr(job), repr(base), *map(repr, rows), self.tail()])

    # ---- the real CLI ----

    def cli(self, *args: str, timeout: float = 600) -> subprocess.CompletedProcess:
        exe = Path(sys.executable).with_name("swarm")
        argv = [str(exe)] if exe.exists() else [sys.executable, "-m", "swarm.cli"]
        env = {**scrubbed_env(), "SWARM_API_URL": self.api, "SWARM_HOME": str(self.home),
               "SWARM_DATABASE_URL": self.database_url, "SWARM_RATE_FILE": str(self.rate_file)}
        return subprocess.run([*argv, *args], cwd=ROOT, env=env, capture_output=True, text=True, timeout=timeout)


@pytest.fixture
def swarmd(fake_stack, e2e_db, tmp_path, agent_image, sandbox):  # noqa: ARG001 - fixtures for their effect
    """A stopped Swarmd with a fresh database, home and rate file; stopped and cleaned up after."""
    reset_database(e2e_db)
    rate_file = tmp_path / "rates.toml"
    rate_file.write_text(RATE_FILE)
    logdir = tmp_path / "logs"
    logdir.mkdir()
    d = Swarmd(e2e_db, tmp_path / "home", rate_file, logdir)
    try:
        yield d
    finally:
        d.stop()
        with dbmod.connect(e2e_db) as conn:
            ids = [r["id"] for r in conn.execute("SELECT id FROM attempts").fetchall()]
        remove_attempt_containers(sandbox.client, ids)
        remove_test_containers_except_fake(sandbox.client)


def remove_test_containers_except_fake(client) -> None:
    for c in client.containers.list(all=True, filters={"label": f"{TEST_LABEL[0]}={TEST_LABEL[1]}"}):
        if c.name != FAKE:
            c.remove(force=True)


# ---------------------------------------------------------------- checks on a closed job


def job_checks(url: str, job_id: str, home: Path) -> dict:
    """Every invariant the crash matrix and e2e tests assert on a closed job. Returns facts for
    test-specific assertions: job row, receipts, attempts, frozen digest, totals."""
    jid = UUID(job_id)
    with dbmod.connect(url) as conn:
        job = conn.execute("SELECT * FROM jobs WHERE id = %s", (jid,)).fetchone()
        assert job["state"] == "closed" and job["outcome"] is not None, job
        rcpts = conn.execute("SELECT * FROM receipts WHERE job_id = %s", (jid,)).fetchall()
        assert len(rcpts) <= 1
        totals = ledger.totals(conn, jid)
        assert totals.charges <= job["cap_micros"], (totals, job["cap_micros"])
        assert ledger.check_invariants(conn, jid, settled=True) == []
        attempts = conn.execute(
            "SELECT a.*, t.kind, t.epoch AS task_epoch, t.parent_digest AS task_parent FROM attempts a "
            "JOIN tasks t ON t.id = a.task_id WHERE a.job_id = %s ORDER BY a.created_at, a.id", (jid,)).fetchall()
        for a in attempts:
            assert metering.unsettled_reservations(conn, a["id"]) == 0, a["id"]
            assert a["state"] != "running", a
            if a["state"] == "succeeded":   # only the attempt holding the task's current epoch counts
                assert a["epoch"] == a["task_epoch"], a
        open_holds = [r for r in conn.execute(
            "SELECT attempt_id, sum(CASE WHEN entry_type = 'hold' THEN amount_micros ELSE -amount_micros END) "
            "AS remaining FROM ledger WHERE job_id = %s AND entry_type <> 'platform_absorbed' "
            "GROUP BY attempt_id", (jid,)).fetchall() if r["remaining"] != 0]
        assert open_holds == [], open_holds
        grades = [a for a in attempts if a["kind"] == "grade"]
        frozen = grades[0]["task_parent"] if grades else None
        assert len({a["task_parent"] for a in grades}) <= 1   # one frozen digest per job
        finals = conn.execute(
            "SELECT e.artifact_digest, e.verdict FROM evidence e WHERE e.job_id = %s AND e.stage = 'final'",
            (jid,)).fetchall()
        assert all(f["artifact_digest"] == frozen for f in finals), (finals, frozen)
        if frozen is not None:   # the frozen patch came from an attempt whose output counted
            producer = conn.execute(
                "SELECT a.state, a.epoch, t.epoch AS task_epoch FROM job_artifacts r JOIN attempts a "
                "ON a.id = r.producing_attempt_id JOIN tasks t ON t.id = a.task_id "
                "WHERE r.job_id = %s AND r.digest = %s AND r.kind = 'patch'", (jid, frozen)).fetchone()
            assert producer["state"] == "succeeded" and producer["epoch"] == producer["task_epoch"], producer
        if job["outcome"] == "accepted":
            assert len(finals) == 1 and finals[0]["verdict"] == "pass", finals
            assert sum(1 for a in grades if a["state"] == "succeeded") == 1
    bundle = home / "results" / job_id
    if rcpts:
        assert rcpts[0]["verdict"] == job["outcome"]
        pk = receipts.public_key_b64(receipts.load_or_create_key(home))
        assert receipts.verify_bundle(bundle, public_key=pk) == []
        payload = json.loads((bundle / "receipt.json").read_text())["payload"]
        assert payload == rcpts[0]["payload"]
        assert payload["outcome"] == job["outcome"]
        bill = json.loads((bundle / "bill.json").read_text())
        assert bill["totals"]["charged_micros"] == totals.charges, (bill, totals)
    return {"job": job, "receipts": rcpts, "attempts": attempts, "frozen": frozen, "totals": totals,
            "bundle": bundle}
