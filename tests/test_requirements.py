"""What the person asked for, who does it and what waits for what, in whole rounds: the real runner, database and git.
Only the agents' sessions are played; each changes the files that `does` says, in its own copy of the project."""
from __future__ import annotations

import json
import subprocess
import threading
from pathlib import Path
from uuid import UUID, uuid4

import pytest

from swarm import chats, grader, ledger, names, orchestrator, proof, requirements, store, team
from swarm.agents import CliResult
from swarm.db import connect
from swarm.grader import GradeResult, Stage
from swarm.session import SessionResult
from swarm.tasks import load_task
from tests.task_factory import GIT_ENV
from tests.test_api import client, home, make_client, rate_file, task  # noqa: F401 - fixtures
from tests.test_choosing import lab, says  # noqa: F401 - fixture
from tests.test_runner import FakeGrader, run


class Tests(FakeGrader):
    """A patch with WRONG in it fails. It says which files changed, as the real one does."""

    def grade(self, task, patch, mode, seed=None, baseline=None, **_):  # noqa: F811
        ok = b"WRONG" not in patch
        paths = [x[6:].decode() for x in patch.splitlines() if x.startswith(b"+++ b/")]
        return GradeResult(mode, "pass" if ok else "rejected:correctness",
                           (Stage("gate", True, {"changes": [{"path": p} for p in paths]}), Stage("visible", ok, {"executed": 1})), "ev1")


class Work:
    """`does[text]`: the files that a session writes if this is in its task, or without one in its prompt; `says[text]`: how it ends.
    The longest text counts. Whoever has a task and nothing to write writes something. `checks`: what each checker says and the
    files it writes, one after the other; without them it finds nothing. `empty`: tasks at which nothing is written."""

    def __init__(self, folder: Path) -> None:
        self.folder, self.route, self.does, self.says, self.seen, self.lock = folder, [], {}, {}, [], threading.Lock()
        self.checks: list[tuple[str, dict]] = []
        self.empty: set[str] = set()
        self.tests, self.proofs = [], []            # the files that each turn of the test writer leaves (None: it fails), and its turns

    def __call__(self, sandbox, db_url, spec, clock=None, **kw):
        prompt = spec.run.argv[-1]
        with connect(db_url) as conn:
            r = conn.execute("SELECT t.role, t.source, t.lane, t.wave, t.told, t.agent_id FROM attempts a JOIN tasks t ON t.id = a.task_id WHERE a.id = %s", (spec.attempt_id,)).fetchone()
            name = team.get(conn, r["agent_id"]).name if r["agent_id"] else names.HELPERS[r["role"]]
        assert (spec.talk is None) == (r["agent_id"] is None)
        if r["role"] == "proof":
            with self.lock:
                self.proofs.append({"prompt": prompt, "found": dict(spec.tests.files), "talk": spec.talk, **r})
                left = self.tests.pop(0) if self.tests else {}
            return SessionResult(b"thrown away", "", CliResult(left is not None, {}, "SECRET-WORDS"), 0, "completed", 1.0,
                                 tests={f: t.encode() for f, t in (left or {}).items()})
        patch, said, tests = b"", "Done.", {}
        with self.lock:
            self.seen.append({"name": name, "prompt": prompt, "resumed": bool(spec.talk and spec.talk.resume), "parent": spec.parent_patch, "found": dict(spec.tests.files) if spec.tests else {}, **r})
            if r["role"] == "route":
                said = self.route.pop(0)
            elif r["role"] == "check":
                said, files = self.checks.pop(0) if self.checks else ("It is fine.", {})
                patch, tests = self.patch(spec, files), {f.removeprefix(".proof/"): t.encode() for f, t in files.items() if f.removeprefix(".proof/") in spec.tests.names}
            else:
                asked = r["told"].get("task") if r["wave"] == 1 and r["told"].get("task") else prompt
                files = self.of(self.does, asked)
                patch = self.patch(spec, {f"{uuid4().hex}.txt": "1\n"} if files is None and r["wave"] == 1 and asked not in self.empty else files or {})
                said = self.of(self.says, asked) or said
        if spec.talk:
            spec.talk.file.parent.mkdir(parents=True, exist_ok=True)
            spec.talk.file.write_bytes(b"kept")
        return SessionResult(patch, "", CliResult(True, {}, said, f"s-{uuid4()}"), 0, "completed", 1.0, True, tests)

    @staticmethod
    def of(what, prompt):
        return next((what[k] for k in sorted(what, key=len, reverse=True) if k in prompt), None)

    def patch(self, spec, files) -> bytes:
        def git(*a, stdin=None):
            return subprocess.run(["git", "-C", str(there), *a], input=stdin, capture_output=True, check=True, env=GIT_ENV).stdout
        there = self.folder / uuid4().hex
        subprocess.run(["git", "clone", "-q", str(grader.repo_path(spec.task)), str(there)], check=True, env=GIT_ENV)
        git("checkout", "-q", "--detach", spec.task.base_commit)
        if spec.parent_patch:
            git("apply", "--index", "--binary", "-", stdin=spec.parent_patch)
        for path, text in files.items():
            (there / path).parent.mkdir(parents=True, exist_ok=True)
            (there / path).write_text(text(there / path) if callable(text) else text)
        git("add", "-A")
        return git("diff", "--cached", "--binary", "--no-renames", spec.task.base_commit)


