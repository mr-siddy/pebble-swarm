"""The orchestrator's skills, and what it writes with them: swarm.skills, chats.documents, and the way into the project."""
from __future__ import annotations

from uuid import UUID

import pytest

from swarm import agents, chats, library, prompts, skills, store, team
from swarm.objects import ObjectStore
from swarm.plans import designs, read, without_plan
from tests.task_factory import git, make_repo
from tests.test_api import client, home, make_client, rate_file, task  # noqa: F401
from tests.test_chats import files, new_chat, patch_for, src  # noqa: F401
from tests.test_one_swarm import at_work, say

SPEC, PLAN = "docs/superpowers/specs/2027-01-03-shop-design.md", "docs/superpowers/plans/2027-01-03-shop.md"
ASK = '{"do": "ask", "design": true, "questions": ["Is this right?"]}'


def run(agent, **kw):
    return agents.build_run(agent, "owner_subscription", "Hi", "m", gateway_url=None, lease_token=None, owner_token="t", timeout_s=60, max_turns=5, **kw)


def test_both_agents_get_the_skills_and_only_if_they_are_asked_for():
    claude, codex = run("claude", skills=True), run("codex", skills=True)
    assert claude.argv[claude.argv.index("--plugin-dir") + 1] == skills.PLUGIN and claude.argv[-2:] == ["--", "Hi"]
    assert codex.links[skills.CODEX] == f"{skills.PLUGIN}/skills"
    for r in (claude, codex):
        assert {f"{skills.PLUGIN}/skills/{n}/SKILL.md" for n in ("brainstorming", "writing-plans")} <= set(r.files)
        assert not any("hooks" in f for f in r.files)                       # its rule to use skills at the slightest chance is not for us
    for agent in agents.AGENTS:
        r = run(agent)
        assert "--plugin-dir" not in r.argv and not any("superpowers" in x for x in (*r.files, *r.links))
    # a message that comes meanwhile restarts the CLI, which needs them again
    talks = run("claude", skills=True, talk=agents.Talk("0" * 36))
    assert " ".join(talks.argv).count("--plugin-dir") == 2


def test_what_the_skills_say_still_fits_our_folders():
    text = {n: (skills.SOURCE / "skills" / n / "SKILL.md").read_text() for n in ("brainstorming", "writing-plans")}
    assert skills.FOLDERS[0] in text["brainstorming"] and skills.FOLDERS[1] in text["writing-plans"]
    assert f"release {skills.VERSION}" in (skills.SOURCE / "README.md").read_text() and "MIT License" in (skills.SOURCE / "LICENSE").read_text()


def test_the_orchestrator_is_told_where_older_documents_are():
    assert f"are in {skills.KEPT}." in prompts.DESIGN and all(f"{f}/" in prompts.DESIGN for f in skills.FOLDERS)


def test_a_question_about_a_design():
    said = f"Two ways.\n\n```swarm\n{ASK}\n```"
    assert read(said, ()).design and designs(said) and without_plan(said) == "Two ways.\n\nIs this right?"
    assert not designs('```swarm\n{"do": "ask", "questions": ["So?"]}\n```') and not designs("words")
    assert not designs('```swarm\n{"do": "ask", "design": "yes", "questions": ["So?"]}\n```')


def test_only_the_documents_of_all_changes_are_kept(tmp_path):
    project, repo = tmp_path / "p", tmp_path / "c" / "repo"
    make_repo(project, {"app.py": "x\n", "docs/superpowers/specs/old.md": "old\n", "docs/superpowers/specs/gone.md": "g\n"})
    chats.make_repo(repo, project)
    base = git(repo, "rev-parse", "refs/heads/main")
    git(repo, "checkout", "-q", "-f", "--detach", base)
    patch = patch_for(repo, {SPEC: "# Shop\n", PLAN: "# Plan\n", "docs/superpowers/specs/old.md": "new\n", "docs/superpowers/plans/run.sh": "rm\n", "docs/other.md": "o\n", "app.py": "y\n",
                             "docs/superpowers/plans/large.md": "x" * (skills.MOST_BYTES + 1), "docs/superpowers/specs/é ü.md": "named\n"})
    kept, paths = chats.documents(repo, base, patch)
    assert set(paths) == {SPEC, PLAN, "docs/superpowers/specs/old.md", "docs/superpowers/specs/é ü.md"}
    after = chats._files(repo, chats.commit_patch(repo, base, kept))
    before = chats._files(repo, base)
    assert {k.decode() for k in after if after[k] != before.get(k)} == set(paths) and set(before) <= set(after)         # nothing is taken away
    assert paths[PLAN] == b"# Plan\n" and chats.documents(repo, base, kept) == (kept, paths)                # the same again, so a part that adds nothing is seen as that
    assert chats.documents(repo, base, patch_for(repo, {"app.py": "y\n"})) == chats.documents(repo, base, b"") == chats.documents(repo, base, b"no patch") == (b"", {})


