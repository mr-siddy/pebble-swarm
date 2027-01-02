"""Agent CLIs: how to run Claude Code and Codex headless, and how to read what they print.

`build_run` only describes a run (argv, env, config files, output path); `swarm.session` starts
it in the agent image. Verified against claude 2.1.353 and codex-cli 0.179.0 (image labels
`swarm.claude-code.version`, `swarm.codex.version`) by running the real CLIs against a fake
provider (tests/test_agents.py):

* claude sends `POST {ANTHROPIC_BASE_URL}/v1/messages?beta=true` (streaming) with
  `Authorization: Bearer <ANTHROPIC_AUTH_TOKEN>` and `anthropic-version`/`anthropic-beta`.
  `--max-turns` is accepted although `claude --help` no longer lists it. `--output-format
  stream-json` (with `-p` it needs `--verbose`) prints every message as a line when it is complete, and last one
  `{"type": "result", ...}` object with per-model usage in `modelUsage`.
  `--dangerously-skip-permissions` works as uid 1000 (Claude Code refuses it as root).
* codex sends `POST {base_url}/responses` (streaming) with `Authorization: Bearer $<env_key>`;
  with `supports_websockets = false` it tries no websocket and no other endpoint. Without
  `requires_openai_auth = false` it refuses to start ("Not logged in"). CODEX_HOME must not be
  under /tmp. `codex exec --json` prints JSONL events; `turn.completed.usage` carries tokens
  (input INCLUDES cached) but no model name, so the caller passes `model` to the parser.
  Codex has no turn limit: `max_turns` only applies to claude; `timeout_s` bounds both.
* Both read stdin: run them with stdin closed (`</dev/null`), or codex waits for EOF.
* A conversation that lasts (`Talk`): claude keeps it in `~/.claude/projects/<folder>/<id>.jsonl` and goes on with
  `--resume <id>`; codex keeps it in `$CODEX_HOME/sessions/<date>/rollout-*<id>.jsonl` and goes on with
  `codex exec resume … <id>`. These files are all they need, also in a new container. Both then count the tokens of
  the whole conversation, so `parse_cli_output` subtracts those that were there `before`.
"""
from __future__ import annotations

import json
import re
from dataclasses import dataclass, field, replace
from uuid import uuid4

from swarm import skills as orchestrators
from swarm.money import Usage

AGENTS = ("claude", "codex")
AUTH_MODES = ("api", "owner_subscription")
AGENT_IMAGE = "swarm-agent:2"   # images/agent, built FROM a task image (build arg BASE_IMAGE)

HOME = "/home/runner"
CODEX_HOME = f"{HOME}/.codex"   # must not be under /tmp (codex refuses to set up its helpers there)
OUTPUT_PATHS = {"claude": "/work/cli-output.json", "codex": "/work/cli-output.jsonl"}
LOGIN_DIR = "/login"            # a subscription's login volume (swarm.logins)
LEASE_ENV = "SWARM_LEASE_TOKEN"
SUMMARY_LIMIT = 48 * 1024
MAX_PROMPT_BYTES = 120_000       # one argv entry is capped at 128 KiB by Linux (MAX_ARG_STRLEN)
# api mode: Claude Code's max_tokens per request (CLAUDE_CODE_MAX_OUTPUT_TOKENS). The gateway
# reserves max_tokens at worst case against the session's hold, and newer models default to 128k
# (about $1.28 a request at $10/Mtok output), more than a session's hold under a small cap. Same
# bound as the gateway's default for Codex (GatewayConfig.default_max_output_tokens).
CLAUDE_MAX_OUTPUT_TOKENS = 32_000
MIN_COMPACT_WINDOW = 16_384
KILL_GRACE_S = 30                # `timeout` sends SIGTERM, then SIGKILL this much later
TALK_DIR = "/work/session"       # where the CLI keeps a conversation that lasts (swarm.session saves it)
INBOX = "/work/inbox"            # what is said to it while it works
TALK_SCRIPT = "/work/talk.py"    # swarm.talk_script

QUIET_ENV = {  # no autoupdate, telemetry, error reporting or other nonessential traffic
    "DISABLE_AUTOUPDATER": "1",
    "DISABLE_TELEMETRY": "1",
    "DISABLE_ERROR_REPORTING": "1",
    "CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC": "1",
}


@dataclass(frozen=True)
class Talk:
    """A conversation that is kept, so that the agent can go on with it. `session`: the CLI's id of one it had before."""
    session: str = ""


@dataclass(frozen=True)
class AgentRun:
    argv: list[str]                 # command run inside the container (cwd /work/repo, stdin closed)
    env: dict[str, str]
    files: dict[str, bytes]         # absolute in-container path -> content (config files)
    output_path: str                # where the CLI's JSON output is written (stdout redirect target)
    links: dict[str, str] = field(default_factory=dict)   # symlinks to create: path under HOME -> target
    agent: str = ""
    model: str = ""
    session: str = ""               # the CLI's id of the conversation, if it is known already
    talks: bool = False             # it was run with a Talk: it takes messages while it works


