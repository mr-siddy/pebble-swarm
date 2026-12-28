import asyncio
import json
import socket
import subprocess
import sys
import time

import httpx
import pytest

from swarm.fakeprovider import FakeScript, create_app
from swarm.money import Usage
from swarm.usage_parse import ParsedUsage, StreamMeter, parse_response

SCRIPT = FakeScript(text="Here is the patch you asked for.", input_tokens=150, output_tokens=33,
                    cache_read_tokens=400, cache_write_tokens=60)
ANTHROPIC_BODY = {"model": "claude-sonnet-4-5", "max_tokens": 1024,
                  "messages": [{"role": "user", "content": "hi"}]}
OPENAI_BODY = {"model": "gpt-5-codex", "input": "hi"}


def call(app, path, body, headers=None, raise_app_exceptions=True):
    async def go():
        transport = httpx.ASGITransport(app=app, raise_app_exceptions=raise_app_exceptions)
        async with httpx.AsyncClient(transport=transport, base_url="http://fake") as client:
            content = body if isinstance(body, bytes) else json.dumps(body).encode()
            return await client.post(path, content=content, headers=headers or {})
    return asyncio.run(go())


def events_of(raw: bytes) -> list[dict]:
    out = []
    for block in raw.decode().split("\n\n"):
        if not block.strip():
            continue
        lines = dict(line.split(": ", 1) for line in block.split("\n"))
        data = json.loads(lines["data"])
        assert lines["event"] == data["type"]
        out.append(data)
    return out


def metered(supplier, raw: bytes) -> ParsedUsage | None:
    m = StreamMeter(supplier)
    for i in range(0, len(raw), 7):  # odd chunk size: events straddle chunks
        m.feed(raw[i:i + 7])
    return m.result()


# ---- Anthropic ----

def test_anthropic_non_stream():
    app = create_app(SCRIPT)
    r = call(app, "/v1/messages", ANTHROPIC_BODY)
    assert r.status_code == 200
    assert r.headers["request-id"].startswith("req_")
    body = r.json()
    assert body["type"] == "message" and body["role"] == "assistant"
    assert body["content"] == [{"type": "text", "text": SCRIPT.text}]
    assert body["usage"]["cache_read_input_tokens"] == 400
    assert parse_response("anthropic", r.content) == ParsedUsage(
        "claude-sonnet-4-5", Usage(150, 33, 400, 60), True)


def test_anthropic_stream_sequence_and_round_trip():
    app = create_app(SCRIPT)
    r = call(app, "/v1/messages", {**ANTHROPIC_BODY, "stream": True})
    assert r.status_code == 200
    assert r.headers["content-type"].startswith("text/event-stream")
    events = events_of(r.content)
    kinds = [e["type"] for e in events]
    assert kinds[:3] == ["message_start", "content_block_start", "ping"]
    assert kinds[-3:] == ["content_block_stop", "message_delta", "message_stop"]
    deltas = [e for e in events if e["type"] == "content_block_delta"]
    assert len(deltas) > 1 and all(d["delta"]["type"] == "text_delta" for d in deltas)
    assert "".join(d["delta"]["text"] for d in deltas) == SCRIPT.text
    assert events[-2]["usage"] == {"output_tokens": 33}
    assert metered("anthropic", r.content) == ParsedUsage(
        "claude-sonnet-4-5", Usage(150, 33, 400, 60), True)


def test_anthropic_requires_max_tokens():
    r = call(create_app(), "/v1/messages", {"model": "m", "messages": []})
    assert r.status_code == 400
    assert r.json()["error"]["type"] == "invalid_request_error"


def test_count_tokens():
    r = call(create_app(SCRIPT), "/v1/messages/count_tokens", {"model": "m", "messages": []})
    assert r.json() == {"input_tokens": 610}
    assert parse_response("anthropic", r.content) is None


# ---- OpenAI ----

def test_openai_non_stream():
    r = call(create_app(SCRIPT), "/v1/responses", OPENAI_BODY)
    assert r.status_code == 200
    assert r.headers["x-request-id"].startswith("req_")
    body = r.json()
    assert body["object"] == "response" and body["status"] == "completed"
    assert body["output"][0]["content"][0]["text"] == SCRIPT.text
    assert body["usage"]["input_tokens"] == 550
    assert body["usage"]["input_tokens_details"] == {"cached_tokens": 400}
    assert parse_response("openai", r.content) == ParsedUsage("gpt-5-codex", Usage(150, 33, 400, 0), True)


