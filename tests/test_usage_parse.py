import json

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

from swarm.money import Usage
from swarm.usage_parse import SUPPLIERS, ParsedUsage, StreamMeter, parse_response


def sse(events: list[tuple[str, dict]], newline: str = "\n") -> bytes:
    out = []
    for name, data in events:
        out.append(f"event: {name}{newline}data: {json.dumps(data)}{newline}{newline}")
    return "".join(out).encode()


ANTHROPIC_EVENTS = [
    ("message_start", {"type": "message_start", "message": {
        "id": "msg_01", "type": "message", "role": "assistant", "model": "claude-sonnet-4-5",
        "content": [], "stop_reason": None, "stop_sequence": None,
        "usage": {"input_tokens": 120, "cache_creation_input_tokens": 30,
                  "cache_read_input_tokens": 500, "output_tokens": 1}}}),
    ("content_block_start", {"type": "content_block_start", "index": 0,
                             "content_block": {"type": "text", "text": ""}}),
    ("ping", {"type": "ping"}),
    ("content_block_delta", {"type": "content_block_delta", "index": 0,
                             "delta": {"type": "text_delta", "text": "Hello, wörld"}}),
    ("content_block_delta", {"type": "content_block_delta", "index": 0,
                             "delta": {"type": "text_delta", "text": "! Done."}}),
    ("content_block_stop", {"type": "content_block_stop", "index": 0}),
    ("message_delta", {"type": "message_delta",
                       "delta": {"stop_reason": "end_turn", "stop_sequence": None},
                       "usage": {"output_tokens": 15}}),
    ("message_delta", {"type": "message_delta",
                       "delta": {"stop_reason": "end_turn", "stop_sequence": None},
                       "usage": {"output_tokens": 42}}),
    ("message_stop", {"type": "message_stop"}),
]
ANTHROPIC_RESULT = ParsedUsage(
    model="claude-sonnet-4-5",
    usage=Usage(input_tokens=120, output_tokens=42, cache_read_tokens=500, cache_write_tokens=30),
    complete=True,
)

OPENAI_RESPONSE = {
    "id": "resp_1", "object": "response", "created_at": 1766300000, "status": "completed",
    "model": "gpt-5-codex", "output": [],
    "usage": {"input_tokens": 1000, "input_tokens_details": {"cached_tokens": 800},
              "output_tokens": 70, "output_tokens_details": {"reasoning_tokens": 50},
              "total_tokens": 1070},
}
OPENAI_EVENTS = [
    ("response.created", {"type": "response.created", "sequence_number": 0, "response": {
        **OPENAI_RESPONSE, "status": "in_progress", "usage": None}}),
    ("response.in_progress", {"type": "response.in_progress", "sequence_number": 1, "response": {
        **OPENAI_RESPONSE, "status": "in_progress", "usage": None}}),
    ("response.output_text.delta", {"type": "response.output_text.delta", "sequence_number": 2,
                                    "item_id": "msg_1", "output_index": 0, "content_index": 0,
                                    "delta": "Hi there", "logprobs": []}),
    ("response.output_text.done", {"type": "response.output_text.done", "sequence_number": 3,
                                   "item_id": "msg_1", "output_index": 0, "content_index": 0,
                                   "text": "Hi there", "logprobs": []}),
    ("response.completed", {"type": "response.completed", "sequence_number": 4,
                            "response": OPENAI_RESPONSE}),
]
OPENAI_RESULT = ParsedUsage(
    model="gpt-5-codex", usage=Usage(input_tokens=200, output_tokens=70, cache_read_tokens=800),
    complete=True,
)


def meter(supplier: str, *chunks: bytes) -> ParsedUsage | None:
    m = StreamMeter(supplier)
    for c in chunks:
        m.feed(c)
    return m.result()


def test_suppliers():
    assert SUPPLIERS == ("anthropic", "openai")


# ---- non-streaming ----

def test_parse_anthropic_message():
    body = json.dumps({
        "id": "msg_1", "type": "message", "role": "assistant", "model": "claude-opus-4-1",
        "content": [{"type": "text", "text": "hi"}], "stop_reason": "end_turn", "stop_sequence": None,
        "usage": {"input_tokens": 10, "output_tokens": 5, "cache_read_input_tokens": 7,
                  "cache_creation_input_tokens": 3},
    }).encode()
    assert parse_response("anthropic", body) == ParsedUsage(
        "claude-opus-4-1", Usage(10, 5, 7, 3), True)


