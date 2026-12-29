"""swarm.crew: what agents can be, and who decides (pure)."""
from __future__ import annotations

import pytest

from swarm.crew import Use, Want, WantError, asked, chosen, kinds, told, use
from swarm.sources import build

CLAUDE = build(kind="subscription", agent="claude", model="claude-sonnet-5-5")
SECOND = build(kind="subscription", agent="claude", model="claude-sonnet-5-5", name="claude-2")
CODEX = build(kind="subscription", agent="codex", model="gpt-6.2-sol", name="codex-2")
API = build(kind="api", agent="claude", model="claude-sonnet-5-5")
OWN = build(kind="endpoint", agent="codex", name="ollama", model="qwen", base_url="http://localhost:11434/v1")
KINDS = kinds([CLAUDE, SECOND, CODEX, API, OWN], refused={"claude-2": ["claude-fable-5-2"]}, blocked=["claude"],
              priced={(API.supplier, "claude-sonnet-5-5"), (API.supplier, "claude-opus-5-5")})


def test_kinds():
    claude, codex, api, own = KINDS
    assert (claude.id, claude.logins, claude.at_once, claude.blocked, claude.refused) == ("claude", ("claude", "claude-2"), None, False, {"claude-fable-5-2"})
    assert (codex.id, codex.logins, codex.at_once) == ("codex", ("codex-2",), 1)
    assert (api.id, [m for m, _ in api.models]) == ("claude-api", ["claude-opus-5-5", "claude-sonnet-5-5"]) and "xhigh" not in api.efforts
    assert (own.id, own.models, own.efforts) == ("ollama", (("qwen", ""),), ())
    assert kinds([CLAUDE], blocked=["claude"])[0].blocked


@pytest.mark.parametrize("given,fixed,want", [
    ({"on": "codex", "model": "gpt-6.3-astra", "effort": "high"}, "", Want("codex", "gpt-6.3-astra", "high")),
    ({"model": "gpt-6.3-astra"}, "", Want("codex", "gpt-6.3-astra")),
    ({"on": "claude", "model": "gpt-6.3-astra", "effort": "extreme"}, "", Want("claude")),
    ({"on": "claude", "model": "claude-fable-5-2"}, "", Want("claude")),                    # a login refused it
    ({"on": "gemini"}, "", Want()), ({"on": 3, "model": None}, "", Want()),
    ({"on": "codex", "effort": "low"}, "claude", Want("claude", "", "low")),                # it stays what it is
    ({"on": "codex"}, "claude", Want()),
])
def test_what_the_orchestrator_writes(given, fixed, want):
    assert asked(given, KINDS, fixed) == want


@pytest.mark.parametrize("model,effort,only,want", [
    ("opus", "", None, Want("claude", "claude-opus-5-6")), ("claude-opus-5-6", "HIGH", None, Want("claude", "claude-opus-5-6", "high")),
    ("codex/gpt-7", "", None, Want("codex", "gpt-7")), ("gpt-7-new", "default", None, Want("codex", "gpt-7-new")),
    ("codex", "low", None, Want("codex", "gpt-6.2-sol", "low")), ("astra", "", "codex", Want("codex", "gpt-6.3-astra")),
    ("ollama/qwen", "", None, Want("ollama", "qwen")), ("fable", "", None, Want("claude", "claude-fable-5-2")),      # they may try it again
])
def test_what_the_person_chooses(model, effort, only, want):
    assert chosen(KINDS, model, effort, only) == want


@pytest.mark.parametrize("model,effort,only", [
    ("gemini", "", None), ("", "", None), ("5", "", None), ("opus", "extreme", None), ("claude-api/claude-opus-5-6", "", None), ("ollama/llama", "", None),
    ("opus", "", "codex"), ("codex/a b", "", None), ("codex/--help", "", None), ("ollama/qwen", "high", None), ("opus", "", "nobody"),
])
def test_what_cannot_be_chosen(model, effort, only):
    with pytest.raises(WantError):
        chosen(KINDS, model, effort, only)


def test_the_person_decides_before_the_orchestrator():
    mine, all_claude, order = Want("claude", "a"), {"claude": {"on": "claude", "model": "b", "effort": "low"}}, Want("claude", "c", "high")
    assert use(CLAUDE, mine, all_claude, order) == Use("a", "", "you")
    assert use(CLAUDE, Want(), all_claude, order) == Use("b", "low", "you")
    assert use(CLAUDE, Want(), {}, order) == Use("c", "high", "orchestrator")
    assert use(CLAUDE, Want(), {}, Want("claude", "", "high")) == Use(CLAUDE.model, "high", "orchestrator")
    assert use(CODEX, mine, all_claude, order) == Use("gpt-6.2-sol")                        # its login was blocked, so another kind does it


def test_what_an_order_leaves_open_stays():
    before = Want("claude", "a", "high")
    assert Want("claude", "", "low").over(before) == Want("claude", "a", "low") and Want().over(before) == before
    assert Want("claude", "b").over(before) == Want("claude", "b") and Want("codex").over(before) == Want("codex")


def test_the_orchestrator_is_told():
    said = told(kinds([CLAUDE, CODEX], blocked=["codex-2"], refused={"claude": ["claude-opus-5-6"]}), {"claude": {"on": "claude", "model": "m", "effort": "low"}})
    claude, codex = said.splitlines()
    assert "The person chose m with low effort for all" in claude and "NOT AVAILABLE" in codex and "1 can work at the same time" in codex
    assert "claude-opus-5-6" not in told(kinds([CLAUDE], refused={"claude": ["claude-opus-5-6"]}), {})