@pytest.fixture
def swarm(lab, tmp_path):  # noqa: F811
    lab.runner.session_fn, lab.runner.grader = Work(tmp_path / "copies"), Tests()
    (tmp_path / "copies").mkdir()
    return Swarm(lab)


class Swarm:
    def __init__(self, lab) -> None:  # noqa: F811
        self.lab, self.db, self.work = lab, lab.db, lab.runner.session_fn

    def round(self, text, *route, does=None, says=None, outcome="accepted") -> dict:  # noqa: F811
        self.work.route, self.work.seen, self.work.does, self.work.says = list(route), [], does or {}, says or {}
        self.job = self.lab.say(text)
        run(self.db, self.lab.runner, self.job, max_steps=2_000)
        assert self.lab.runner.errors == [] and ledger.check_invariants(self.db, UUID(self.job), settled=True) == []
        d = self.lab.client.get(f"/jobs/{self.job}/detail").json()
        assert outcome in (None, d["outcome"]), d
        return d

    @property
    def wishes(self) -> list[dict]:
        return requirements.of_job(self.db, UUID(self.job))

    @property
    def merged(self) -> dict:
        """What came of putting the parts together, as it is stored."""
        return self.db.execute("SELECT a.result FROM attempts a JOIN tasks t ON t.id = a.task_id WHERE a.job_id = %s AND t.kind = 'merge' AND a.state = 'succeeded'",
                               (self.job,)).fetchone()["result"]

    def files(self, d) -> dict[str, str]:
        """The project with the result in it."""
        t = load_task(Path(store.job_row(self.db, UUID(self.job))["task_path"]))
        c = chats.commit_patch(grader.repo_path(t), t.base_commit, self.lab.runner.objects.get(d["frozen_digest"]))

        def git(*a) -> str:
            return subprocess.run(["git", "-C", str(grader.repo_path(t)), *a], capture_output=True, text=True, check=True, env=GIT_ENV).stdout
        return {n: git("show", f"{c}:{n}") for n in git("ls-tree", "-r", "--name-only", c).split()}

    def now(self):
        """What the next round knows."""
        self.round("What is it?", says(do="answer"), outcome="no_candidate")
        return store.swarm_view(self.db, UUID(self.job))

    def who(self) -> list[str]:
        return [x["name"] for x in self.work.seen]


def part(label, name="new", task=None, **more) -> dict:
    return {"part": label, "name": name, "task": task or f"Do the {label}.", "requirements": [1], **more}


def gives(*agents, words="Make a shop", **more) -> str:
    return says(**{"do": "work", "requirements": [{"id": 1, "words": words, "proof": "test", "expect": "it works"}], "assumed": ["in euros"],
                   "interfaces": [{"name": "cart", "spec": "add(id)"}], "agents": list(agents), **more})