def test_parse_anthropic_null_cache_fields():
    body = json.dumps({"type": "message", "model": "m", "usage": {
        "input_tokens": 10, "output_tokens": 5, "cache_read_input_tokens": None,
        "cache_creation_input_tokens": None}}).encode()
    assert parse_response("anthropic", body) == ParsedUsage("m", Usage(10, 5, 0, 0), True)


def test_parse_openai_response():
    assert parse_response("openai", json.dumps(OPENAI_RESPONSE).encode()) == OPENAI_RESULT


def test_openai_cached_subtraction_never_negative():
    body = json.dumps({"object": "response", "model": "m", "usage": {
        "input_tokens": 10, "input_tokens_details": {"cached_tokens": 50}, "output_tokens": 1}}).encode()
    parsed = parse_response("openai", body)
    assert parsed.usage.input_tokens == 0
    assert parsed.usage.cache_read_tokens == 50


def test_openai_missing_details():
    body = json.dumps({"object": "response", "model": "m",
                       "usage": {"input_tokens": 10, "output_tokens": 2}}).encode()
    assert parse_response("openai", body) == ParsedUsage("m", Usage(10, 2), True)


@pytest.mark.parametrize("supplier,body", [
    ("anthropic", b'{"type":"error","error":{"type":"rate_limit_error","message":"slow down"}}'),
    ("anthropic", b'{"type":"error","error":{"type":"overloaded_error","message":"Overloaded"}}'),
    ("anthropic", b'{"input_tokens": 42}'),  # count_tokens response
    ("openai", b'{"error":{"message":"Rate limit reached","type":"requests","param":null,'
               b'"code":"rate_limit_exceeded"}}'),
    ("openai", b'{"object":"response","model":"m","usage":null}'),
    ("anthropic", b"not json"),
    ("openai", b""),
    ("openai", b"[1,2]"),
    ("anthropic", b'{"model":"m","usage":"lots"}'),
])
def test_error_bodies_are_none(supplier, body):
    assert parse_response(supplier, body) is None


def test_negative_or_bogus_counts_are_zeroed():
    body = json.dumps({"model": "m", "usage": {"input_tokens": -5, "output_tokens": True,
                                               "cache_read_input_tokens": "9"}}).encode()
    assert parse_response("anthropic", body) == ParsedUsage("m", Usage(0, 0, 0, 0), True)


def test_unknown_supplier():
    with pytest.raises(ValueError):
        parse_response("gemini", b"{}")
    with pytest.raises(ValueError):
        StreamMeter("gemini")


# ---- streaming ----

def test_anthropic_stream_whole():
    assert meter("anthropic", sse(ANTHROPIC_EVENTS)) == ANTHROPIC_RESULT


def test_openai_stream_whole():
    assert meter("openai", sse(OPENAI_EVENTS)) == OPENAI_RESULT


@pytest.mark.parametrize("supplier,events,expected", [
    ("anthropic", ANTHROPIC_EVENTS, ANTHROPIC_RESULT), ("openai", OPENAI_EVENTS, OPENAI_RESULT)])
@pytest.mark.parametrize("newline", ["\n", "\r\n", "\r"])
def test_split_at_every_byte_boundary(supplier, events, expected, newline):
    raw = sse(events, newline)
    for i in range(len(raw) + 1):
        assert meter(supplier, raw[:i], raw[i:]) == expected, i


@settings(max_examples=200, deadline=None)
@given(data=st.data(), supplier=st.sampled_from(["anthropic", "openai"]),
       newline=st.sampled_from(["\n", "\r\n", "\r"]))
def test_random_chunking(data, supplier, newline):
    events, expected = (ANTHROPIC_EVENTS, ANTHROPIC_RESULT) if supplier == "anthropic" \
        else (OPENAI_EVENTS, OPENAI_RESULT)
    raw = sse(events, newline)
    cuts = sorted(data.draw(st.lists(st.integers(0, len(raw)), max_size=40)))
    chunks = [raw[a:b] for a, b in zip([0, *cuts], [*cuts, len(raw)])]
    assert meter(supplier, *chunks) == expected


def test_byte_at_a_time_crlf():
    raw = sse(ANTHROPIC_EVENTS, "\r\n")
    assert meter("anthropic", *[raw[i:i + 1] for i in range(len(raw))]) == ANTHROPIC_RESULT


