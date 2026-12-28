"""A scriptable stand-in for the Anthropic Messages and OpenAI Responses APIs.

Used by gateway and end-to-end tests; real provider APIs are never called by tests. Responses
mirror the real wire formats (JSON bodies, SSE event sequences, request-id headers, error shapes)
closely enough for the real CLIs and for swarm.usage_parse.

Script semantics: `input_tokens` is UNCACHED input (as in swarm.money.Usage). For OpenAI the
reported `usage.input_tokens` is input_tokens + cache_read_tokens with the cached part in
`input_tokens_details.cached_tokens`, as the real API does; OpenAI has no cache-write count.

Scripted conversations: `turns` is a list of assistant turns, each a dict with optional
`text`, `thinking` (an Anthropic thinking block with a signature / an OpenAI reasoning item with
encrypted content), `tool_calls` (list of {"name", "input"}; Anthropic `tool_use`; OpenAI
`function_call` when input is an object, `custom_tool_call` when it is a string, e.g. apply_patch)
and per-turn `input_tokens` / `output_tokens`. The turn served is chosen statelessly from the
request's history: turns are consumed in order while the tool results in the request cover their
tool calls, so retries and side requests never advance the script. A turn without tool calls
stops there (it answers every later request); past a script that ends in tool calls, or with no
turns, the reply is `text`.

Several agents at once: `cases` is a list of {"when": text, "turns": [...]}. The case counts whose `when` was said last
to the agent (of two in the same message the first one), and its turns start there: tool results from before are not
counted. Without one, `turns` counts.

Test-only control endpoints (for a fake running in a container):
  GET    /_fake/requests   recorded requests (body as text)
  DELETE /_fake/requests   clear them
  PUT    /_fake/script     replace the script (JSON object of FakeScript fields)

Run standalone: `python -m swarm.fakeprovider --port 9999`.
"""
from __future__ import annotations

import argparse
import json
import secrets
import time
from dataclasses import asdict, dataclass, fields, replace

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, Response, StreamingResponse

DEFAULT_ANTHROPIC_MODEL = "claude-sonnet-4-5"
DEFAULT_OPENAI_MODEL = "gpt-5-codex"
SSE_MEDIA_TYPE = "text/event-stream; charset=utf-8"
DELTA_CHARS = 8

ANTHROPIC_ERROR_TYPES = {
    400: "invalid_request_error", 401: "authentication_error", 402: "billing_error",
    403: "permission_error", 404: "not_found_error", 413: "request_too_large",
    429: "rate_limit_error", 500: "api_error", 529: "overloaded_error",
}
OPENAI_ERROR_CODES = {
    400: ("invalid_request_error", None), 401: ("invalid_request_error", "invalid_api_key"),
    403: ("invalid_request_error", "unsupported_country_region_territory"),
    404: ("invalid_request_error", None), 429: ("requests", "rate_limit_exceeded"),
    500: ("server_error", "server_error"), 503: ("server_error", "server_error"),
}


@dataclass
class FakeScript:
    text: str = "done"                    # assistant reply text
    input_tokens: int = 100
    output_tokens: int = 20
    cache_read_tokens: int = 0
    cache_write_tokens: int = 0
    status: int = 200                     # e.g. 429 to simulate throttling
    retry_after_s: int | None = None
    cut_stream_after_events: int | None = None   # drop the connection mid-stream
    request_id: str | None = None         # default: random; sent as `request-id` / `x-request-id`
    turns: list[dict] | None = None       # scripted assistant turns (see module docstring)
    cases: list[dict] | None = None       # the same, by what the agent was told (see module docstring)


TURN_KEYS = {"text", "thinking", "tool_calls", "input_tokens", "output_tokens"}