def test_openai_stream_sequence_and_round_trip():
    r = call(create_app(SCRIPT), "/v1/responses", {**OPENAI_BODY, "stream": True})
    events = events_of(r.content)
    kinds = [e["type"] for e in events]
    assert kinds[:4] == ["response.created", "response.in_progress", "response.output_item.added",
                         "response.content_part.added"]
    assert kinds[-4:] == ["response.output_text.done", "response.content_part.done",
                          "response.output_item.done", "response.completed"]
    assert [e["sequence_number"] for e in events] == list(range(len(events)))
    assert events[0]["response"]["usage"] is None
    text = "".join(e["delta"] for e in events if e["type"] == "response.output_text.delta")
    assert text == SCRIPT.text
    assert metered("openai", r.content) == ParsedUsage("gpt-5-codex", Usage(150, 33, 400, 0), True)


# ---- recording, errors, cuts ----

def test_requests_are_recorded():
    app = create_app()
    call(app, "/v1/messages", ANTHROPIC_BODY, headers={"x-api-key": "sk-real", "anthropic-version": "2023-06-01"})
    call(app, "/v1/responses", OPENAI_BODY, headers={"authorization": "Bearer sk-oai"})
    first, second = app.state.requests
    assert first["path"] == "/v1/messages"
    assert first["headers"]["x-api-key"] == "sk-real"
    assert json.loads(first["body"]) == ANTHROPIC_BODY
    assert second["headers"]["authorization"] == "Bearer sk-oai"


def test_fixed_request_id():
    app = create_app(FakeScript(request_id="req_fixed"))
    assert call(app, "/v1/messages", ANTHROPIC_BODY).headers["request-id"] == "req_fixed"
    assert call(app, "/v1/responses", OPENAI_BODY).headers["x-request-id"] == "req_fixed"


@pytest.mark.parametrize("stream", [False, True])
def test_429_with_retry_after(stream):
    app = create_app(FakeScript(status=429, retry_after_s=7))
    r = call(app, "/v1/messages", {**ANTHROPIC_BODY, "stream": stream})
    assert r.status_code == 429 and r.headers["retry-after"] == "7"
    assert r.json() == {"type": "error", "error": {"type": "rate_limit_error", "message": "scripted error"}}
    assert parse_response("anthropic", r.content) is None
    r = call(app, "/v1/responses", {**OPENAI_BODY, "stream": stream})
    assert r.status_code == 429 and r.headers["retry-after"] == "7"
    assert r.json()["error"]["code"] == "rate_limit_exceeded"


def test_529_overloaded_without_retry_after():
    r = call(create_app(FakeScript(status=529)), "/v1/messages", ANTHROPIC_BODY)
    assert r.status_code == 529 and "retry-after" not in r.headers
    assert r.json()["error"]["type"] == "overloaded_error"


@pytest.mark.parametrize("supplier,path,body", [
    ("anthropic", "/v1/messages", ANTHROPIC_BODY), ("openai", "/v1/responses", OPENAI_BODY)])
def test_stream_cut_asgi(supplier, path, body):
    app = create_app(FakeScript(text="x" * 30, cut_stream_after_events=5))
    r = call(app, path, {**body, "stream": True}, raise_app_exceptions=False)
    assert len(events_of(r.content)) == 5
    result = metered(supplier, r.content)
    assert result.complete is False
    assert result.usage.output_tokens >= 1


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


