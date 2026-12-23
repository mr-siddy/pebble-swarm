"""`pebble-swarm setup` against the fake Ollama and the real API app; only swarmd's runner is played by the tests."""
from __future__ import annotations

import os
import signal
import types

import pytest
from typer.testing import CliRunner

from swarm import app_cli, cli, install, local_setup, models, ollama, service, sources
from tests.fakeollama import FakeOllama, serve
from tests.test_api import home, make_client, rate_file, task  # noqa: F401 - fixtures

GPT, QWEN = "gpt-oss:20b", "qwen3.5:9b"
MADE = "pebble-gpt-oss-20b-64k"


@pytest.fixture
def fake(monkeypatch):
    f = FakeOllama(pullable={m.tag: 1_000_000_000 for m in models.catalog()})
    with serve(f) as url:
        monkeypatch.setenv("SWARM_OLLAMA_URL", url)
        yield f


@pytest.fixture
def machine(monkeypatch, tmp_path):
    """36 GB of memory and 100 GB of free disk; tests change it."""
    m = types.SimpleNamespace(memory=36.0, free=100_000_000_000, terminal=False)
    monkeypatch.setattr(models, "machine_memory_gb", lambda: m.memory)
    monkeypatch.setattr(local_setup, "models_folder", lambda: tmp_path)
    monkeypatch.setattr(local_setup.shutil, "disk_usage", lambda p: types.SimpleNamespace(free=m.free))
    monkeypatch.setattr(local_setup, "interactive", lambda: m.terminal)
    return m


@pytest.fixture(autouse=True)
def signals():
    """As in a terminal: a shell starts its background jobs, maybe pytest, with SIGINT ignored."""
    usual = {signal.SIGINT: signal.default_int_handler, signal.SIGHUP: signal.SIG_DFL, signal.SIGTERM: signal.SIG_DFL}
    old = {s: signal.signal(s, handler) for s, handler in usual.items()}
    yield
    for s, handler in old.items():
        signal.signal(s, handler)


def finish(db, outcome, reason):
    """Stands in for the runner: every open job ends like this, or as cancelled if that was asked."""
    for j in db.execute("SELECT id, cancel_requested_at FROM jobs WHERE state <> 'closed'").fetchall():
        o, r = ("cancelled", "cancelled") if j["cancel_requested_at"] else (outcome, reason)
        if o:
            db.execute("UPDATE jobs SET state = 'closed', outcome = %s, outcome_reason = %s WHERE id = %s", (o, r, j["id"]))


@pytest.fixture
def app(db, fake, machine, home, make_client, monkeypatch):  # noqa: F811
    """`outcome` is how the check ends; `on_sleep` runs at each pause of the wait."""
    a = types.SimpleNamespace(outcome=("accepted", "pass"), on_sleep=lambda: None, started=0)
    monkeypatch.setenv("SWARM_HOME", str(home))
    monkeypatch.delenv("SWARM_API_URL", raising=False)
    docker = types.SimpleNamespace(info=lambda: {"MemTotal": 8 * 2**30})
    monkeypatch.setattr(service, "docker_client", lambda: docker)
    monkeypatch.setattr(service, "_taken", lambda port: False)
    monkeypatch.setattr(service, "reaches", lambda *a: True)

    def start(h, port=None, say=None):
        a.started += 1
        inst = install.read(h) or install.create(h, 8700)
        service.install_tasks(h)
        return inst, True
    monkeypatch.setattr(service, "start", start)
    monkeypatch.setattr(cli, "http_client", lambda: make_client(authed=False))

    def sleep(_):
        a.on_sleep()
        finish(db, *a.outcome)
    monkeypatch.setattr(local_setup, "sleep", sleep)
    return a


def setup(*args, input=None):  # noqa: A002
    return CliRunner().invoke(app_cli.app, ["setup", *args], input=input)


def connected(db):
    return [s.name for s in sources.list_all(db)]


# ---------------------------------------------------------------- success

