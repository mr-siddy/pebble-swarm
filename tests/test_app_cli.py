import os
from importlib import metadata
from pathlib import Path

import httpx
import pytest
import typer
from typer.testing import CliRunner

from swarm import app_cli, cli, config, doctor, install, resources, seedtasks, service


@pytest.fixture(autouse=True)
def apart(monkeypatch):
    monkeypatch.setattr(config, "AS_APP", False)       # main() sets it for its process
    # a command that wrongly falls back must not reach a real swarmd or its database
    monkeypatch.setattr(config, "DEFAULT_DATABASE_URL", "postgresql://127.0.0.1:1/5435")
    monkeypatch.setattr(cli, "DEFAULT_API_URL", "http://127.0.0.1:1")


@pytest.fixture
def home(monkeypatch, tmp_path):
    monkeypatch.setenv("SWARM_HOME", str(tmp_path))
    monkeypatch.delenv("SWARM_API_URL", raising=False)
    return tmp_path


def run(*args):
    return CliRunner().invoke(app_cli.app, list(args))


def test_has_the_old_commands_and_the_new_ones():
    out = run("--help").output
    for c in ("submit", "connect", "experiment", "start", "stop", "doctor"):
        assert c in out
    assert run("experiment", "list", "--help").exit_code == 0
    assert "doctor" not in CliRunner().invoke(cli.app, ["--help"]).output


def test_start_opens_the_app_signed_in(home, monkeypatch):
    opened = []
    monkeypatch.setattr(service, "start", lambda h, p, say: (install.create(h, p or 8700), True))
    monkeypatch.setattr(cli, "ui", lambda url, open_browser: opened.append((url, open_browser)))
    r = run("start", "--port", "8799", "--no-open")
    assert r.exit_code == 0 and "http://127.0.0.1:8799" in r.output and opened == [("", False)]
    assert str(home / "tasks") in r.output and "pebble-swarm submit tasks/invoice-rounding" in r.output


def test_start_asks_its_own_port_for_the_link(home, monkeypatch):
    asked = []
    monkeypatch.setenv("SWARM_API_URL", "http://127.0.0.1:1")
    monkeypatch.setattr(service, "start", lambda h, p, say: (install.create(h, 8799), True))
    monkeypatch.setattr(cli, "_call", lambda *a, **k: asked.append(cli.api_url()) or httpx.Response(200, json={"code": "abc"}))
    r = run("start", "--no-open")
    assert asked == ["http://127.0.0.1:8799"] and "http://127.0.0.1:8799/#connect=abc" in r.output


def test_errors_are_plain(home, monkeypatch):
    def fail(*a, **k):
        raise service.ServiceError("Docker is not running")
    monkeypatch.setattr(service, "start", fail)
    r = run("start")
    assert r.exit_code == 1 and "error: Docker is not running" in r.output and "Traceback" not in r.output


def test_stop(home, monkeypatch):
    monkeypatch.setattr(service, "stop", lambda h: True)
    assert "stopped" in run("stop").output
    monkeypatch.setattr(service, "stop", lambda h: False)
    assert "was not running" in run("stop").output


def test_doctor_exit_code(home, monkeypatch):
    monkeypatch.setattr(doctor, "run", lambda h: [doctor.Check("A", True, "fine")])
    assert run("doctor").exit_code == 0
    monkeypatch.setattr(doctor, "run", lambda h: [doctor.Check("A", False, "bad", "do this")])
    r = run("doctor")
    assert r.exit_code == 1 and "do this" in r.output


def test_doctor_changes_nothing_and_reports_damaged_settings(monkeypatch, tmp_path):
    def down():
        raise service.ServiceError("Docker is not running")
    monkeypatch.setattr(service, "docker_client", down)
    home = tmp_path / "home"
    monkeypatch.setenv("SWARM_HOME", str(home))
    assert "not running" in run("doctor").output and not home.exists()
    home.mkdir()
    (home / install.FILE).write_text("{")
    r = run("doctor")
    assert r.exit_code == 1 and "damaged settings" in r.output and "backup" in r.output


@pytest.mark.parametrize("given, used", [
    ("", Path.home() / ".pebble-swarm"), ("~/x", Path.home() / "x"), ("x", Path.cwd() / "x")])
def test_main_sets_the_home(monkeypatch, given, used):
    monkeypatch.setenv("SWARM_HOME", given)
    monkeypatch.setattr(app_cli, "app", lambda: None)
    app_cli.main()
    assert os.environ["SWARM_HOME"] == str(used)


