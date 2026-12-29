"""`swarm` command line. Talks HTTP to swarmd at $SWARM_API_URL (default http://127.0.0.1:8700),
except `verify`, `tasks seed` and `rates seed`, which work locally. Every API call carries
`Authorization: Bearer <token>` with the token swarmd wrote to $SWARM_HOME/api-token (default
~/.swarm, or ~/.pebble-swarm when installed), so the CLI must run as a user who can read swarmd's home.

    swarm connect claude|codex [--name N] [--api] [--model M] [--parallel N]     (a new name adds another login)
    swarm connect ollama --model M [--context N]         (makes the model ready for Codex and checks it)
    swarm connect lmstudio --model M | swarm connect endpoint --name N --base-url URL --model M
    swarm sources [--check] | swarm disconnect <name>
    swarm submit tasks/<name> [--source NAME | --source ROLE=NAME]...      (default: every source)
    swarm submit tasks/<name> --agent claude|codex [--auth api|owner_subscription] [--model M]
                 [--cap USD] [--reserve USD] [--ttl 30m] [--session-timeout 10m] [--idle-timeout 5m]
                 [--max-sessions N] [--max-turns N] [--wait]
    swarm status <job> | swarm cancel <job> | swarm result <job> | swarm verify <bundle>
    swarm experiment start tasks/* --source NAME [--trial] [--repeats N] [--cap USD] [--ttl 20m] ...
    swarm experiment list | show NAME | pause NAME | resume NAME | cancel NAME
    swarm tasks seed | swarm rates seed
"""
from __future__ import annotations

import json
import os
import subprocess
import time
from pathlib import Path
from typing import Optional
from urllib.parse import quote

import httpx
import typer

from swarm.money import format_micros

DEFAULT_API_URL = "http://127.0.0.1:8700"
TERMINAL_OK = "accepted"

app = typer.Typer(no_args_is_help=True, add_completion=False, help="Submit and inspect swarm jobs.")
tasks_app = typer.Typer(no_args_is_help=True, help="Seed task suite.")
rates_app = typer.Typer(no_args_is_help=True, help="Rate cards.")
app.add_typer(tasks_app, name="tasks")
app.add_typer(rates_app, name="rates")
experiment_app = typer.Typer(no_args_is_help=True, help="Compare the strategies on the same tasks.")
app.add_typer(experiment_app, name="experiment")

sleep = time.sleep   # tests replace these
run_command = subprocess.run
SETUP_TASK = "first-check"
LOCAL_SERVERS = {"ollama": "http://localhost:11434/v1", "lmstudio": "http://localhost:1234/v1"}


def api_url() -> str:
    from swarm import install
    from swarm.config import load_settings

    if url := os.environ.get("SWARM_API_URL"):
        return url.rstrip("/")
    inst = install.read(load_settings().home)
    return f"http://127.0.0.1:{inst.api_port}" if inst else DEFAULT_API_URL


def http_client() -> httpx.Client:
    return httpx.Client(base_url=api_url(), timeout=30.0)


def _auth_headers() -> dict[str, str]:
    """The bearer token from $SWARM_HOME/api-token; none if swarmd has not created it yet."""
    from swarm.api import read_api_token
    from swarm.config import load_settings

    token = read_api_token(load_settings().home)
    return {"Authorization": f"Bearer {token}"} if token else {}


def _call(method: str, path: str, *, ok_404: bool = False, **kwargs) -> httpx.Response:
    try:
        with http_client() as c:
            r = c.request(method, path, headers=_auth_headers(), **kwargs)
    except httpx.TransportError as e:
        typer.echo(f"error: cannot reach swarmd at {api_url()} ({type(e).__name__}). "
                   "Start it with `pebble-swarm start`, or `swarmd` in a checkout", err=True)
        raise typer.Exit(2) from None
    if r.status_code == 401:
        from swarm.api import api_token_path
        from swarm.config import load_settings

        typer.echo(f"error (401): swarmd refused the API token; the CLI reads it from "
                   f"{api_token_path(load_settings().home)} (set SWARM_HOME to swarmd's home)", err=True)
        raise typer.Exit(1)
    if r.status_code >= 400 and not (ok_404 and r.status_code == 404):
        try:
            detail = r.json().get("detail", r.text)
        except ValueError:
            detail = r.text
        typer.echo(f"error ({r.status_code}): {detail}", err=True)
        raise typer.Exit(1)
    return r


def _money(micros: int | None) -> str:
    return format_micros(int(micros or 0))