def check_turns(turns) -> None:
    """Raise ValueError unless `turns` is None or a well-formed list of turns."""
    if turns is None:
        return
    if not isinstance(turns, list):
        raise ValueError("turns must be a list")
    for n, turn in enumerate(turns):
        if not isinstance(turn, dict) or set(turn) - TURN_KEYS:
            raise ValueError(f"turns[{n}] must be an object with keys from {sorted(TURN_KEYS)}")
        for key in ("text", "thinking"):
            if key in turn and not isinstance(turn[key], str):
                raise ValueError(f"turns[{n}].{key} must be a string")
        for key in ("input_tokens", "output_tokens"):
            if key in turn and (not isinstance(turn[key], int) or turn[key] < 0):
                raise ValueError(f"turns[{n}].{key} must be a non-negative integer")
        calls = turn.get("tool_calls", [])
        if not isinstance(calls, list) or not all(
                isinstance(c, dict) and set(c) == {"name", "input"} and isinstance(c["name"], str)
                and isinstance(c["input"], (dict, str)) for c in calls):
            raise ValueError(f"turns[{n}].tool_calls must be a list of {{name, input}}")


def check_cases(cases) -> None:
    if cases is None:
        return
    if not isinstance(cases, list) or not all(isinstance(c, dict) and set(c) == {"when", "turns"} and isinstance(c["when"], str) for c in cases):
        raise ValueError("cases must be a list of {when, turns}")
    for c in cases:
        check_turns(c["turns"])


def _said(supplier: str, body: dict) -> list[str]:
    """What the user side said, one string for each message or item; "" for the others, so that places stay."""
    out = []
    for m in body.get("messages" if supplier == "anthropic" else "input") or []:
        content = m.get("content") if isinstance(m, dict) and m.get("role") == "user" else None
        out.append(content if isinstance(content, str) else "\n".join(
            b["text"] for b in content or [] if isinstance(b, dict) and isinstance(b.get("text"), str)))
    return out


def _case(s: FakeScript, supplier: str, body: dict) -> tuple[list[dict], dict]:
    """The turns that count for this request, and the request from the place on where they start."""
    said = _said(supplier, body)
    for i in range(len(said) - 1, -1, -1):
        for c in s.cases or []:
            if c["when"] in said[i]:
                key = "messages" if supplier == "anthropic" else "input"
                return c["turns"], {key: body[key][i:]}
    return s.turns or [], body


def _tool_results(supplier: str, body: dict) -> int:
    n = 0
    if supplier == "anthropic":
        for m in body.get("messages") or []:
            content = m.get("content") if isinstance(m, dict) else None
            if isinstance(content, list):
                n += sum(1 for b in content if isinstance(b, dict) and b.get("type") == "tool_result")
    else:
        items = body.get("input")
        if isinstance(items, list):
            n = sum(1 for i in items if isinstance(i, dict)
                    and i.get("type") in ("function_call_output", "custom_tool_call_output"))
    return n


def _turn(s: FakeScript, supplier: str, body: dict) -> tuple[FakeScript, dict]:
    """The script for this request (usage overrides applied) and the turn to answer with."""
    turns, body = _case(s, supplier, body)
    results, idx, acc = _tool_results(supplier, body), 0, 0
    while idx < len(turns):
        calls = len(turns[idx].get("tool_calls", []))
        if calls == 0 or acc + calls > results:
            break
        acc += calls
        idx += 1
    if idx >= len(turns):
        return s, {"text": s.text}
    turn = turns[idx]
    overrides = {k: turn[k] for k in ("input_tokens", "output_tokens") if k in turn}
    return replace(s, **overrides), turn


class StreamCut(Exception):
    """Raised inside a streaming response to drop the connection without finishing the body."""


def _rand(prefix: str) -> str:
    return prefix + secrets.token_hex(12)


def _sse(event: dict) -> bytes:
    return f"event: {event['type']}\ndata: {json.dumps(event, separators=(',', ':'))}\n\n".encode()


def _pieces(text: str) -> list[str]:
    return [text[i:i + DELTA_CHARS] for i in range(0, len(text), DELTA_CHARS)]


# ---- Anthropic Messages ----

def _anthropic_usage(s: FakeScript, output_tokens: int) -> dict:
    return {
        "input_tokens": s.input_tokens,
        "cache_creation_input_tokens": s.cache_write_tokens,
        "cache_read_input_tokens": s.cache_read_tokens,
        "output_tokens": output_tokens,
        "service_tier": "standard",
    }


