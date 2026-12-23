"""What the gateway lets through: allow-lists for request bodies, betas and headers (spec §7.3a).

Derived from real requests captured from the pinned CLIs in the agent image (Claude Code 2.1.353,
Codex 0.179.0 with `web_search = "disabled"`) running against a recording fake provider: a
session that thinks, runs a shell command, reads an image and writes a file. The captures are
tests/fixtures/gateway/*.json.gz, and tests/test_gateway.py checks that every captured body,
beta and header passes these rules unchanged.

Everything not listed is rejected with 400, which closes cost routes we do not price
(server tools, MCP servers, premium tiers or speed, 1-hour cache writes, long-context betas,
background or stored responses) and provider-side fetching (URL/file/container sources), which
would otherwise route around the agent network's isolation (§7.4).

A few shapes are allowed although the captures did not exercise them, because the CLIs must echo
them back to continue a session and none adds cost or a fetch: Anthropic `redacted_thinking`
blocks (returned instead of `thinking` when the provider redacts), base64/text `document` blocks
(Claude Code's Read on a PDF), `cache_control` with the default 5-minute TTL anywhere, the
`clear_tool_uses_20250919` context edit, OpenAI assistant `output_text`/`refusal` parts (history
of earlier turns) and `tool_choice` none/required.

For OpenAI's newer models (gpt-5.6 and later) Codex sends its tools in the input, as an
`additional_tools` item, and `reasoning.context` (which earlier reasoning in the request the model sees;
nothing is stored or fetched). The tools in that item follow the same rule as `tools`: only those that
Codex runs itself, in the groups it needs.
"""
from __future__ import annotations

from typing import Any


class PolicyError(ValueError):
    """The request is outside the allow-list; the message names the offending field."""


# ---------------------------------------------------------------- headers

# Forwarded request headers (all others are dropped; credentials are set by the gateway).
FORWARD_REQUEST_HEADERS = {
    "anthropic": frozenset({
        "accept", "user-agent", "anthropic-version", "anthropic-beta", "x-app",
        "x-claude-code-session-id", "x-stainless-arch", "x-stainless-lang", "x-stainless-os",
        "x-stainless-package-version", "x-stainless-retry-count", "x-stainless-runtime",
        "x-stainless-runtime-version", "x-stainless-timeout",
    }),
    "openai": frozenset({
        "accept", "user-agent", "originator", "session-id", "thread-id", "x-codex-beta-features",
        "x-codex-exclude", "x-codex-exclude-stream-fields", "x-codex-turn-metadata", "x-codex-window-id",
        "x-openai-internal-codex-responses-lite",      # sent with `additional_tools`
    }),
}
# Response headers passed back to the agent (all others, e.g. organisation ids and rate-limit
# details of our account, are dropped).
FORWARD_RESPONSE_HEADERS = frozenset({
    "content-type", "cache-control", "retry-after", "retry-after-ms", "x-should-retry",
    "request-id", "x-request-id",
})
ANTHROPIC_VERSIONS = frozenset({"2023-06-01"})
# Sent by Claude Code 2.1.353 by default (effort-2025-11-24 only for Opus). None adds a priced
# dimension: interleaved thinking counts as output tokens, context management only removes
# input, advanced-tool-use enables client-side deferred tool loading, thinking-token-count only
# reports. context-1m, output-128k, fast mode, MCP, web fetch/search, code execution and files
# betas are rejected.
ANTHROPIC_BETAS = frozenset({
    "claude-code-20250219", "interleaved-thinking-2025-05-14", "context-management-2025-06-27",
    "thinking-token-count-2026-05-13", "advanced-tool-use-2025-11-20", "effort-2025-11-24",
})
# Query strings: Claude Code appends ?beta=true; Codex sends none.
ALLOWED_QUERIES = {"anthropic": frozenset({b"", b"beta=true"}), "openai": frozenset({b""})}