def _progress(s: dict) -> str:
    sessions = s["sessions"]
    best = s.get("best")
    parts = [f"[{s['state']}]", f"sessions {len(sessions)}"]
    if s.get("running_sessions"):
        parts.append(f"(+{s['running_sessions']} running)")
    parts.append(f"spent {_money(s['spent'])} of {_money(s['cap'])}")
    if s.get("baseline") is not None and not s["baseline"]["ok"]:
        parts.append("baseline broken")
    if best:
        parts.append(f"best {best['patch_digest'][:12]} screen={best['screen_verdict']}")
    if s.get("cancel_requested") and s["state"] != "closed":
        parts.append("cancelling")
    return " ".join(parts)


def _label(strategy: str | None, x: dict) -> str:
    """What a session was for: `branch 2`, `planner 1`, `wave 3.2`, ..."""
    lane = x.get("lane", 0) + 1
    if x.get("role") == "plan":
        return f"planner {lane}"
    return {"independent_branches": f"branch {lane}", "planning_team": "implementer",
            "adaptive_swarm": f"wave {x.get('wave', 0) + 1}.{lane}"}.get(strategy or "", "session")


def _print_status(s: dict) -> None:
    typer.echo(f"job      {s['job_id']}")
    typer.echo(f"task     {s.get('task_path')}")
    typer.echo(f"agent    {s['agent']} ({s['auth_mode']}) model {s.get('model') or 'per source'}")
    for x in s.get("sources") or []:
        roles = "" if len(x["roles"]) > 1 else f" for {x['roles'][0]} sessions"
        blocked = " (blocked: rate limit, plan limit or login)" if x["blocked"] and s["state"] != "closed" else ""
        typer.echo(f"source   {x['name']}: {x['agent']} {x['model']}{roles}{blocked}")
    typer.echo(f"strategy {s.get('strategy') or '-'}")
    state = s["state"] + (" (cancel requested)" if s.get("cancel_requested") and s["state"] != "closed" else "")
    typer.echo(f"state    {state}")
    if s["outcome"]:
        typer.echo(f"outcome  {s['outcome']}" + (f" ({s['reason']})" if s.get("reason") else ""))
    typer.echo(f"money    spent {_money(s['spent'])} of cap {_money(s['cap'])} "
               f"(reserve {_money(s['reserve_micros'])}, committed {_money(s['committed_micros'])}, "
               f"absorbed {_money(s['absorbed_micros'])})")
    typer.echo(f"deadline {s['deadline']}")
    b = s.get("baseline")
    if b is not None:
        typer.echo(f"baseline {'ok' if b['ok'] else 'BROKEN'} ({b['check_seconds']:.1f}s)")
    typer.echo(f"sessions {len(s['sessions'])} finished, {s.get('running_sessions', 0)} running")
    for i, x in enumerate(s["sessions"], 1):
        patch = (x["patch_digest"] or "-")[:12]
        typer.echo(f"  {i}. {x.get('name') or '-':<9} {_label(s.get('strategy'), x):<12} {x.get('source') or '-':<12} {x['ended_by']:<10} patch {patch:<12} screen {x['screen_verdict'] or '-':<16} "
                   f"cost {_money(x['cost_micros'])}" + (" LOST" if x["lost"] and x["ended_by"] != "superseded" else ""))
    paid = {x["name"] for x in s.get("sources") or [] if x.get("kind") == "api"}
    if s["outcome"] == "no_candidate" and any(x.get("source") in paid and not x["cost_micros"] for x in s["sessions"]):
        typer.echo("hint     some agents never got an answer they paid for. If the cap was small, each agent's share may "
                   "have been too little for one request: try a higher --cap or fewer agents (--max-sessions)")
    best = s.get("best")
    if best:
        typer.echo(f"best     {best['patch_digest']} (screen {best['screen_verdict']})")
    if s.get("task_error"):
        typer.echo(f"warning  task folder unreadable: {s['task_error']}")


def _print_result(res: dict) -> None:
    typer.echo(f"outcome  {res['outcome']}" + (f" ({res['reason']})" if res.get("reason") else ""))
    receipt = res.get("receipt")
    if receipt:
        p = receipt["payload"]
        usage = p.get("usage", {}).get("real", {})
        typer.echo(f"verdict  {p.get('verdict') or '-'}")
        typer.echo(f"charged  {_money(usage.get('charged_micros'))}")
        if p.get("candidate_patch_digest"):
            typer.echo(f"patch    {p['candidate_patch_digest']}")
    typer.echo(f"bundle   {res.get('bundle_path') or '(missing)'}")
    if res.get("bundle_path"):
        typer.echo(f"verify   {_say()} verify {res['bundle_path']}")