@dataclass(frozen=True)
class CliResult:
    ok: bool
    usage_by_model: dict[str, Usage]   # for shadow usage in owner_subscription mode
    summary: str                       # final assistant message, truncated to SUMMARY_LIMIT
    session: str = ""                  # the CLI's id of the conversation
    total_by_model: dict[str, Usage] = field(default_factory=dict)     # of the whole conversation


def build_run(agent: str, auth_mode: str, prompt: str, model: str, *, gateway_url: str | None,
              lease_token: str | None, owner_token: str | None, timeout_s: int, max_turns: int,
              max_output_tokens: int = CLAUDE_MAX_OUTPUT_TOKENS, login: bool = False,
              context_window: int | None = None, talk: Talk | None = None, effort: str = "", skills: bool = False) -> AgentRun:
    """`max_output_tokens`: per request, claude in api mode only (the gateway limits codex).
    `login`: owner_subscription through the login volume at LOGIN_DIR instead of `owner_token`; the
    CLI reads and refreshes its login there, while its config and history stay in the container.
    `context_window`: for models codex does not know (api mode).
    `talk`: keep the conversation, and go on with the one it names.
    `effort`: how much the model thinks; "" is the CLI's own default.
    `skills`: it gets those of the orchestrator (swarm.skills)."""
    _check_args(agent, auth_mode, prompt, model, gateway_url, lease_token, owner_token, timeout_s, max_turns, login)
    api = auth_mode == "api"
    base = gateway_url.rstrip("/") if api else ""
    env = {"HOME": HOME, **QUIET_ENV}
    files: dict[str, bytes] = {}
    links: dict[str, str] = {}
    session, resume = talk.session if talk else "", ()
    if skills:
        files |= orchestrators.files()
    if agent == "claude":
        cli = ["claude", "-p", "--output-format", "stream-json", "--verbose", "--thinking-display", "omitted",
               "--include-partial-messages",         # only they count the output of an answer (swarm.vitals)
               "--model", model, "--max-turns", str(max_turns), "--dangerously-skip-permissions",
               *(["--effort", effort] if effort else []), *(["--plugin-dir", orchestrators.PLUGIN] if skills else [])]
        if talk:
            resume = (*cli, "--resume", "{session}", "--", "{message}")
            links[f"{HOME}/.claude/projects"] = TALK_DIR
            cli += ["--resume", session] if session else ["--session-id", session := str(uuid4())]
        cli += ["--", prompt]
        # With stream-json it would also ask for updates about the thinking: a beta the gateway refuses, and unused.
        env["CLAUDE_CODE_THINKING_DISPLAY_UPDATES"] = "0"
        if api:
            env |= {"ANTHROPIC_BASE_URL": f"{base}/anthropic", "ANTHROPIC_AUTH_TOKEN": lease_token,
                    "CLAUDE_CODE_MAX_OUTPUT_TOKENS": str(max_output_tokens)}
        elif login:
            env["CLAUDE_SECURESTORAGE_CONFIG_DIR"] = LOGIN_DIR
        else:
            env["CLAUDE_CODE_OAUTH_TOKEN"] = owner_token
    else:
        options = ["--json", "--strict-config", "--skip-git-repo-check", "--dangerously-bypass-approvals-and-sandbox", "-m", model]
        cli = ["codex", "exec", *(["resume"] if session else []), *options, *([session] if session else []), "--", prompt]
        if talk:
            resume = ("codex", "exec", "resume", *options, "{session}", "--", "{message}")
            links[f"{CODEX_HOME}/sessions"] = TALK_DIR
        env["CODEX_HOME"] = CODEX_HOME
        if skills:
            links[orchestrators.CODEX] = f"{orchestrators.PLUGIN}/skills"
        files[f"{CODEX_HOME}/config.toml"] = _codex_config(model, base if api else None, context_window, effort).encode()
        if api:
            env[LEASE_ENV] = lease_token
        elif login:
            links[f"{CODEX_HOME}/auth.json"] = f"{LOGIN_DIR}/auth.json"
        else:
            files[f"{CODEX_HOME}/auth.json"] = owner_token.encode()
    if talk:
        plan = {"inbox": INBOX, "output": OUTPUT_PATHS[agent], "session": session, "resume": resume}
        cli = ["python3", "-I", TALK_SCRIPT, json.dumps(plan), *cli]
    argv = ["timeout", f"--kill-after={KILL_GRACE_S}", str(timeout_s), *cli]
    return AgentRun(argv=argv, env=env, files=files, output_path=OUTPUT_PATHS[agent], links=links, agent=agent, model=model,
                    session=session, talks=talk is not None)