def check_betas(value: str) -> None:
    for beta in (b.strip() for b in value.split(",")):
        if beta and beta not in ANTHROPIC_BETAS:
            raise PolicyError(f"anthropic-beta {beta!r} is not allowed through this gateway")


# ---------------------------------------------------------------- helpers

def _obj(value: Any, where: str) -> dict:
    if not isinstance(value, dict):
        raise PolicyError(f"{where}: must be an object")
    return value


def _list(value: Any, where: str) -> list:
    if not isinstance(value, list):
        raise PolicyError(f"{where}: must be an array")
    return value


def _keys(obj: dict, allowed: frozenset | set, where: str) -> None:
    extra = set(obj) - set(allowed)
    if extra:
        raise PolicyError(f"{where}: field {sorted(extra)[0]!r} is not allowed through this gateway")


def _str(value: Any, where: str) -> None:
    if not isinstance(value, str):
        raise PolicyError(f"{where}: must be a string")


def _one_of(value: Any, allowed, where: str) -> None:
    if value not in allowed:
        raise PolicyError(f"{where}: value {value!r} is not allowed through this gateway")


def _int(value: Any, where: str) -> None:
    if not isinstance(value, int) or isinstance(value, bool) or value < 0:
        raise PolicyError(f"{where}: must be a non-negative integer")


# ---------------------------------------------------------------- Anthropic Messages

A_TOP = frozenset({"model", "messages", "system", "tools", "metadata", "max_tokens", "thinking",
                   "context_management", "stream", "output_config"})
A_COUNT_TOP = A_TOP - {"stream"}
A_CONTEXT_EDITS = frozenset({"clear_thinking_20251015", "clear_tool_uses_20250919"})
A_EFFORTS = frozenset({"low", "medium", "high", "max"})
A_TOOL_KEYS = frozenset({"name", "description", "input_schema", "defer_loading", "cache_control", "type"})
A_IMAGE_MEDIA = frozenset({"image/png", "image/jpeg", "image/gif", "image/webp"})


def _cache_control(value: Any, where: str) -> None:
    cc = _obj(value, where)
    _keys(cc, {"type", "ttl"}, where)
    _one_of(cc.get("type"), {"ephemeral"}, f"{where}.type")
    if "ttl" in cc:
        _one_of(cc["ttl"], {"5m"}, f"{where}.ttl")


def _a_block(block: Any, where: str, allowed_types: frozenset) -> None:
    b = _obj(block, where)
    kind = b.get("type")
    _one_of(kind, allowed_types, f"{where}.type")
    if "cache_control" in b:
        _cache_control(b["cache_control"], f"{where}.cache_control")
    if kind == "text":
        _keys(b, {"type", "text", "cache_control"}, where)
        _str(b.get("text"), f"{where}.text")
    elif kind == "image":
        _keys(b, {"type", "source", "cache_control"}, where)
        src = _obj(b.get("source"), f"{where}.source")
        _keys(src, {"type", "media_type", "data"}, f"{where}.source")
        _one_of(src.get("type"), {"base64"}, f"{where}.source.type")
        _one_of(src.get("media_type"), A_IMAGE_MEDIA, f"{where}.source.media_type")
        _str(src.get("data"), f"{where}.source.data")
    elif kind == "document":
        _keys(b, {"type", "source", "cache_control", "title", "context"}, where)
        src = _obj(b.get("source"), f"{where}.source")
        _keys(src, {"type", "media_type", "data"}, f"{where}.source")
        _one_of(src.get("type"), {"base64", "text"}, f"{where}.source.type")
        _one_of(src.get("media_type"), {"application/pdf", "text/plain"}, f"{where}.source.media_type")
        _str(src.get("data"), f"{where}.source.data")
    elif kind == "tool_use":
        _keys(b, {"type", "id", "name", "input", "cache_control"}, where)
        _str(b.get("id"), f"{where}.id")
        _str(b.get("name"), f"{where}.name")
        _obj(b.get("input"), f"{where}.input")
    elif kind == "tool_result":
        _keys(b, {"type", "tool_use_id", "content", "is_error", "cache_control"}, where)
        _str(b.get("tool_use_id"), f"{where}.tool_use_id")
        content = b.get("content", "")
        if not isinstance(content, str):
            for i, inner in enumerate(_list(content, f"{where}.content")):
                _a_block(inner, f"{where}.content[{i}]", frozenset({"text", "image", "document"}))
    elif kind == "thinking":
        _keys(b, {"type", "thinking", "signature"}, where)
    elif kind == "redacted_thinking":
        _keys(b, {"type", "data"}, where)