def test_yes_downloads_connects_and_checks(db, app, fake, home):  # noqa: F811
    r = setup("--yes", "--model", GPT)
    assert r.exit_code == 0, r.output
    assert fake.pulled == [(GPT, 0)] and f"{MADE}:latest" in fake.installed
    s, = sources.list_all(db)
    assert (s.name, s.model, s.context_window) == ("gpt-oss-20b", MADE, 65_536)
    job, = db.execute("SELECT * FROM jobs").fetchall()
    assert job["task_path"] == str((home / "tasks" / "first-check").resolve())
    assert [x["name"] for x in job["settings"]["sources"]] == ["gpt-oss-20b"]
    assert job["settings"]["session_timeout_s"] == 900 and job["settings"]["max_sessions"] == 2
    for text in ("13.8 GB", "Apache 2.0", "not tested by us", "fewer tasks than Claude or Codex", "It works",
                 "pebble-swarm ui", "submit tasks/invoice-rounding --source gpt-oss-20b"):
        assert text in r.output, r.output
    assert (home / local_setup.FILE).read_text() == ""
    assert "\r" not in r.output                 # not a terminal: lines only


def test_running_it_again_checks_the_same_source(db, app, fake):
    assert setup("--yes", "--model", GPT).exit_code == 0
    r = setup("--yes")                          # it is installed now, so it is the suggestion
    assert r.exit_code == 0 and "already installed" in r.output and connected(db) == ["gpt-oss-20b"]
    assert len(fake.pulled) == 1
    assert db.execute("SELECT count(*) AS n FROM jobs").fetchone()["n"] == 2
    app.outcome = ("no_candidate", "no_candidate")
    r = setup("--yes")
    assert r.exit_code == 1 and connected(db) == ["gpt-oss-20b"]        # this run did not connect it
    assert "stays connected" in r.output


def test_no_model_only_starts_the_app(db, app, monkeypatch):
    monkeypatch.setenv("SWARM_OLLAMA_URL", "http://127.0.0.1:1")
    r = setup("--no-model")
    assert r.exit_code == 0 and app.started == 1 and connected(db) == [] and "8700" in r.output
    assert setup("--no-model", "--model", GPT).exit_code == 1


def test_warns_about_a_model_outside_the_gpu(app, fake):
    fake.gpu_share = 0.6
    r = setup("--yes", "--model", GPT)
    assert r.exit_code == 0 and "60%" in r.output and "slow" in r.output


def test_warns_about_little_docker_memory(app, monkeypatch):
    monkeypatch.setattr(service, "docker_client", lambda: types.SimpleNamespace(info=lambda: {"MemTotal": 2 * 2**30}))
    r = setup("--yes", "--model", GPT)
    assert r.exit_code == 0 and "2.0 GiB" in r.output and "Resources" in r.output


# ---------------------------------------------------------------- before anything is changed

def test_docker_comes_first(app, home, monkeypatch):  # noqa: F811
    def down():
        raise service.DockerDown("Docker is not running")
    monkeypatch.setattr(service, "docker_client", down)
    r = setup("--yes")
    assert r.exit_code == 1 and "error: Docker is not running" in r.output and app.started == 0


@pytest.mark.parametrize("found, system, says", [
    (None, "darwin", "https://ollama.com/download"), ("program", "linux", "ollama serve"),
    ("app", "darwin", "Open the Ollama app"), (None, "linux", "https://ollama.com/download")])
def test_ollama_missing_or_not_running(app, monkeypatch, tmp_path, found, system, says):
    monkeypatch.setenv("SWARM_OLLAMA_URL", "http://127.0.0.1:1")
    monkeypatch.setattr(local_setup.sys, "platform", system)
    monkeypatch.setattr(local_setup.shutil, "which", lambda name: "/bin/ollama" if (name, found) == ("ollama", "program") else None)
    monkeypatch.setattr(local_setup, "MAC_APPS", (tmp_path / "Ollama.app",))
    if found == "app":
        (tmp_path / "Ollama.app").mkdir()
    r = setup("--yes")
    assert r.exit_code == 1 and says in r.output and ("not installed" in r.output) == (found is None)
    assert ("SWARM_OLLAMA_URL" in r.output) == (found is not None)
    assert app.started == 0


def test_ollama_too_old(app, fake):
    fake.version = "0.12.0"
    r = setup("--yes")
    assert r.exit_code == 1 and "too old" in r.output and "ollama.com/download" in r.output and app.started == 0


def test_a_taken_port_shows_before_the_download(app, fake, monkeypatch):
    monkeypatch.setattr(service, "_taken", lambda port: True)
    r = setup("--yes")
    assert r.exit_code == 1 and "8700" in r.output and "start --port" in r.output and not fake.pulled