def _task_path(path: Path) -> str:
    """Absolute. In the app, a path that is no usable task here may be one of the home's example tasks: a
    checkout has the same folders, but without their projects until `tasks seed`."""
    from swarm.config import is_app, load_settings

    path = path.expanduser()
    if is_app() and not path.is_absolute():
        unusable = not path.exists() or (path.parent.name == "tasks" and (path / "source").is_dir()
                                         and not (path / "repo").exists())
        if unusable and (example := load_settings().home / path).exists():
            path = example
    return str(path.resolve())


@app.command()
def submit(
    task: Path = typer.Argument(..., help="Task folder (contains task.toml)."),
    source: Optional[list[str]] = typer.Option(
        None, "--source", help="Connected source to use, or ROLE=NAME (role plan or work). Repeatable. "
                               "Default: every connected source."),
    agent: Optional[str] = typer.Option(None, "--agent", help="claude | codex, instead of connected sources."),
    auth: Optional[str] = typer.Option(None, "--auth", help="With --agent: api (default) | owner_subscription"),
    strategy: Optional[str] = typer.Option(
        None, "--strategy", help="restarted_solo (default) | independent_branches | planning_team | adaptive_swarm"),
    model: Optional[str] = typer.Option(None, "--model", help="Default: the rate file's model for the agent."),
    cap: Optional[str] = typer.Option(None, "--cap", help="Spending cap in USD (default: from task.toml; max $50)."),
    reserve: Optional[str] = typer.Option(
        None, "--reserve", help="Grading reserve in USD, held back from the cap for the final grade (default $0.50)."),
    ttl: Optional[str] = typer.Option(None, "--ttl", help="Time to live, e.g. 30m (default: from task.toml; max 7 days)."),
    session_timeout: Optional[str] = typer.Option(
        None, "--session-timeout",
        help="Wall-time limit per agent session, e.g. 10m (default: from task.toml; at most the ttl and 2h)."),
    idle_timeout: Optional[str] = typer.Option(
        None, "--idle-timeout", help="End a session after this long without progress, e.g. 5m "
                                     "(default 10m; at most the session timeout)."),
    max_sessions: Optional[int] = typer.Option(
        None, "--max-sessions", help="Most agent sessions for the job (default: from task.toml, more for swarm strategies; max 50)."),
    max_turns: Optional[int] = typer.Option(
        None, "--max-turns", help="Most turns per Claude Code session (default 200; max 500)."),
    key: Optional[str] = typer.Option(None, "--key", help="Idempotency key (resubmitting it is safe)."),
    wait: bool = typer.Option(False, "--wait", help="Wait for the outcome; exit 0 only if accepted."),
    poll: float = typer.Option(5.0, "--poll", help="Seconds between status checks with --wait."),
) -> None:
    """Submit a job."""
    body = {"task_path": _task_path(task)}
    for name, value in (("agent", agent), ("auth_mode", auth), ("sources", source or None), ("strategy", strategy), ("model", model), ("cap_usd", cap), ("ttl", ttl), ("reserve_usd", reserve),
                        ("session_timeout", session_timeout), ("idle_timeout", idle_timeout),
                        ("max_sessions", max_sessions), ("max_turns", max_turns), ("idempotency_key", key)):
        if value is not None:
            body[name] = value
    out = _call("POST", "/jobs", json=body).json()
    job_id = out["job_id"]
    typer.echo(f"job {job_id} {'submitted' if out['created'] else 'already exists (same key)'}")
    if wait:
        raise typer.Exit(_wait(job_id, poll))


def _wait(job_id: str, poll: float) -> int:
    last = None
    try:
        while True:
            s = _call("GET", f"/jobs/{job_id}").json()
            line = _progress(s)
            if line != last:
                typer.echo(line)
                last = line
            if s["state"] == "closed":
                break
            sleep(poll)
    except KeyboardInterrupt:
        typer.echo(f"\nstopped waiting; the job keeps running. `{_say()} status {job_id}`", err=True)
        return 130
    res = _call("GET", f"/jobs/{job_id}/result").json()
    _print_result(res)
    return 0 if res["outcome"] == TERMINAL_OK else 1


