"""Agent CLI wiring (package C): argv/env/config generation, output parsing, and real-CLI runs.

The docker tests run the real `claude` and `codex` CLIs from the agent image against a tiny
stdlib fake provider on a throwaway bridge network, using dummy tokens only. Output fixtures in
tests/fixtures/agents/ were captured from those CLIs (claude 2.1.353, codex-cli 0.179.0).
"""
from __future__ import annotations

import json
import time
import tomllib
from pathlib import Path
from uuid import uuid4

import pytest

from swarm.agents import (
    AGENT_IMAGE,
    CLAUDE_MAX_OUTPUT_TOKENS,
    AGENTS,
    CODEX_HOME,
    SUMMARY_LIMIT,
    AgentRun,
    CliResult,
    build_run,
    parse_cli_output,
)
from swarm.money import Usage

FIXTURES = Path(__file__).resolve().parent / "fixtures" / "agents"
GATEWAY = "http://gw.internal:8787"
LEASE = "lease-token-dummy-123"
OWNER = "owner-token-dummy-456"


def api_run(agent: str, prompt: str = "fix the bug", **kw) -> AgentRun:
    args = dict(gateway_url=GATEWAY, lease_token=LEASE, owner_token=None, timeout_s=600, max_turns=50)
    args.update(kw)
    return build_run(agent, "api", prompt, "some-model", **args)


def owner_run(agent: str, **kw) -> AgentRun:
    args = dict(gateway_url=None, lease_token=None, owner_token=OWNER, timeout_s=600, max_turns=50)
    args.update(kw)
    return build_run(agent, "owner_subscription", "fix the bug", "some-model", **args)


def fixture(name: str) -> bytes:
    return (FIXTURES / name).read_bytes()


# --- build_run: validation -------------------------------------------------------------------


def test_agents_and_image_constants():
    assert AGENTS == ("claude", "codex")
    assert AGENT_IMAGE == "swarm-agent:2"


@pytest.mark.parametrize("agent", AGENTS)
def test_api_mode_requires_gateway_and_lease_and_forbids_owner_token(agent):
    with pytest.raises(ValueError):
        api_run(agent, gateway_url=None)
    with pytest.raises(ValueError):
        api_run(agent, lease_token=None)
    with pytest.raises(ValueError):
        api_run(agent, owner_token=OWNER)


@pytest.mark.parametrize("agent", AGENTS)
def test_owner_mode_requires_owner_token_and_forbids_gateway_and_lease(agent):
    with pytest.raises(ValueError):
        owner_run(agent, owner_token=None)
    with pytest.raises(ValueError):
        owner_run(agent, gateway_url=GATEWAY)
    with pytest.raises(ValueError):
        owner_run(agent, lease_token=LEASE)


def test_unknown_agent_mode_and_bad_numbers_are_rejected():
    with pytest.raises(ValueError):
        api_run("gemini")
    with pytest.raises(ValueError):
        build_run("claude", "free", "p", "m", gateway_url=GATEWAY, lease_token=LEASE,
                  owner_token=None, timeout_s=60, max_turns=5)
    with pytest.raises(ValueError):
        api_run("claude", timeout_s=0)
    with pytest.raises(ValueError):
        api_run("claude", max_turns=0)
    with pytest.raises(ValueError):
        build_run("claude", "api", "p", "", gateway_url=GATEWAY, lease_token=LEASE,
                  owner_token=None, timeout_s=60, max_turns=5)


@pytest.mark.parametrize("agent", AGENTS)
def test_prompt_must_be_nonempty_and_fit_in_one_argv_entry(agent):
    with pytest.raises(ValueError):
        api_run(agent, prompt="")
    with pytest.raises(ValueError):
        api_run(agent, prompt="x" * 200_000)
    with pytest.raises(ValueError):
        api_run(agent, prompt="a\x00b")


def test_effort_goes_to_the_cli_only_if_one_was_chosen():
    for run in (api_run, owner_run):
        argv = run("claude", effort="high").argv
        assert argv[argv.index("--effort") + 1] == "high" and argv.index("--effort") < argv.index("--")
        config = next(v for k, v in run("codex", effort="low").files.items() if k.endswith("config.toml")).decode()
        assert tomllib.loads(config)["model_reasoning_effort"] == "low"
        assert "--effort" not in run("claude").argv and "reasoning_effort" not in str(run("codex").files)