A_MESSAGE_BLOCKS = frozenset({"text", "image", "document", "tool_use", "tool_result", "thinking",
                              "redacted_thinking"})


def check_anthropic(body: dict, *, count_tokens: bool = False) -> None:
    """Raise PolicyError unless the Messages (or count_tokens) body is within the allow-list."""
    _keys(body, A_COUNT_TOP if count_tokens else A_TOP, "body")
    if "stream" in body and not isinstance(body["stream"], bool):
        raise PolicyError("stream: must be a boolean")
    if "metadata" in body:
        md = _obj(body["metadata"], "metadata")
        _keys(md, {"user_id"}, "metadata")
        if "user_id" in md:
            _str(md["user_id"], "metadata.user_id")
    if "thinking" in body:
        th = _obj(body["thinking"], "thinking")
        _keys(th, {"type", "budget_tokens", "display"}, "thinking")
        # adaptive: the model decides how much to think (Claude Code sends it for newer models);
        # thinking tokens are output tokens, bounded by max_tokens like any others.
        _one_of(th.get("type"), {"enabled", "disabled", "adaptive"}, "thinking.type")
        if "budget_tokens" in th:
            _int(th["budget_tokens"], "thinking.budget_tokens")
        if "display" in th:
            _one_of(th["display"], {"omitted", "summarized"}, "thinking.display")
    if "context_management" in body:
        cm = _obj(body["context_management"], "context_management")
        _keys(cm, {"edits"}, "context_management")
        for i, edit in enumerate(_list(cm.get("edits", []), "context_management.edits")):
            _one_of(_obj(edit, f"context_management.edits[{i}]").get("type"), A_CONTEXT_EDITS,
                    f"context_management.edits[{i}].type")
    if "output_config" in body:
        oc = _obj(body["output_config"], "output_config")
        _keys(oc, {"effort"}, "output_config")
        if "effort" in oc:
            _one_of(oc["effort"], A_EFFORTS, "output_config.effort")
    if "system" in body and not isinstance(body["system"], str):
        for i, block in enumerate(_list(body["system"], "system")):
            _a_block(block, f"system[{i}]", frozenset({"text"}))
    for i, tool in enumerate(_list(body.get("tools", []), "tools")):
        t = _obj(tool, f"tools[{i}]")
        _keys(t, A_TOOL_KEYS, f"tools[{i}]")
        if "type" in t:   # client tools only: server tools (web_search_*, code_execution_*, ...) carry a type
            _one_of(t["type"], {"custom"}, f"tools[{i}].type")
        _str(t.get("name"), f"tools[{i}].name")
        if "cache_control" in t:
            _cache_control(t["cache_control"], f"tools[{i}].cache_control")
        if "defer_loading" in t and not isinstance(t["defer_loading"], bool):
            raise PolicyError(f"tools[{i}].defer_loading: must be a boolean")
    for i, message in enumerate(_list(body.get("messages"), "messages")):
        m = _obj(message, f"messages[{i}]")
        _keys(m, {"role", "content"}, f"messages[{i}]")
        _one_of(m.get("role"), {"user", "assistant"}, f"messages[{i}].role")
        content = m.get("content")
        if not isinstance(content, str):
            for j, block in enumerate(_list(content, f"messages[{i}].content")):
                _a_block(block, f"messages[{i}].content[{j}]", A_MESSAGE_BLOCKS)