@app.command()
def connect(
    target: str = typer.Argument(..., help="claude | codex | ollama | lmstudio | endpoint"),
    api: bool = typer.Option(False, "--api", help="claude/codex: use the API key in swarmd's environment "
                                                  "instead of your subscription."),
    model: Optional[str] = typer.Option(None, "--model", help="Default for claude/codex: the rate file's model."),
    name: Optional[str] = typer.Option(None, "--name", help="Name of the source (default: from the target; "
                                                                "for Ollama, from the model)."),
    parallel: Optional[int] = typer.Option(
        None, "--parallel", help="Most sessions at once (default: no limit; Codex subscription and endpoint 1). "
                                       "A Codex subscription always runs 1."),
    base_url: Optional[str] = typer.Option(None, "--base-url", help="Endpoint URL up to /v1."),
    key_env: Optional[str] = typer.Option(
        None, "--key-env", help="Name of the variable in swarmd's environment that holds the endpoint's key."),
    context: Optional[int] = typer.Option(None, "--context", help="Endpoint: the model's context window in tokens."),
    input_price: Optional[str] = typer.Option(None, "--input-price", help="Endpoint: USD per million input tokens."),
    output_price: Optional[str] = typer.Option(None, "--output-price", help="Endpoint: USD per million output tokens."),
) -> None:
    """Connect compute the swarm may use: a subscription, an API key or a model server."""
    if target in ("claude", "codex"):
        body = {"kind": "api" if api else "subscription", "agent": target}
        if not api:
            _login(target, name)
    elif target in (*LOCAL_SERVERS, "endpoint"):
        if api:
            _fail("--api goes with claude or codex")
        body = {"kind": "endpoint", "agent": "codex", "name": target if target != "endpoint" else None,
                "base_url": LOCAL_SERVERS.get(target)}
    else:
        _fail(f"cannot connect {target!r}: use claude, codex, {', '.join(LOCAL_SERVERS)} or endpoint")
    prepared = target == "ollama" and base_url is None
    if prepared:
        name, model, base_url, context = _prepare_ollama(model, context, name)
    given = {"name": name, "model": model, "max_parallel": parallel, "base_url": base_url, "key_env": key_env,
             "context_window": context, "input_usd_per_mtok": input_price, "output_usd_per_mtok": output_price}
    body |= {k: v for k, v in given.items() if v is not None}
    s = _call("POST", "/sources", json={k: v for k, v in body.items() if v is not None}).json()
    typer.echo(f"connected {s['name']}: {s['agent']} with model {s['model']}, {_at_once(s)}")
    if s["kind"] == "subscription":
        typer.echo("note: these agents have internet access and can read this login; use it only with code you trust")
        typer.echo(f"to add another {s['agent']} login: `{_say()} connect {s['agent']} --name NAME`")
    if not s["key_loaded"]:
        typer.echo(f"note: set {s['key_env']} in swarmd's environment and restart swarmd before using it")
    if s["kind"] == "endpoint" and not s["key_env"] and not prepared:
        _probe(s)


def _say() -> str:
    """How this home's commands start: `pebble-swarm`, or in a checkout `uv run ...`."""
    from swarm.config import command, load_settings

    return command(load_settings().home)


def _at_once(s: dict) -> str:
    return f"up to {s['max_parallel']} at once" if s["max_parallel"] else "any number at once"


def _free_model_hint() -> str:
    """How to get a free local model. A plain checkout's swarmd has no `setup`: that is another app, with its own home."""
    say = _say()
    return ("`ollama pull TAG`, then `uv run swarm connect ollama --model TAG`" if say == "uv run swarm"
            else f"`{say} setup`")


def _in_use(name: str) -> str | None:
    """An unfinished job that uses this source."""
    unfinished = [j["job_id"] for j in _call("GET", "/jobs").json()["jobs"] if j["state"] != "closed"]
    return next((j for j in unfinished
                 if any(s["name"] == name for s in _call("GET", f"/jobs/{j}").json()["sources"])), None)