# --- build_run: claude -----------------------------------------------------------------------


def test_claude_api_run_shape():
    run = api_run("claude", prompt="--help is not a flag here")
    assert run.argv[:4] == ["timeout", "--kill-after=30", "600", "claude"]
    cli = run.argv[3:]
    assert cli[:2] == ["claude", "-p"]
    assert cli[cli.index("--output-format") + 1] == "stream-json" and "--verbose" in cli
    assert cli[cli.index("--thinking-display") + 1] == "omitted" and run.env["CLAUDE_CODE_THINKING_DISPLAY_UPDATES"] == "0"
    assert cli[cli.index("--model") + 1] == "some-model"
    assert cli[cli.index("--max-turns") + 1] == "50"
    assert "--dangerously-skip-permissions" in cli
    assert cli[-2:] == ["--", "--help is not a flag here"]  # prompt can never be read as a flag
    assert run.env["ANTHROPIC_BASE_URL"] == GATEWAY + "/anthropic"
    assert run.env["ANTHROPIC_AUTH_TOKEN"] == LEASE
    for k in ("DISABLE_AUTOUPDATER", "CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC", "DISABLE_TELEMETRY",
              "DISABLE_ERROR_REPORTING"):
        assert run.env[k] == "1"
    assert run.env["HOME"] == "/home/runner"
    assert "ANTHROPIC_API_KEY" not in run.env and "CLAUDE_CODE_OAUTH_TOKEN" not in run.env
    assert run.files == {}
    assert run.output_path.startswith("/work/") and not run.output_path.startswith("/work/repo")


def test_claude_api_run_bounds_max_output_tokens():
    """Regression: for newer models Claude Code asks for max_tokens 128k, a $1.28
    worst case per request at $10/Mtok, more than a session's hold under the seed tasks' default
    $2 cap, so every request was refused with 402. api mode bounds it like Codex's 32k default."""
    run = api_run("claude")
    assert run.env["CLAUDE_CODE_MAX_OUTPUT_TOKENS"] == str(CLAUDE_MAX_OUTPUT_TOKENS) == "32000"
    assert "CLAUDE_CODE_MAX_OUTPUT_TOKENS" not in owner_run("claude").env


def test_gateway_url_trailing_slash_is_normalised():
    assert api_run("claude", gateway_url=GATEWAY + "/").env["ANTHROPIC_BASE_URL"] == GATEWAY + "/anthropic"


def test_claude_owner_run_uses_oauth_token_and_no_gateway():
    run = owner_run("claude")
    assert run.env["CLAUDE_CODE_OAUTH_TOKEN"] == OWNER
    assert not any(k.startswith("ANTHROPIC_") for k in run.env)
    assert run.env["DISABLE_AUTOUPDATER"] == "1"
    assert run.files == {}


# --- build_run: codex ------------------------------------------------------------------------


def codex_config(run: AgentRun) -> dict:
    return tomllib.loads(run.files[f"{CODEX_HOME}/config.toml"].decode())


def test_codex_api_run_shape_and_config():
    run = api_run("codex", prompt="-x looks like a flag")
    assert run.argv[:4] == ["timeout", "--kill-after=30", "600", "codex"]
    cli = run.argv[3:]
    assert cli[:2] == ["codex", "exec"]
    for flag in ("--json", "--skip-git-repo-check", "--dangerously-bypass-approvals-and-sandbox",
                 "--strict-config"):
        assert flag in cli
    assert cli[cli.index("-m") + 1] == "some-model"
    assert cli[-2:] == ["--", "-x looks like a flag"]
    assert run.env["CODEX_HOME"] == CODEX_HOME and run.env["HOME"] == "/home/runner"
    assert run.env["SWARM_LEASE_TOKEN"] == LEASE
    assert "OPENAI_API_KEY" not in run.env and "CODEX_API_KEY" not in run.env
    cfg = codex_config(run)
    assert cfg["model"] == "some-model"
    assert cfg["model_provider"] == "swarm"
    assert cfg["check_for_update_on_startup"] is False
    assert cfg["web_search"] == "disabled"   # the gateway rejects server-side tools
    assert cfg["analytics"] == {"enabled": False} and cfg["feedback"] == {"enabled": False}
    assert cfg["model_providers"]["swarm"] == {
        "name": "swarm",
        "base_url": GATEWAY + "/openai/v1",
        "env_key": "SWARM_LEASE_TOKEN",
        "wire_api": "responses",
        "supports_websockets": False,
        "requires_openai_auth": False,
    }
    assert set(run.files) == {f"{CODEX_HOME}/config.toml"}
    assert LEASE.encode() not in run.files[f"{CODEX_HOME}/config.toml"]  # token only via env