def test_multiline_data_and_comments():
    start = json.dumps(ANTHROPIC_EVENTS[0][1], indent=2)
    delta = json.dumps(ANTHROPIC_EVENTS[-2][1], indent=1)
    raw = (
        ": keep-alive comment\n"
        "event: message_start\n" + "".join(f"data: {line}\n" for line in start.splitlines()) + "\n"
        "event: message_delta\n" + "".join(f"data:{line}\n" for line in delta.splitlines()) + "\n"
        "retry: 1000\nid: 7\n\n"
        "event: message_stop\ndata: {\"type\":\"message_stop\"}\n\n"
    ).encode()
    assert meter("anthropic", raw) == ParsedUsage(
        "claude-sonnet-4-5", Usage(120, 42, 500, 30), True)


def test_anthropic_missing_final_usage_is_estimated():
    cut = [e for e in ANTHROPIC_EVENTS if e[0] not in ("message_delta", "message_stop")]
    chars = len("Hello, wörld") + len("! Done.")  # 19 characters -> ceil(19/3) = 7
    assert meter("anthropic", sse(cut)) == ParsedUsage(
        "claude-sonnet-4-5", Usage(120, 7, 500, 30), complete=False)


def test_anthropic_cut_mid_event_is_estimated():
    raw = sse(ANTHROPIC_EVENTS)
    cut_at = raw.index(b"event: message_delta") + 30
    result = meter("anthropic", raw[:cut_at])
    assert result.complete is False
    assert result.usage.output_tokens == 7


def test_openai_missing_final_usage_is_estimated():
    result = meter("openai", sse(OPENAI_EVENTS[:3]))
    assert result == ParsedUsage("gpt-5-codex", Usage(0, 3, 0, 0), complete=False)  # ceil(8/3)


def test_openai_incomplete_and_failed_carry_usage():
    for kind in ("response.incomplete", "response.failed"):
        events = [*OPENAI_EVENTS[:3], (kind, {"type": kind, "sequence_number": 3, "response": {
            **OPENAI_RESPONSE, "status": kind.split(".")[1]}})]
        assert meter("openai", sse(events)) == OPENAI_RESULT


def test_openai_failed_without_usage_is_estimated():
    events = [*OPENAI_EVENTS[:3], ("response.failed", {"type": "response.failed", "response": {
        **OPENAI_RESPONSE, "status": "failed", "usage": None}})]
    assert meter("openai", sse(events)).complete is False


def test_anthropic_counts_tool_and_thinking_deltas():
    events = [ANTHROPIC_EVENTS[0],
              ("content_block_delta", {"type": "content_block_delta", "index": 0,
                                       "delta": {"type": "thinking_delta", "thinking": "abcdef"}}),
              ("content_block_delta", {"type": "content_block_delta", "index": 1,
                                       "delta": {"type": "input_json_delta", "partial_json": "{\"a\":"}})]
    assert meter("anthropic", sse(events)).usage.output_tokens == 4  # ceil(11/3)


def test_anthropic_message_delta_cumulative_input_used():
    delta = ("message_delta", {"type": "message_delta", "delta": {"stop_reason": "end_turn"},
                               "usage": {"input_tokens": 130, "cache_read_input_tokens": 500,
                                         "cache_creation_input_tokens": 30, "output_tokens": 9}})
    result = meter("anthropic", sse([ANTHROPIC_EVENTS[0], delta]))
    assert result.usage == Usage(130, 9, 500, 30)


def test_empty_and_error_streams_are_none():
    assert meter("anthropic") is None
    assert meter("anthropic", b"") is None
    error = sse([("error", {"type": "error", "error": {"type": "overloaded_error", "message": "x"}})])
    assert meter("anthropic", error) is None
    assert meter("openai", sse([("error", {"type": "error", "code": "server_error", "message": "x"})])) is None


def test_garbage_is_ignored():
    raw = b"data: not json\n\ndata: [DONE]\n\n" + sse(ANTHROPIC_EVENTS)
    assert meter("anthropic", raw) == ANTHROPIC_RESULT


def test_oversized_event_is_dropped_not_buffered():
    m = StreamMeter("anthropic")
    m.feed(b"data: " + b"x" * (StreamMeter.MAX_EVENT_BYTES + 10))
    assert len(m._buf) + m._event_size <= StreamMeter.MAX_EVENT_BYTES + 64
    m.feed(b"\n\n" + sse(ANTHROPIC_EVENTS))
    assert m.result() == ANTHROPIC_RESULT