@pytest.fixture
def standalone():
    port = free_port()
    proc = subprocess.Popen([sys.executable, "-m", "swarm.fakeprovider", "--port", str(port)],
                            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    base = f"http://127.0.0.1:{port}"
    try:
        for _ in range(100):
            try:
                httpx.get(f"{base}/_fake/requests", timeout=0.5)
                break
            except httpx.TransportError:
                time.sleep(0.1)
        else:
            pytest.fail("fake provider did not start")
        yield base
    finally:
        proc.terminate()
        proc.wait(10)


def test_standalone_server_control_and_real_stream_cut(standalone):
    r = httpx.put(f"{standalone}/_fake/script", json={"text": "y" * 40, "cut_stream_after_events": 6})
    assert r.status_code == 200
    assert httpx.put(f"{standalone}/_fake/script", json={"bogus": 1}).status_code == 400
    meter, received = StreamMeter("anthropic"), b""
    with pytest.raises(httpx.RemoteProtocolError):
        with httpx.stream("POST", f"{standalone}/v1/messages",
                          json={**ANTHROPIC_BODY, "stream": True}) as resp:
            for chunk in resp.iter_raw():
                received += chunk
                meter.feed(chunk)
    assert len(events_of(received)) == 6
    assert meter.result().complete is False
    recorded = httpx.get(f"{standalone}/_fake/requests").json()
    assert json.loads(recorded[0]["body"])["stream"] is True
    httpx.delete(f"{standalone}/_fake/requests")
    assert httpx.get(f"{standalone}/_fake/requests").json() == []


# ---- scripted multi-turn conversations ----

TURNS = [
    {"thinking": "Let me look.", "tool_calls": [{"name": "Bash", "input": {"command": "ls"}}],
     "input_tokens": 500, "output_tokens": 40},
    {"text": "Writing the fix.", "tool_calls": [{"name": "Write", "input": {"file_path": "a.py", "content": "x\n"}},
                                                {"name": "Bash", "input": {"command": "true"}}]},
    {"text": "All done."},
]


def a_history(n_results: int) -> dict:
    """An Anthropic request whose history carries `n_results` tool results."""
    messages = [{"role": "user", "content": "go"}]
    for i in range(n_results):
        messages += [{"role": "assistant", "content": [{"type": "tool_use", "id": f"t{i}", "name": "Bash", "input": {}}]},
                     {"role": "user", "content": [{"type": "tool_result", "tool_use_id": f"t{i}", "content": "ok"}]}]
    return {**ANTHROPIC_BODY, "messages": messages}


def o_history(n_results: int) -> dict:
    items = [{"role": "user", "content": "go"}]
    for i in range(n_results):
        kind = "function_call_output" if i % 2 == 0 else "custom_tool_call_output"
        items.append({"type": kind, "call_id": f"c{i}", "output": "ok"})
    return {**OPENAI_BODY, "input": items}


@pytest.mark.parametrize("stream", [False, True])
def test_anthropic_turns_follow_the_conversation(stream):
    app = create_app(FakeScript(turns=TURNS))

    def content(n):
        r = call(app, "/v1/messages", {**a_history(n), "stream": stream})
        assert r.status_code == 200
        if not stream:
            body = r.json()
            return body["content"], body["stop_reason"], parse_response("anthropic", r.content)
        blocks, stop = {}, None
        for e in events_of(r.content):
            if e["type"] == "content_block_start":
                blocks[e["index"]] = dict(e["content_block"], _json="")
            elif e["type"] == "content_block_delta":
                b, d = blocks[e["index"]], e["delta"]
                if d["type"] == "text_delta":
                    b["text"] += d["text"]
                elif d["type"] == "thinking_delta":
                    b["thinking"] += d["thinking"]
                elif d["type"] == "signature_delta":
                    b["signature"] += d["signature"]
                elif d["type"] == "input_json_delta":
                    b["_json"] += d["partial_json"]
            elif e["type"] == "message_delta":
                stop = e["delta"]["stop_reason"]
        out = []
        for i in sorted(blocks):
            b = blocks[i]
            raw = b.pop("_json")
            if b["type"] == "tool_use":
                b["input"] = json.loads(raw)
            out.append(b)
        return out, stop, metered("anthropic", r.content)

    blocks, stop, usage = content(0)
    assert stop == "tool_use"
    assert [b["type"] for b in blocks] == ["thinking", "tool_use"]
    assert blocks[0]["thinking"] == "Let me look." and blocks[0]["signature"]
    assert blocks[1]["name"] == "Bash" and blocks[1]["input"] == {"command": "ls"}
    assert blocks[1]["id"].startswith("toolu_")
    assert usage.usage == Usage(500, 40, 0, 0)
    # one result finishes turn 1, so turn 2 is served
    blocks, stop, _ = content(1)
    assert stop == "tool_use"
    assert [b["type"] for b in blocks] == ["text", "tool_use", "tool_use"]
    assert [b["name"] for b in blocks[1:]] == ["Write", "Bash"]
    assert [b["type"] for b in content(2)[0]] == ["text", "tool_use", "tool_use"]   # turn 2 still open
    blocks, stop, usage = content(3)
    assert stop == "end_turn" and blocks == [{"type": "text", "text": "All done."}]
    assert usage.usage == Usage(100, 20, 0, 0)       # script defaults
    # a turn without tool calls answers every later request
    assert content(9)[0] == [{"type": "text", "text": "All done."}]
    # past a script that ends in tool calls: the default text
    app.state.script = FakeScript(turns=TURNS[:1])
    assert content(1)[0] == [{"type": "text", "text": "done"}]


@pytest.mark.parametrize("stream", [False, True])
def test_openai_turns_follow_the_conversation(stream):
    turns = [
        {"thinking": "plan", "tool_calls": [{"name": "exec_command", "input": {"cmd": "ls"}}]},
        {"tool_calls": [{"name": "apply_patch", "input": "*** Begin Patch\n*** End Patch\n"}],
         "output_tokens": 77},
        {"text": "finished"},
    ]
    app = create_app(FakeScript(turns=turns))

    def output(n):
        r = call(app, "/v1/responses", {**o_history(n), "stream": stream})
        assert r.status_code == 200
        if not stream:
            return r.json()["output"], parse_response("openai", r.content)
        events = events_of(r.content)
        assert [e["sequence_number"] for e in events] == list(range(len(events)))
        done = [e["item"] for e in events if e["type"] == "response.output_item.done"]
        assert done == events[-1]["response"]["output"]
        return done, metered("openai", r.content)

    items, _ = output(0)
    assert [i["type"] for i in items] == ["reasoning", "function_call"]
    assert items[0]["encrypted_content"]
    assert items[1]["name"] == "exec_command" and json.loads(items[1]["arguments"]) == {"cmd": "ls"}
    assert items[1]["call_id"].startswith("call_")
    items, usage = output(1)
    assert [i["type"] for i in items] == ["custom_tool_call"]
    assert items[0]["name"] == "apply_patch" and items[0]["input"].startswith("*** Begin Patch")
    assert usage.usage.output_tokens == 77
    items, _ = output(2)
    assert [i["type"] for i in items] == ["message"]
    assert items[0]["content"][0]["text"] == "finished"


def test_bad_turns_are_refused_by_the_control_endpoint(standalone):
    ok = httpx.put(f"{standalone}/_fake/script", json={"turns": TURNS})
    assert ok.status_code == 200 and ok.json()["turns"] == TURNS
    for bad in ([{"bogus": 1}], [{"tool_calls": [{"input": {}}]}], "x", [1]):
        assert httpx.put(f"{standalone}/_fake/script", json={"turns": bad}).status_code == 400


@pytest.mark.parametrize("supplier", ["anthropic", "openai"])
def test_cases_answer_by_what_was_said_last(supplier):
    from swarm.fakeprovider import FakeScript, _turn
    call = {"tool_calls": [{"name": "Bash", "input": {}}]}
    s = FakeScript(turns=[{"text": "else"}], cases=[{"when": "Task B", "turns": [call, {"text": "B done"}]}, {"when": "Task A", "turns": [{"text": "A done"}]}])

    def ask(*said):
        """str: the person; int: that many tool results"""
        if supplier == "anthropic":
            return {"messages": [{"role": "user", "content": [{"type": "text", "text": x}] if isinstance(x, str) else [{"type": "tool_result"}] * x} for x in said]}
        return {"input": [i for x in said for i in ([{"type": "message", "role": "user", "content": [{"type": "input_text", "text": x}]}]
                                                    if isinstance(x, str) else [{"type": "function_call_output"}] * x)]}

    def answer(*said):
        return _turn(s, supplier, ask(*said))[1]
    assert answer("hello")["text"] == "else" and answer("Task A", 3)["text"] == "A done"
    assert answer("Task A", 3, "Task B") == call and answer("Task A", 3, "Task B", 1)["text"] == "B done"
    assert answer("Task A after Task B") == call


def test_bad_cases_are_refused():
    from swarm.fakeprovider import check_cases
    check_cases(None)
    for bad in ({}, [{"when": "x"}], [{"when": 1, "turns": []}], [{"when": "x", "turns": [{"no": 1}]}]):
        with pytest.raises(ValueError):
            check_cases(bad)
