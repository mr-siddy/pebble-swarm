"""swarm.talk: what agents write to each other. The rules (pure), the command and the outbox, the table, and what people see.
Whole rounds are in test_talk_rounds."""
from __future__ import annotations

import base64
import json
import os
import subprocess
import sys
from dataclasses import replace
from datetime import timedelta
from pathlib import Path
from uuid import UUID, uuid4

import pytest

from swarm import jobs, leases, say_script, session, store, talk, team
from swarm.db import apply_schema
from swarm.orchestrator import CHECK, JOIN, REPAIR
from swarm.scheduler import dispatch
from swarm.strategies import decide
from swarm.views import Freeze, QuestionView, RunningSession, Stop, SwarmView, Wait, WorkOrder
from tests.test_api import client, home, make_client, rate_file, task  # noqa: F401 - fixtures
from tests.test_chats import src  # noqa: F401 - fixture
from tests.test_orchestrator import BOSS, FLINT, OPAL, block, route, s, v, work
from tests.test_strategy import NOW, RCOR, USD, sess, uid

# ---------------------------------------------------------------- the rules

TEAM = SwarmView("Make a shop", None, BOSS, (FLINT, OPAL), first_new=2)
ONE = route(work(("new", "the front")))
JASPER = RunningSession("work", 0, 1, agent=uid(73), attempt_id=uid(90))
FLINT_ANSWERS = RunningSession("reply", 0, 0, agent=FLINT.id, attempt_id=uid(92))
ASKS = QuestionView(uid(50), uid(90), "Jasper", FLINT, "Which field?")


def reply_of(agent, **kw):
    return replace(sess(9, None, patch=False, **kw), role="reply", agent=agent.id)


def view(*sessions, **kw):
    kw.setdefault("swarm", TEAM)
    return v(*sessions, **kw)


def test_an_agent_that_does_not_work_is_woken_for_a_question():
    d = decide(view(ONE, running=[JASPER], asked=(ASKS,)))
    assert isinstance(d, WorkOrder) and (d.role, d.agent, d.answers, d.asker, d.brief, d.lane) == ("reply", FLINT.id, ASKS.id, "Jasper", "answer Jasper", 0)
    assert "> Which field?" in d.again and "> Make a shop" in d.again and d.prompt == d.again and not d.names
    assert d.session_timeout_s <= 300 and 0 < d.hold_micros <= 4 * USD * 15 // 100 and d.parent_digest is None


@pytest.mark.parametrize("change", [
    {"running": [replace(JASPER, attempt_id=uid(91))]},                       # another session of it: the one that asked has ended
    {"running": [JASPER, FLINT_ANSWERS]},                                     # it answers somebody else now
    {"asked": (replace(ASKS, tries=2),)}, {"asked": (replace(ASKS, to=replace(FLINT, goes_on=False)),)}, {"asked": ()},
    {"held": frozenset({FLINT.id})}, {"committed_micros": 5 * USD}, {"deadline": NOW}])
def test_when_nobody_is_woken(change):
    assert decide(view(ONE, **{"running": [JASPER], "asked": (ASKS,), **change})) == Wait()


def test_a_question_to_a_busy_agent_holds_up_no_other_question():
    d = decide(view(ONE, running=[JASPER, FLINT_ANSWERS], asked=(ASKS, replace(ASKS, id=uid(51), to=OPAL))))
    assert (d.agent, d.answers, d.lane) == (OPAL.id, uid(51), 1)


def test_work_comes_before_answers():
    two = route(work(("new", "the front"), ("Flint", "the back")))
    d = decide(view(two, running=[JASPER], asked=(ASKS,)))
    assert (d.role, d.agent, d.lane) == ("work", FLINT.id, 1)
    assert decide(view(two, running=[JASPER], asked=(ASKS,), waiting=frozenset({(1, 1)}), held=frozenset({FLINT.id}))) == Wait()