# ---------------------------------------------------------------- OpenAI Responses

O_TOP = frozenset({"model", "input", "tools", "tool_choice", "parallel_tool_calls", "reasoning", "store",
                   "stream", "include", "prompt_cache_key", "text", "client_metadata", "max_output_tokens"})
O_INCLUDE = frozenset({"reasoning.encrypted_content"})
O_EFFORTS = frozenset({"none", "minimal", "low", "medium", "high", "xhigh"})
O_CONTEXTS = frozenset({"auto", "current_turn", "all_turns"})
# Tool groups inside `additional_tools`. Not `collaboration` (sub-agents): swarm.agents switches it off.
O_TOOL_GROUPS = frozenset({"functions", "clock"})
ASK_USER_TOOLS = frozenset({"request_user_input_async", "send_message_to_user_async"})
O_ROLES = frozenset({"user", "assistant", "developer", "system"})


def _o_part(part: Any, where: str, allowed: frozenset) -> None:
    p = _obj(part, where)
    kind = p.get("type")
    _one_of(kind, allowed, f"{where}.type")
    if kind == "input_text":
        _keys(p, {"type", "text"}, where)
        _str(p.get("text"), f"{where}.text")
    elif kind == "output_text":
        _keys(p, {"type", "text", "annotations", "logprobs"}, where)
        _str(p.get("text"), f"{where}.text")
    elif kind == "refusal":
        _keys(p, {"type", "refusal"}, where)
    elif kind == "input_image":
        _keys(p, {"type", "image_url", "detail"}, where)
        url = p.get("image_url")
        if not isinstance(url, str) or not url.startswith("data:image/"):
            raise PolicyError(f"{where}.image_url: only inline data: images are allowed")
        if "detail" in p:
            _one_of(p["detail"], {"auto", "low", "high", "original"}, f"{where}.detail")


def _o_tool(tool: Any, where: str) -> None:
    t = _obj(tool, where)
    kind = t.get("type")
    if kind == "function":
        _keys(t, {"type", "name", "description", "parameters", "strict"}, where)
    elif kind == "custom":
        _keys(t, {"type", "name", "description", "format"}, where)
    elif kind == "tool_search":
        _keys(t, {"type", "execution", "description", "parameters"}, where)
        _one_of(t.get("execution"), {"client"}, f"{where}.execution")
    else:   # web_search, file_search, code_interpreter, image_generation, mcp, computer_use, ...
        raise PolicyError(f"{where}.type: value {kind!r} is not allowed through this gateway")


def _o_additional_tools(item: dict, where: str) -> None:
    _keys(item, {"type", "id", "role", "tools"}, where)
    _one_of(item.get("role"), {"developer"}, f"{where}.role")
    for i, tool in enumerate(_list(item.get("tools"), f"{where}.tools")):
        at = f"{where}.tools[{i}]"
        t = _obj(tool, at)
        if t.get("type") != "namespace":
            _o_tool(t, at)
            continue
        _keys(t, {"type", "name", "description", "tools"}, at)
        _one_of(t.get("name"), O_TOOL_GROUPS, f"{at}.name")
        for j, inner in enumerate(_list(t.get("tools"), f"{at}.tools")):
            _o_tool(inner, f"{at}.tools[{j}]")          # a group inside a group is refused there