def _prepare_ollama(tag: str | None, context: int | None, name: str | None) -> tuple[str, str, str, int]:
    """Ollama on this computer: the name, model, base URL and context to connect, once the model has shown it can work."""
    from swarm import models, ollama, sources

    if not tag:
        _fail("say which model with --model, by its Ollama name, e.g. gpt-oss:20b (`ollama list` shows yours). "
              f"To get one: {_free_model_hint()}")
    if context is not None and context < sources.MIN_CONTEXT:
        _fail(f"the context window must be at least {sources.MIN_CONTEXT} tokens")
    # what swarmd would refuse shows now: preparing takes minutes
    rows, here = _call("GET", "/sources").json()["sources"], sources.container_url(f"{ollama.url()}/v1")
    if not name:        # the source that has this model already, or a new one
        same = (s["name"] for s in rows if s["model"] == ollama.derived_name(tag, context or ollama.CONTEXT)
                and s["base_url"] and sources.container_url(s["base_url"]) == here)
        listed = models.ours(tag)
        name = next(same, None) or models.source_name(listed.tag if listed else tag)
    old = next((s for s in rows if s["name"] == name), None)
    if old and old["kind"] != "endpoint":
        _fail(f"a source named {name} already exists; choose another name with --name")
    if old and (job := _in_use(name)):
        _fail(f"source {name} is used by job {job}, which has not finished. Wait for it, or choose another name with "
              "--name")
    try:
        ready, url = ollama.prepare(tag, context or ollama.CONTEXT, typer.echo), ollama.url()
    except ollama.OllamaError as e:
        _fail(str(e))
    typer.echo(f"note: {tag}: {models.tested(tag) or 'not tested by us, so it may solve few tasks or none'}")
    if warning := models.gpu_warning(ready):
        typer.echo(f"warning: {warning}")
    return name, ready.model, f"{url}/v1", ready.context


def _fail(message: str) -> None:
    typer.echo(f"error: {message}", err=True)
    raise typer.Exit(1)


def _login(agent: str, name: str | None) -> None:
    """The CLI's own login, in a container attached to this terminal."""
    from swarm import logins

    info = _call("GET", f"/logins/{agent}", params={"name": name} if name else {}).json()
    volume, image = info["volume"], info["image"]
    typer.echo(f"Signing in to {agent}" + (f" as {info['name']}" if info["name"] != agent else "") + f". The login stays in the Docker volume {volume} on this machine.")
    for argv in (logins.prepare_argv(volume, image), logins.login_argv(agent, volume, image)):
        try:
            code = run_command(argv).returncode
        except OSError as e:
            _fail(f"cannot run docker: {e}")
        if code != 0:
            _fail(f"{agent} login did not finish (exit {code}); nothing was connected")


def _probe(s: dict) -> None:
    """Warn if a keyless endpoint does not answer or does not list the model."""
    try:
        r = httpx.get(f"{s['base_url']}/models", timeout=3.0)
        r.raise_for_status()
        names = {m.get("id") for m in r.json().get("data", [])}
    except (httpx.HTTPError, ValueError, AttributeError):
        typer.echo(f"warning: {s['base_url']} does not answer yet; start the server before submitting a job")
        return
    if s["model"] not in names:
        typer.echo(f"warning: the server does not list the model {s['model']!r}")


@app.command("sources")
def list_sources(check: bool = typer.Option(False, "--check", help="Also ask each subscription's CLI if it is signed in.")
                 ) -> None:
    """List connected sources."""
    rows = _call("GET", "/sources").json()["sources"]
    if not rows:
        typer.echo(f"nothing connected; try `{_say()} connect claude` or `codex`, or for a free local model {_free_model_hint()}")
    for s in rows:
        state = f"blocked until {s['blocked_until']}" if s["blocked_until"] else "ready"
        if not s["key_loaded"]:
            state = "needs its API key in swarmd's environment"
        if check and s["kind"] == "subscription" and not _call("POST", f"/sources/{s['name']}/check").json()["logged_in"]:
            state = f"not signed in; run `{_say()} connect {s['agent']} --name {s['name']}`"
        typer.echo(f"{s['name']:<16} {s['kind']:<12} {s['agent']:<6} {s['model']:<24} "
                   f"{_at_once(s)}   {state}")


@app.command()
def disconnect(name: str = typer.Argument(..., help="Source name.")) -> None:
    """Remove a source; for a subscription, also delete its login from this machine."""
    from swarm import logins

    before = _call("GET", "/sources").json()["sources"]
    volume = _call("DELETE", f"/sources/{name}").json()["login_volume"]
    typer.echo(f"disconnected {name}")
    for s in before:
        if s["name"] == name and not any(o["model"] == s["model"] for o in before if o is not s):
            _tell_disk_space(s)
    if volume:
        try:
            ok = run_command(logins.remove_argv(volume), stdout=subprocess.DEVNULL).returncode == 0
        except OSError:
            ok = False
        if not ok:
            _fail(f"the login is still in the Docker volume {volume}; remove it with "
                  f"`docker volume rm {volume}` once no container uses it")
        typer.echo("its login was deleted from this machine; to revoke it as well, use the provider's website")


