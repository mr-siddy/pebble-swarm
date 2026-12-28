"""Conversations that last: a kept conversation, messages to an agent that works, and what the tokens then mean."""
from __future__ import annotations

import json
import os
import signal
import subprocess
import sys
import time

import pytest

from swarm import activity, agents, talk_script, vitals
from swarm.agents import Talk, build_run, parse_cli_output
from swarm.money import Usage

SID = "0199aaaa-bbbb-7ccc-8ddd-eeeeeeeeeeee"


def run(agent, talk):
    return build_run(agent, "api", "do it", "m", gateway_url="http://g", lease_token="t", owner_token=None, timeout_s=9, max_turns=3, talk=talk)


def plan_and_cli(r):
    assert r.talks and r.argv[:4] == ["timeout", "--kill-after=30", "9", "python3"] and r.argv[5] == agents.TALK_SCRIPT
    return json.loads(r.argv[6]), r.argv[7:]


def test_claude_starts_a_conversation_and_goes_on_with_it():
    plan, cli = plan_and_cli(first := run("claude", Talk()))
    assert cli[cli.index("--session-id") + 1] == first.session == plan["session"] and cli[-2:] == ["--", "do it"]
    assert plan["resume"][-4:] == ["--resume", "{session}", "--", "{message}"] and "--session-id" not in plan["resume"]
    assert first.links == {"/home/runner/.claude/projects": agents.TALK_DIR}
    _, cli = plan_and_cli(run("claude", Talk(SID)))
    assert cli[cli.index("--resume") + 1] == SID and "--session-id" not in cli


def test_codex_starts_a_conversation_and_goes_on_with_it():
    plan, cli = plan_and_cli(first := run("codex", Talk()))
    assert cli[:3] == ["codex", "exec", "--json"] and first.session == ""      # it says its id itself
    assert plan["resume"][:3] == ["codex", "exec", "resume"] and plan["resume"][-3:] == ["{session}", "--", "{message}"]
    assert first.links["/home/runner/.codex/sessions"] == agents.TALK_DIR
    _, cli = plan_and_cli(run("codex", Talk(SID)))
    assert cli[:3] == ["codex", "exec", "resume"] and cli[-3:] == [SID, "--", "do it"]


def test_without_a_talk_nothing_changes():
    r = run("claude", None)
    assert r.argv[3] == "claude" and not r.talks and r.links == {}


# ---- tokens ----

def codex_out(*events):
    return "\n".join(json.dumps(e) for e in events).encode()


def done(n, out, cached=0):
    return {"type": "turn.completed", "usage": {"input_tokens": n, "cached_input_tokens": cached, "output_tokens": out}}


def test_tokens_of_earlier_turns_are_not_counted_again():
    start = {"type": "thread.started", "thread_id": SID}
    first = parse_cli_output("codex", codex_out(start, done(100, 10, 40)), model="m", before={})
    assert first.usage_by_model == first.total_by_model == {"m": Usage(60, 10, 40)} and first.session == SID
    # told something in the middle, so it ran twice; each time it reports all of the conversation
    more = parse_cli_output("codex", codex_out(start, done(250, 30, 100), start, {"type": "item.completed", "item": {"type": "agent_message", "text": "ok"}},
                                               done(400, 50, 200)), model="m", before=first.total_by_model)
    assert more.ok and more.summary == "ok" and more.usage_by_model == {"m": Usage(140, 40, 160)} and more.total_by_model == {"m": Usage(200, 50, 200)}
    # a conversation that started again reports less than before
    again = parse_cli_output("codex", codex_out(start, done(90, 5)), model="m", before=more.total_by_model)
    assert again.usage_by_model == {"m": Usage(90, 5)}