def _anthropic_blocks(turn: dict) -> list[dict]:
    blocks = []
    if "thinking" in turn:
        blocks.append({"type": "thinking", "thinking": turn["thinking"], "signature": _rand("sig_") * 2})
    if turn.get("text"):
        blocks.append({"type": "text", "text": turn["text"]})
    for call in turn.get("tool_calls", []):
        blocks.append({"type": "tool_use", "id": _rand("toolu_"), "name": call["name"], "input": call["input"]})
    return blocks or [{"type": "text", "text": ""}]


def _stop_reason(blocks: list[dict]) -> str:
    return "tool_use" if any(b["type"] == "tool_use" for b in blocks) else "end_turn"


def _anthropic_message(s: FakeScript, model: str, msg_id: str, blocks: list[dict]) -> dict:
    return {
        "id": msg_id, "type": "message", "role": "assistant", "model": model,
        "content": blocks,
        "stop_reason": _stop_reason(blocks), "stop_sequence": None,
        "usage": _anthropic_usage(s, s.output_tokens),
    }


def _anthropic_block_events(index: int, block: dict) -> list[dict]:
    kind = block["type"]
    if kind == "text":
        start = {"type": "text", "text": ""}
        deltas = [{"type": "text_delta", "text": p} for p in _pieces(block["text"])]
    elif kind == "thinking":
        start = {"type": "thinking", "thinking": "", "signature": ""}
        deltas = [{"type": "thinking_delta", "thinking": p} for p in _pieces(block["thinking"])]
        deltas.append({"type": "signature_delta", "signature": block["signature"]})
    else:
        start = {"type": "tool_use", "id": block["id"], "name": block["name"], "input": {}}
        deltas = [{"type": "input_json_delta", "partial_json": p}
                  for p in _pieces(json.dumps(block["input"]))]
    return ([{"type": "content_block_start", "index": index, "content_block": start}]
            + [{"type": "content_block_delta", "index": index, "delta": d} for d in deltas]
            + [{"type": "content_block_stop", "index": index}])


def _anthropic_events(s: FakeScript, model: str, msg_id: str, blocks: list[dict]) -> list[dict]:
    events = [
        {"type": "message_start", "message": {
            "id": msg_id, "type": "message", "role": "assistant", "model": model, "content": [],
            "stop_reason": None, "stop_sequence": None, "usage": _anthropic_usage(s, 1)}},
    ]
    for index, block in enumerate(blocks):
        block_events = _anthropic_block_events(index, block)
        events += block_events[:1] + ([{"type": "ping"}] if index == 0 else []) + block_events[1:]
    events += [
        {"type": "message_delta", "delta": {"stop_reason": _stop_reason(blocks), "stop_sequence": None},
         "usage": {"output_tokens": s.output_tokens}},
        {"type": "message_stop"},
    ]
    return events


def _anthropic_error(status: int, message: str) -> dict:
    return {"type": "error", "error": {"type": ANTHROPIC_ERROR_TYPES.get(status, "api_error"),
                                       "message": message}}


# ---- OpenAI Responses ----

def _openai_usage(s: FakeScript) -> dict:
    return {
        "input_tokens": s.input_tokens + s.cache_read_tokens,
        "input_tokens_details": {"cached_tokens": s.cache_read_tokens},
        "output_tokens": s.output_tokens,
        "output_tokens_details": {"reasoning_tokens": 0},
        "total_tokens": s.input_tokens + s.cache_read_tokens + s.output_tokens,
    }


def _openai_items(turn: dict) -> list[dict]:
    items = []
    if "thinking" in turn:
        items.append({"id": _rand("rs_"), "type": "reasoning",
                      "summary": [{"type": "summary_text", "text": turn["thinking"]}],
                      "encrypted_content": _rand("enc_") * 4})
    for call in turn.get("tool_calls", []):
        if isinstance(call["input"], str):
            items.append({"id": _rand("ctc_"), "type": "custom_tool_call", "status": "completed",
                          "call_id": _rand("call_"), "name": call["name"], "input": call["input"]})
        else:
            items.append({"id": _rand("fc_"), "type": "function_call", "status": "completed",
                          "call_id": _rand("call_"), "name": call["name"],
                          "arguments": json.dumps(call["input"])})
    if turn.get("text") or not items:
        items.append(_openai_message(turn.get("text", ""), _rand("msg_"), True))
    return items