def test_an_agent_that_answers_gets_its_work_afterwards():
    two = route(work(("Flint", "the back"), ("new", "the front")))
    assert decide(view(two, running=[FLINT_ANSWERS])).lane == 1               # others start
    assert decide(view(two, s(3, lane=1), running=[FLINT_ANSWERS])) == Wait()       # its part is missing: the round is not over
    assert decide(view(two, s(3, lane=1), reply_of(FLINT))).agent == FLINT.id
    assert decide(view(two, s(3, lane=1), *[reply_of(FLINT, lost=True)] * 3)).agent == FLINT.id       # those were no tries at its part
    failed, alone = s(2, RCOR, agent=FLINT.id), route(work(("Flint", "x")))
    assert decide(view(alone, failed, running=[FLINT_ANSWERS])) == Wait()
    assert decide(view(alone, failed)).lane == REPAIR


@pytest.mark.parametrize("sessions,end", [((s(2),), Freeze("p2")), ((s(2, None, patch=False),), Stop("answered")),
                                          ((s(2, None, patch=False, ended_by="crashed"),), Stop("no_candidate"))])
def test_a_round_ends_as_if_nobody_had_been_woken(sessions, end):
    replies = (reply_of(FLINT), reply_of(OPAL, lost=True, ended_by="model_refused"))
    for running in ((), [replace(FLINT_ANSWERS, agent=OPAL.id)]):
        assert decide(view(ONE, *sessions, *replies, running=running, asked=(ASKS,))) == end
        assert decide(view(ONE, *sessions, *replies, running=running, asked=(ASKS,), max_sessions=2)) == end
    assert decide(view(route(block(do="answer")), *replies)) == Stop("answered")


def test_answers_do_not_count_where_two_compete_or_parts_are_joined():
    replies = [reply_of(FLINT)] * 9
    a = decide(view(route(block(do="compete", task="x")), *replies, running=[FLINT_ANSWERS]))
    assert (a.role, a.wave, a.lane, a.names) == ("work", 0, 0, ())            # who competes writes to nobody
    d = decide(view(route(work(("new", "a"), ("new", "b"))), s(2, lane=0), s(3, lane=1), *replies, running=[FLINT_ANSWERS]))
    assert (d.lane, d.wave, d.patches) == (JOIN, 2, ("p2", "p3"))


def test_everybody_is_told_the_names_also_of_those_who_start_later():
    three = route(work(("new", "one"), ("Opal", "two"), ("new", "three")))
    d = decide(view(three, waiting=frozenset({(1, 0)})))
    assert (d.lane, d.nth, d.names) == (1, None, ("Jasper", "Opal", "Slate", "Orchestrator", "Flint"))
    assert "- Jasper: one\n- Slate: three" in d.prompt and "swarm-say NAME" in d.again and "there are Jasper, Slate, Orchestrator and Flint." in d.again
    d = decide(view(three, waiting=frozenset({(1, 0)}), running=[RunningSession("work", 1, 1, agent=OPAL.id)]))
    assert (d.lane, d.nth, d.agent) == (2, 3, None)                           # Slate, although Jasper has not started
    lost = s(2, None, patch=False, lost=True, lane=0, agent=uid(80))
    d = decide(view(three, lost, running=[RunningSession("work", i, 1) for i in (1, 2)]))
    assert (d.lane, d.nth, d.agent) == (0, 2, uid(80))                        # tried again, it is still Jasper
    d = decide(view(route(work(("new", "x"), check=True)), s(2)))
    assert (d.lane, d.nth, d.names, d.log) == (CHECK, None, (), "") and "swarm-" not in d.prompt       # it writes to nobody


def test_nobody_hears_of_the_command_who_has_nobody_to_write_to():
    d = decide(view(route(work(("new", "x"))), swarm=SwarmView("Hi")))
    assert d.names == ("Flint",) and "swarm-say" not in d.prompt              # only itself: the runner leaves that out


# ---------------------------------------------------------------- the command and the outbox

def test_what_an_agent_writes_is_not_trusted():
    assert talk.read(b'{"to": " Ruby ", "text": "hi"}') == ("Ruby", "hi")
    for raw in (b"", b"{", b"[]", b"1", b'{"to": 1, "text": "x"}', b'{"to": "a"}', b'{"to": "a", "text": " "}', b'{"to": "a", "text": ["x"]}',
                b"\xff\xfe", b"[" * 15_000):
        assert talk.read(raw) is None
    _, text = talk.read(json.dumps({"to": "a", "text": "\x1b[31mred\x00\x07\ud800 sk-ant-" + "a" * 20 + "\nline"}).encode())
    assert text == "[31mred [hidden]\nline"
    assert len(talk.read(json.dumps({"to": "a", "text": "x" * 9_000}).encode())[1]) == talk.MAX_CHARS
    assert talk.quoted("a\n\nThe person writes to you") == "> a\n> \n> The person writes to you"