def test_result_is_repeatable_and_feed_after_result_ok():
    m = StreamMeter("openai")
    raw = sse(OPENAI_EVENTS)
    m.feed(raw[:50])
    m.result()
    m.feed(raw[50:])
    assert m.result() == m.result() == OPENAI_RESULT


# ---- unpriced cost dimensions (spec §7.3a) ----

def _anthropic_body(**usage):
    return json.dumps({"type": "message", "model": "m",
                       "usage": {"input_tokens": 10, "output_tokens": 10, **usage}}).encode()


@pytest.mark.parametrize("usage,flag", [
    ({"server_tool_use": {"web_search_requests": 3}}, "server_tool_use"),
    ({"server_tool_use": {"web_fetch_requests": 1}}, "server_tool_use"),
    ({"cache_creation": {"ephemeral_5m_input_tokens": 0, "ephemeral_1h_input_tokens": 100}}, "cache_write_1h"),
    ({"service_tier": "priority"}, "service_tier"),
    ({"speed": "fast"}, "speed"),
    ({"inference_geo": "us"}, "inference_geo"),
    ({"input_tokens": 150_000, "cache_read_input_tokens": 60_000}, "long_context"),
])
def test_anthropic_unpriced_dimensions_flagged(usage, flag):
    parsed = parse_response("anthropic", _anthropic_body(**usage))
    assert flag in parsed.unpriced


def test_anthropic_standard_usage_has_no_unpriced_flags():
    body = _anthropic_body(service_tier="standard", server_tool_use={"web_search_requests": 0},
                           cache_creation={"ephemeral_5m_input_tokens": 50, "ephemeral_1h_input_tokens": 0})
    assert parse_response("anthropic", body).unpriced == ()
    assert meter("anthropic", sse(ANTHROPIC_EVENTS)).unpriced == ()
    assert meter("openai", sse(OPENAI_EVENTS)).unpriced == ()


def test_stream_unpriced_from_message_start_and_delta():
    events = [list(e) for e in ANTHROPIC_EVENTS]
    events[0][1] = json.loads(json.dumps(events[0][1]))
    events[0][1]["message"]["usage"]["service_tier"] = "priority"
    events[-2][1] = {**events[-2][1], "usage": {"output_tokens": 42, "server_tool_use": {"web_search_requests": 2}}}
    assert meter("anthropic", sse([tuple(e) for e in events])).unpriced == ("server_tool_use", "service_tier")


@pytest.mark.parametrize("tier,flagged", [("priority", True), ("flex", True), ("default", False), (None, False)])
def test_openai_service_tier_flagged(tier, flagged):
    resp = {**OPENAI_RESPONSE, "service_tier": tier}
    assert ("service_tier" in parse_response("openai", json.dumps(resp).encode()).unpriced) is flagged
    events = OPENAI_EVENTS[:-1] + [("response.completed", {"type": "response.completed", "response": resp})]
    assert ("service_tier" in meter("openai", sse(events)).unpriced) is flagged


def test_openai_long_context_flagged():
    resp = {**OPENAI_RESPONSE, "usage": {"input_tokens": 300_000, "output_tokens": 5}}
    assert parse_response("openai", json.dumps(resp).encode()).unpriced == ("long_context",)


def test_openai_completed_event_over_1mib_is_parsed():
    """Regression: response.completed echoes the request; a >1 MiB terminal event must still count."""
    resp = {**OPENAI_RESPONSE, "instructions": "a " * 600_000,
            "usage": {"input_tokens": 300_000, "output_tokens": 100_000}}
    raw = sse(OPENAI_EVENTS[:-1] + [("response.completed", {"type": "response.completed", "response": resp})])
    parsed = meter("openai", *[raw[i:i + 65536] for i in range(0, len(raw), 65536)])
    assert parsed.complete and parsed.usage.output_tokens == 100_000


@pytest.mark.parametrize("details, want", [
    ({"cached_tokens": 4000, "cache_write_tokens": 7000}, Usage(1000, 5, 4000, 7000)),
    ({"cache_write_tokens": 99_999}, Usage(0, 5, 0, 12_000)),          # never more than the whole input
    ({"cached_tokens": 4000}, Usage(8000, 5, 4000, 0)), (None, Usage(12_000, 5, 0, 0))])
def test_openai_cache_writes_are_part_of_the_input(details, want):
    body = {"model": "gpt-6.2-sol", "usage": {"input_tokens": 12_000, "output_tokens": 5, "input_tokens_details": details}}
    assert parse_response("openai", json.dumps(body).encode()).usage == want