def _openai_message(text: str, item_id: str, done: bool) -> dict:
    return {
        "id": item_id, "type": "message", "status": "completed" if done else "in_progress",
        "role": "assistant",
        "content": [{"type": "output_text", "annotations": [], "logprobs": [], "text": text}] if done else [],
    }


def _openai_response(s: FakeScript, model: str, resp_id: str, items: list[dict], created: int,
                     done: bool, body: dict) -> dict:
    return {
        "id": resp_id, "object": "response", "created_at": created,
        "status": "completed" if done else "in_progress",
        "background": False, "error": None, "incomplete_details": None,
        "instructions": body.get("instructions"),
        "max_output_tokens": body.get("max_output_tokens"),
        "model": model,
        "output": items if done else [],
        "parallel_tool_calls": True, "previous_response_id": None,
        "reasoning": {"effort": None, "summary": None},
        "store": body.get("store", True), "temperature": 1.0,
        "text": {"format": {"type": "text"}}, "tool_choice": "auto", "tools": [],
        "top_p": 1.0, "truncation": "disabled",
        "usage": _openai_usage(s) if done else None,
        "user": None, "metadata": {},
    }


def _openai_item_events(n: int, item: dict) -> list[dict]:
    if item["type"] != "message":
        pending = {**item, "status": "in_progress"} if "status" in item else item
        return [{"type": "response.output_item.added", "output_index": n, "item": pending},
                {"type": "response.output_item.done", "output_index": n, "item": item}]
    text = item["content"][0]["text"]
    part = {"type": "output_text", "annotations": [], "logprobs": [], "text": ""}
    loc = {"item_id": item["id"], "output_index": n, "content_index": 0}
    events = [
        {"type": "response.output_item.added", "output_index": n, "item": _openai_message(text, item["id"], False)},
        {"type": "response.content_part.added", **loc, "part": part},
    ]
    events += [{"type": "response.output_text.delta", **loc, "delta": p, "logprobs": []} for p in _pieces(text)]
    events += [
        {"type": "response.output_text.done", **loc, "text": text, "logprobs": []},
        {"type": "response.content_part.done", **loc, "part": {**part, "text": text}},
        {"type": "response.output_item.done", "output_index": n, "item": item},
    ]
    return events


def _openai_events(s: FakeScript, model: str, body: dict, items: list[dict]) -> list[dict]:
    resp_id, created = _rand("resp_"), int(time.time())
    pending = _openai_response(s, model, resp_id, items, created, False, body)
    events = [
        {"type": "response.created", "response": pending},
        {"type": "response.in_progress", "response": pending},
    ]
    for n, item in enumerate(items):
        events += _openai_item_events(n, item)
    events.append({"type": "response.completed",
                   "response": _openai_response(s, model, resp_id, items, created, True, body)})
    for n, e in enumerate(events):
        e["sequence_number"] = n
    return events


def _openai_error(status: int, message: str) -> dict:
    etype, code = OPENAI_ERROR_CODES.get(status, ("server_error", None))
    return {"error": {"message": message, "type": etype, "param": None, "code": code}}


# ---- app ----