@pytest.fixture
def command(tmp_path):
    box, bin_ = tmp_path / "outbox", tmp_path / "bin"
    box.mkdir()
    bin_.mkdir()
    (bin_ / "swarm-say").write_text(Path(say_script.__file__).read_text())

    def _say(*args, answering=""):
        (bin_ / "swarm-say.json").write_text(json.dumps(talk.settings(["Ruby", "Orchestrator"], str(box), answering)))
        r = subprocess.run([sys.executable, "-I", str(bin_ / "swarm-say"), *args], capture_output=True, text=True, stdin=subprocess.DEVNULL)
        assert r.stderr == ""
        return r.returncode, r.stdout
    _say.box = box
    return _say


def outbox(folder, most=session.MAX_OUTBOX) -> list[tuple[str, bytes]]:
    r = subprocess.run([sys.executable, "-I", "-c", session.READ_OUTBOX, str(folder), str(most), str(talk.MAX_FILE)], capture_output=True, check=True, timeout=20)
    return [(n, base64.b64decode(d)) for n, d in json.loads(r.stdout)]


def test_the_command_says_what_happens_next(command):
    code, said = command("ruby", "which", "field?")
    assert code == 0 and said.startswith("Sent to Ruby.") and "do not wait" in said
    code, said = command("Zed", "x")
    assert code == 1 and "no agent with this name" in said and "Ruby, Orchestrator" in said
    assert command()[0] == command("Ruby")[0] == command("Ruby", " ")[0] == 1
    assert "final message goes there" in command("Ruby", "x", answering="Onyx")[1]
    code, said = command("Ruby", "\U0001f600" * 9_000)
    assert code == 0 and "Only the first 4000" in said
    assert [talk.read(raw) for _, raw in outbox(command.box)] == [("Ruby", "which field?"), ("Ruby", "\U0001f600" * 4_000)]
    for _ in range(talk.LIMIT - 2):
        assert command("Ruby", "x")[0] == 0
    code, said = command("Ruby", "x")
    assert code == 1 and "that is the limit" in said and len(outbox(command.box)) == talk.LIMIT


def test_only_small_plain_files_leave_the_outbox(tmp_path):
    box, secret = tmp_path / "outbox", tmp_path / "secret.json"
    box.mkdir()
    secret.write_text('{"to": "Ruby", "text": "root only"}')
    (box / "1.json").write_text("one")
    (box / "2.json").symlink_to(secret)
    os.mkfifo(box / "3.json")
    (box / "4.json").mkdir()
    (box / "5.json").write_bytes(b"x" * (talk.MAX_FILE + 1))
    (box / "6.txt").write_text("no")
    (box / "7.json").write_text("seven")
    assert outbox(box) == [("1.json", b"one"), ("7.json", b"seven")]
    for i in range(50):
        (box / f"0{i:02}.json").write_text("x")
    assert len(outbox(box, most=5)) == 5
    (tmp_path / "link").symlink_to(box)
    with pytest.raises(subprocess.CalledProcessError):
        outbox(tmp_path / "link")


class Box:
    """The container of a session, as far as its post needs one."""

    def __init__(self):
        self.got = []

    def root(self, handle, argv, stdin=None, out=None):
        if stdin:
            self.got.append(json.loads(stdin)["text"])
        return b""


def test_words_of_agents_wait_until_no_command_runs(monkeypatch):
    now, box = [100.0], Box()
    monkeypatch.setattr(session.time, "monotonic", lambda: now[0])
    person, agents = [], []
    talks = session.Conversation(Path("x"), mail=lambda c: list(person), heard=lambda c: list(agents))
    post = session._Post(box, "h", None, type("Spec", (), {"talk": talks}))
    post.deliver({"tests"})
    agents.append({"id": "a", "text": "from Onyx"})
    post.deliver({"tests"})
    now[0] += 59
    person.append({"id": "p", "text": "from the person", "position": 1, "files": []})
    post.deliver({"tests"})
    assert box.got == ["from the person"]                                     # at once, as before
    agents.append({"id": "b", "text": "from Ruby"})
    post.deliver({"tests"})
    now[0] += 1
    post.deliver({"tests"})
    assert box.got == ["from the person", "from Onyx"]                        # it has waited long enough, the other one not
    post.deliver(set())
    post.deliver(set())
    assert box.got == ["from the person", "from Onyx", "from Ruby"]