def test_git_is_needed_before_the_download(app, fake, monkeypatch, tmp_path):
    monkeypatch.setenv("PATH", str(tmp_path))
    r = setup("--yes")
    assert r.exit_code == 1 and "git-scm.com" in r.output and not fake.pulled
    (tmp_path / "git").write_text("#!/bin/sh\nexit 1\n")        # a Mac without the developer tools
    (tmp_path / "git").chmod(0o755)
    assert "git-scm.com" in setup("--yes").output


def test_a_database_it_cannot_use_shows_before_the_download(app, fake, home, monkeypatch):  # noqa: F811
    bad = "postgresql://me:secret@127.0.0.1:1/none"
    monkeypatch.setenv("SWARM_DATABASE_URL", bad)
    out = [setup("--yes").output]                       # the first start would keep it
    install.create(home, 8700, bad)
    out.append(setup("--yes").output)
    monkeypatch.delenv("SWARM_DATABASE_URL")
    out.append(setup("--yes").output)
    install.create(home, 8700)
    monkeypatch.setenv("SWARM_DATABASE_URL", bad)       # another one than this home's
    out.append(setup("--yes").output)
    assert all("SWARM_DATABASE_URL" in o and "secret" not in o for o in out), out
    assert not fake.pulled and app.started == 0


def test_a_taken_name_shows_before_the_download(db, app, fake, monkeypatch):
    monkeypatch.setattr(service, "running", lambda home: 1)
    monkeypatch.setattr(service, "outdated", lambda home: False)
    sources.save(db, sources.build(kind="endpoint", agent="codex", name="gpt-oss-20b", model="x",
                                   base_url="http://localhost:1/v1"))
    r = setup("--yes", "--model", GPT)
    assert r.exit_code == 1 and "disconnect gpt-oss-20b" in r.output and not fake.pulled


def test_in_a_checkout_the_commands_are_run_with_uv(app):
    r = setup("--yes", "--model", GPT)
    assert r.output.count("uv run pebble-swarm") == r.output.count("pebble-swarm") > 0


def test_without_a_terminal_it_needs_yes(app, fake):
    r = setup()
    assert r.exit_code == 1 and "--yes" in r.output and not fake.pulled and app.started == 0


# ---------------------------------------------------------------- the choice

def test_yes_takes_the_best_that_fits(app, fake, machine):
    assert setup("--yes").exit_code == 0 and fake.pulled == [("devstral-small-2:24b", 0)]


def test_yes_prefers_an_installed_model_of_our_list(db, app, fake):
    fake.installed = {QWEN: 6_600_000_000, "mistral:7b": 4_000_000_000}
    assert setup("--yes").exit_code == 0 and fake.pulled == [] and connected(db) == ["qwen3-5-9b"]


def test_yes_never_takes_what_does_not_fit(db, app, fake, machine):
    machine.memory = 8.0
    r = setup("--yes")
    assert r.exit_code == 1 and "16 GB" in r.output and "8 GB" in r.output
    machine.memory = 16.0
    r = setup("--yes", "--model", GPT)
    assert r.exit_code == 1 and "24 GB" in r.output
    r = setup("--yes", "--model", "someones/model:7b")
    assert r.exit_code == 1 and "ollama pull someones/model:7b" in r.output
    fake.installed = {"huge:70b": 40_000_000_000}
    assert setup("--yes", "--model", "huge:70b").exit_code == 1
    assert not fake.pulled and connected(db) == [] and app.started == 0


def test_a_download_must_fit_the_disk(app, fake, machine):
    machine.free = 12_000_000_000
    r = setup("--yes", "--model", GPT)
    assert r.exit_code == 1 and "13.8 GB" in r.output and "12.0 GB" in r.output and not fake.pulled
    assert setup("--yes").exit_code == 0 and fake.pulled == [(QWEN, 0)]     # the best that fits both
    machine.free, machine.terminal = 1, True
    r = setup("--model", GPT, input="2\nq\n")       # refused, then the list
    assert r.exit_code == 1 and len(fake.pulled) == 1 and "devstral-small-2:24b does not fit on the disk" in r.output