# ---- requirements ----

def test_a_plan_is_written_down_once(swarm):
    d = swarm.round("Make a shop", gives(part("cart", area=["server/**"]), start={"command": "make run", "url": "http://localhost:1"}), does={"Do the cart.": {"server/cart.py": "1\n"}})
    assert swarm.wishes == [{"n": 1, "words": "Make a shop", "proof": "test", "expect": "it works", "state": swarm.wishes[0]["state"], "why": proof.LEFT_OUT}]
    rest = {"assumed": ["in euros"], "start": "make run", "url": "http://localhost:1", "interfaces": [{"name": "cart", "between": ["Flint"], "spec": "add(id)"}]}
    assert requirements.agreed(swarm.db, UUID(swarm.job)) == rest
    plan = orchestrator.read(gives(part("other"), assumed=[]), ())
    requirements.keep(swarm.db, UUID(swarm.job), plan)                   # a runner that comes back
    assert requirements.agreed(swarm.db, UUID(swarm.job)) == rest and len(swarm.wishes) == 1
    [told] = [a["told"] for a in d["attempts"] if a["kind"] == "explore" and a["role"] == "work"]
    assert (told["area"], told["requirements"]) == (["server/**"], [1])
    assert swarm.db.execute("SELECT area FROM agents WHERE kind = 'worker'").fetchone()["area"] == ["server/**"]


def test_without_requirements_it_is_the_message(swarm):
    swarm.round("Make a shop", says(do="work", agents=[{"name": "new", "task": "x"}]))
    assert [(w["words"], w["proof"]) for w in swarm.wishes] == [("Make a shop", "look")]
    swarm.round("What is it?", says(do="answer"), outcome="no_candidate")
    assert swarm.wishes == [] and requirements.agreed(swarm.db, UUID(swarm.job)) == {}
    flint = swarm.lab.agents()["Flint"]["id"]
    r = swarm.lab.client.post(f"/chats/{swarm.lab.id}/messages", json={"text": "Use tabs", "to": flint})
    swarm.job = r.json()["job_id"]
    run(swarm.db, swarm.lab.runner, swarm.job, max_steps=500)
    assert [(w["words"], w["proof"]) for w in swarm.wishes] == [("Use tabs", "look")]


def test_a_plan_that_goes_back(swarm):
    d = swarm.round("Make a shop", gives(part("cart"), words="Make a bank"), gives(part("cart")))
    assert swarm.who() == ["Orchestrator", "Orchestrator", "Flint", "Checker"] and swarm.wishes[0]["words"] == "Make a shop" and d["outcome"] == "accepted"
    back = swarm.work.seen[1]
    assert back["resumed"] and back["prompt"].startswith("Your plan cannot be carried out like this") and '"Make a bank"' in back["prompt"]
    swarm.round("Add tax", gives(part("tax"), words="nope"), gives(part("tax"), words="nope"))
    assert swarm.who()[:2] == ["Orchestrator"] * 2 and len(swarm.who()) == 3 and "The person asks you:\n\nAdd tax" in swarm.work.seen[2]["prompt"]


def test_questions_and_their_answer(swarm):
    asks = says(do="ask", questions=["Which colour?", "For whom?"])
    d = swarm.round("Make a shop", asks, outcome="no_candidate")
    assert d["reason"] == "answered" and swarm.who() == ["Orchestrator"] and swarm.wishes == []
    assert [a["summary"] for a in d["attempts"] if a["kind"] == "explore"] == ["So be it.\n\n1. Which colour?\n2. For whom?"]
    assert d["questions"] == ["Which colour?", "For whom?"]
    d = swarm.round("Blue, for me", asks, gives(part("cart")))
    assert d["questions"] == []                                          # that plan went back: nobody was asked
    assert swarm.who() == ["Orchestrator", "Orchestrator", "Flint", "Checker"]
    assert "The last round ended with questions" in swarm.work.seen[0]["prompt"] and "do not ask again" in swarm.work.seen[1]["prompt"]
    assert swarm.wishes[0]["words"] == "Make a shop"                     # said before the questions
    first, second = swarm.now().rounds
    assert first.questions == ("Which colour?", "For whom?") and second.questions == ()
    d = swarm.round("What is it?", says(do="answer"), outcome="no_candidate")
    assert d["reason"] == "answered" and d["questions"] == []