def test_one_short_command_after_the_other_does_not_hold_up_words(monkeypatch):
    now, box, agents = [100.0], Box(), []
    monkeypatch.setattr(session.time, "monotonic", lambda: now[0])
    talks = session.Conversation(Path("x"), mail=lambda c: [], heard=lambda c: list(agents))
    post = session._Post(box, "h", None, type("Spec", (), {"talk": talks}))
    post.deliver({"1"})
    agents.append({"id": "a", "text": "from Onyx"})
    post.deliver({"1", "2"})
    assert box.got == []                                                      # the first one still runs
    post.deliver({"3"})
    assert box.got == ["from Onyx"]                                           # each look finds one, but it has only just begun


# ---------------------------------------------------------------- the table

class Round:
    """A round in which Flint and Opal work. Jasper does not, and remembers something."""

    def __init__(self, client, db, now):  # noqa: F811
        r = client.post("/chats", json={"id": str(uuid4()), "text": "One"}).json()
        self.db, self.now, self.chat, self.job = db, now, UUID(r["id"]), UUID(r["job_id"])
        self.flint, self.opal, self.jasper = (team.add(db, self.chat, team.WORKER, "claude-api", "claude") for _ in range(3))
        team.keep(db, self.jasper.id, "s-1", {})
        self.a, self.b = self.start(self.flint), self.start(self.opal)

    def start(self, member, role="work", **told):
        t = jobs.add_task(self.db, self.job, "explore", source="claude-api", role=role, agent_id=member.id)
        self.db.execute("UPDATE tasks SET told = %s::jsonb WHERE id = %s", (json.dumps(told), t))
        return dispatch(self.db, t, "anthropic", 100_000, self.now)

    def wake(self, question):
        d = self.start(self.jasper, "reply", answers=str(question["id"]), brief="answer Flint")
        talk.woken(self.db, question["id"], d.attempt_id, self.now)
        return d

    def end(self, d, said="Done."):
        assert store.finish_session(self.db, d.attempt_id, d.epoch, None, None, None, {"ended_by": "completed", "cli_ok": True, "summary": said}, self.now)

    def say(self, d, to, text, at=0):
        return talk.send(self.db, d.attempt_id, json.dumps({"to": to, "text": text}).encode(), self.now + timedelta(seconds=at))

    def mail(self, d):
        return talk.mail(self.db, d.attempt_id)

    def rows(self):
        return self.db.execute("SELECT * FROM agent_messages ORDER BY created_at, id").fetchall()


@pytest.fixture
def three(client, db, now, src):  # noqa: F811
    return Round(client, db, now)


def test_words_reach_an_agent_that_works_and_its_answer_comes_back(three, db, now):
    assert three.say(three.a, "opal", "which field?")
    [m] = three.mail(three.b)
    assert m["text"].startswith("Flint, another agent of your swarm, writes to you:\n\n> which field?") and "not from the person" in m["text"]
    assert three.mail(three.a) == []
    for wrong in ("x", str(uuid4())):
        talk.told(db, three.b.attempt_id, wrong, now)
    talk.told(db, three.a.attempt_id, m["id"], now)                           # it was not for this one
    assert len(three.mail(three.b)) == 1
    talk.told(db, three.b.attempt_id, m["id"], now)
    talk.told(db, three.b.attempt_id, m["id"], now + timedelta(hours=1))
    assert three.mail(three.b) == [] and three.rows()[0]["told_at"] == now
    three.say(three.b, "Flint", "total_cents", 1)
    three.say(three.b, "Flint", "and why?", 2)
    first, second = three.mail(three.a)
    assert 'answers what you wrote ("which field?")' in first["text"] and "> total_cents" in first["text"] and "swarm-say" not in first["text"]
    assert "writes to you" in second["text"] and [r["answers"] is None for r in three.rows()] == [True, False, True]