def test_a_download_larger_than_expected_is_stopped(app, fake, machine):
    machine.terminal = True
    fake.pullable["someones/model:7b"] = 200_000_000_000
    r = setup("--model", "someones/model:7b", input="y\n")
    assert r.exit_code == 1 and "200.0 GB" in r.output and "someones/model:7b" not in fake.installed


def test_an_interrupted_download_counts_as_there(monkeypatch, tmp_path):
    (tmp_path / "blobs").mkdir()
    (tmp_path / "blobs" / "sha256-ab-partial").write_bytes(b"x" * 100_000)
    assert 100_000 <= local_setup._half_downloaded(tmp_path) < 200_000
    assert local_setup._half_downloaded(tmp_path / "none") == 0


@pytest.mark.skipif(os.geteuid() == 0, reason="root may read everything")
def test_a_folder_we_may_not_read_is_no_reason_to_refuse(app, fake, machine, tmp_path):
    """On Linux the models belong to the user `ollama`; an interrupted download could never go on."""
    machine.free = 6_000_000_000
    (tmp_path / "blobs").mkdir()
    assert setup("--yes", "--model", GPT).exit_code == 1 and not fake.pulled
    (tmp_path / "blobs").chmod(0)
    try:
        r = setup("--yes", "--model", GPT)
        assert r.exit_code == 0 and "cannot be seen" in r.output and fake.pulled == [(GPT, 0)], r.output
        machine.free = 100_000_000_000
        assert "cannot be seen" not in setup("--yes").output
    finally:
        (tmp_path / "blobs").chmod(0o700)


def test_where_ollama_keeps_its_models(monkeypatch, tmp_path):
    monkeypatch.setenv("OLLAMA_MODELS", str(tmp_path / "m"))
    assert local_setup.models_folder() == tmp_path / "m"
    assert local_setup._free_bytes(tmp_path / "m" / "not" / "there") > 0
    monkeypatch.delenv("OLLAMA_MODELS")
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setattr(local_setup.sys, "platform", "darwin")
    assert local_setup.models_folder() == tmp_path / ".ollama" / "models"


def test_asks_and_lets_the_user_choose(db, app, fake, machine):
    machine.terminal = True
    fake.installed = {"mistral:7b": 4_000_000_000}
    r = setup(input="q\n")
    assert r.exit_code == 1 and "nothing was connected" in r.output and app.started == 0
    assert "48 GB" in r.output                  # the one that does not fit says why
    for tag in (*(m.tag for m in models.catalog()), "mistral:7b"):
        assert tag in r.output
    r = setup(input="\nn\nq\n")                 # the suggestion, but no download; then stop
    assert "Download 15.2 GB" in r.output and not fake.pulled
    r = setup(input="9\nx\n3\ny\n")             # two wrong answers, then the third
    assert r.exit_code == 0, r.output
    assert fake.pulled == [(QWEN, 0)] and connected(db) == ["qwen3-5-9b"]


def test_a_model_that_does_not_fit_asks(app, fake, machine):
    machine.terminal, machine.memory = True, 16.0
    r = setup("--model", GPT, input="n\nq\n")
    assert r.exit_code == 1 and "24 GB" in r.output and not fake.pulled
    assert setup("--model", GPT, input="y\ny\n").exit_code == 0 and fake.pulled == [(GPT, 0)]


def test_an_installed_model_outside_our_list(db, app, fake):
    fake.installed = {"mistral:7b": 4_000_000_000}
    r = setup("--yes", "--model", "Mistral:7B")
    assert r.exit_code == 0, r.output
    assert "not tested by us" in r.output and not fake.pulled and connected(db) == [models.source_name("mistral:7b")]


# ---------------------------------------------------------------- failure leaves nothing behind

def test_not_accepted_disconnects(db, app, home):  # noqa: F811
    app.outcome = ("no_candidate", "no_candidate")
    r = setup("--yes", "--model", GPT)
    assert r.exit_code == 1 and connected(db) == [] and "disconnected" in r.output, r.output
    assert f"ollama rm {MADE} {GPT}" in r.output and "--model" in r.output
    assert (home / local_setup.FILE).read_text() == ""


def test_a_failing_model_is_never_connected(db, app, fake):
    fake.answers = ["I would read the file."]
    r = setup("--yes", "--model", GPT)
    assert r.exit_code == 1 and "tool call" in r.output and app.started == 0 and connected(db) == []
    assert f"{MADE}:latest" not in fake.installed