# ---- owners ----

def test_what_an_agent_owns_and_a_full_memory(swarm):
    swarm.round("Make a shop", gives(part("back", area=["server/**"]), part("front", area=["web/**"])),
                does={"Do the back.": {"server/a.py": "1\n"}, "Do the front.": {"web/a.ts": "1\n"}})
    assert sorted(swarm.who()) == ["Checker", "Flint", "Opal", "Orchestrator"]
    there = {a.name: a for a in swarm.now().agents}
    assert (there["Flint"].area, there["Flint"].files) == (("server/**",), ("server/a.py",)) and there["Opal"].files == ("web/a.ts",)
    assert sorted(there) == ["Flint", "Opal"]                            # who checks is no agent of the project

    d = swarm.round("Make a shop bigger", gives(part("more", area=["web/list/**"], why="a fresh look")))
    assert swarm.who() == ["Orchestrator", "Opal", "Checker"] and swarm.work.seen[1]["resumed"]
    assert swarm.work.seen[1]["told"]["why"].startswith("Opal has worked on these files") and [a["told"].get("why", "")[:4] for a in d["attempts"] if a.get("name") == "Opal"] == ["Opal"]

    before = swarm.db.execute("SELECT session FROM agents WHERE nth = 1 AND kind = 'worker'").fetchone()["session"]
    swarm.db.execute("INSERT INTO vitals (attempt_id, facts, updated_at) SELECT id, '{\"context\": 90, \"window\": 100}', now() FROM attempts "
                     "ON CONFLICT (attempt_id) DO UPDATE SET facts = EXCLUDED.facts")
    swarm.round("Make a shop blue", gives(part("blue", area=["web/**"])), says={"Do the blue.": "It is blue."})
    _, opal, _ = swarm.work.seen
    assert opal["name"] == "Opal" and not opal["resumed"] and opal["told"]["fresh"] and "You are Opal" in opal["prompt"] and "full" in opal["told"]["why"]
    assert swarm.db.execute("SELECT session FROM agents WHERE nth = 1 AND kind = 'worker'").fetchone()["session"] not in ("", before)
    assert len(swarm.lab.agents()) == 3


def test_nine_messages_to_a_small_project_need_few_agents(swarm):
    """The orchestrator says "new" each time; who is there does it."""
    back, front = part("back", area=["server/**", "tests/**"]), part("front", area=["web/**"])
    back2, front2 = ({**p, "why": "it is independent"} for p in (back, front))
    rounds = [
        ("Make a page where children practise sums", [back, front]),
        ("The sums are too hard, begin with small numbers", [part("numbers", area=["server/sums.py"])]),
        ("Show a star for each right answer", [part("stars", area=["web/stars.ts", "web/page.css"])]),
        ("Teachers want a list of their class", [back2, front2]),
        ("The list is empty after a restart", [part("keep", area=["server/store.py", "tests/test_store.py"])]),
        ("Make the page work on a phone", [part("phone", area=["web/**"])]),
        ("A teacher can give homework", [part("api", area=["server/homework/**"]), part("form", area=["web/homework/**"])]),
        ("The button does nothing", [part("button", area=["web/homework/form.ts"])]),
        ("Say how to start it", [part("readme", area=["README.md"])]),
    ]
    n = 0
    for text, some in rounds:
        n += 1
        d = swarm.round(text, gives(*some, words=text), does={p["task"]: {p["area"][0].replace("**", f"f{n}.txt"): f"{n}\n"} for p in some})
        assert len(swarm.files(d)) >= n
    there = sorted(swarm.lab.agents())
    assert len(there) == 1 + 3, there            # one for each side, and one for the README, which was nobody's


# ---- one after the other ----

