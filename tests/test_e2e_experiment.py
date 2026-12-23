"""An experiment end to end: real swarmd, CLI, gateway, Claude Code containers and grader, with the
fake provider. swarmd is stopped in the middle of the first run and started again."""
from __future__ import annotations

import json
import time

import pytest

from tests.swarmd_stack import e2e_db, fake_stack, fix_turns, seed_task, swarmd  # noqa: F401 - fixtures
from tests.test_agents import agent_image  # noqa: F401 - fixture

pytestmark = pytest.mark.docker


def test_experiment_survives_a_restart(swarmd, fake_stack, tmp_path):  # noqa: F811
    task, path, fixed = seed_task(tmp_path)
    fake_stack.script(turns=fix_turns(path, fixed))
    swarmd.start()
    assert swarmd.cli("connect", "claude", "--api").returncode == 0

    def show() -> dict:
        r = swarmd.cli("experiment", "show", "pilot", "--json")
        assert r.returncode == 0, r.stderr
        return json.loads(r.stdout)

    def wait(ready, timeout=240) -> dict:
        end = time.monotonic() + timeout
        while not ready(e := show()):
            assert swarmd.alive() and time.monotonic() < end, f"{e}\n{swarmd.tail()}"
            time.sleep(0.5)
        return e

    r = swarmd.cli("experiment", "start", str(task), "--source", "claude-api", "--name", "pilot", "--cap", "6",
                   "--strategy", "restarted_solo", "--strategy", "independent_branches", "--yes")
    assert r.returncode == 0, r.stdout + r.stderr
    wait(lambda e: any(x["state"] == "running" for x in e["runs"]))
    swarmd.stop()
    swarmd.start()
    e = wait(lambda e: e["state"] != "running")
    assert e["state"] == "done", f"{e}\n{swarmd.tail()}"
    assert [(s["runs"], s["accepted"]) for s in e["report"]["strategies"]] == [(1, 1), (1, 1)], e
    assert [x["reason"] for x in e["report"]["repeated"]] == ["swarmd restarted during the run"]
    assert all(s["cost_micros"] > 0 and not s["shared_runs"] for s in e["report"]["strategies"])
    assert e["mode"] == "api" and not e["cost_is_estimate"]
    print(swarmd.cli("experiment", "show", "pilot").stdout)