def test_claudes_tokens_too_and_a_run_that_was_interrupted_first():
    def result(sub, n, text):
        return {"type": "result", "subtype": sub, "is_error": sub != "success", "session_id": SID, "result": text,
                "modelUsage": {"m": {"inputTokens": n, "outputTokens": n // 10}, "small": {"inputTokens": 7, "outputTokens": 1}}}
    raw = codex_out(result("error_during_execution", 150, ""), {"type": "swarm.told", "id": "x"}, result("success", 200, "fine"))
    got = parse_cli_output("claude", raw, before={"m": Usage(100, 10), "small": Usage(7, 1)})
    assert got.ok and got.summary == "fine" and got.session == SID and got.usage_by_model == {"m": Usage(100, 10)}


def test_vitals_are_of_this_turn_only():
    v = vitals.Vitals(model="m")
    v.goes_on([Usage(60, 10, 40)])
    v.codex(done(250, 30, 100))
    assert (v.input, v.cached, v.output) == (150, 60, 20)
    v = vitals.Vitals(model="m")
    v.goes_on([Usage(100, 10)])
    v.claude({"type": "result", "modelUsage": {"m": {"inputTokens": 160, "outputTokens": 15, "contextWindow": 200_000}}})
    assert (v.input, v.output, v.window) == (60, 5, 200_000)


# ---- steps ----

def feed(reader, *events):
    return reader.feed(codex_out(*events) + b"\n")


def test_what_a_command_printed_is_kept_and_cannot_harm_a_terminal():
    r = activity.Reader("claude")
    feed(r, {"type": "assistant", "message": {"content": [{"type": "tool_use", "id": "a", "name": "Bash", "input": {"command": "ls"}}]}})
    said = "\x1b[31mred\x1b[0m\x1b]0;title\x07\r\n50%\r100%\nkey sk-ant-" + "a" * 20 + "\x07\n"
    [s] = feed(r, {"type": "user", "message": {"content": [{"type": "tool_result", "tool_use_id": "a", "content": said}]}})
    assert s.output == "red\n100%\nkey [hidden]"
    s = feed(r, {"type": "assistant", "message": {"content": [{"type": "text", "text": "One.\n\n- two"}]}})[-1]
    assert s.text == "One. - two" and s.output == "One.\n\n- two"
    assert activity._lines("x" * 9_000).startswith("…") and len(activity._lines("x" * 9_000)) == activity.MAX_OUTPUT + 1


def test_codex_counts_from_zero_again_after_a_message():
    r, start = activity.Reader("codex"), {"type": "thread.started", "thread_id": SID}

    def command(over, code=None):
        return {"type": f"item.{'completed' if over else 'started'}", "item": {"id": "item_0", "type": "command_execution", "command": "sleep 9",
                                                                                "exit_code": code, "aggregated_output": "hi\n"}}
    a, = feed(r, start, command(False))
    ended, = feed(r, {"type": "swarm.told", "id": "m"})
    assert (ended.key, ended.ok, ended.detail) == (a.key, False, "interrupted")
    b, c = feed(r, start, command(False), command(True, 0))
    assert b.key == c.key != a.key and c.ok and c.output == "hi"


# ---- the script that delivers messages ----

CLI = """
import json, os, signal, sys, time
say = lambda **e: print(json.dumps(e), flush=True)
def stop(*_):
    say(type="result", subtype="error_during_execution"); sys.exit(1)
signal.signal(signal.SIGINT, stop)
signal.signal(signal.SIGTERM, lambda *_: sys.exit(143))
say(type="thread.started", thread_id="%s"); say(type="args", args=sys.argv[1:])
time.sleep(float(os.environ.get("THINK", "0")))
say(type="item.started"); time.sleep(float(os.environ["WORK"])); say(type="turn.completed")
sys.exit(int(os.environ.get("CODE", "0")))
""" % SID


@pytest.fixture
def box(tmp_path):
    class Box:
        inbox, output = tmp_path / "inbox", tmp_path / "out"

        def start(self, **env):
            self.inbox.mkdir()
            cli = [sys.executable, "-c", CLI]
            plan = {"inbox": str(self.inbox), "output": str(self.output), "session": "", "resume": [*cli, "resume", "{session}", "{message}"]}
            with open(self.output, "wb") as out:
                self.p = subprocess.Popen([sys.executable, "-I", talk_script.__file__, json.dumps(plan), *cli, "first"], stdout=out,
                                          env={"PATH": os.environ["PATH"], "WORK": "30", **env})
            return self

        def events(self):
            return [json.loads(x) for x in self.output.read_text().splitlines() if x.strip()]

        def say(self, n, text):
            (self.inbox / f"{n}.json").write_text(json.dumps({"id": f"m{n}", "text": text}))

        def until(self, kind, times=1):
            end = time.monotonic() + 10
            while sum(e["type"] == kind for e in self.events()) < times:
                assert time.monotonic() < end, self.events()
                time.sleep(0.05)
    b = Box()
    yield b
    if b.p.poll() is None:
        b.p.kill()


def test_a_message_interrupts_the_work_and_is_what_comes_next(box):
    box.start()
    box.until("item.started")
    box.say(1, "also {session} this")
    box.until("args", 2)
    kinds = [e["type"] for e in box.events()]
    assert kinds.index("result") < kinds.index("swarm.told") < len(kinds) - 1 - kinds[::-1].index("args")
    assert [e["args"] for e in box.events() if e["type"] == "args"] == [["first"], ["resume", SID, "also {session} this"]]
    box.until("item.started", 2)
    box.say(2, "b")
    box.until("swarm.told", 2)
    assert [e["id"] for e in box.events() if e["type"] == "swarm.told"] == ["m1", "m2"]
    box.until("args", 3)
    box.p.send_signal(signal.SIGTERM)
    assert box.p.wait(5) == 143


def test_it_is_not_interrupted_before_its_first_answer(box):
    box.start(THINK="1.2")
    box.until("args")
    box.say(1, "x")
    time.sleep(0.6)
    assert not any(e["type"] == "swarm.told" for e in box.events())
    box.until("swarm.told")


def test_a_message_that_comes_as_it_finishes_is_still_told_and_the_exit_code_is_the_last_one(box):
    box.start(WORK="0.3", CODE="3")
    box.until("args")
    box.say(1, "x")
    assert box.p.wait(10) == 3
    kinds = [e["type"] for e in box.events()]
    assert kinds.count("args") == 2 and "swarm.told" in kinds


def test_without_a_message_it_only_runs_the_command(box):
    box.start(WORK="0", CODE="124")
    assert box.p.wait(10) == 124
    assert [e["type"] for e in box.events()] == ["thread.started", "args", "item.started", "turn.completed"]
