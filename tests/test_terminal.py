"""How a person's terminal is run. What it can reach is tried with a real container in test_terminal_docker.py."""
from dataclasses import replace

import pytest
from fastapi.testclient import TestClient

from swarm import people, terminal
from swarm.api import create_app
from swarm.config import Settings
from tests.conftest import TEST_DATABASE_URL
from tests.test_api import API_BASE, client, home, make_client, rate_file, task  # noqa: F401 - fixtures
from tests.test_people import ANN, BOB, login, root, server  # noqa: F401 - fixtures


def ask(c, **body):
    return c.post("/terminal", json=body)


def after(argv, option):
    return [b for a, b in zip(argv, argv[1:]) if a == option]


def test_a_shell_has_only_their_folder_and_their_login(server, root):  # noqa: F811
    home_of = root / ANN / "home"
    home_of.mkdir()
    r = ask(server(ANN), folder=str(home_of))
    assert r.status_code == 200, r.text
    run = r.json()["run"]
    assert after(run, "--volume") == [f"{home_of.resolve()}:/home/runner", "swarm-login-abc-ann-1.claude:/login"]
    assert after(run, "--name") == [r.json()["container"]] == ["swarm-terminal-abc-ann-1-shell"]
    assert after(run, "--user") == ["1000:1000"] and after(run, "--cap-drop") == ["ALL"] and after(run, "--network") == ["swarm-people"]
    assert after(run, "--memory") == after(run, "--memory-swap") == ["1g"] and "--read-only" in run and "docker.sock" not in str(r.json())
    assert after(run, "--group-add") == [str(home_of.stat().st_gid)]
    assert all(argv[0] == "docker" and after(argv, "--network") == ["none"] for argv in r.json()["prepare"])
    login(server(ANN), name="second")                        # the one that is connected
    assert "swarm-login-abc-ann-1.claude-second:/login" in ask(server(ANN), folder=str(home_of)).json()["run"]


def test_a_sign_in_has_only_the_place_for_the_login(server):  # noqa: F811
    for agent, words in (("claude", "claude auth login"), ("codex", "codex login --device-auth")):
        r = ask(server(BOB), sign_in=agent).json()
        assert after(r["run"], "--volume") == [f"swarm-login-abc-bob-2.{agent}:/login"] and words in r["run"][-1]
        assert r["container"] == f"swarm-terminal-abc-bob-2-{agent}"


def test_with_a_slice(make_client, root, home):  # noqa: F811
    cfg = replace(make_client(instance="abc").app.state.config, people=root, agents_slice="agents.slice", people_network="net-people")
    app = create_app(Settings(TEST_DATABASE_URL, home), config=cfg)
    c = TestClient(app, base_url=API_BASE, headers={"Authorization": f"Bearer {cfg.api_token}", people.HEADER: ANN})
    run = ask(c, sign_in="claude").json()["run"]
    assert after(run, "--cgroup-parent") == ["agents.slice"] and after(run, "--network") == ["net-people"]


def test_what_is_refused(server, root):  # noqa: F811
    ann = server(ANN)
    (root / ANN / "out").symlink_to(root / BOB)
    (root / ANN / "a:b").mkdir()
    for folder in (root / BOB / "shop", root / ANN, root / ANN / "out" / "shop", root / ANN / ".." / BOB / "shop", root / ANN / "a:b", root / ANN / "none", "shop", ""):
        assert ask(ann, folder=str(folder)).status_code == 400, folder
    assert ask(ann).status_code == ask(ann, folder=str(root / ANN / "shop"), sign_in="claude").status_code == 400
    assert ask(ann, sign_in="bash").status_code == 400
    assert ask(server(), folder=str(root / ANN / "shop")).status_code == 400      # who runs swarmd needs none


@pytest.mark.parametrize("person", ["local", "", "Ann", "a b", "--privileged"])
def test_nobody_without_a_proper_id(person, tmp_path):
    with pytest.raises(ValueError):
        terminal.shell("i", person, tmp_path, "image", "net", "volume")