def test_a_link_is_no_document(tmp_path):
    repo = tmp_path / "c" / "repo"
    chats.make_repo(repo, None)
    base = git(repo, "rev-parse", "refs/heads/main")
    link = (f"diff --git a/{SPEC} b/{SPEC}\nnew file mode 120000\nindex 0000000..1111111\n--- /dev/null\n+++ b/{SPEC}\n@@ -0,0 +1 @@\n+/etc/passwd\n\\ No newline at end of file\n")
    assert chats.documents(repo, base, link.encode()) == (b"", {})


@pytest.fixture
def wrote(client, db, home, now, src, tmp_path):  # noqa: F811
    """A round in which the orchestrator wrote a design and asked about it."""
    project = tmp_path / "shop"
    make_repo(project, {"app.py": "x\n"})
    r = new_chat(client, "Brainstorm a shop", folder=str(project)).json()
    repo, objects = home.resolve() / "chats" / r["id"] / "repo", ObjectStore(home / "objects")
    left, paths = chats.documents(repo, git(repo, "rev-parse", "refs/heads/main"), patch_for(repo, {SPEC: "# Shop\n"}))
    _, d = at_work(db, r["id"], r["job_id"], now, team.ORCHESTRATOR, "route")
    digest = objects.put(left)
    store.put_artifact(db, UUID(r["job_id"]), digest, "patch", [], d.attempt_id)
    store.finish_session(db, d.attempt_id, d.epoch, None, None, None, {"ended_by": "completed", "cli_ok": True, "documents": digest, "document_paths": list(paths),
                                                                       "summary": f"It is written.\n\n```swarm\n{ASK}\n```"}, now)
    assert client.get(f"/jobs/{r['job_id']}/detail").json()["documents"] is None             # it still runs
    db.execute("UPDATE jobs SET state = 'closed', outcome = 'no_candidate', outcome_reason = 'answered'")
    return r, repo, project, digest


def test_a_design_becomes_a_part_of_the_project_though_nobody_built(wrote, client, db):  # noqa: F811
    r, repo, project, digest = wrote
    d = client.get(f"/jobs/{r['job_id']}/detail").json()
    assert (d["documents"], d["questions"], d["card"], d["frozen_digest"]) == ({"digest": digest, "paths": [SPEC]}, ["Is this right?"], None, None)
    assert "+# Shop" in client.get(f"/jobs/{r['job_id']}/patches/{digest}").text
    two = say(client, r["id"], "Yes")
    assert files(repo, "refs/heads/main") == {"app.py", SPEC}                 # also if the person's folder does not have it yet
    swarm = store.swarm_view(db, UUID(two["job_id"]))
    assert swarm.rounds[0].design and swarm.rounds[0].questions == ("Is this right?",) and SPEC in swarm.rounds[0].ended and not swarm.rounds[0].out


def test_a_design_that_the_person_took_out_is_gone(wrote, client, db):  # noqa: F811
    r, repo, project, _ = wrote
    assert client.post(f"/chats/{r['id']}/folder", json={"applied": [], "undone": [r["job_id"]]}).status_code == 200
    two = say(client, r["id"], "Not like this")
    assert files(repo, "refs/heads/main") == {"app.py"} and store.swarm_view(db, UUID(two["job_id"])).rounds[0].out


