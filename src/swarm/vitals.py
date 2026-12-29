"""How each agent is doing while it works: its tokens, how full its context is and when it compacts it, and the
container it lives in. Read from what its CLI prints, and for Codex also from the record it keeps of its session.

Like the steps (swarm.activity) this is the agent's own word: bounded, only shown, and decides nothing but who may get a next task (`full`).
What was not reported is left out, never guessed.
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Iterable
from uuid import UUID

import psycopg
from psycopg.types.json import Jsonb

from swarm.money import Usage

MAX_CALLS = 20_000
_SIZE = r"([\d.]+)\s?([km]?)"
_WINDOW = re.compile(rf"\*\*Tokens:\*\*[^/\n]*/ {_SIZE}")
_BUFFER = re.compile(rf"Autocompact buffer \| {_SIZE}")
_RAISED = re.compile(rf"auto-compact window from \S+ to {_SIZE} tokens")


def _dict(x: Any) -> dict:
    return x if isinstance(x, dict) else {}


def _n(x: Any) -> int:
    return x if isinstance(x, int) and not isinstance(x, bool) and 0 < x < 10**15 else 0


def _size(found: re.Match | None) -> int:
    """`400k` as a number."""
    try:
        return round(float(found[1]) * {"": 1, "k": 1_000, "m": 1_000_000}[found[2].lower()]) if found else 0
    except ValueError:
        return 0


def claude_limits(said: str) -> tuple[int, int] | None:
    """From what `/context` prints: how much Claude Code lets a conversation grow to, and the part of it that it
    keeps free. It compacts when only that is left."""
    window, spare = _size(_WINDOW.search(said)), _size(_BUFFER.search(said))
    return (window, spare) if 0 < spare < window else None


@dataclass
class Vitals:
    program: str = ""               # the CLI's version
    model: str = ""
    calls: int = 0                  # answers of the model
    input: int = 0                  # tokens sent, those from the provider's cache included
    cached: int = 0
    output: int = 0
    context: int = 0                # tokens in its conversation now
    window: int = 0                 # what the model can take
    compact_at: int = 0             # the CLI sums the conversation up when it gets this long
    compactions: int = 0
    compacting: bool = False
    box: str = ""                   # its container
    cpus: float = 0
    memory: int = 0                 # bytes it may use, and uses now
    memory_used: int = 0
    told_limit: int = 0             # the limit we gave Codex, if we gave it one
    _spare: int = 0
    _before: tuple[int, int, int] = (0, 0, 0)       # tokens of the same conversation in earlier turns
    _answers: dict[str, list[int]] = field(default_factory=dict)
    _open: str | None = None        # the answer that is coming in

    def facts(self) -> dict[str, Any]:
        return {k: v for k, v in vars(self).items() if v and not k.startswith("_") and k != "told_limit"}

    def goes_on(self, used: Iterable[Usage]) -> None:
        """A conversation that lasts: the CLIs' own sums are of all of it."""
        used = list(used)
        cached = sum(u.cache_read_tokens for u in used)
        self._before = (cached + sum(u.input_tokens + u.cache_write_tokens for u in used), cached, sum(u.output_tokens for u in used))

    def _sum(self, sent: int, cached: int, output: int) -> None:
        now = (sent, cached, output)
        if all(a >= b for a, b in zip(now, self._before)):
            sent, cached, output = (a - b for a, b in zip(now, self._before))
        self.input, self.cached, self.output = max(self.input, sent), max(self.cached, cached), max(self.output, output)

    def limits(self, window: int, spare: int) -> None:
        self._spare, self.compact_at = spare, window - spare

    # ---- Claude Code: --output-format stream-json ----

    def claude(self, event: dict) -> None:
        kind, sub = event.get("type"), event.get("subtype")
        alone = event.get("parent_tool_use_id") is None        # else it is from a helper with a context of its own
        if kind == "system" and sub == "init":
            self.program, self.model = str(event.get("claude_code_version") or "")[:40], str(event.get("model") or "")[:80]
        elif kind == "system" and sub == "status":
            self.compacting = event.get("status") == "compacting"
        elif kind == "system" and sub == "compact_boundary":
            self.compactions, self.compacting = self.compactions + 1, False
            self.context = _n(_dict(event.get("compact_metadata")).get("post_tokens"))
        elif kind == "system" and event.get("tag") == "auto_compact_window":
            window = _size(_RAISED.search(str(event.get("content") or "")))
            if window > self._spare > 0:
                self.compact_at = window - self._spare
        elif kind == "assistant":
            message = _dict(event.get("message"))
            self._answer(message.get("id"), _dict(message.get("usage")), alone)
        elif kind == "stream_event":
            inner = _dict(event.get("event"))
            if inner.get("type") == "message_start":
                message = _dict(inner.get("message"))
                self._open = message.get("id") if isinstance(message.get("id"), str) else None
                self._answer(self._open, _dict(message.get("usage")), alone)
            elif inner.get("type") == "message_delta":
                self._answer(self._open, _dict(inner.get("usage")), alone)
        elif kind == "result":
            self._total(_dict(event.get("modelUsage")))

    def _answer(self, key: Any, usage: dict, alone: bool) -> None:
        """One answer is reported several times, with numbers that only grow."""
        if not isinstance(key, str) or not usage or (key not in self._answers and len(self._answers) >= MAX_CALLS):
            return
        cached = _n(usage.get("cache_read_input_tokens"))
        new = [_n(usage.get("input_tokens")) + cached + _n(usage.get("cache_creation_input_tokens")), cached, _n(usage.get("output_tokens"))]
        old = self._answers.get(key, [0, 0, 0])
        now = self._answers[key] = [max(a, b) for a, b in zip(old, new)]
        self.input, self.cached, self.output = (t + b - a for t, a, b in zip((self.input, self.cached, self.output), old, now))
        self.calls = len(self._answers)
        if alone:
            self.context = now[0] + now[2]

    def _total(self, by_model: dict) -> None:
        """The CLI's own sum at the end."""
        used = [_dict(u) for u in by_model.values()]
        cached = sum(_n(u.get("cacheReadInputTokens")) for u in used)
        sent = cached + sum(_n(u.get("inputTokens")) + _n(u.get("cacheCreationInputTokens")) for u in used)
        self._sum(sent, cached, sum(_n(u.get("outputTokens")) for u in used))
        self.window = _n(_dict(by_model.get(self.model)).get("contextWindow")) or self.window

    # ---- Codex: exec --json, and the record of the session under CODEX_HOME ----

    def codex(self, event: dict) -> None:
        kind, inner = event.get("type"), _dict(event.get("payload"))
        what = inner.get("type")
        if kind == "turn.completed":
            self._codex_total(_dict(event.get("usage")))
        elif kind == "session_meta":
            self.program = str(inner.get("cli_version") or "")[:40]
        elif kind == "turn_context":
            self.model = str(inner.get("model") or "")[:80] or self.model
        elif kind == "compacted":
            self.compactions += 1
        elif kind == "event_msg" and what == "task_started":
            self._codex_window(inner.get("model_context_window"))
        elif kind == "event_msg" and what == "token_count":
            info = _dict(inner.get("info"))
            before = self.input
            self._codex_total(_dict(info.get("total_token_usage")))
            self.calls += self.input > before       # the same numbers can come twice
            self.context = _n(_dict(info.get("last_token_usage")).get("total_tokens")) or self.context
            self._codex_window(info.get("model_context_window"))

    def _codex_total(self, u: dict) -> None:
        self._sum(_n(u.get("input_tokens")), _n(u.get("cached_input_tokens")), _n(u.get("output_tokens")))

    def _codex_window(self, window: Any) -> None:
        """Codex reports 95% of what the model takes, and compacts at 90% of it (measured with 0.179.0: not at
        446,000 tokens of 500,000, but at 458,000)."""
        self.window = _n(window) or self.window
        if self.window:
            self.compact_at = self.told_limit or self.window * 18 // 19