def test_a_broken_download_goes_on_next_time(app, fake):
    fake.fail_pull_at = 0.5
    r = setup("--yes", "--model", GPT)
    assert r.exit_code == 1 and "goes on where it stopped" in r.output
    assert setup("--yes", "--model", GPT).exit_code == 0 and fake.pulled[1] == (GPT, 500_000_000)


@pytest.mark.parametrize("how", [signal.SIGINT, signal.SIGHUP, signal.SIGTERM])
def test_interrupted_while_checking(db, app, home, how):  # noqa: F811
    """Also with the terminal gone: closing its window sends SIGHUP."""
    app.outcome = (None, None)
    app.on_sleep = lambda: connected(db) and not cancels(db) and os.kill(os.getpid(), how)
    before = signal.getsignal(how)
    r = setup("--yes", "--model", GPT)
    assert r.exit_code == 130 and connected(db) == [] and "disconnected" in r.output, r.output
    assert cancels(db) == 1 and (home / local_setup.FILE).read_text() == ""
    assert signal.getsignal(how) is before


def cancels(db):
    return db.execute("SELECT count(*) AS n FROM jobs WHERE cancel_requested_at IS NOT NULL").fetchone()["n"]


def test_a_dead_terminal_does_not_stop_the_tidying(db, app, monkeypatch):
    app.outcome = (None, None)
    real = local_setup.typer.echo

    def echo(*a, **k):
        if connected(db):
            raise OSError(5, "Input/output error")
        real(*a, **k)
    monkeypatch.setattr(local_setup.typer, "echo", echo)
    assert setup("--yes", "--model", GPT).exit_code != 0 and connected(db) == []


def test_interrupted_while_downloading_connects_nothing(db, app, monkeypatch):
    def pull(tag, progress):
        raise KeyboardInterrupt
    monkeypatch.setattr(ollama, "pull", pull)
    r = setup("--yes", "--model", GPT)
    assert r.exit_code == 130 and "nothing was connected" in r.output and app.started == 0


def test_the_next_run_undoes_one_that_was_killed(db, app, fake, home, monkeypatch):  # noqa: F811
    """SIGKILL or a power cut in the middle of the check: the source and its job are still there."""
    def killed(*a):
        raise KeyboardInterrupt
    with monkeypatch.context() as m:
        m.setattr(local_setup, "_undo", killed)
        app.on_sleep = lambda: os.kill(os.getpid(), signal.SIGINT)
        assert setup("--yes", "--model", GPT).exit_code == 130
    assert connected(db) == ["gpt-oss-20b"] and (home / local_setup.FILE).read_text() == "gpt-oss-20b"
    app.on_sleep = lambda: None
    r = setup("--yes", "--model", QWEN)
    assert r.exit_code == 0 and cancels(db) == 1 and connected(db) == ["qwen3-5-9b"], r.output


@pytest.mark.parametrize("args", [["--no-model"], ["--yes"], ["--yes", "--model", "nope:1b"]])
def test_what_a_killed_setup_left_is_undone_before_anything_can_exit(db, app, fake, home, monkeypatch, args):  # noqa: F811
    install.create(home, 8700)
    sources.save(db, sources.build(kind="endpoint", agent="codex", name="gpt-oss-20b", model=MADE,
                                   base_url="http://127.0.0.1:1/v1"))
    (home / local_setup.FILE).write_text("gpt-oss-20b")
    monkeypatch.setenv("SWARM_OLLAMA_URL", "http://127.0.0.1:1")        # so the rest of setup fails
    r = setup(*args)
    assert connected(db) == [] and (home / local_setup.FILE).read_text() == "" and "cut off" in r.output, r.output
    assert r.exit_code == (0 if args == ["--no-model"] else 1)


def test_containers_must_reach_the_model(db, app, monkeypatch):
    monkeypatch.setattr(service, "reaches", lambda *a: False)
    monkeypatch.setattr(local_setup, "REACH_S", 0)
    r = setup("--yes")
    assert r.exit_code == 1 and "containers cannot reach the model" in r.output
    assert connected(db) == [] and db.execute("SELECT 1 FROM jobs").fetchone() is None