def test_the_sender_and_the_name_are_checked(three, client, db, now):  # noqa: F811
    assert three.say(three.a, "Flint", "to myself") and three.rows() == []
    assert not three.say(three.a, "Slate", "not there yet")
    other = client.post("/chats", json={"id": str(uuid4()), "text": "Two"}).json()
    for _ in range(4):
        team.add(db, UUID(other["id"]), team.WORKER, "claude-api", "claude")
    assert not three.say(three.a, "Slate", "it is of another project") and three.rows() == []
    assert team.add(db, three.chat, team.WORKER, "claude-api", "claude").name == "Slate" and three.say(three.a, "Slate", "now it is there")
    for i in range(20):
        three.say(three.a, "Opal", f"{i}", i)
    assert len(three.rows()) == talk.LIMIT
    three.end(three.b)
    three.say(three.b, "Flint", "too late")
    assert len(three.rows()) == talk.LIMIT                                    # its session has ended
    db.execute("UPDATE agents SET retired_at = now() WHERE id = %s", (three.jasper.id,))
    assert not three.say(three.start(three.opal), "Jasper", "x")


def test_a_new_agent_gets_the_number_that_was_told(three, db):
    assert team.add(db, three.chat, team.WORKER, "a", "claude", 5).nth == 5
    assert team.add(db, three.chat, team.WORKER, "a", "claude", 3).nth == 3
    assert team.add(db, three.chat, team.WORKER, "a", "claude", 3).nth == 6                          # it is taken
    assert team.add(db, three.chat, team.ORCHESTRATOR, "a", "claude", 0).nth == 0


def test_a_question_wakes_and_its_answer_goes_to_the_session_that_asked(three, db, now):
    three.say(three.a, "Jasper", "why cents?")
    [q] = talk.waiting(db, three.job)
    assert (q["to_agent"], q["from_attempt"], q["tries"]) == (three.jasper.id, three.a.attempt_id, 0)
    c = three.wake(q)
    assert talk.waiting(db, three.job) == [] and three.mail(c) == []
    assert three.say(c, "Opal", "from an answer nothing is sent") and len(three.rows()) == 1
    three.say(three.b, "Jasper", "me too", 1)                                 # it waits until the answer is there
    assert three.mail(c) == []
    leases.fence(db, c.attempt_id, "recovered")                               # lost: the question waits again, and that counts
    assert [(x["text"], x["tries"]) for x in talk.waiting(db, three.job)] == [("why cents?", 1), ("me too", 0)]
    c = three.wake(q)
    three.end(c)
    talk.answer(db, c.attempt_id, "no floats", now)
    [m] = three.mail(three.a)
    assert m["text"].startswith("Jasper") and "> no floats" in m["text"]
    three.end(three.a)
    assert three.mail(three.start(three.flint)) == []                         # another turn did not ask
    for _ in range(2):
        talk.close(db, three.job)
        assert [r["failed"] for r in three.rows() if r["told_at"] is None] == ["the round ended first"] * 2
    assert len(three.rows()) == 3


def test_nobody_is_woken_or_answered_for_one_that_has_ended(three, db, now):
    three.say(three.a, "Jasper", "why cents?")
    [q] = talk.waiting(db, three.job)
    three.say(three.a, "Opal", "I call it total")
    three.end(three.a)
    assert talk.waiting(db, three.job) == []
    c = three.wake(q)
    three.end(c)
    talk.answer(db, c.attempt_id, "no floats", now)
    assert len(three.rows()) == 2 and len(three.mail(three.b)) == 1           # but who works still hears what it said


def test_what_a_person_writes_to_one_that_only_answers_is_its_next_task(three, client, db):  # noqa: F811
    c = three.start(three.jasper, "reply")
    assert team.running(db, three.jasper.id) is None and team.running(db, three.jasper.id, reply=True) == c.attempt_id
    m = client.post(f"/chats/{three.chat}/messages", json={"text": "Use tabs", "to": str(three.jasper.id)}).json()
    assert m["state"] == "waiting"                                            # what it changes in this turn is thrown away
    assert next(a for a in client.get(f"/chats/{three.chat}").json()["agents"] if a["name"] == "Jasper")["working"]


def test_the_schema_can_be_applied_again(three, db):
    three.say(three.a, "Opal", "x")
    apply_schema(db)
    assert len(three.rows()) == 1