def _tell_disk_space(s: dict) -> None:
    """A model that `prepare` made shares its files with the original: they go when both are removed."""
    from swarm import ollama

    if s["kind"] != "endpoint" or not ollama.made_by_us(s["model"]):
        return
    context = s["context_window"] or ollama.CONTEXT
    try:
        original = next((m.name for m in ollama.installed() if ollama.derived_name(m.name, context) == s["model"]), None)
    except ollama.OllamaError:
        original = None
    typer.echo(f"its model is still on this computer; to free the disk space: `ollama rm {s['model']}"
               + (f" {original}`" if original else "`, and the same for the model it was made from (see `ollama list`)"))


@app.command()
def ui(url: str = typer.Option("", "--url", help="Address of the web UI, if swarmd does not serve it (npm run dev)."),
       open_browser: bool = typer.Option(True, "--open/--no-open", help="Open it in the browser.")) -> None:
    """Open the web UI, signed in. The link works once, for a minute."""
    code = _call("POST", "/ui/codes").json()["code"]
    link = f"{(url or api_url()).rstrip('/')}/#connect={code}"
    typer.echo(link)
    if open_browser:
        typer.launch(link)


@app.command()
def status(job: str = typer.Argument(..., help="Job id.")) -> None:
    """Show a job's state, money and sessions."""
    _print_status(_call("GET", f"/jobs/{job}").json())


@app.command()
def cancel(job: str = typer.Argument(..., help="Job id.")) -> None:
    """Cancel a job: running sessions are stopped and the job is settled with outcome `cancelled`."""
    out = _call("POST", f"/jobs/{job}/cancel").json()
    typer.echo(f"cancel requested for job {job} (state {out['state']}); `{_say()} status {job}` to follow")


@app.command()
def result(job: str = typer.Argument(..., help="Job id."),
           as_json: bool = typer.Option(False, "--json", help="Print the signed receipt as JSON.")) -> None:
    """Show a closed job's outcome and result bundle."""
    r = _call("GET", f"/jobs/{job}/result", ok_404=True)
    if r.status_code == 404:
        typer.echo(r.json().get("detail", "no result yet"), err=True)
        raise typer.Exit(1)
    res = r.json()
    if as_json:
        typer.echo(json.dumps(res, indent=2, sort_keys=True))
    else:
        _print_result(res)


@app.command()
def verify(bundle: Path = typer.Argument(..., help="Result bundle directory."),
           public_key: Optional[str] = typer.Option(
               None, "--public-key", help="Trusted signer (base64); default: this machine's swarmd key.")) -> None:
    """Verify a result bundle's signature and file digests (offline). A bundle at
    $SWARM_HOME/results/<job id> must also be signed for that job id."""
    from swarm.config import load_settings
    from swarm.receipts import load_or_create_key, public_key_b64, verify_bundle

    home = load_settings().home
    if public_key is None:
        public_key = public_key_b64(load_or_create_key(home))
    problems = verify_bundle(bundle, public_key=public_key, job_id=_bundle_job_id(bundle, home))
    if problems:
        for p in problems:
            typer.echo(f"FAIL {p}")
        raise typer.Exit(1)
    typer.echo(f"OK {bundle}: signature by {public_key} and every file digest check out")


def _bundle_job_id(bundle: Path, home: Path) -> str | None:
    """The job id a bundle must be signed for: its directory name, when that is a UUID and the
    directory sits directly under <home>/results/ (where swarmd writes bundles)."""
    from uuid import UUID

    try:
        b = bundle.expanduser().resolve()
        if b.parent != (home.expanduser() / "results").resolve():
            return None
        return str(UUID(b.name))
    except (ValueError, OSError):
        return None


TRIAL_NOTE = "TRIAL on a subscription: costs are estimates; do not combine with API results"


def _minutes(seconds: float | None) -> str:
    return "-" if seconds is None else f"{seconds / 60:.1f} min"