def _check_args(agent, auth_mode, prompt, model, gateway_url, lease_token, owner_token, timeout_s, max_turns,
                login=False):
    if agent not in AGENTS:
        raise ValueError(f"unknown agent {agent!r}")
    if auth_mode not in AUTH_MODES:
        raise ValueError(f"unknown auth mode {auth_mode!r}")
    if auth_mode == "api":
        if not gateway_url or not lease_token:
            raise ValueError("api mode needs gateway_url and lease_token")
        if owner_token is not None or login:
            raise ValueError("api mode must not be given an owner token")
    else:
        if bool(owner_token) == login:
            raise ValueError("owner_subscription mode needs owner_token or a login volume")
        if gateway_url is not None or lease_token is not None:
            raise ValueError("owner_subscription mode must not be given a gateway or lease token")
    if not model:
        raise ValueError("model is required")
    if not prompt or "\x00" in prompt or len(prompt.encode()) > MAX_PROMPT_BYTES:
        raise ValueError(f"prompt must be non-empty, NUL-free and at most {MAX_PROMPT_BYTES} bytes")
    if timeout_s <= 0 or max_turns <= 0:
        raise ValueError("timeout_s and max_turns must be positive")


def _toml_str(s: str) -> str:
    return json.dumps(s)   # a JSON string literal is a valid TOML basic string


def _compact_at(window: int) -> int | None:
    """When codex should summarise its history, so that a prompt and its answer fit the window together: the
    gateway allows answers of window // 4. By itself codex 0.179.0 waits for 90% of the window.

    The last window // 16 is for the newest tool outputs, which codex counts as 4 bytes a token until the next
    answer reports real numbers; it keeps about 12 kB of each, and code or digits need more tokens than that.
    None for a window so small that codex's own instructions (about 25 kB) are near the limit: it would
    summarise after every step."""
    return window - window // 4 - window // 16 if window >= MIN_COMPACT_WINDOW else None


def _codex_config(model: str, gateway_base: str | None, context_window: int | None = None, effort: str = "") -> str:
    lines = [
        f"model = {_toml_str(model)}",
        "check_for_update_on_startup = false",
        'cli_auth_credentials_store = "file"',
    ]
    if effort:
        lines.append(f"model_reasoning_effort = {_toml_str(effort)}")
    if context_window is not None:
        lines.append(f"model_context_window = {int(context_window)}")
        if (limit := _compact_at(int(context_window))) is not None:
            lines.append(f"model_auto_compact_token_limit = {limit}")
    if gateway_base is not None:
        lines.append('model_provider = "swarm"')
        # The gateway rejects server-side tools (spec §7.3a); without this codex 0.179.0 sends a
        # `web_search` tool on every request (verified against the real CLI).
        lines.append('web_search = "disabled"')
    lines += ["", "[analytics]", "enabled = false", "", "[feedback]", "enabled = false"]
    if gateway_base is not None:
        lines += [
            "",
            # The swarm runs the agents: no sub-agents or goals of codex's own. For models without
            # their own tool set (gpt-5-codex, any local model) codex 0.179.0 would also send them as
            # `namespace` tools, which the gateway refuses and other servers may not know.
            "[features]",
            "multi_agent = false",
            "goals = false",
            "",
            # The same for newer models (gpt-5.6 and later), where codex ignores `multi_agent`.
            "[agents]",
            "enabled = false",
            "",
            "[model_providers.swarm]",
            'name = "swarm"',
            f"base_url = {_toml_str(gateway_base + '/openai/v1')}",
            f"env_key = {_toml_str(LEASE_ENV)}",
            'wire_api = "responses"',
            "supports_websockets = false",
            "requires_openai_auth = false",
        ]
    return "\n".join(lines) + "\n"


# --- output parsing --------------------------------------------------------------------------


def parse_cli_output(agent: str, raw: bytes, *, model: str = "", before: dict[str, Usage] | None = None) -> CliResult:
    """Read a CLI's stdout. Never raises on bad output (returns ok=False).

    `model` names the codex usage (codex events carry no model name); ignored for claude.
    `before`: this is a conversation that lasts (`Talk`), and what it had used before; it can be empty.
    """
    if agent not in AGENTS:
        raise ValueError(f"unknown agent {agent!r}")
    text = raw.decode("utf-8", errors="replace")
    found = _parse_claude(text) if agent == "claude" else _parse_codex(text, model or "unknown", lasting=before is not None)
    if before is None:
        return found
    total = found.usage_by_model
    now = {m: used for m, u in total.items() if any(vars(used := since(u, before.get(m))).values())}
    return replace(found, usage_by_model=now, total_by_model=before | total, session=_session_of(text))