def test_codex_owner_run_writes_auth_json_and_uses_default_provider():
    run = owner_run("codex")
    assert run.files[f"{CODEX_HOME}/auth.json"] == OWNER.encode()
    cfg = codex_config(run)
    assert "model_provider" not in cfg and "model_providers" not in cfg
    assert cfg["cli_auth_credentials_store"] == "file"
    assert "SWARM_LEASE_TOKEN" not in run.env


def test_codex_config_escapes_values():
    run = build_run("codex", "api", "p", 'we"ird\\model', gateway_url=GATEWAY, lease_token=LEASE,
                    owner_token=None, timeout_s=60, max_turns=5)
    assert codex_config(run)["model"] == 'we"ird\\model'


def test_codex_compacts_while_an_answer_still_fits():
    """The gateway allows answers of a quarter of the window, so a prompt may fill at most the rest."""
    def limits(window):
        run = build_run("codex", "api", "p", "m", gateway_url=GATEWAY, lease_token=LEASE, owner_token=None,
                        timeout_s=60, max_turns=5, context_window=window)
        cfg = codex_config(run)
        return cfg.get("model_context_window"), cfg.get("model_auto_compact_token_limit")
    assert limits(65_536) == (65_536, 65_536 - 16_384 - 4_096)
    assert limits(16_384) == (16_384, 11_264)
    assert limits(8_192) == (8_192, None)       # codex's instructions alone would be at the limit
    assert limits(None) == (None, None)


# --- parse_cli_output ------------------------------------------------------------------------


def test_parse_claude_success_fixture():
    r = parse_cli_output("claude", fixture("claude_success.json"))
    assert r == CliResult(ok=True, summary="done", usage_by_model={
        "claude-sonnet-4-5": Usage(input_tokens=100, output_tokens=20)})


def test_parse_claude_stream():
    raw = fixture("claude_stream.jsonl")
    r = parse_cli_output("claude", raw)
    assert r.ok and r.summary == "Fixed: rounding happens once."
    assert r.usage_by_model == {"claude-sonnet-4-5": Usage(400, 80, 0, 0)}
    stopped = parse_cli_output("claude", b"".join(raw.splitlines(True)[:4]))      # no result line: killed
    assert not stopped.ok and stopped.summary == "Let me look at the code."


def test_parse_claude_max_turns_fixture():
    r = parse_cli_output("claude", fixture("claude_max_turns.json"))
    assert not r.ok
    assert r.usage_by_model == {"claude-sonnet-4-5": Usage(input_tokens=200, output_tokens=40)}
    assert "error_max_turns" in r.summary


def test_parse_claude_api_error_fixture():
    r = parse_cli_output("claude", fixture("claude_api_error.json"))
    assert not r.ok and r.usage_by_model == {}
    assert "claude-sonnet-4-5" in r.summary


def test_parse_claude_cache_fields_and_multiple_models():
    doc = json.loads(fixture("claude_success.json"))
    doc["modelUsage"] = {
        "a": {"inputTokens": 1, "outputTokens": 2, "cacheReadInputTokens": 3, "cacheCreationInputTokens": 4},
        "b": {"inputTokens": 5, "outputTokens": 6},
    }
    r = parse_cli_output("claude", json.dumps(doc).encode())
    assert r.usage_by_model == {"a": Usage(1, 2, 3, 4), "b": Usage(5, 6, 0, 0)}


def test_parse_codex_success_fixture_subtracts_cached_input():
    r = parse_cli_output("codex", fixture("codex_success.jsonl"), model="gpt-5.5")
    assert r == CliResult(ok=True, summary="done", usage_by_model={
        "gpt-5.5": Usage(input_tokens=70, output_tokens=20, cache_read_tokens=30)})