@experiment_app.command("start")
def experiment_start(
    tasks: list[Path] = typer.Argument(..., help="Task folders, e.g. tasks/*"),
    source: str = typer.Option(..., "--source", help="The one connected source every run uses."),
    trial: bool = typer.Option(False, "--trial", help="Run on a subscription; the results are labelled as a trial."),
    name: Optional[str] = typer.Option(None, "--name", help="Default: the mode and the time."),
    strategy: Optional[list[str]] = typer.Option(None, "--strategy", help="Repeatable. Default: all four."),
    repeats: int = typer.Option(1, "--repeats", help="Runs of each task with each strategy."),
    cap: Optional[str] = typer.Option(None, "--cap", help="Cap per run in USD (default: each task's own)."),
    reserve: Optional[str] = typer.Option(None, "--reserve", help="Grading reserve per run in USD."),
    ttl: Optional[str] = typer.Option(None, "--ttl", help="Time limit per run (default: each task's own)."),
    session_timeout: Optional[str] = typer.Option(None, "--session-timeout"),
    idle_timeout: Optional[str] = typer.Option(None, "--idle-timeout"),
    max_sessions: Optional[int] = typer.Option(
        None, "--max-sessions", help="Most sessions per run, the same for every strategy."),
    max_turns: Optional[int] = typer.Option(None, "--max-turns"),
    order_seed: Optional[int] = typer.Option(None, "--order-seed", help="Repeat an earlier experiment's order."),
    yes: bool = typer.Option(False, "--yes", help="Do not ask before starting."),
) -> None:
    """Plan an experiment, show what it can cost, and start it once you agree."""
    mode = "trial" if trial else "api"
    folders = [Path(_task_path(t)) for t in tasks]
    if len(folders) > 1 and any(f.name == SETUP_TASK for f in folders):     # in tasks/*; it would flatter every result
        folders = [f for f in folders if f.name != SETUP_TASK]
        typer.echo(f"note: {SETUP_TASK} is left out: it only checks that a model works")
    body = {"name": name or f"{mode}-{time.strftime('%Y%m%d-%H%M%S')}", "mode": mode, "source": source,
            "task_paths": [str(t) for t in folders if t.is_dir() or not t.exists()], "repeats": repeats}
    for field, value in (("strategies", strategy or None), ("cap_usd", cap), ("reserve_usd", reserve), ("ttl", ttl),
                         ("session_timeout", session_timeout), ("idle_timeout", idle_timeout),
                         ("max_sessions", max_sessions), ("max_turns", max_turns), ("order_seed", order_seed)):
        if value is not None:
            body[field] = value
    p = _call("POST", "/experiments", json=body | {"dry_run": True}).json()
    typer.echo(f"experiment {p['name']}: {len(p['tasks'])} tasks x {len(p['strategies'])} strategies x "
               f"{p['repeats']} = {p['runs']} runs, one at a time, on {p['source']} ({p['model']})")
    typer.echo(f"time       at most {p['longest_s'] / 3600:.1f} h; up to {p['max_sessions']} sessions per run")
    if trial:
        typer.echo("cost       uses your subscription's allowance; nothing is charged per run")
        typer.echo(TRIAL_NOTE)
    else:
        typer.echo(f"cost       at most {_money(p['cap_total_micros'])} (the runs' caps added up; repeated runs are extra)")
    if not yes and not typer.confirm("Start it?"):
        raise typer.Exit(1)
    out = _call("POST", "/experiments", json=body | {"order_seed": p["order_seed"]}).json()
    typer.echo(f"started {out['name']}; `{_say()} experiment show {out['name']}` to follow")


@experiment_app.command("list")
def experiment_list() -> None:
    """List experiments, newest first."""
    for e in _call("GET", "/experiments").json()["experiments"]:
        typer.echo(f"{e['name']:<28} {e['mode']:<6} {e['state']:<10} {e['counted_runs']}/{e['total_runs']} runs"
                   + (f"   {e['pause_reason']}" if e["pause_reason"] else ""))


@experiment_app.command("show")
def experiment_show(name: str = typer.Argument(..., help="Name or id."),
                    as_json: bool = typer.Option(False, "--json", help="Everything, as JSON.")) -> None:
    """Progress and results."""
    e = _call("GET", f"/experiments/{quote(name, safe='')}").json()
    if as_json:
        typer.echo(json.dumps(e, indent=2))
        return
    report, est = e["report"], "~" if e["cost_is_estimate"] else ""
    typer.echo(f"{e['name']}: {e['state']}" + (f" ({e['pause_reason']})" if e["pause_reason"] else "")
               + f", {e['counted_runs']} of {e['total_runs']} runs, {e['source']} ({e['model']}), "
               f"{est}{_money(e['cost_micros'])} so far")
    if e["mode"] == "trial":
        typer.echo(TRIAL_NOTE)
    if e["state"] == "paused":
        typer.echo(f"`{_say()} experiment resume {e['name']}` to go on")
    for r in e["runs"]:
        if r["state"] == "running":
            typer.echo(f"now: {r['task']} with {r['strategy']}, job {r['tries'][-1]['job_id']}")
    typer.echo(f"\n{'strategy':<22} {'accepted':<10} {'cost':<12} {'per accepted':<14} {'median time':<12}")
    for s in report["strategies"]:
        per = "-" if s["cost_per_accepted_micros"] is None else est + _money(s["cost_per_accepted_micros"])
        typer.echo(f"{s['strategy']:<22} {str(s['accepted']) + '/' + str(s['runs']):<10} "
                   f"{est + _money(s['cost_micros']):<12} {per:<14} {_minutes(s['median_s']):<12}")
    typer.echo("\naccepted within a share of the time limit / of the cap")
    for s in report["strategies"]:
        typer.echo(f"{s['strategy']:<22} " + "   ".join(
            f"{w['share']:.0%}: {w['time']} / {w['spend']}" for w in s["accepted_within"]))
    typer.echo(f"\ncompared with {report['reference']}, 95% intervals over tasks")
    for c in report["comparisons"]:
        typer.echo(f"{c['strategy']:<22} accepted {_range(c['accepted_difference'], '{:+.0%}')}: {c['acceptance']}; "
                   f"cost per accepted {_range(c['cost_ratio'], 'x{:.2f}')}: {c['cost']}")
    for line in report["notes"]:
        typer.echo(f"note: {line}")