def test_another_source_of_the_same_name_is_left_alone(db, app):
    mine = sources.build(kind="endpoint", agent="codex", name="gpt-oss-20b", model="x", base_url="http://localhost:1/v1")
    sources.save(db, mine)
    r = setup("--yes", "--model", GPT)
    assert r.exit_code == 1 and "pebble-swarm disconnect gpt-oss-20b" in r.output and sources.list_all(db) == [mine]


def test_a_source_somebody_else_uses_is_reported(db, app, home, task, monkeypatch):  # noqa: F811
    """The user submitted a job of their own to it during the check: that job is not ours to cancel."""
    monkeypatch.setattr(local_setup, "GIVE_UP_S", 0)
    app.outcome = ("no_candidate", "no_candidate")

    def other_job():
        finish(db, *app.outcome)
        cli._call("POST", "/jobs", json={"task_path": str(task.root), "sources": ["gpt-oss-20b"]})
        app.on_sleep, app.outcome = lambda: None, (None, None)
    app.on_sleep = other_job
    r = setup("--yes", "--model", GPT)
    assert r.exit_code == 1 and "pebble-swarm disconnect gpt-oss-20b" in r.output and cancels(db) == 0
    assert "did not pass the check: the check itself could not run" in r.output or "did not change the code" in r.output
    assert (home / local_setup.FILE).read_text() == "gpt-oss-20b"


def test_one_setup_at_a_time(app, home):  # noqa: F811
    with local_setup._pending(home):
        r = setup("--yes", "--model", GPT)
    assert r.exit_code == 1 and "already running" in r.output


# ---------------------------------------------------------------- what went wrong

def job(outcome="no_candidate", reason="no_candidate", **attempt):
    a = {"kind": "explore", "ended_by": "completed", "cli_ok": True, "summary": "", "error": None,
         "patch_digest": None, "calls": [{"output_tokens": 5}], **attempt}
    return {"outcome": outcome, "reason": reason, "attempts": [a]}


@pytest.mark.parametrize("d, says, fault", [
    (job(summary="I \x1b[31mcannot."), 'did not change the code. It said: "I cannot."', local_setup.MODEL),
    (job(patch_digest="ab"), "the bug is still there", local_setup.MODEL),
    (job(ended_by="timeout"), "too slow", local_setup.SLOW), (job(ended_by="idle"), "too slow", local_setup.SLOW),
    (job(reason="deadline_passed"), "too slow", local_setup.SLOW),
    (job(cli_ok=False, summary="stream error: 500"), "stream error: 500", local_setup.MODEL),
    (job(cli_ok=False, calls=[]), "Ollama is running", local_setup.ELSE),
    ({"outcome": "baseline_failed", "reason": "baseline_failed", "attempts": []}, "could not run", local_setup.ELSE),
    ({"outcome": "cancelled", "reason": "cancelled", "attempts": []}, "cancelled", local_setup.ELSE)])
def test_the_reason(fake, d, says, fault):
    why, whose = local_setup.explain(d)
    assert says in why and whose == fault and "\x1b" not in why


def test_what_to_try(fake, machine, monkeypatch):
    found = local_setup.options()
    o, ready = next(x for x in found if x.tag == GPT), ollama.Ready(MADE, 65_536, 1.0)

    def text(d):
        return local_setup._failure(o, ready, d, "the-job", found)
    assert "--model devstral-small-2:24b" in text(job()) and "status the-job" in text(job())
    slow = text(job(ended_by="timeout"))
    assert f"--model {QWEN}" in slow and "devstral" not in slow
    monkeypatch.setenv("SWARM_OLLAMA_URL", "http://127.0.0.1:1")
    gone = text(job(cli_ok=False, calls=[]))
    assert "Ollama stopped answering" in gone and "pebble-swarm doctor" in gone and QWEN not in gone


def test_terminal_line_and_plain_lines(monkeypatch, capsys):
    for live in (True, False):
        monkeypatch.setattr(local_setup.sys.stdout, "isatty", lambda live=live: live)
        line = local_setup.Line()
        for n in range(3):
            line.show(f"step {n}", key="same")
        line.show("other", key="other")
        line.end("done")
        out = capsys.readouterr().out
        assert out.split("\r")[-1].split()[-1:] == ["done"] and out.endswith("\n") and (out.count("\r") >= 2) == live
        if not live:
            assert out == "step 0\nother\ndone\n"
