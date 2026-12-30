"""The person takes a result out of the folder again, or puts one in that failed: what the rounds after it are told."""
from __future__ import annotations

from uuid import UUID, uuid4

from swarm import store
from swarm.tui import patches
from tests.test_api import client, home, make_client, rate_file, task  # noqa: F401 - fixtures
from tests.test_checking import Judge, always, judged
from tests.test_choosing import lab, says  # noqa: F401 - fixture
from tests.test_requirements import gives, part, swarm  # noqa: F401 - fixture

CART = {"Do the cart.": {"cart.py": "1\n"}}
OUT = "There was a result, but the person took it out of the project again, so it is not part of the files you have."


def take(swarm, d, back=False, **body) -> dict:  # noqa: F811
    """As the terminal app does it. `body`: what it says, if not the usual."""
    (patches.undo if back else lambda f, p: patches.apply(f, [p]))(swarm.lab.folder, swarm.lab.runner.objects.get(d["frozen_digest"]))
    r = swarm.lab.client.post(f"/chats/{swarm.lab.id}/folder", json=body.get("body", {"undone" if back else "applied": [d["job_id"]]}))
    assert r.status_code == 200, r.text
    return r.json()


def told(swarm) -> str:  # noqa: F811
    """What the orchestrator reads next."""
    swarm.now()
    return swarm.work.seen[0]["prompt"]


def test_a_result_that_was_taken_out_is_not_done(swarm):  # noqa: F811
    d = swarm.round("Make a shop", gives(part("cart")), does=CART) | {"job_id": swarm.job}
    take(swarm, d)
    assert swarm.now().unproven[0][0] == "Make a shop"
    take(swarm, d, back=True)
    text = told(swarm)
    assert 'The person took what came of this out of the project again: "Make a shop"' in text and "From earlier rounds" not in text
    assert not (swarm.lab.folder / "cart.py").exists() and swarm.now().unproven == ()
    assert store.swarm_view(swarm.db, UUID(swarm.job)).rounds[0].ended == OUT
    assert "took what came of this" not in swarm.work.seen[0]["prompt"]         # once is enough
    take(swarm, d)
    assert 'The person put what came of this back into the project: "Make a shop"' in told(swarm)
    assert store.swarm_view(swarm.db, UUID(swarm.job)).rounds[0].ended != OUT and swarm.now().unproven[0][0] == "Make a shop"


def test_taken_out_at_once_the_next_round_hears_it_instead_of_done(swarm):  # noqa: F811
    d = swarm.round("Make a shop", gives(part("cart")), does=CART) | {"job_id": swarm.job}
    take(swarm, d)
    take(swarm, d, back=True)
    text = told(swarm)
    assert OUT in text and "is part of the files" not in text


def test_what_it_had_settled_is_open_again(swarm):  # noqa: F811
    one = swarm.round("Make a shop", gives(part("cart")), does=CART) | {"job_id": swarm.job}
    take(swarm, one)
    judged(swarm, Judge(one=lambda p: ("passed" if p and b"good" in p else "failed",) * 3), tests=({"test_r1.py": "SECRET-ONE"},))
    two = swarm.round("Again", gives(part("cart")), does={"Do the cart.": {"cart.py": "good\n"}}) | {"job_id": swarm.job}
    take(swarm, two)
    assert swarm.now().unproven == ()
    for _ in range(2):          # saying it again changes nothing
        assert swarm.lab.client.post(f"/chats/{swarm.lab.id}/folder", json={"undone": [two["job_id"]]}).json() == {"looked": True}
        assert [w for w, _ in swarm.now().unproven] == ["Make a shop"]
    swarm.lab.client.post(f"/chats/{swarm.lab.id}/folder", json={"applied": [two["job_id"]]})
    assert swarm.now().unproven == ()
    swarm.lab.client.post(f"/chats/{swarm.lab.id}/folder", json={"undone": [two["job_id"], one["job_id"]]})
    assert swarm.now().unproven == ()           # nothing of it is there


def test_a_failed_result_that_is_put_in_leaves_what_failed(swarm):  # noqa: F811
    judged(swarm, Judge(one=always("failed")), tests=({"test_r1.py": "SECRET-ONE"},))
    d = swarm.round("Make a shop", gives(part("cart")), does=CART, outcome=None) | {"job_id": swarm.job}
    assert d["card"]["tag"] == "failed" and swarm.now().unproven == ()         # it is not in the project
    take(swarm, d)
    now = swarm.now()
    assert now.unproven == (("Make a shop", "its test failed; expected: it works"),)
    assert now.rounds[0].ended == "The result failed its checks, but the person put it in all the same, so it is part of the files you have."
    assert "SECRET" not in swarm.work.seen[0]["prompt"]
    take(swarm, d, back=True)
    assert swarm.now().unproven == ()


def test_an_app_that_says_nothing_and_jobs_of_others(swarm):  # noqa: F811
    """The web app, and a terminal app of before: as it always was."""
    d = swarm.round("Make a shop", gives(part("cart")), does=CART) | {"job_id": swarm.job}
    take(swarm, d, body=None)
    before = swarm.now()
    assert before.unproven[0][0] == "Make a shop" and before.rounds[0].ended.startswith("It was done")
    assert swarm.lab.client.post(f"/chats/{swarm.lab.id}/folder", json={"undone": [str(uuid4())]}).status_code == 200
    assert swarm.lab.client.post(f"/chats/{uuid4()}/folder", json={"undone": [d["job_id"]]}).status_code == 404
    assert swarm.now().unproven == before.unproven and swarm.now().rounds[0].ended == before.rounds[0].ended


def test_while_a_round_runs_it_stays_as_it_began(swarm):  # noqa: F811
    d = swarm.round("Make a shop", gives(part("cart")), does=CART) | {"job_id": swarm.job}
    take(swarm, d)
    job = UUID(swarm.lab.say("What is it?"))
    before = store.swarm_view(swarm.db, job)
    assert take(swarm, d, back=True) == {"looked": False}
    now = store.swarm_view(swarm.db, job)
    assert now.unproven == before.unproven and [r.ended for r in now.rounds] == [r.ended for r in before.rounds] and before.unproven