def _range(x: dict, form: str) -> str:
    def f(v: float | None) -> str:
        return "?" if v is None else form.format(v)

    return f"{f(x['value'])} [{f(x['low'])} to {f(x['high'])}]"


def _change_experiment(name: str, action: str) -> None:
    out = _call("POST", f"/experiments/{quote(name, safe='')}/{action}").json()
    typer.echo(f"{name}: {out['state']}")


@experiment_app.command("pause")
def experiment_pause(name: str = typer.Argument(..., help="Name or id.")) -> None:
    """Start no more runs; the one in progress finishes and counts."""
    _change_experiment(name, "pause")


@experiment_app.command("resume")
def experiment_resume(name: str = typer.Argument(..., help="Name or id.")) -> None:
    """Go on with a paused experiment."""
    _change_experiment(name, "resume")


@experiment_app.command("cancel")
def experiment_cancel(name: str = typer.Argument(..., help="Name or id.")) -> None:
    """Stop for good, cancelling the run in progress. Finished runs stay in the report."""
    _change_experiment(name, "cancel")


@tasks_app.command("seed")
def tasks_seed(root: Optional[Path] = typer.Option(
        None, "--root", help="Folder holding the seed tasks (default: tasks in the app's home, or here in a "
                             "checkout).")) -> None:
    """Materialize the seed tasks' repositories (deterministic)."""
    from swarm.config import is_app, load_settings

    try:
        from swarm.seedtasks import materialize_all
    except ImportError:
        typer.echo("error: the seed task suite (swarm.seedtasks) is not installed in this build", err=True)
        raise typer.Exit(1) from None
    if root is None:
        root = load_settings().home / "tasks" if is_app() else Path("tasks")
    for path in materialize_all(root):
        typer.echo(f"ready {path}")


@rates_app.command("seed")
def rates_seed(file: Optional[Path] = typer.Option(
        None, "--file", help="Rate file (default: $SWARM_RATE_FILE or rates/2026-12-23.2.toml).")) -> None:
    """Load a rate file into the database. A version is immutable once seeded: to change prices,
    give the file a new version. Prices must be checked before real use."""
    import psycopg

    from swarm import db
    from swarm.config import load_settings
    from swarm.metering import RateConflict
    from swarm.rates import RateFileError, load_rate_file, seed

    try:
        rf = load_rate_file(file)
    except RateFileError as e:
        typer.echo(f"error: {e}", err=True)
        raise typer.Exit(1) from None
    try:
        conn = db.connect(load_settings().database_url)
    except psycopg.OperationalError:
        _fail("cannot reach the database. Start it with `pebble-swarm start`, or `docker compose up -d` in a checkout")
    with conn:
        db.apply_schema(conn)
        try:
            n = seed(conn, rf)
        except RateConflict as e:
            typer.echo(f"error: {e}", err=True)
            raise typer.Exit(1) from None
    typer.echo(f"seeded {n} rates as version {rf.version} from {rf.path}")
    for (supplier, model), rate in sorted(rf.rates.items()):
        typer.echo(f"  {supplier:<9} {model:<22} in {_money(rate.input_per_mtok)} out {_money(rate.output_per_mtok)}"
                   f" per Mtok")
    typer.echo("note: prices change; check these against the providers' pricing pages before real use")


def run(commands: typer.Typer) -> None:
    from swarm.install import InstallError

    try:
        commands()
    except InstallError as e:       # most commands read the install's settings
        typer.echo(f"error: {e}", err=True)
        raise SystemExit(1) from None


def main() -> None:
    run(app)


if __name__ == "__main__":
    main()