def test_parse_codex_without_model_keys_usage_as_unknown():
    r = parse_cli_output("codex", fixture("codex_success.jsonl"))
    assert set(r.usage_by_model) == {"unknown"}


def test_parse_codex_sums_turns_and_takes_last_message():
    lines = fixture("codex_success.jsonl").decode().splitlines()
    second = [ln.replace('"text":"done"', '"text":"second"') for ln in lines[1:]]
    r = parse_cli_output("codex", ("\n".join(lines + second) + "\n").encode(), model="m")
    assert r.ok and r.summary == "second"
    assert r.usage_by_model == {"m": Usage(140, 40, 60, 0)}


def test_parse_codex_failed_fixture():
    r = parse_cli_output("codex", fixture("codex_failed.jsonl"), model="m")
    assert not r.ok and r.usage_by_model == {}
    assert "404" in r.summary


@pytest.mark.parametrize("agent", AGENTS)
@pytest.mark.parametrize("raw", [b"", b"not json at all", b"\xff\xfe garbage", b'{"type": "result"', b"[1,2]"])
def test_parse_garbage_is_not_ok_and_never_raises(agent, raw):
    r = parse_cli_output(agent, raw)
    assert not r.ok and r.usage_by_model == {}
    assert len(r.summary.encode()) <= SUMMARY_LIMIT


def test_parse_claude_takes_result_line_after_noise():
    raw = b"some warning on stdout\n" + fixture("claude_success.json")
    assert parse_cli_output("claude", raw).ok


def test_summary_is_truncated_on_a_character_boundary():
    doc = json.loads(fixture("claude_success.json"))
    doc["result"] = "x" + "\u00e9" * SUMMARY_LIMIT
    r = parse_cli_output("claude", json.dumps(doc).encode())
    assert len(r.summary.encode()) == SUMMARY_LIMIT - 1 and r.summary.endswith("\u00e9")


def test_parse_negative_or_bogus_usage_does_not_raise():
    doc = json.loads(fixture("claude_success.json"))
    doc["modelUsage"] = {"a": {"inputTokens": -5, "outputTokens": "x"}}
    r = parse_cli_output("claude", json.dumps(doc).encode())
    assert r.usage_by_model == {"a": Usage(0, 0, 0, 0)}


def test_parse_unknown_agent_raises():
    with pytest.raises(ValueError):
        parse_cli_output("gemini", b"{}")


# --- real CLIs in the agent image against a fake provider ------------------------------------