def create_app(script: FakeScript | None = None) -> FastAPI:
    app = FastAPI(title="swarm fake provider")
    app.state.script = script or FakeScript()
    check_turns(app.state.script.turns)
    check_cases(app.state.script.cases)
    app.state.requests = []

    async def receive(request: Request) -> tuple[bytes, dict | None]:
        body = await request.body()
        app.state.requests.append({
            "method": request.method, "path": request.url.path,
            "headers": dict(request.headers), "body": body,
        })
        try:
            obj = json.loads(body)
        except (ValueError, UnicodeDecodeError):
            return body, None
        return body, obj if isinstance(obj, dict) else None

    def error(supplier: str, status: int, message: str, headers: dict) -> JSONResponse:
        payload = _anthropic_error(status, message) if supplier == "anthropic" else _openai_error(status, message)
        return JSONResponse(payload, status_code=status, headers=headers)

    def headers_for(supplier: str, s: FakeScript) -> dict:
        rid = s.request_id or _rand("req_")
        h = {"request-id": rid} if supplier == "anthropic" else {"x-request-id": rid}
        if s.status != 200 and s.retry_after_s is not None:
            h["retry-after"] = str(s.retry_after_s)
        return h

    def stream(events: list[dict], s: FakeScript, headers: dict) -> StreamingResponse:
        async def gen():
            for n, event in enumerate(events):
                if s.cut_stream_after_events is not None and n >= s.cut_stream_after_events:
                    raise StreamCut(f"stream cut after {n} events")
                yield _sse(event)
        return StreamingResponse(gen(), media_type=SSE_MEDIA_TYPE,
                                 headers={**headers, "cache-control": "no-cache"})

    @app.post("/v1/messages")
    async def messages(request: Request) -> Response:
        s: FakeScript = app.state.script
        _, body = await receive(request)
        headers = headers_for("anthropic", s)
        if s.status != 200:
            return error("anthropic", s.status, "scripted error", headers)
        if body is None:
            return error("anthropic", 400, "There was an issue with the format of your request", headers)
        for field in ("model", "max_tokens", "messages"):
            if field not in body:
                return error("anthropic", 400, f"{field}: Field required", headers)
        model, msg_id = str(body["model"]), _rand("msg_")
        s, turn = _turn(s, "anthropic", body)
        blocks = _anthropic_blocks(turn)
        if body.get("stream"):
            return stream(_anthropic_events(s, model, msg_id, blocks), s, headers)
        return JSONResponse(_anthropic_message(s, model, msg_id, blocks), headers=headers)

    @app.post("/v1/messages/count_tokens")
    async def count_tokens(request: Request) -> Response:
        s: FakeScript = app.state.script
        _, body = await receive(request)
        headers = headers_for("anthropic", s)
        if s.status != 200:
            return error("anthropic", s.status, "scripted error", headers)
        if body is None or "model" not in body:
            return error("anthropic", 400, "model: Field required", headers)
        return JSONResponse({"input_tokens": s.input_tokens + s.cache_read_tokens + s.cache_write_tokens},
                            headers=headers)

    @app.post("/v1/responses")
    async def responses(request: Request) -> Response:
        s: FakeScript = app.state.script
        _, body = await receive(request)
        headers = headers_for("openai", s)
        if s.status != 200:
            return error("openai", s.status, "scripted error", headers)
        if body is None:
            return error("openai", 400, "We could not parse the JSON body of your request.", headers)
        if "model" not in body:
            return error("openai", 400, "Missing required parameter: 'model'.", headers)
        model = str(body["model"])
        s, turn = _turn(s, "openai", body)
        events = _openai_events(s, model, body, _openai_items(turn))
        if body.get("stream"):
            return stream(events, s, headers)
        return JSONResponse(events[-1]["response"], headers=headers)

    @app.get("/_fake/requests")
    async def list_requests() -> list[dict]:
        return [{**r, "body": r["body"].decode("utf-8", "replace")} for r in app.state.requests]

    @app.delete("/_fake/requests")
    async def clear_requests() -> dict:
        app.state.requests.clear()
        return {"ok": True}

    @app.put("/_fake/script")
    async def set_script(request: Request) -> Response:
        try:
            values = json.loads(await request.body())
            known = {f.name for f in fields(FakeScript)}
            if not isinstance(values, dict) or set(values) - known:
                raise ValueError(f"unknown fields: {sorted(set(values) - known)}")
            check_turns(values.get("turns"))
            check_cases(values.get("cases"))
            app.state.script = FakeScript(**values)
        except (ValueError, TypeError) as e:
            return JSONResponse({"error": str(e)}, status_code=400)
        return JSONResponse(asdict(app.state.script))

    return app


def main(argv: list[str] | None = None) -> None:
    import uvicorn

    parser = argparse.ArgumentParser(prog="python -m swarm.fakeprovider")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=9999)
    args = parser.parse_args(argv)
    uvicorn.run(create_app(), host=args.host, port=args.port, log_level="warning")


if __name__ == "__main__":
    main()