def since(total: Usage, before: Usage | None) -> Usage:
    """What was used after `before`. A total that became smaller is one that started again."""
    if before is None or any(getattr(total, k) < v for k, v in vars(before).items()):
        return total
    return Usage(**{k: getattr(total, k) - v for k, v in vars(before).items()})


def _session_of(text: str) -> str:
    for o in _json_lines(text):
        found = o.get("thread_id") if o.get("type") == "thread.started" else o.get("session_id")
        if isinstance(found, str) and _SESSION.fullmatch(found):
            return found
    return ""


_SESSION = re.compile(r"[0-9a-fA-F][0-9a-fA-F-]{7,63}")


def _json_lines(text: str):
    for line in text.splitlines():
        line = line.strip()
        if line.startswith("{"):
            try:
                obj = json.loads(line)
            except ValueError:
                continue
            if isinstance(obj, dict):
                yield obj


def _int(v) -> int:
    return v if isinstance(v, int) and not isinstance(v, bool) and v > 0 else 0


def _truncate(s: str) -> str:
    b = s.encode()
    return s if len(b) <= SUMMARY_LIMIT else b[:SUMMARY_LIMIT].decode("utf-8", errors="ignore")


def _failed(text: str) -> CliResult:
    return CliResult(ok=False, usage_by_model={}, summary=_truncate(text.strip()[-SUMMARY_LIMIT:]))


def _parse_claude(text: str) -> CliResult:
    results = [o for o in _json_lines(text) if o.get("type") == "result"]
    if not results:
        try:   # pretty-printed (multi-line) output
            whole = json.loads(text)
            results = [whole] if isinstance(whole, dict) and whole.get("type") == "result" else []
        except ValueError:
            pass
    if not results:                # stopped before it could sum up: what it said last, not raw JSON
        said = [b["text"] for o in _json_lines(text) if o.get("type") == "assistant"
                for b in ((o.get("message") or {}).get("content") or [])
                if isinstance(b, dict) and isinstance(b.get("text"), str)]
        lines = any(isinstance(o.get("type"), str) for o in _json_lines(text))
        return CliResult(False, {}, _truncate(said[-1] if said else "")) if lines else _failed(text)
    doc = results[-1]
    usage = {}
    model_usage = doc.get("modelUsage")
    if isinstance(model_usage, dict):
        for name, u in model_usage.items():
            if isinstance(u, dict):
                usage[str(name)] = Usage(_int(u.get("inputTokens")), _int(u.get("outputTokens")),
                                         _int(u.get("cacheReadInputTokens")), _int(u.get("cacheCreationInputTokens")))
    subtype = doc.get("subtype")
    ok = doc.get("is_error") is False and subtype == "success"
    result = doc.get("result")
    summary = result if isinstance(result, str) else ""
    if not ok:
        detail = [str(subtype)] + [str(e) for e in doc.get("errors") or [] if e]
        summary = f"{' '.join(detail)}: {summary}" if summary else " ".join(detail)
    return CliResult(ok=ok, usage_by_model=usage, summary=_truncate(summary))


def _parse_codex(text: str, model: str, lasting: bool = False) -> CliResult:
    """`lasting`: each run reports the tokens of the whole conversation, so the last one says it all."""
    totals = [0, 0, 0, 0]   # input (excl. cached), output, cache read, cache write
    completed = failed = False
    message, error = "", ""
    seen = False
    for ev in _json_lines(text):
        kind = ev.get("type")
        seen = seen or isinstance(kind, str)
        if kind == "turn.completed":
            completed, failed = True, False
            if lasting:
                totals = [0, 0, 0, 0]
            u = ev.get("usage") if isinstance(ev.get("usage"), dict) else {}
            cached = _int(u.get("cached_input_tokens"))
            totals[0] += max(_int(u.get("input_tokens")) - cached, 0)
            totals[1] += _int(u.get("output_tokens"))
            totals[2] += cached
            totals[3] += _int(u.get("cache_write_input_tokens"))
        elif kind == "thread.started" and lasting:       # it goes on after a message
            completed = failed = False
            error = ""
        elif kind == "turn.failed":
            failed = True
            err = ev.get("error")
            error = str(err.get("message", "")) if isinstance(err, dict) else str(err or "")
        elif kind == "error" and not error:
            error = str(ev.get("message", ""))
        elif kind == "item.completed":
            item = ev.get("item")
            if isinstance(item, dict) and item.get("type") == "agent_message" and isinstance(item.get("text"), str):
                message = item["text"]
    if not seen:
        return _failed(text)
    usage = {model: Usage(*totals)} if any(totals) else {}
    ok = completed and not failed
    summary = message if ok else (f"{error}: {message}" if message and error else error or message)
    return CliResult(ok=ok, usage_by_model=usage, summary=_truncate(summary))