FAKE_SERVER = r'''
import json, sys, uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

def sse(events):
    return b"".join(f"event: {n}\ndata: {json.dumps(d)}\n\n".encode() for n, d in events)

def anthropic(body):
    mid, model = "msg_" + uuid.uuid4().hex[:12], body.get("model", "m")
    usage = {"input_tokens": 100, "output_tokens": 0, "cache_read_input_tokens": 0,
             "cache_creation_input_tokens": 0}
    return sse([
        ("message_start", {"type": "message_start", "message": {"id": mid, "type": "message",
            "role": "assistant", "model": model, "content": [], "stop_reason": None,
            "stop_sequence": None, "usage": usage}}),
        ("content_block_start", {"type": "content_block_start", "index": 0,
            "content_block": {"type": "text", "text": ""}}),
        ("content_block_delta", {"type": "content_block_delta", "index": 0,
            "delta": {"type": "text_delta", "text": "done"}}),
        ("content_block_stop", {"type": "content_block_stop", "index": 0}),
        ("message_delta", {"type": "message_delta", "delta": {"stop_reason": "end_turn",
            "stop_sequence": None}, "usage": {"output_tokens": 20}}),
        ("message_stop", {"type": "message_stop"}),
    ])

def openai(body):
    item = {"id": "msg_" + uuid.uuid4().hex[:12], "type": "message", "role": "assistant",
            "status": "completed", "content": [{"type": "output_text", "text": "done", "annotations": []}]}
    usage = {"input_tokens": 100, "input_tokens_details": {"cached_tokens": 30}, "output_tokens": 20,
             "output_tokens_details": {"reasoning_tokens": 0}, "total_tokens": 120}
    resp = {"id": "resp_" + uuid.uuid4().hex[:12], "object": "response", "status": "completed",
            "model": body.get("model", "m"), "output": [item], "usage": usage}
    return sse([
        ("response.created", {"type": "response.created", "sequence_number": 0,
            "response": dict(resp, status="in_progress", output=[], usage=None)}),
        ("response.output_item.added", {"type": "response.output_item.added", "sequence_number": 1,
            "output_index": 0, "item": dict(item, status="in_progress", content=[])}),
        ("response.output_text.delta", {"type": "response.output_text.delta", "sequence_number": 2,
            "item_id": item["id"], "output_index": 0, "content_index": 0, "delta": "done"}),
        ("response.output_item.done", {"type": "response.output_item.done", "sequence_number": 3,
            "output_index": 0, "item": item}),
        ("response.completed", {"type": "response.completed", "sequence_number": 4, "response": resp}),
    ])

class H(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    def log_message(self, *a): pass
    def handle_any(self):
        n = int(self.headers.get("content-length") or 0)
        raw = self.rfile.read(n) if n else b""
        try:
            body = json.loads(raw or b"{}")
        except ValueError:
            body = {}
        print(json.dumps({"method": self.command, "path": self.path,
                          "headers": {k.lower(): v for k, v in self.headers.items()},
                          "model": body.get("model"), "stream": body.get("stream"),
                          "has_prompt": b"PROMPT-MARKER-7" in raw}), flush=True)
        route = self.path.split("?")[0]
        if self.command == "POST" and route == "/anthropic/v1/messages" and body.get("stream"):
            status, data = 200, anthropic(body)
        elif self.command == "POST" and route == "/openai/v1/responses" and body.get("stream"):
            status, data = 200, openai(body)
        else:
            status, data = 404, b'{"error": {"type": "not_found_error", "message": "fake"}}'
        self.send_response(status)
        self.send_header("content-type", "text/event-stream" if status == 200 else "application/json")
        self.send_header("content-length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)
    do_GET = do_POST = do_PUT = do_DELETE = handle_any

ThreadingHTTPServer(("0.0.0.0", 8080), H).serve_forever()
'''

LABELS = {"swarm": "1"}


@pytest.fixture(scope="module")
def agent_image(sandbox, task_image):
    root = Path(__file__).resolve().parent.parent / "images" / "agent"
    image, _ = sandbox.client.images.build(path=str(root), tag=AGENT_IMAGE, rm=True,
                                           buildargs={"BASE_IMAGE": task_image})
    return AGENT_IMAGE


@pytest.fixture
def fake_provider(sandbox, task_image):
    """A stdlib fake provider on a fresh user-defined bridge network; yields (network, url, logs())."""
    client = sandbox.client
    suffix = uuid4().hex[:8]
    net = client.networks.create(f"swarm-pkgc-test-net-{suffix}", driver="bridge", labels=LABELS)
    name = f"swarm-pkgc-test-fake-{suffix}"
    fake = client.containers.run(task_image, ["python3", "-u", "-c", FAKE_SERVER], name=name, detach=True,
                                 labels=LABELS, network=net.name)

    def requests_seen() -> list[dict]:
        return [json.loads(ln) for ln in fake.logs(stdout=True, stderr=False).decode().splitlines()
                if ln.startswith("{")]

    try:
        deadline = time.monotonic() + 20
        while fake.exec_run(["python3", "-c", "import socket; socket.create_connection(('127.0.0.1', 8080))"]
                            ).exit_code != 0:
            assert time.monotonic() < deadline, fake.logs().decode()
            time.sleep(0.2)
        yield net.name, f"http://{name}:8080", requests_seen
    finally:
        fake.remove(force=True)
        net.remove()


def home_tar(files: dict[str, bytes]) -> bytes:
    """Tar the run's files (all under /home/runner) relative to /home/runner, owned by uid 1000."""
    from swarm.sandbox import tar_bytes

    prefix = "/home/runner/"
    assert all(p.startswith(prefix) for p in files)
    return tar_bytes({p[len(prefix):]: data for p, data in files.items()})