def full(facts: dict[str, Any]) -> int | None:
    """How full an agent's context is, in percent of the size at which its CLI sums it up; None if that was not reported."""
    context, most = facts.get("context"), facts.get("compact_at") or facts.get("window")
    return min(100, context * 100 // most) if context and most else None


def store(conn: psycopg.Connection, attempt_id: UUID, facts: dict[str, Any], now: datetime) -> None:
    conn.execute("INSERT INTO vitals (attempt_id, facts, updated_at) VALUES (%s, %s, %s) ON CONFLICT (attempt_id) "
                 "DO UPDATE SET facts = EXCLUDED.facts, updated_at = EXCLUDED.updated_at", (attempt_id, Jsonb(facts), now))


def of_attempts(conn: psycopg.Connection, attempt_ids: list[UUID]) -> dict[UUID, dict[str, Any]]:
    """What was reported, with the tokens that were counted for the bill where they say more."""
    out = {r["attempt_id"]: r["facts"] for r in conn.execute(
        "SELECT attempt_id, facts FROM vitals WHERE attempt_id = ANY(%s)", (attempt_ids,)).fetchall()}
    for r in conn.execute(
            """
            SELECT attempt_id, sum(input_tokens + cache_read_tokens + cache_write_tokens)::bigint AS input,
                   sum(cache_read_tokens)::bigint AS cached, sum(output_tokens)::bigint AS output,
                   count(*) FILTER (WHERE NOT shadow) AS calls, min(model) AS model
            FROM usage_events WHERE attempt_id = ANY(%s) GROUP BY attempt_id
            """, (attempt_ids,)).fetchall():
        facts = out.setdefault(r["attempt_id"], {})
        for k in ("input", "cached", "output", "calls"):
            if (r[k] or 0) > facts.get(k, 0):
                facts[k] = int(r[k])
        facts.setdefault("model", r["model"])
    return out