def test_every_version_is_kept_in_a_folder_of_its_own(tmp_path):
    root = tmp_path / "c"
    root.mkdir()
    folder = library.make(root)
    assert (folder / "specs").is_dir() and (folder / "plans").is_dir() and library.listed(root) == [] and library.latest(root) == {}
    library.keep(root, {SPEC: b"one\n"}, "Brainstorm a shop\nwith me")
    library.keep(root, {SPEC: b"one\n"}, "nothing new")
    library.keep(root, {SPEC: b"two\n", PLAN: b"plan\n", "docs/superpowers/specs/\u00e9 \u00fc.md": b"named\n"}, "")
    found = {d["path"]: d["versions"] for d in library.listed(root)}
    assert {k: len(v) for k, v in found.items()} == {SPEC: 2, PLAN: 1, "docs/superpowers/specs/\u00e9 \u00fc.md": 1} and found[SPEC][1]["why"] == "Brainstorm a shop with me"
    assert [library.read(root, v["version"], SPEC) for v in found[SPEC]] == [b"two\n", b"one\n"] and library.latest(root)[PLAN] == b"plan\n"
    for version, path in (("HEAD", SPEC), ("0" * 40, SPEC), (found[SPEC][0]["version"], "docs/superpowers/../../repo/config"), (found[SPEC][0]["version"], "app.py"), (found[PLAN][0]["version"], "docs/superpowers/none.md")):
        assert library.read(root, version, path) is None
    (folder / "specs" / "x.md").mkdir()
    library.keep(root, {"docs/superpowers/specs/x.md": b"x"}, "cannot be written")              # that stops no round


def test_what_the_person_changes_or_deletes_is_a_version_too(wrote, client, db, home):  # noqa: F811
    r, repo, project, _ = wrote
    (project / SPEC).parent.mkdir(parents=True)
    (project / SPEC).write_text("# My shop\n")
    assert client.post(f"/chats/{r['id']}/folder", json={"applied": [r["job_id"]], "undone": []}).json() == {"looked": True}
    kept = client.get(f"/chats/{r['id']}/documents").json()
    [d] = kept["documents"]
    assert (d["path"], d["in_project"], d["versions"][0]["why"]) == (SPEC, True, "Changed in the project")
    assert kept["folder"] == str(home.resolve() / "chats" / r["id"] / "superpowers")
    assert client.get(f"/chats/{r['id']}/documents/{d['versions'][0]['version']}", params={"path": SPEC}).text == "# My shop\n"
    assert client.get(f"/chats/{r['id']}/documents/{'0' * 40}", params={"path": SPEC}).status_code == 404
    (project / SPEC).unlink()
    client.post(f"/chats/{r['id']}/folder")
    [d] = client.get(f"/chats/{r['id']}/documents").json()["documents"]
    assert not d["in_project"] and library.latest(repo.parent) == {SPEC: b"# My shop\n"}
    assert client.get("/chats/00000000-0000-0000-0000-000000000000/documents").status_code == 404


@pytest.mark.parametrize("outcome, reason", [("cancelled", "cancelled"), ("inconclusive", "deadline_passed"), ("no_candidate", "no_candidate")])
def test_a_plan_outlives_a_round_that_came_to_nothing(wrote, client, db, outcome, reason):  # noqa: F811
    r, repo, _, digest = wrote
    db.execute("UPDATE jobs SET outcome = %s, outcome_reason = %s", (outcome, reason))
    assert client.get(f"/jobs/{r['job_id']}/detail").json()["documents"]["digest"] == digest
    two = say(client, r["id"], "Go on")
    assert files(repo, "refs/heads/main") == {"app.py", SPEC}
    [before] = store.swarm_view(db, UUID(two["job_id"])).rounds
    assert SPEC in before.ended and "Nothing usable was built" in before.ended


@pytest.mark.parametrize("failed", [True, False])
def test_a_plan_outlives_work_that_failed(wrote, client, db, home, now, failed):  # noqa: F811
    r, repo, _, digest = wrote
    jid = UUID(r["job_id"])
    result = ObjectStore(home / "objects").put(patch_for(repo, {SPEC: "# Shop\n", "shop.py": "x\n"}))
    db.execute("UPDATE jobs SET state = 'open', outcome = NULL, outcome_reason = NULL")
    store.put_artifact(db, jid, result, "patch", [], None)
    store.record_evidence(db, jid, result, "final", "rejected:visible" if failed else "pass", {}, "ev")
    store.set_state(db, jid, "open", "grading")
    store.open_grade_task(db, jid, result)
    db.execute("UPDATE jobs SET state = 'closed', outcome = %s", ("rejected" if failed else "accepted",))
    d = client.get(f"/jobs/{r['job_id']}/detail").json()
    assert d["card"]["tag"] == ("failed" if failed else "unproven") and (d["documents"] or {}).get("digest") == (digest if failed else None)
    two = say(client, r["id"], "Try again")
    assert files(repo, "refs/heads/main") == {"app.py", SPEC} | (set() if failed else {"shop.py"})
    [before] = store.swarm_view(db, UUID(two["job_id"])).rounds
    assert ("failed its checks" in before.ended and SPEC in before.ended) is failed