def test_a_part_starts_from_what_it_waited_for(swarm):
    d = swarm.round("Make a shop", gives(part("back", area=["server/**"]), part("front", area=["web/**"], after=["back"])),
                    does={"Do the back.": {"server/a.py": "1\n", "app.py": "x = 2\n"}, "Do the front.": {"web/a.ts": lambda p: p.parents[1].joinpath("server/a.py").read_text() + "2\n"}},
                    says={"Do the back.": "Cart is add(id)."})
    assert swarm.who() == ["Orchestrator", "Flint", "Opal", "Checker"]
    _, back, front, whole = swarm.work.seen
    assert "Cart is add(id)." in front["prompt"] and "{conflicts}" not in front["prompt"] and front["told"]["after"] == [0]
    assert swarm.files(d) == {"app.py": "x = 2\n", "server/a.py": "1\n", "web/a.ts": "1\n2\n"} and whole["parent"].count(b"+++ b/") == 3
    assert {a.name: a.files for a in swarm.now().agents} == {"Flint": ("app.py", "server/a.py"), "Opal": ("web/a.ts",)}


def test_each_change_is_put_in_once(swarm):
    """The second part changes the same lines again, and a third one is made beside them."""
    d = swarm.round("Make a shop", gives(part("back"), part("front", after=["back"]), part("text")),
                    does={"Do the back.": {"app.py": "x = 2\n"}, "Do the front.": {"app.py": "x = 3\n"}, "Do the text.": {"README.md": "Hi\n"}})
    assert swarm.files(d) == {"app.py": "x = 3\n", "README.md": "Hi\n"} and swarm.merged["conflicts"] == []


def test_a_part_that_waits_for_two(swarm):
    d = swarm.round("Make a shop", gives(part("one"), part("two"), part("both", after=["one", "two"])),
                    does={"Do the one.": {"app.py": "x = 1\n", "a": "1\n", "same": "1\n"}, "Do the two.": {"b": "2\n", "same": "2\n"},
                          "Do the both.": {"same": lambda p: str(p.read_text().count("<<<<<<<")) + "\n", "c": "3\n"}})
    [both] = [x for x in swarm.work.seen if x["lane"] == 2 and x["wave"] == 1]
    assert "- same" in both["prompt"] and "settle each one" in both["prompt"] and len(both["told"]["joins"]) == 2
    assert swarm.files(d) == {"app.py": "x = 1\n", "a": "1\n", "b": "2\n", "c": "3\n", "same": "1\n"}


def test_what_others_wait_for_is_repaired_first_and_the_second_time_anew(swarm):
    d = swarm.round("Make a shop", gives(part("back"), part("front", after=["back"])),
                    does={"Do the back.": {"a.py": "WRONG 1\n"}, "Your result was tested": {"a.py": "WRONG 2\n"}, "look at it afresh": {"a.py": "good\n"},
                          "Do the front.": {"b.py": "b\n"}}, says={"Do the back.": "I tried one thing."})
    who = [(x["name"], x["wave"], x["lane"], x["resumed"]) for x in swarm.work.seen[1:]]
    assert who == [("Flint", 1, 0, False), ("Flint", 1, 0, True), ("Flint", 1, 0, False), ("Opal", 1, 1, False), ("Checker", 3, orchestrator.CHECK, False)]
    assert "I tried one thing." in swarm.work.seen[3]["prompt"] and "They are done" in swarm.work.seen[4]["prompt"]
    assert swarm.files(d) == {"app.py": "x = 1\n", "a.py": "good\n", "b.py": "b\n"}


def test_what_stays_wrong_does_not_stop_the_others(swarm):
    d = swarm.round("Make a shop", gives(part("back"), part("front", after=["back"])),
                    does={"Do the back.": {"a.py": "WRONG 1\n"}, "Do the front.": {"a.py": "good\n", "b.py": "b\n"}})
    [front] = [x for x in swarm.work.seen if x["lane"] == 1 and x["wave"] == 1]
    assert "This is not right yet" in front["prompt"] and swarm.files(d)["a.py"] == "good\n"