def run_in_agent_image(sandbox, image: str, network: str, run: AgentRun, timeout_s: int = 180) -> tuple[int, bytes]:
    """Run `run.argv` as uid 1000 in /work/repo (a uid-1000 tmpfs /work, as a session has) with stdin
    closed and stdout -> run.output_path; return (exit code, output file)."""
    client = sandbox.client
    shell = 'mkdir -p /work/repo && cd /work/repo && "$@" </dev/null >"$OUT"; code=$?; cat "$OUT"; exit $code'
    c = client.containers.create(image, ["sh", "-c", shell, "sh", *run.argv], user="1000:1000",
                                 environment={**run.env, "OUT": run.output_path}, network=network,
                                 labels=LABELS, name=f"swarm-pkgc-test-agent-{uuid4().hex[:8]}",
                                 tmpfs={"/work": "uid=1000,gid=1000,exec"})
    try:
        c.put_archive("/home/runner", home_tar(run.files)) if run.files else None
        c.start()
        code = c.wait(timeout=timeout_s)["StatusCode"]
        return code, c.logs(stdout=True, stderr=False)
    finally:
        c.remove(force=True)


@pytest.mark.docker
def test_agent_image_has_pinned_clis_and_runs_as_runner(sandbox, agent_image):
    out = sandbox.client.containers.run(
        agent_image, ["sh", "-c", "id -u; echo $HOME; claude --version; codex --version; node --version"],
        user="1000:1000", remove=True, labels=LABELS, network_disabled=True).decode().split("\n")
    labels = sandbox.client.images.get(agent_image).labels
    assert out[0] == "1000" and out[1] == "/home/runner"
    assert out[2].startswith(labels["swarm.claude-code.version"] + " ")
    assert out[3] == "codex-cli " + labels["swarm.codex.version"]
    assert out[4] == "v" + labels["swarm.node.version"]


@pytest.mark.docker
def test_real_claude_cli_talks_to_gateway_path_with_lease_token(sandbox, agent_image, fake_provider):
    network, url, seen = fake_provider
    run = build_run("claude", "api", "say done PROMPT-MARKER-7", "claude-sonnet-4-5", gateway_url=url,
                    lease_token=LEASE, owner_token=None, timeout_s=120, max_turns=3)
    code, out = run_in_agent_image(sandbox, agent_image, network, run)
    reqs = seen()
    assert reqs, "the CLI never reached the fake provider"
    first = reqs[0]
    assert (first["method"], first["path"].split("?")[0]) == ("POST", "/anthropic/v1/messages")
    assert first["headers"]["authorization"] == f"Bearer {LEASE}"
    assert "x-api-key" not in first["headers"]
    assert first["model"] == "claude-sonnet-4-5" and first["stream"] is True and first["has_prompt"]
    assert all(r["path"].startswith("/anthropic/v1/messages") for r in reqs)
    result = parse_cli_output("claude", out)
    assert code == 0, out
    assert result.ok and result.summary == "done"
    assert result.usage_by_model == {"claude-sonnet-4-5": Usage(input_tokens=100, output_tokens=20)}


@pytest.mark.docker
def test_real_codex_cli_talks_to_gateway_path_with_lease_token(sandbox, agent_image, fake_provider):
    network, url, seen = fake_provider
    run = build_run("codex", "api", "say done PROMPT-MARKER-7", "gpt-5.5", gateway_url=url,
                    lease_token=LEASE, owner_token=None, timeout_s=120, max_turns=3)
    code, out = run_in_agent_image(sandbox, agent_image, network, run)
    reqs = seen()
    assert reqs, "the CLI never reached the fake provider"
    first = reqs[0]
    assert (first["method"], first["path"]) == ("POST", "/openai/v1/responses")
    assert first["headers"]["authorization"] == f"Bearer {LEASE}"
    assert first["model"] == "gpt-5.5" and first["stream"] is True and first["has_prompt"]
    assert all(r["path"] == "/openai/v1/responses" for r in reqs)  # no websocket, no /models
    result = parse_cli_output("codex", out, model="gpt-5.5")
    assert code == 0, out
    assert result.ok and result.summary == "done"
    assert result.usage_by_model == {"gpt-5.5": Usage(input_tokens=70, output_tokens=20, cache_read_tokens=30)}