# ---------------------------------------------------------------- what people see

def test_who_said_what_to_whom(three, client, db, now):  # noqa: F811
    three.say(three.a, "Opal", "which field?" + "!" * 400)
    three.say(three.a, "Jasper", "why cents?", 1)
    talk.told(db, three.b.attempt_id, three.mail(three.b)[0]["id"], now)
    [q] = talk.waiting(db, three.job)
    three.now = now + timedelta(seconds=2)
    c = three.wake(q)

    d = client.get(f"/jobs/{three.job}/detail").json()
    said = [m for m in d["messages"] if m["kind"] == "say"]
    assert [(m["from"], m["to"], m["of"], m["good"]) for m in said] == [(str(three.a.attempt_id), str(x.attempt_id), [], None) for x in (three.b, c)]
    assert len(said[0]["text"]) == 412 and said[1]["text"] == "why cents?"
    assert not [m for m in d["messages"] if m["kind"] != "say" and str(c.attempt_id) in (m["from"], m["to"])]
    [answers] = [a for a in d["attempts"] if a.get("role") == "reply"]
    assert answers["name"] == "Jasper" and answers["told"]["brief"] == "answer Flint"

    [turn] = client.get(f"/agents/{three.flint.id}").json()["turns"]
    assert "parent_digest" in turn
    assert [(x["way"], x["name"]) for x in turn["said"]] == [("to", "Opal"), ("to", "Jasper")]
    assert len(turn["said"][0]["text"]) == 412 and set(turn["said"][0]) == {"id", "at", "way", "name", "text"}
    [turn] = client.get(f"/agents/{three.jasper.id}").json()["turns"]
    assert [(x["way"], x["name"], x["text"]) for x in turn["said"]] == [("from", "Flint", "why cents?")]
    assert (turn["role"], turn["from"], turn["task"]) == ("reply", "swarm", "answer Flint")

    listed = client.get("/jobs").json()["jobs"][0]
    assert (listed["sessions"], listed["running_sessions"]) == (2, 2) and client.get(f"/jobs/{three.job}").json()["running_sessions"] == 2
    assert len(client.get("/world").json()["swarms"][0]["rounds"][0]["agents"]) == 2


def test_an_answer_changes_nothing_of_what_an_agent_did(three, client, db):  # noqa: F811
    def flint():
        return next(a for a in client.get("/world").json()["swarms"][0]["agents"] if a["name"] == "Flint")
    three.end(three.a)
    c = three.start(three.flint, "reply")
    assert (flint()["role"], flint()["state"], flint()["attempt_id"], len(flint()["worked"])) == ("reply", "running", str(c.attempt_id), 2)
    three.end(c, "Because.")
    assert (flint()["role"], flint()["state"], flint()["attempt_id"], flint()["turns"]) == ("work", "succeeded", str(three.a.attempt_id), 1)
    leases.fence(db, three.b.attempt_id, "settle")
    db.execute("UPDATE jobs SET state = 'closed', outcome = 'no_candidate', outcome_reason = 'answered'")
    db.execute("INSERT INTO outbox (topic, payload) VALUES ('job.closed', jsonb_build_object('job_id', %s::text))", (str(three.job),))
    d = client.get(f"/jobs/{three.job}/detail").json()
    [end] = [m for m in d["messages"] if m["kind"] == "answer"]
    assert (end["text"], end["from"]) == ("Done.", str(three.a.attempt_id))
    r = client.post(f"/chats/{three.chat}/messages", json={"text": "Two"})
    assert r.status_code == 200 and r.json()["job_id"], r.text
    assert store.swarm_view(db, UUID(r.json()["job_id"])).rounds[0].work == (("Flint", "Done."), ("Opal", ""))


@pytest.mark.parametrize("has, path", [({}, None), ({"say": {"names": ["Opal"]}}, session.PATHS), ({"note": {"most": 1}}, session.PATHS), ({"log": "read"}, session.PATHS)])
def test_each_of_the_commands_is_found(has, path):
    talks = session.Conversation(Path("x"), **has)
    assert bool(talks.commands()) == bool(has)
    assert session._variables(type("Spec", (), {"talk": talks}), None).get("PATH") == path
