"""Read token usage out of provider responses. Pure: no I/O.

Anthropic Messages API: `usage.input_tokens` already excludes cache reads/writes, which are
reported separately (`cache_read_input_tokens`, `cache_creation_input_tokens`).
OpenAI Responses API: `usage.input_tokens` INCLUDES `input_tokens_details.cached_tokens`; we
subtract them so `Usage.input_tokens` always means uncached input. The same goes for
`cache_write_tokens`, which newer models report and charge at a price of their own.
`output_tokens` includes reasoning tokens for both suppliers.

Streams are Server-Sent Events. StreamMeter parses them incrementally as bytes pass through the
gateway: it holds at most one incomplete line plus the data lines of the current event, and drops
any event larger than MAX_EVENT_BYTES instead of buffering it. The cap is above the gateway's
request body cap plus a full response, because a terminal event (OpenAI `response.completed`)
echoes the request's tools/instructions and the whole output; a dropped terminal event leaves the
result incomplete, which the gateway charges at the worst case.

`ParsedUsage.unpriced` names cost dimensions the usage reports but swarm.money does not price
(server tool calls, 1-hour cache writes, non-standard service tiers or speed, long-context
premiums). The gateway charges such requests at their reserved worst case (spec §7.3a).
"""
from __future__ import annotations

import json
import re
from dataclasses import dataclass

from swarm.money import Usage

SUPPLIERS = ("anthropic", "openai")

CHARS_PER_ESTIMATED_TOKEN = 3
# Above these prompt sizes (uncached + cached input) providers charge long-context premiums.
LONG_CONTEXT_TOKENS = {"anthropic": 200_000, "openai": 272_000}
STANDARD_TIERS = {"anthropic": {None, "standard"}, "openai": {None, "default", "auto"}}

_LINE_END = re.compile(rb"[\r\n]")


@dataclass(frozen=True)
class ParsedUsage:
    model: str
    usage: Usage          # input_tokens EXCLUDES cached tokens
    complete: bool        # False if the final usage event never arrived (estimated)
    unpriced: tuple[str, ...] = ()   # reported cost dimensions we do not price (sorted)


def _check_supplier(supplier: str) -> None:
    if supplier not in SUPPLIERS:
        raise ValueError(f"unknown supplier {supplier!r}")


def _count(value) -> int:
    """A token count from untrusted JSON: non-negative int, anything else counts as 0."""
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        return 0
    return value


def _model(obj) -> str:
    model = obj.get("model") if isinstance(obj, dict) else None
    return model if isinstance(model, str) else ""


def _anthropic_usage(usage: dict) -> Usage:
    return Usage(
        input_tokens=_count(usage.get("input_tokens")),
        output_tokens=_count(usage.get("output_tokens")),
        cache_read_tokens=_count(usage.get("cache_read_input_tokens")),
        cache_write_tokens=_count(usage.get("cache_creation_input_tokens")),
    )


def _openai_usage(usage: dict) -> Usage:
    details = usage.get("input_tokens_details")
    details = details if isinstance(details, dict) else {}
    total_input = _count(usage.get("input_tokens"))
    cached = _count(details.get("cached_tokens"))
    written = min(_count(details.get("cache_write_tokens")), max(total_input - cached, 0))
    return Usage(
        input_tokens=max(total_input - cached - written, 0),
        output_tokens=_count(usage.get("output_tokens")),
        cache_read_tokens=cached,
        cache_write_tokens=written,
    )


def _positive(value) -> bool:
    return _count(value) > 0


def _anthropic_extras(usage: dict) -> set[str]:
    out = set()
    stu = usage.get("server_tool_use")
    if isinstance(stu, dict) and any(_positive(v) for v in stu.values()):
        out.add("server_tool_use")
    cc = usage.get("cache_creation")
    if isinstance(cc, dict) and any(_positive(v) for k, v in cc.items() if k != "ephemeral_5m_input_tokens"):
        out.add("cache_write_1h")
    if usage.get("service_tier") not in STANDARD_TIERS["anthropic"]:
        out.add("service_tier")
    if usage.get("speed") not in (None, "standard"):
        out.add("speed")
    if usage.get("inference_geo") not in (None, "", "global", "not_available"):
        out.add("inference_geo")
    return out


def _openai_extras(response: dict) -> set[str]:
    out = set()
    if response.get("service_tier") not in STANDARD_TIERS["openai"]:
        out.add("service_tier")
    return out


def _long_context(supplier: str, usage: Usage) -> set[str]:
    prompt = usage.input_tokens + usage.cache_read_tokens + usage.cache_write_tokens
    return {"long_context"} if prompt > LONG_CONTEXT_TOKENS[supplier] else set()


def _usage_from(supplier: str, usage) -> Usage | None:
    if not isinstance(usage, dict):
        return None
    return _anthropic_usage(usage) if supplier == "anthropic" else _openai_usage(usage)


def parse_response(supplier: str, body: bytes) -> ParsedUsage | None:
    """Usage from a non-streaming JSON response body; None if it carries no usage."""
    _check_supplier(supplier)
    try:
        obj = json.loads(body)
    except (ValueError, UnicodeDecodeError, RecursionError):
        return None
    if not isinstance(obj, dict) or "error" in obj and obj.get("type") == "error":
        return None
    raw = obj.get("usage")
    usage = _usage_from(supplier, raw)
    if usage is None:
        return None
    extras = _anthropic_extras(raw) if supplier == "anthropic" else _openai_extras(obj)
    extras |= _long_context(supplier, usage)
    return ParsedUsage(model=_model(obj), usage=usage, complete=True, unpriced=tuple(sorted(extras)))


