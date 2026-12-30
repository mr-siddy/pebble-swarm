"""The files of an agent, while it works and afterwards: swarmd, a real CLI in its container, the fake model."""
from __future__ import annotations

import time

import pytest

from tests.swarmd_stack import e2e_db, fake_stack, swarmd  # noqa: F401
from tests.test_agents import agent_image  # noqa: F401 - fixture
from tests.test_e2e_swarm import CHECKS, FIRST, Swarm, checked, work

pytestmark = pytest.mark.docker


def test_the_files_of_an_agent_are_seen_while_it_works(swarmd, fake_stack, tmp_path):  # noqa: F811
    folder = tmp_path / "shop"
    folder.mkdir()
    (folder / "README.md").write_text("# Shop\n")
    s = Swarm(swarmd, fake_stack, folder, ("claude", "main"))
    s.routes("Make a shop", "One does it.", **work(("new", "The front")))
    s.does(FIRST + "The front", "echo Open >> README.md; echo 1 > front.py", *["sleep 1"] * 15, "echo 2 > front.py", says="Front done.")
    s.does(CHECKS, says=checked())
    job = s.say("Make a shop")["job_id"]

    seen, end = None, time.monotonic() + 90
    while not (seen and seen["files"]):
        assert time.monotonic() < end, "its files were not seen while it worked"
        time.sleep(0.3)
        if flint := s.agents().get("Flint"):
            r = s.http.get(f"/agents/{flint['id']}/files", params={"path": "README.md"})
            seen = r.json() if r.status_code == 200 else None
    assert seen["files"] == [{"path": "README.md", "plus": 1, "minus": 0, "gone": False}, {"path": "front.py", "plus": 1, "minus": 0, "gone": False}]
    assert seen["file"]["text"] == "# Shop\nOpen\n" and "+Open" in seen["file"]["diff"]

    d = s.end(job)
    assert s.file(d, "front.py") == "2\n"                                   # being looked at did not disturb it
    assert s.http.get(f"/agents/{flint['id']}/files").status_code == 404
    [turn] = s.look("Flint")["turns"]
    assert turn["patch_digest"] and turn["parent_digest"] is None
