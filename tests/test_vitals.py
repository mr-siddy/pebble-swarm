"""How an agent is doing, from what the CLIs print. The lines are cut from real output of the pinned CLIs with the fake model."""
from __future__ import annotations

import json

import pytest

from swarm import vitals
from swarm.activity import Reader
from swarm.vitals import Vitals, claude_limits

CONTEXT = """## Context Usage

**Model:** claude-sonnet-5-5  
**Tokens:** 16k / 400k (4%)

| Category | Tokens | Percentage |
|----------|--------|------------|
| Free space | 351k | 87.7% |
| Autocompact buffer | 33k | 8.3% |
"""


def usage(sent, cached, out) -> dict:
    return {"input_tokens": sent, "cache_creation_input_tokens": 0, "cache_read_input_tokens": cached, "output_tokens": out}


def answer(key, sent, cached, out, **more) -> list[dict]:
    """One answer as Claude Code reports it with --include-partial-messages."""
    return [{"type": "stream_event", "event": {"type": "message_start", "message": {"id": key, "usage": usage(sent, cached, 1)}}, **more},
            {"type": "assistant", "message": {"id": key, "content": [], "usage": usage(sent, cached, 1)}, **more},
            {"type": "stream_event", "event": {"type": "message_delta", "usage": usage(sent, cached, out)}, **more}]


INIT = {"type": "system", "subtype": "init", "model": "claude-sonnet-5-5", "claude_code_version": "2.1.353"}
RAISED = {"type": "system", "subtype": "informational", "tag": "auto_compact_window",
          "content": "Raised this conversation's auto-compact window from 400k to 806k tokens · /context to see why"}


def count(total, last, cached=0, out=50) -> dict:
    return {"type": "event_msg", "payload": {"type": "token_count", "info": {
        "total_token_usage": {"input_tokens": total, "cached_input_tokens": cached, "output_tokens": out},
        "last_token_usage": {"total_tokens": last}, "model_context_window": 475000}}}


def test_claude_reports_its_tokens_its_context_and_when_it_compacts():
    v = Vitals()
    v.limits(*claude_limits(CONTEXT))
    for e in [INIT, *answer("m1", 20000, 2000, 50), *answer("m2", 21000, 2000, 60), *answer("helper", 500, 0, 5, parent_tool_use_id="t1")]:
        v.claude(e)
    assert v.facts() == {"program": "2.1.353", "model": "claude-sonnet-5-5", "calls": 3, "input": 45500, "cached": 4000, "output": 115,
                         "context": 23060, "compact_at": 367_000}         # the helper has a context of its own
    v.claude({"type": "system", "subtype": "status", "status": "compacting"})
    assert v.compacting
    v.claude({"type": "system", "subtype": "compact_boundary", "compact_metadata": {"trigger": "auto", "pre_tokens": 367061, "post_tokens": 2586}})
    v.claude(RAISED)
    assert (v.compactions, v.compacting, v.context, v.compact_at) == (1, False, 2586, 773_000)
    v.claude({"type": "result", "modelUsage": {
        "claude-sonnet-5-5": {"inputTokens": 45000, "cacheReadInputTokens": 6000, "outputTokens": 130, "contextWindow": 1000000},
        "claude-haiku-5-5": {"inputTokens": 100, "outputTokens": 9, "contextWindow": 400000}}})
    assert (v.input, v.cached, v.output, v.window) == (51100, 6000, 139, 1_000_000)


def test_codex_reports_them_in_the_record_of_its_session():
    v = Vitals(model="gpt-6.2-sol")
    for e in [{"type": "session_meta", "payload": {"cli_version": "0.179.0"}},
              {"type": "event_msg", "payload": {"type": "task_started", "model_context_window": 475000}},
              count(457000, 457050, 2000), count(457000, 457050, 2000), {"type": "compacted", "payload": {"message": "…"}}, count(457000, 12663, 2000)]:
        v.codex(e)
    assert v.facts() == {"program": "0.179.0", "model": "gpt-6.2-sol", "calls": 1, "input": 457000, "cached": 2000, "output": 50,
                         "context": 12663, "window": 475000, "compact_at": 450_000, "compactions": 1}
    v.codex({"type": "turn.completed", "usage": {"input_tokens": 460000, "cached_input_tokens": 3000, "output_tokens": 70}})
    assert (v.input, v.cached, v.output) == (460000, 3000, 70)
    v = Vitals(told_limit=22_000)
    v.codex(count(9000, 9050))
    assert v.compact_at == 22_000 and "told_limit" not in v.facts()       # a local model: we told Codex when


@pytest.mark.parametrize("said, want", [(CONTEXT, (400_000, 33_000)), (CONTEXT.replace("400k", "1m"), (1_000_000, 33_000)), ("", None),
                                        ("**Tokens:** 16k / 400k", None), (CONTEXT.replace("400k", "4..0k"), None)])
def test_when_claude_compacts_is_read_from_its_own_words(said, want):
    assert claude_limits(said) == want


@pytest.mark.parametrize("junk", [None, 7, [], {}, {"id": 3, "usage": {"input_tokens": -4}}, {"id": "a", "usage": {"input_tokens": "9", "output_tokens": True}}])
def test_an_agents_own_words_are_not_trusted(junk):
    v = Vitals()
    for e in [{"type": "assistant", "message": junk}, {"type": "stream_event", "event": {"type": "message_start", "message": junk}},
              {"type": "stream_event", "event": {"type": "message_delta", "usage": junk}}, {"type": "result", "modelUsage": junk},
              {"type": "system", "subtype": "compact_boundary", "compact_metadata": junk}, {"type": "system", "tag": "auto_compact_window", "content": junk}]:
        Reader("claude", also=v.claude).feed(json.dumps(e).encode() + b"\n")
    for e in [{"type": "event_msg", "payload": junk}, {"type": "event_msg", "payload": {"type": "token_count", "info": junk}}, {"type": "turn.completed", "usage": junk}]:
        Reader("codex", also=v.codex).feed(json.dumps(e).encode() + b"\n")
    assert v.input == v.output == v.context == 0


def test_they_are_stored_and_the_bill_wins_where_it_counted_more(db, now, seed_job, seed_attempt):
    a, b = seed_attempt(seed_job()), seed_attempt(seed_job())
    vitals.store(db, a, {"input": 10}, now)
    vitals.store(db, a, {"input": 100, "output": 5, "context": 70}, now)
    for who in (a, b):
        db.execute("INSERT INTO usage_events (attempt_id, provider_request_id, model, input_tokens, output_tokens, cache_read_tokens, cost_micros, shadow) "
                   "VALUES (%s, 'cli:m', 'm', 60, 7, 30, 0, true)", (who,))
    got = vitals.of_attempts(db, [a, b])
    assert got[a] == {"input": 100, "output": 7, "context": 70, "cached": 30, "model": "m"}
    assert got[b] == {"input": 90, "output": 7, "cached": 30, "model": "m"} and vitals.of_attempts(db, []) == {}