def _ceil_div(a: int, b: int) -> int:
    return -(-a // b)


class StreamMeter:
    """Feed raw SSE bytes as they pass through; never buffers more than one event."""

    MAX_EVENT_BYTES = 9 << 20

    def __init__(self, supplier: str) -> None:
        _check_supplier(supplier)
        self.supplier = supplier
        # SSE framing state
        self._buf = b""                 # incomplete line
        self._skip_lf = False           # last chunk ended in CR: a leading LF belongs to it
        self._line_overflow = False     # current line exceeded the cap; skipping to its end
        self._event_name = ""
        self._data: list[bytes] = []
        self._event_size = 0
        self._event_dropped = False
        # usage state
        self._model = ""
        self._start: Usage | None = None     # anthropic message_start usage
        self._final: Usage | None = None     # final usage (anthropic message_delta / openai terminal)
        self._chars = 0                      # streamed output characters, for the estimate
        self._extras: set[str] = set()

    # ---- SSE framing ----

    def feed(self, chunk: bytes) -> None:
        if not chunk:
            return
        if self._skip_lf:
            self._skip_lf = False
            if chunk[:1] == b"\n":
                chunk = chunk[1:]
        data = self._buf + chunk
        self._buf = b""
        pos = 0
        while True:
            m = _LINE_END.search(data, pos)
            if m is None:
                break
            end = m.start()
            line = data[pos:end]
            nxt = end + 1
            if data[end:end + 1] == b"\r":
                if nxt < len(data):
                    if data[nxt:nxt + 1] == b"\n":
                        nxt += 1
                else:
                    self._skip_lf = True
            pos = nxt
            if self._line_overflow:
                self._line_overflow = False
                self._event_dropped = True
                continue
            self._line(line)
        rest = data[pos:]
        if self._line_overflow:
            return
        if len(rest) > self.MAX_EVENT_BYTES:
            self._line_overflow = True
            return
        self._buf = rest

    def _line(self, line: bytes) -> None:
        if not line:
            self._dispatch()
            return
        if line[:1] == b":":
            return
        field, sep, value = line.partition(b":")
        if sep and value[:1] == b" ":
            value = value[1:]
        if field == b"data":
            self._event_size += len(value) + 1
            if self._event_size > self.MAX_EVENT_BYTES:
                self._event_dropped = True
                self._data = []
            elif not self._event_dropped:
                self._data.append(value)
        elif field == b"event":
            self._event_name = value.decode("utf-8", "replace")

    def _dispatch(self) -> None:
        name, data, dropped = self._event_name, self._data, self._event_dropped
        self._event_name, self._data, self._event_size, self._event_dropped = "", [], 0, False
        if dropped or not data:
            return
        try:
            obj = json.loads(b"\n".join(data))
        except (ValueError, UnicodeDecodeError, RecursionError):
            return
        if not isinstance(obj, dict):
            return
        kind = obj.get("type") if isinstance(obj.get("type"), str) else name
        if self.supplier == "anthropic":
            self._anthropic_event(kind, obj)
        else:
            self._openai_event(kind, obj)

    # ---- event semantics ----

    def _anthropic_event(self, kind: str, obj: dict) -> None:
        if kind == "message_start":
            message = obj.get("message")
            if isinstance(message, dict):
                self._model = _model(message) or self._model
                self._start = _usage_from("anthropic", message.get("usage")) or Usage()
                if isinstance(message.get("usage"), dict):
                    self._extras |= _anthropic_extras(message["usage"])
        elif kind == "content_block_delta":
            delta = obj.get("delta")
            if isinstance(delta, dict):
                for key in ("text", "thinking", "partial_json"):
                    if isinstance(delta.get(key), str):
                        self._chars += len(delta[key])
        elif kind == "message_delta":
            usage = obj.get("usage")
            if isinstance(usage, dict):
                self._extras |= _anthropic_extras(usage)
                # output_tokens is cumulative; newer API versions also repeat (cumulative)
                # input/cache counts here. Take the larger of start and delta for those.
                delta = _anthropic_usage(usage)
                start = self._start or Usage()
                self._final = Usage(
                    input_tokens=max(start.input_tokens, delta.input_tokens),
                    output_tokens=delta.output_tokens,
                    cache_read_tokens=max(start.cache_read_tokens, delta.cache_read_tokens),
                    cache_write_tokens=max(start.cache_write_tokens, delta.cache_write_tokens),
                )

    def _openai_event(self, kind: str, obj: dict) -> None:
        response = obj.get("response")
        if isinstance(response, dict):
            self._model = _model(response) or self._model
            self._extras |= _openai_extras(response)
        if kind in ("response.completed", "response.incomplete", "response.failed"):
            if isinstance(response, dict):
                usage = _usage_from("openai", response.get("usage"))
                if usage is not None:
                    self._final = usage
        elif kind.endswith(".delta") and isinstance(obj.get("delta"), str):
            # output_text, refusal, reasoning(_summary)_text, function_call_arguments, ...
            self._chars += len(obj["delta"])

    def result(self) -> ParsedUsage | None:
        if self._final is not None:
            extras = self._extras | _long_context(self.supplier, self._final)
            return ParsedUsage(self._model, self._final, complete=True, unpriced=tuple(sorted(extras)))
        if not self._model and self._start is None:
            return None
        start = self._start or Usage()
        estimated = max(_ceil_div(self._chars, CHARS_PER_ESTIMATED_TOKEN), start.output_tokens)
        usage = Usage(start.input_tokens, estimated, start.cache_read_tokens, start.cache_write_tokens)
        extras = self._extras | _long_context(self.supplier, usage)
        return ParsedUsage(self._model, usage, complete=False, unpriced=tuple(sorted(extras)))