def _o_item(item: Any, where: str) -> None:
    it = _obj(item, where)
    kind = it.get("type", "message")
    if kind == "message":
        _keys(it, {"type", "id", "role", "content", "status"}, where)
        _one_of(it.get("role"), O_ROLES, f"{where}.role")
        content = it.get("content")
        if not isinstance(content, str):
            for j, part in enumerate(_list(content, f"{where}.content")):
                _o_part(part, f"{where}.content[{j}]",
                        frozenset({"input_text", "output_text", "refusal", "input_image"}))
    elif kind == "function_call":
        _keys(it, {"type", "id", "call_id", "name", "arguments", "status"}, where)
    elif kind == "custom_tool_call":
        _keys(it, {"type", "id", "call_id", "name", "input", "status"}, where)
    elif kind in ("function_call_output", "custom_tool_call_output"):
        _keys(it, {"type", "id", "call_id", "output", "status"}, where)
        output = it.get("output")
        if not isinstance(output, str):
            for j, part in enumerate(_list(output, f"{where}.output")):
                _o_part(part, f"{where}.output[{j}]", frozenset({"input_text", "input_image"}))
    elif kind == "reasoning":
        _keys(it, {"type", "id", "summary", "encrypted_content", "content", "status"}, where)
    elif kind == "additional_tools":
        _o_additional_tools(it, where)
    else:
        raise PolicyError(f"{where}.type: value {kind!r} is not allowed through this gateway")


def drop_ask_user(body: dict) -> None:
    """Remove codex's tools for asking the user, which cannot be switched off: nobody is there to
    answer. They are the `message_user` group (models without their own tool set) or two functions
    inside `additional_tools` (newer models). Everything else stays, for check_openai to judge."""
    tools = body.get("tools")
    if isinstance(tools, list):
        body["tools"] = [t for t in tools if not (isinstance(t, dict) and t.get("type") == "namespace"
                                                  and t.get("name") == "message_user")]
    items = body.get("input")
    for item in items if isinstance(items, list) else []:
        groups = item.get("tools") if isinstance(item, dict) and item.get("type") == "additional_tools" else None
        for group in groups if isinstance(groups, list) else []:
            if isinstance(group, dict) and group.get("name") == "functions" and isinstance(group.get("tools"), list):
                group["tools"] = [t for t in group["tools"]
                                  if not (isinstance(t, dict) and isinstance(t.get("name"), str) and t["name"] in ASK_USER_TOOLS)]


def check_openai(body: dict) -> None:
    """Raise PolicyError unless the Responses body is within the allow-list. `store` must be false
    (the caller sets it to false when absent): nothing is kept provider-side between requests."""
    _keys(body, O_TOP, "body")
    if body.get("store", False) is not False:
        raise PolicyError("store: only store=false is allowed through this gateway")
    if "stream" in body and not isinstance(body["stream"], bool):
        raise PolicyError("stream: must be a boolean")
    for i, inc in enumerate(_list(body.get("include", []), "include")):
        _one_of(inc, O_INCLUDE, f"include[{i}]")
    if "reasoning" in body:
        r = _obj(body["reasoning"], "reasoning")
        _keys(r, {"effort", "summary", "context"}, "reasoning")
        if "context" in r:
            _one_of(r["context"], O_CONTEXTS, "reasoning.context")
        if "effort" in r:
            _one_of(r["effort"], O_EFFORTS, "reasoning.effort")
        if "summary" in r and r["summary"] is not None:
            _one_of(r["summary"], {"auto", "concise", "detailed"}, "reasoning.summary")
    if "text" in body:
        t = _obj(body["text"], "text")
        _keys(t, {"verbosity"}, "text")
        if "verbosity" in t:
            _one_of(t["verbosity"], {"low", "medium", "high"}, "text.verbosity")
    if "tool_choice" in body:
        _one_of(body["tool_choice"], {"auto", "none", "required"}, "tool_choice")
    if "parallel_tool_calls" in body and not isinstance(body["parallel_tool_calls"], bool):
        raise PolicyError("parallel_tool_calls: must be a boolean")
    if "prompt_cache_key" in body:
        _str(body["prompt_cache_key"], "prompt_cache_key")
    if "client_metadata" in body:
        md = _obj(body["client_metadata"], "client_metadata")
        for k, v in md.items():
            _str(v, f"client_metadata.{k}")
    for i, tool in enumerate(_list(body.get("tools", []), "tools")):
        _o_tool(tool, f"tools[{i}]")
    inp = body.get("input")
    if not isinstance(inp, str):
        for i, item in enumerate(_list(inp, "input")):
            _o_item(item, f"input[{i}]")