def test_damaged_settings_are_a_plain_error_in_every_command(home, monkeypatch, capsys):
    (home / install.FILE).write_text("{")
    monkeypatch.setattr("sys.argv", ["pebble-swarm", "sources"])
    with pytest.raises(SystemExit) as e:
        app_cli.main()
    assert e.value.code == 1 and "error: cannot read" in capsys.readouterr().err


@pytest.mark.parametrize("args", [
    ["sources"], ["submit", "x"], ["experiment", "list"], ["tasks", "seed"], ["rates", "seed"], ["verify", "x"], ["ui"]])
@pytest.mark.parametrize("command", ["pebble-swarm", "installed swarm"])
def test_before_the_first_start_every_command_says_so(home, monkeypatch, capsys, command, args):
    monkeypatch.delenv("SWARM_DATABASE_URL", raising=False)
    if command == "installed swarm":
        monkeypatch.setattr(resources, "BUNDLE", home)
    rates_dir = resources.CHECKOUT / "rates"
    monkeypatch.setenv("SWARM_RATE_FILE", str(next(rates_dir.glob("*.toml"))))
    monkeypatch.setattr("sys.argv", ["x", *args])
    with pytest.raises(SystemExit) as e:
        (app_cli if command == "pebble-swarm" else cli).main()
    err = capsys.readouterr().err
    assert e.value.code == 1 and "not set up yet: run `" in err and "pebble-swarm start`" in err and "5435" not in err


def test_a_stopped_database_is_a_plain_error(home):
    install.create(home, 8700)
    r = run("rates", "seed")
    assert r.exit_code == 1 and "error: cannot reach the database" in r.output


def test_the_examples_are_found_from_any_folder(home, monkeypatch, tmp_path_factory):
    install.create(home, 8700)
    example = home / "tasks" / "a"
    example.mkdir(parents=True)
    here = tmp_path_factory.mktemp("here")
    monkeypatch.chdir(here)
    sent, seeded = [], []

    def call(method, path, json):
        sent.append(json)
        raise typer.Exit(0)
    monkeypatch.setattr(cli, "_call", call)
    monkeypatch.setattr(seedtasks, "materialize_all", lambda root: seeded.append(root) or [])

    def paths():
        sent.clear()
        run("submit", "tasks/a")
        run("experiment", "start", "tasks/a", "--source", "s")
        run("tasks", "seed")
        return [sent[0]["task_path"], *sent[1]["task_paths"], str(seeded.pop())]
    assert paths() == [str((here / "tasks/a").resolve())] * 2 + ["tasks"]      # `swarm` in a checkout
    monkeypatch.setattr(config, "AS_APP", True)
    assert paths() == [str(example.resolve())] * 2 + [str(home / "tasks")]
    (here / "tasks" / "a").mkdir(parents=True)
    assert paths()[0] == str((here / "tasks/a").resolve())


def test_a_checkouts_example_without_its_project_means_the_homes(home, monkeypatch, tmp_path_factory):
    install.create(home, 8700)
    (home / "tasks" / "a").mkdir(parents=True)
    checkout = tmp_path_factory.mktemp("checkout")
    (checkout / "tasks" / "a" / "source").mkdir(parents=True)
    monkeypatch.setattr(config, "AS_APP", True)
    monkeypatch.setenv("SWARM_HOME", str(home))
    monkeypatch.chdir(checkout)
    assert cli._task_path(Path("tasks/a")) == str((home / "tasks" / "a").resolve())
    (checkout / "tasks" / "a" / "repo").mkdir()             # after `tasks seed` it is the checkout's own
    assert cli._task_path(Path("tasks/a")) == str((checkout / "tasks" / "a").resolve())


def test_version():
    assert run("--version").output.strip() == metadata.version("pebble-swarm")


@pytest.mark.parametrize("kind, cost, hinted", [("api", 0, True), ("api", 5, False), ("subscription", 0, False)])
def test_status_hints_at_a_cap_that_is_too_small(home, capsys, kind, cost, hinted):
    cli._print_status({
        "job_id": "j", "agent": "claude", "auth_mode": "api", "state": "closed", "outcome": "no_candidate", "spent": 0,
        "cap": 1, "reserve_micros": 0, "committed_micros": 0, "absorbed_micros": 0, "deadline": "d",
        "sources": [{"name": "s", "kind": kind, "agent": "claude", "model": "m", "roles": ["plan", "work"], "blocked": False}],
        "sessions": [{"patch_digest": None, "source": "s", "ended_by": "completed", "screen_verdict": None,
                      "cost_micros": cost, "lost": False}]})
    assert ("higher --cap" in capsys.readouterr().out) is hinted
