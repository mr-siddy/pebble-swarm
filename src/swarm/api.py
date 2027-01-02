"""Local HTTP API of swarmd (spec §3, §6 step 1, §9.5). swarmd binds it to 127.0.0.1 only.

GET  /jobs                 every job in brief, newest first
POST /jobs                 submit (validated before anything is created; idempotent per key)
GET  /jobs/{id}            status: state, outcome, money, sessions, best candidate
POST /jobs/{id}/cancel     ask the runner to cancel (it fences, kills and settles)
GET  /jobs/{id}/result     404 until the job is closed; then the bundle path and signed receipt
GET  /sources              connected sources, and what `swarm connect` needs to log a CLI in
POST /sources              connect one (a subscription must already be logged in)
GET  /local-models         the models Ollama has on this computer (swarm.models)
GET  /models               what agents can be with the connected sources: kinds, models, effort levels (swarm.crew)
POST /chats/{id}/model     choose the model of the orchestrator, of a kind of agents or of one agent
POST /local-models/connect begin to make one ready and connect it (202); GET says how it goes (swarm.connecting)
DELETE /sources/{name}     disconnect it (409 while an unfinished job uses it)
GET  /jobs/{id}/detail     one job in full, for the web UI (swarm.detail)
GET  /jobs/{id}/patches/{digest}  a patch the job produced, as text
GET  /jobs/{id}/shots/{digest}    a picture of its result, taken by the grader (swarm.card)
POST /experiments          plan and start an experiment (dry_run: only plan it)
GET  /experiments          every experiment in brief
GET  /experiments/{id}     one with its runs and report
POST /experiments/{id}/pause | resume | cancel
GET  /jobs/{id}/patches/{digest}/file?path=  a file of the project with that patch applied, as text
GET  /jobs/{id}/patches/{digest}/project.zip  the whole project with that patch applied
GET  /chats                the projects' swarms, latest first (swarm.chats)
POST /chats                the first message to one, with its folder if any; a folder's swarm that exists gets the message.
                          `crew`, here or with a later message: the agents, named by the person (swarm.crew.Mate)
GET  /chats/{id}           what was said to it, and what became of each message
POST /chats/{id}/messages  the next message: it starts a round, is told to an agent that works, or waits
DELETE /chats/{id}/messages/{mid}  take back one that waits
POST /chats/{id}/folder    look at the folder now: the person took a result, or took one back (`applied`, `undone`: those jobs)
GET  /chats/{id}/documents the designs and plans with all their versions, and the folder they are kept in
GET  /chats/{id}/documents/{version}?path=...  one as it was in that version
POST /chats/{id}/fresh     start anew: new agents that know nothing of what was said
GET  /agents/{id}          one agent of a project: its turns, what it did in them, and what was said to it
GET  /agents/{id}/files?path=  while it works: the files it has changed so far, and one of them in full (swarm.peek)
GET  /tasks                task folders that can be submitted
POST /ui/codes, /ui/session  sign a browser in (swarm.webui)
GET  / and /assets/*       the web UI
GET  /healthz              whether it runs, and its version

Access control (the API is for the owner of this machine, on loopback, but a browser on the
same machine can reach loopback too: cross-site requests and DNS rebinding):
  - Host must be 127.0.0.1:<port>, localhost:<port> or [::1]:<port>, else 421 (DNS rebinding).
  - A request carrying an Origin header must come from a loopback origin on <port>, else 403.
  - A request with a body must say Content-Type: application/json, else 415.
  - Every endpoint but /healthz, the UI's static files and POST /ui/session (which takes a
    one-time code) needs `Authorization: Bearer <token>` (else 401): the API token, or a browser
    session's token (every endpoint but /ui/codes). swarmd creates
    the token at <home>/api-token (32 random bytes, urlsafe base64; file 0600, home 0700) on
    first start; the CLI reads it from $SWARM_HOME. Compared in constant time.

Several people (swarm.people): with SWARM_PEOPLE set, the holder of the API token can say for whom a request is, with
`X-Swarm-Person`. A route that gives its function `person` answers for them, with what is theirs; what is not answers 404. Every
other route is only for the one who runs swarmd, and answers 404 to a request for somebody else. A browser session cannot say it.

Bounds (Limits; defaults overridable via SWARM_MAX_CAP_USD, SWARM_MAX_TTL, SWARM_MAX_SESSION_TIMEOUT,
SWARM_MAX_SESSIONS, SWARM_MAX_TURNS): cap <= $50 and above the reserve, ttl <= 7 days,
session_timeout <= ttl and <= 2 h, idle_timeout <= session_timeout, max_sessions <= 50,
max_turns <= 500. They apply to the effective values (task.toml defaults included).

Task roots. If SWARM_TASK_ROOTS is set (colon-separated directories), task_path must resolve
(realpath, so a symlink cannot escape) under one of them. Unset: any absolute task folder the
swarmd user can read is accepted, so anyone holding the API token can make swarmd read it.

Hidden tests of what was asked for (swarm.proof) never leave through a patch, file, result or list. Only the steps of the turn that
wrote them, in /jobs/{id}/detail, show them to the person. The verdict of a result that fails one is `rejected:proof`.

Every request opens its own short-lived database connection.
"""
from __future__ import annotations

import base64
import hmac
import json
import os
import random
import secrets
import uuid
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from functools import partial
from importlib import metadata
from inspect import signature
from typing import Annotated, Callable
from uuid import UUID

import psycopg
from fastapi import Depends, FastAPI, HTTPException, Query, Request
from fastapi.responses import FileResponse, JSONResponse, PlainTextResponse, Response
from pydantic import Base64Bytes, BaseModel, ConfigDict, Field

from swarm import attached, capacity, card, chats, connecting, crew, db, detail, experiment_report, experiments, jobs, ledger, logins, metering, models, names, ollama, peek, people, preferences, sources, store, strategies, terminal, webui
from swarm.agents import AGENT_IMAGE, AGENTS, AUTH_MODES
from swarm.config import Settings, command, instance_id
from swarm.money import format_micros, usd_to_micros
from swarm.network import PEOPLE_NETWORK
from swarm.objects import ObjectStore
from swarm.people import LOCAL
from swarm.rates import SUPPLIERS
from swarm.tasks import Task, TaskError, load_task, parse_duration

DEFAULT_RESERVE_MICROS = 500_000      # grading reserve when the request names none ($0.50)
MIN_SESSION_HOLD_MICROS = 50_000      # = strategy.decide's default min_hold: below it no session fits
KEY_ENV = {"anthropic": "ANTHROPIC_API_KEY", "openai": "OPENAI_API_KEY"}
OWNER_TOKEN_ENV = {"claude": "SWARM_OWNER_TOKEN_CLAUDE", "codex": "SWARM_OWNER_TOKEN_CODEX"}
DEFAULT_API_PORT = 8700
API_TOKEN_FILE = "api-token"
MAX_SHOWN_FILE = 1024 * 1024
UNAUTHENTICATED_PATHS = frozenset({"/healthz", "/ui/session"})
API_TOKEN_ONLY_PATHS = frozenset({"/ui/codes"})      # a browser session cannot make another one


# ---------------------------------------------------------------- the API token

def api_token_path(home: Path) -> Path:
    return Path(home) / API_TOKEN_FILE


def load_or_create_api_token(home: Path) -> str:
    """swarmd's bearer token: <home>/api-token, created on first call (32 random bytes, urlsafe
    base64, file 0600; home made 0700)."""
    home = Path(home)
    home.mkdir(parents=True, exist_ok=True)
    os.chmod(home, 0o700)
    path = api_token_path(home)
    try:
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    except FileExistsError:
        os.chmod(path, 0o600)
        token = path.read_text(encoding="ascii").strip()
        if not token:
            raise RuntimeError(f"{path} is empty; delete it and restart swarmd to create a new token") from None
        return token
    token = base64.urlsafe_b64encode(secrets.token_bytes(32)).decode("ascii").rstrip("=")
    with os.fdopen(fd, "w", encoding="ascii") as f:
        f.write(token + "\n")
    return token


def read_api_token(home: Path) -> str | None:
    """The token if <home>/api-token exists and is readable (the CLI's side); never creates it."""
    try:
        return api_token_path(home).read_text(encoding="ascii").strip() or None
    except OSError:
        return None


# ---------------------------------------------------------------- bounds

@dataclass(frozen=True)
class Limits:
    max_cap_micros: int = 50_000_000              # $50
    max_ttl_s: int = 7 * 24 * 3600                # 7 days
    max_session_timeout_s: int = 2 * 3600         # 2 h (and never above the ttl)
    max_sessions: int = 50
    max_turns: int = 500


def limits_from_env(env=None) -> Limits:
    """Limits with SWARM_MAX_CAP_USD, SWARM_MAX_TTL, SWARM_MAX_SESSION_TIMEOUT, SWARM_MAX_SESSIONS,
    SWARM_MAX_TURNS overrides (durations like "12h" or seconds)."""
    env = os.environ if env is None else env
    d = Limits()

    def dur(var: str, default: int) -> int:
        v = env.get(var)
        return default if not v else (int(v) if v.strip().isdigit() else parse_duration(v))

    return Limits(
        max_cap_micros=usd_to_micros(env["SWARM_MAX_CAP_USD"]) if env.get("SWARM_MAX_CAP_USD") else d.max_cap_micros,
        max_ttl_s=dur("SWARM_MAX_TTL", d.max_ttl_s),
        max_session_timeout_s=dur("SWARM_MAX_SESSION_TIMEOUT", d.max_session_timeout_s),
        max_sessions=int(env.get("SWARM_MAX_SESSIONS") or d.max_sessions),
        max_turns=int(env.get("SWARM_MAX_TURNS") or d.max_turns),
    )


def task_roots_from_env(env=None) -> tuple[Path, ...]:
    env = os.environ if env is None else env
    return tuple(Path(p).expanduser() for p in (env.get("SWARM_TASK_ROOTS") or "").split(":") if p.strip())


def people_from_env(env=None) -> Path | None:
    text = (os.environ if env is None else env).get("SWARM_PEOPLE", "").strip()
    if text and not Path(text).is_absolute():
        raise ValueError(f"SWARM_PEOPLE must be a folder's full path, not {text!r}")
    return Path(text) if text else None


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


def docker_image_exists(image: str) -> bool:
    """Default image check: is `image` present in the local Docker daemon?"""
    import docker
    from docker.errors import ImageNotFound

    client = docker.from_env()
    try:
        client.images.get(image)
        return True
    except ImageNotFound:
        return False
    finally:
        client.close()


def docker_logged_in(agent: str, volume: str, image: str) -> bool:
    """Default login check: ask the CLI, in a container with the login volume and no network."""
    import docker

    client = docker.from_env()
    try:
        return logins.logged_in(client, agent, volume, image)
    finally:
        client.close()


@dataclass(frozen=True)
class ApiConfig:
    home: Path
    rate_version: str                              # rate card version pinned by new jobs
    default_models: dict[str, str]                 # agent -> model when the request names none
    api_key_suppliers: frozenset[str]              # suppliers whose API key the gateway holds
    owner_token_agents: frozenset[str]             # agents with an owner token configured
    subscription_models: dict[str, str] = field(default_factory=dict)      # the same for a plan, where it differs
    agent_image: str = AGENT_IMAGE
    default_reserve_micros: int = DEFAULT_RESERVE_MICROS
    api_token: str = ""                            # required: create_app refuses an empty token
    port: int = DEFAULT_API_PORT                   # the Host / Origin checks name it
    limits: Limits = field(default_factory=Limits)
    task_roots: tuple[Path, ...] = ()              # empty: any absolute task folder
    people: Path | None = None                     # the folder with one folder for each person (swarm.people); None: only LOCAL
    endpoint_key_envs: frozenset[str] = frozenset()   # endpoint key variables the gateway was given
    instance: str = ""                             # names the login volumes (swarm.logins)
    people_network: str = PEOPLE_NETWORK           # for their terminals (swarm.terminal)
    agents_slice: str | None = None
    ui_dir: Path | None = None                     # the built web UI; None: swarm.webui.ui_dir()


class SubmitRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    task_path: str
    agent: str | None = None                       # either an agent (with auth_mode, model) ...
    auth_mode: str | None = None
    sources: list[str] | None = None               # ... or connected sources: "name" or "role=name"
    strategy: str = strategies.RESTARTED_SOLO
    model: str | None = None
    cap_usd: str | int | float | None = None
    reserve_usd: str | int | float | None = None
    ttl: str | int | None = None                   # "30m" or seconds
    max_sessions: int | None = None
    max_turns: int | None = None
    session_timeout: str | int | None = None
    idle_timeout: str | int | None = None
    grade_micros_per_second: int | None = None
    idempotency_key: str | None = None


class FileRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    label: str                                     # what stands for it in the text: [Image #1], @notes.pdf
    path: str | None = None                        # it is in the project; else:
    name: str = ""
    data: Base64Bytes = b""


class MateRequest(BaseModel):
    """What is missing or wrong is said by crew.enlist."""
    model_config = ConfigDict(extra="forbid")

    name: str = ""
    about: str = ""                                # what it is good at: the orchestrator reads it
    instructions: str = ""                         # how it is to work: the agent reads it
    kind: str = ""                                 # one of GET /models
    model: str | None = None                       # None: the usual one
    tests: bool = False                            # it writes the hidden tests and checks the results


class MessageRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    text: str
    sources: list[str] | None = None               # the rest as in SubmitRequest
    strategy: str = strategies.ORCHESTRATED
    max_sessions: int | None = None
    cap_usd: str | int | float | None = None
    to: UUID | None = None                         # the agent it is for; None: the orchestrator
    message_id: UUID | None = None                 # chosen by the client: a repeated request is the same message
    files: list[FileRequest] = []
    crew: list[MateRequest] | None = None          # the agents, from the next round on; None: as they are
    preferences: str | None = None                 # how the orchestrator is to work in this project, from the next round on; None: as it is


class FolderRequest(BaseModel):
    """What the person did in their folder with the results of these jobs."""
    applied: list[UUID] = Field([], max_length=500)
    undone: list[UUID] = Field([], max_length=500)


class PickRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    who: str                                       # orchestrator, a kind, or an agent's id
    model: str | None = None                       # "opus", "codex/gpt-6.2-sol"; None: no choice any more
    effort: str = ""


class PreferencesRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    text: str                                      # "": none any more


class ChatRequest(MessageRequest):
    id: UUID                                       # chosen by the client: a repeated request is the same chat
    folder: str | None = None                      # copied, never changed; None: a new, empty project
    picks: list[PickRequest] = []                  # models chosen before there was a chat


class ExperimentRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str
    mode: str                                      # trial (subscription) | api (metered)
    source: str                                    # one connected source, so every run has one model
    task_paths: list[str]
    strategies: list[str] | None = None            # default: all of them
    repeats: int = 1
    order_seed: int | None = None
    cap_usd: str | int | float | None = None       # the rest as in SubmitRequest; same for every strategy
    reserve_usd: str | int | float | None = None
    ttl: str | int | None = None
    max_sessions: int | None = None
    max_turns: int | None = None
    session_timeout: str | int | None = None
    idle_timeout: str | int | None = None
    dry_run: bool = False


class TerminalRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    folder: str | None = None                      # the person's home: a shell there
    sign_in: str | None = None                     # or an agent: its CLI's sign-in


class ConnectRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    kind: str
    agent: str
    name: str | None = None
    model: str | None = None
    max_parallel: int | None = None
    base_url: str | None = None
    key_env: str | None = None
    context_window: int | None = None
    input_usd_per_mtok: str | None = None
    output_usd_per_mtok: str | None = None


class LocalModelRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    tag: str                                       # Ollama's name for it


class UiSessionRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    code: str


def _bad(message: str) -> HTTPException:
    return HTTPException(status_code=400, detail=message)


def _usd(value, what: str) -> int:
    if isinstance(value, bool):
        raise _bad(f"{what} must be a dollar amount")
    try:
        micros = usd_to_micros(str(value))
    except ValueError as e:
        raise _bad(f"{what} is not a valid dollar amount: {e}") from None
    if micros <= 0:
        raise _bad(f"{what} must be positive")
    return micros


def _seconds(value, what: str) -> int:
    if isinstance(value, bool):
        raise _bad(f"{what} must be a duration")
    try:
        seconds = value if isinstance(value, int) else parse_duration(str(value))
    except TaskError as e:
        raise _bad(f"{what}: {e}") from None
    if seconds <= 0:
        raise _bad(f"{what} must be positive")
    return seconds


def _price(value: str | None, what: str) -> int | None:
    if value is None:
        return None
    try:
        return usd_to_micros(value)
    except ValueError as e:
        raise _bad(f"{what} is not a valid dollar amount: {e}") from None


def _load_task(path: str, roots: tuple[Path, ...] = ()) -> Task:
    p = Path(path).expanduser()
    if not p.is_absolute():
        raise _bad(f"task_path must be absolute, got {path!r}")
    real = Path(os.path.realpath(p))
    if roots and not any(real.is_relative_to(os.path.realpath(r)) for r in roots):
        raise _bad(f"task_path {path} is not under an allowed task root (SWARM_TASK_ROOTS)")
    try:
        return load_task(real)
    except (TaskError, OSError) as e:
        raise _bad(f"task {path}: {e}") from None


def _project_folder(text: str | None, roots: tuple[Path, ...]) -> Path | None:
    if text is None or not text.strip():
        return None
    p = Path(text.strip()).expanduser()
    if not p.is_absolute():
        raise _bad(f"give the folder's full path, starting with / or ~: got {text!r}")
    real = Path(os.path.realpath(p))
    if roots and not any(real.is_relative_to(os.path.realpath(r)) for r in roots):
        raise _bad(f"{text} is not under an allowed root (SWARM_TASK_ROOTS)")
    if not real.is_dir():
        raise _bad(f"there is no folder {text}")
    return real


def _own_folder(text: str | None, root: Path, person: str) -> Path | None:
    """A project folder of one of several people: only inside their own, and nothing is said about what is elsewhere."""
    if text is None or not text.strip():
        return None
    p = Path(text.strip())
    found = people.folder_of(root, person, p) if p.is_absolute() else None
    if found is None or not found.is_dir():
        raise _bad(f"there is no folder {text} among this person's")
    return found


def _patch(conn: psycopg.Connection, jid: UUID, digest: str, objects: ObjectStore) -> bytes:
    patch = detail.patch_bytes(conn, jid, digest, objects)
    if patch is None:
        raise HTTPException(status_code=404, detail=f"job {jid} has no patch {digest[:12]}")
    return patch


def _is_uuid(text: str) -> bool:
    try:
        return bool(UUID(text))
    except ValueError:
        return False


def _job_uuid(job_id: str) -> UUID:
    try:
        return UUID(job_id)
    except ValueError:
        raise HTTPException(status_code=404, detail=f"unknown job {job_id}") from None


def _settings(req: SubmitRequest, task: Task, ttl_s: int, limits: Limits) -> dict:
    """jobs.settings: task [defaults] overridden by the request, within `limits`. ttl_s is kept so
    a retry with a different ttl under the same idempotency key is a conflict, not the same request."""
    default = strategies.default_max_sessions(req.strategy, task.defaults.max_sessions)
    if default != strategies.NO_LIMIT:
        default = min(default, max(limits.max_sessions, task.defaults.max_sessions))
    settings = {"max_sessions": default,
                "session_timeout_s": task.defaults.session_timeout_s, "ttl_s": ttl_s}
    if req.max_sessions is not None:
        if req.max_sessions < 1:
            raise _bad("max_sessions must be >= 1")
        settings["max_sessions"] = req.max_sessions
    if limits.max_sessions < settings["max_sessions"] != strategies.NO_LIMIT or (req.max_sessions or 0) > limits.max_sessions:
        raise _bad(f"max_sessions {settings['max_sessions']} is above the limit {limits.max_sessions}")
    if settings["max_sessions"] < strategies.min_sessions(req.strategy):
        raise _bad(f"strategy {req.strategy} needs max_sessions of at least "
                   f"{strategies.min_sessions(req.strategy)}")
    if req.max_turns is not None:
        if not 1 <= req.max_turns <= limits.max_turns:
            raise _bad(f"max_turns must be between 1 and {limits.max_turns}")
        settings["max_turns"] = req.max_turns
    if req.session_timeout is not None:
        settings["session_timeout_s"] = _seconds(req.session_timeout, "session_timeout")
    session_s = settings["session_timeout_s"]
    if session_s > min(ttl_s, limits.max_session_timeout_s):
        raise _bad(f"session_timeout {session_s}s must be at most the ttl ({ttl_s}s) and at most "
                   f"{limits.max_session_timeout_s}s")
    if req.idle_timeout is not None:
        idle_s = _seconds(req.idle_timeout, "idle_timeout")
        if idle_s > session_s:
            raise _bad(f"idle_timeout {idle_s}s must be at most the session_timeout ({session_s}s)")
        settings["idle_timeout_s"] = idle_s
    if req.grade_micros_per_second is not None:
        if not 0 <= req.grade_micros_per_second <= limits.max_cap_micros:
            raise _bad(f"grade_micros_per_second must be between 0 and {limits.max_cap_micros}")
        settings["grade_micros_per_second"] = req.grade_micros_per_second
    return settings


def _bounded(value: int, limit: int, what: str, shown: Callable[[int], str] = str) -> int:
    if value > limit:
        raise _bad(f"{what} {shown(value)} is above the limit {shown(limit)}")
    return value


# ---------------------------------------------------------------- access control

def _deny(status: int, message: str, **headers: str) -> JSONResponse:
    return JSONResponse({"detail": message}, status_code=status, headers=headers or None)


def access_guard(config: ApiConfig, ui_sessions: webui.Sessions):
    """HTTP middleware: Host, Origin, bearer token, Content-Type (see the module docstring)."""
    port = config.port
    hosts = {f"127.0.0.1:{port}", f"localhost:{port}", f"[::1]:{port}"}
    origins = {f"http://{h}" for h in hosts}
    expected = f"Bearer {config.api_token}".encode()

    async def guard(request: Request, call_next):
        host = request.headers.get("host", "").lower()
        if host not in hosts:
            return _deny(421, f"unexpected Host header {host!r}: swarmd answers only on 127.0.0.1:{port}")
        origin = request.headers.get("origin")
        if origin is not None and origin.lower() not in origins:
            return _deny(403, f"cross-origin request from {origin!r} refused")
        path, request.state.person = request.url.path, LOCAL
        if path not in UNAUTHENTICATED_PATHS and not webui.is_static(request.method, path):
            got = request.headers.get("authorization", "")
            holder = hmac.compare_digest(got.encode(), expected)
            if not (holder or path not in API_TOKEN_ONLY_PATHS and ui_sessions.valid(got.removeprefix("Bearer "))):
                return _deny(401, "missing or wrong API token (Authorization: Bearer <token> from "
                                  "$SWARM_HOME/api-token)", **{"WWW-Authenticate": "Bearer"})
            if said := request.headers.getlist(people.HEADER):
                if not holder or config.people is None:
                    return _deny(403, "this swarmd does not serve other people (SWARM_PEOPLE)" if holder else "only the API token can speak for a person")
                if len(said) != 1 or not people.valid(said[0]):
                    return _deny(400, f"{people.HEADER} must be one id of small letters, digits and dashes")
                request.state.person = said[0]
        has_body = (request.headers.get("transfer-encoding") is not None
                    or request.headers.get("content-length", "0") not in ("", "0"))
        if request.method == "POST" and request.url.path == "/jobs" or has_body:
            ctype = request.headers.get("content-type", "").split(";")[0].strip().lower()
            if ctype != "application/json":
                return _deny(415, "request bodies must be Content-Type: application/json")
        return await call_next(request)

    return guard


def _person(request: Request) -> str:
    return request.state.person


Person = Annotated[str, Depends(_person)]


def _for_whom(request: Request) -> None:
    if request.state.person != LOCAL and "person" not in signature(request.scope["route"].endpoint).parameters:
        raise HTTPException(status_code=404, detail="only the one who runs swarmd can do this")


def create_app(settings: Settings, *, config: ApiConfig | None = None,
               conn_factory: Callable[[], psycopg.Connection] | None = None,
               clock: Callable[[], datetime] = utcnow,
               image_exists: Callable[[str], bool] = docker_image_exists,
               logged_in: Callable[[str, str, str], bool] = docker_logged_in,
               unreached: Callable[[str], str] | None = None,
               project_room: Callable[[], int] = lambda: capacity.LEAST_ROOM,
               look: peek.Look | None = None) -> FastAPI:
    """The API app. `config` defaults to the rate file plus keys/tokens visible in this process's
    environment (swarmd passes it explicitly). `clock` is kept on app.state.clock. `unreached`: see swarm.connecting.
    `project_room`: the largest project agents can get now, in bytes. `look`: into the container of a turn."""
    if config is None:
        config = default_config(settings)
    if conn_factory is None:
        def conn_factory() -> psycopg.Connection:
            return db.connect(settings.database_url)

    if not config.api_token:
        raise ValueError("ApiConfig.api_token is required (see load_or_create_api_token)")

    app = FastAPI(title="swarmd", docs_url=None, redoc_url=None, openapi_url=None, dependencies=[Depends(_for_whom)])
    app.state.clock = clock
    app.state.config = config
    ui_sessions = webui.Sessions()
    app.middleware("http")(access_guard(config, ui_sessions))
    objects = ObjectStore(settings.objects_dir)
    say = command(settings.home)        # `<say> connect claude`

    @app.exception_handler(OverflowError)
    async def overflow(_request: Request, exc: OverflowError) -> JSONResponse:   # M7: never a 500
        return _deny(400, f"value out of range: {exc}")

    def now(request: Request) -> datetime:
        return request.app.state.clock()

    @app.get("/healthz")
    def healthz() -> dict:
        with conn_factory() as conn:
            conn.execute("SELECT 1")
        # command: for the page, also when it is signed out
        return {"ok": True, "command": say, "version": metadata.version("pebble-swarm")}

    @app.post("/ui/codes")
    def ui_code() -> dict:
        return {"code": ui_sessions.new_code(), "expires_in_s": webui.CODE_S}

    @app.post("/ui/session")
    def ui_session(req: UiSessionRequest) -> dict:
        token = ui_sessions.redeem(req.code)
        if token is None:
            raise HTTPException(status_code=403, detail="this sign-in link was already used or has expired; "
                                                        f"run `{say} ui` again")
        return {"token": token, "expires_in_s": webui.SESSION_S}

    @app.get("/tasks")
    def list_tasks() -> dict:
        return {"tasks": _tasks(config)}

    @app.get("/jobs")
    def list_jobs(person: Person) -> dict:
        with conn_factory() as conn:
            return {"jobs": detail.list_jobs(conn, person)}

    @app.get("/world")
    def world(person: Person, request: Request) -> dict:
        t = now(request)
        with conn_factory() as conn, conn.transaction():
            conn.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY")   # one snapshot
            return detail.world(conn, person, t)

    def plan_job(conn: psycopg.Connection, req: SubmitRequest, t: datetime, roots: tuple[Path, ...] = config.task_roots,
                 allowed: tuple[str, ...] = strategies.STRATEGIES, person: str = LOCAL) -> tuple[jobs.JobSpec, bool]:
        """The job a request means, checked; and whether its idempotency key is still unused."""
        if req.agent is None:
            if req.auth_mode is not None or req.model is not None:
                raise _bad("auth mode and model go with an agent; a connected source has its own")
        elif req.sources:
            raise _bad("give an agent or sources, not both")
        elif req.agent not in AGENTS:
            raise _bad(f"agent must be one of {list(AGENTS)}, got {req.agent!r}")
        auth_mode = req.auth_mode or "api"
        if auth_mode not in AUTH_MODES:
            raise _bad(f"auth mode must be one of {list(AUTH_MODES)}, got {auth_mode!r}")
        if req.strategy not in allowed:
            raise _bad(f"strategy must be one of {list(allowed)}, got {req.strategy!r}")
        task = _load_task(req.task_path, roots)
        model = req.model or _default_model(config, req.agent, auth_mode == "owner_subscription")
        if req.agent and not model:
            raise _bad(f"no model given and no default model for {req.agent} in the rate file")
        limits = config.limits
        cap = _usd(req.cap_usd, "cap") if req.cap_usd is not None else task.defaults.cap_micros
        cap = _bounded(cap, limits.max_cap_micros, "cap", format_micros)
        reserve = (_usd(req.reserve_usd, "reserve") if req.reserve_usd is not None
                   else config.default_reserve_micros)
        if reserve >= cap:
            raise _bad(f"cap {format_micros(cap)} must be above the grading reserve {format_micros(reserve)}")
        ttl_s = _seconds(req.ttl, "ttl") if req.ttl is not None else task.defaults.ttl_s
        ttl_s = _bounded(ttl_s, limits.max_ttl_s, "ttl (seconds)")
        job_settings = _settings(req, task, ttl_s, limits)
        key = req.idempotency_key or f"auto-{uuid.uuid4()}"

        agent = req.agent
        if agent is None:
            try:
                chosen = sources.select(sources.list_all(conn, person), req.sources, req.strategy)
            except sources.SourceError as e:
                raise _bad(str(e)) from None
            job_settings["sources"] = sources.snapshot(chosen)
            agent = sources.common(s.agent for s in chosen)
            auth_mode = sources.common(s.auth_mode for s in chosen)
            model = chosen[0].model if len({s.model for s in chosen}) == 1 else None
        existing = conn.execute("SELECT deadline FROM jobs WHERE tenant = %s AND idempotency_key = %s",
                                (person, key)).fetchone()
        spec = jobs.JobSpec(
            tenant=person, task_digest=task.digest, agent=agent, auth_mode=auth_mode,
            rate_card_version=config.rate_version, cap_micros=cap, grading_reserve_micros=reserve,
            # A retry keeps the first deadline: the deadline is derived, the ttl is the request.
            deadline=existing["deadline"] if existing else t + timedelta(seconds=ttl_s),
            idempotency_key=key, task_path=str(task.root.resolve()), model=model, settings=job_settings,
            strategy=req.strategy,
        )
        if existing is None:
            _validate_new(conn, config, spec, task, image_exists)
        return spec, existing is None

    def create_job(conn: psycopg.Connection, spec: jobs.JobSpec, t: datetime) -> tuple[UUID, bool]:
        try:
            return jobs.create_job(conn, spec, t)
        except jobs.IdempotencyConflict:
            raise HTTPException(status_code=409, detail=(
                f"idempotency key {spec.idempotency_key!r} was already used for a different request")) from None
        except jobs.InvalidJob as e:
            raise _bad(str(e)) from None

    @app.post("/jobs")
    def submit(req: SubmitRequest, request: Request) -> dict:
        t = now(request)
        with conn_factory() as conn:
            spec, _ = plan_job(conn, req, t)
            job_id, created = create_job(conn, spec, t)
        return {"job_id": str(job_id), "created": created}

    # ---- chats ----

    def start_round(person: str, conn: psycopg.Connection, task: Path, key: str, asked: dict) -> UUID:
        t = app.state.clock()
        try:
            # swarmd wrote this folder itself, under its home: SWARM_TASK_ROOTS is about other people's
            spec, _ = plan_job(conn, SubmitRequest(task_path=str(task), idempotency_key=key, **asked), t, (), strategies.ALL, person)
            return create_job(conn, spec, t)[0]
        except HTTPException as e:
            raise chats.Refused(str(e.detail), e.status_code) from None

    def swarms(person: str) -> chats.Chats:
        return chats.Chats(config.home, objects, person, partial(start_round, person), lambda: app.state.clock(), project_room)

    app.state.chat_driver = chats.Driver(conn_factory, swarms)

    @contextmanager
    def swarm_errors():
        try:
            yield
        except chats.ChatBusy as e:
            raise HTTPException(status_code=409, detail=str(e)) from None
        except chats.Refused as e:
            raise HTTPException(status_code=e.status, detail=str(e)) from None
        except chats.ChatError as e:
            raise _bad(str(e)) from None
        except LookupError:
            raise HTTPException(status_code=404, detail="no such chat") from None

    def send(person: str, req: MessageRequest, chat_id: UUID, folder: Path | None, new: bool) -> dict:
        asked = {"sources": req.sources, "strategy": req.strategy, "max_sessions": req.max_sessions, "cap_usd": req.cap_usd}
        with conn_factory() as conn, swarm_errors():
            if req.strategy not in strategies.ALL:      # now, not when its turn comes
                raise _bad(f"strategy must be one of {list(strategies.ALL)}, got {req.strategy!r}")
            if req.crew is not None and req.strategy != strategies.ORCHESTRATED:
                raise _bad(f"a crew works only with the strategy {strategies.ORCHESTRATED}")
            try:
                on = {crew.kind_of(s) for s in sources.select(sources.list_all(conn, person), req.sources, req.strategy)}
                mates = None if req.crew is None else crew.enlist([m.model_dump() for m in req.crew], tuple(k for k in kinds_now(conn, person) if k.id in on),
                                                                  (names.ORCHESTRATOR, *names.HELPERS.values()))
            except (sources.SourceError, crew.WantError) as e:
                raise _bad(str(e)) from None
            sent = swarms(person).send(conn, chat_id, req.text, new=new, folder=folder, to=req.to,
                               message_id=req.message_id or (chat_id if new else None), request=asked,
                               files=[attached.Given(f.label, f.name, f.data, f.path) for f in req.files],
                               picks={p.who: w.kept() for p in getattr(req, "picks", []) if (w := pick_of(conn, person, p))}, mates=mates,
                               wishes=None if req.preferences is None else wishes_of(req.preferences))
            kept = chats.show(conn, person, sent.chat_id)
        return {"id": str(sent.chat_id), "message_id": str(sent.message_id), "state": sent.state,
                "job_id": str(sent.job_id) if sent.job_id else None, "left_out": kept["left_out"], "too_large": kept["too_large"]}

    def kinds_now(conn: psycopg.Connection, person: str) -> tuple[crew.Kind, ...]:
        return sources.kinds(conn, sources.list_all(conn, person), config.rate_version, app.state.clock(), person)

    def pick_of(conn: psycopg.Connection, person: str, p: PickRequest) -> crew.Want | None:
        if p.model is None:
            return None
        kinds = kinds_now(conn, person)
        try:
            return crew.chosen(kinds, p.model, p.effort, p.who if p.who in [k.id for k in kinds] else None)
        except crew.WantError as e:
            raise _bad(str(e)) from None

    @app.get("/models")
    def list_models(person: Person) -> dict:
        with conn_factory() as conn:
            return {"kinds": [{"id": k.id, "cli": k.cli, "how": k.how, "logins": list(k.logins), "default": k.default, "efforts": list(k.efforts),
                               "at_once": k.at_once, "blocked": k.blocked,
                               "models": [{"id": m, "about": about, "refused": m in k.refused} for m, about in k.models]} for k in kinds_now(conn, person)]}

    @app.post("/models")
    def check_model(person: Person, req: PickRequest) -> dict:
        """Whether this can be chosen; for a chat that does not exist yet."""
        with conn_factory() as conn:
            want = pick_of(conn, person, req)
        return {"pick": want.kept() if want else None}

    @app.post("/chats/{chat_id}/model")
    def pick_model(person: Person, chat_id: UUID, req: PickRequest) -> dict:
        with conn_factory() as conn, swarm_errors():
            want = pick_of(conn, person, req)
            if req.who != crew.ORCHESTRATOR and req.who not in [k.id for k in kinds_now(conn, person)] and not _is_uuid(req.who):
                raise _bad(f"there is no agent or kind of agents {req.who[:100]!r}")
            swarms(person).pick(conn, chat_id, req.who, want)
        return {"pick": want.kept() if want else None}

    def wishes_of(text: str) -> str:
        try:
            return preferences.cleaned(text)
        except preferences.PreferencesError as e:
            raise _bad(str(e)) from None

    @app.get("/preferences")
    def preferences_for_all(person: Person) -> dict:
        """How this person's orchestrators are to work in all their projects."""
        with conn_factory() as conn:
            return {"text": preferences.of_all(conn, person)}

    @app.post("/preferences")
    def prefer_for_all(person: Person, req: PreferencesRequest) -> dict:
        text = wishes_of(req.text)
        with conn_factory() as conn:
            preferences.keep_for_all(conn, person, text)
        return {"text": text}

    @app.get("/chats/{chat_id}/preferences")
    def preferences_of_chat(person: Person, chat_id: UUID) -> dict:
        """`text`: for this project; `all`: for all of this person's. The orchestrator gets both."""
        with conn_factory() as conn, swarm_errors():
            chat = chats.find(conn, person, chat_id)
            if chat is None:
                raise LookupError(str(chat_id))
            return {"text": chat["preferences"], "all": preferences.of_all(conn, person)}

    @app.post("/chats/{chat_id}/preferences")
    def prefer(person: Person, chat_id: UUID, req: PreferencesRequest) -> dict:
        text = wishes_of(req.text)
        with conn_factory() as conn, swarm_errors():
            swarms(person).prefer(conn, chat_id, text)
        return {"text": text}

    @app.get("/chats")
    def list_chats(person: Person) -> dict:
        with conn_factory() as conn:
            return {"chats": chats.list_chats(conn, person)}

    @app.post("/chats")
    def start_chat(person: Person, req: ChatRequest) -> dict:
        folder = _project_folder(req.folder, config.task_roots) if person == LOCAL else _own_folder(req.folder, config.people, person)
        return send(person, req, req.id, folder, True)

    @app.get("/chats/{chat_id}")
    def show_chat(person: Person, chat_id: UUID) -> dict:
        with conn_factory() as conn:
            found = chats.show(conn, person, chat_id)
        if found is None:
            raise HTTPException(status_code=404, detail="no such chat")
        return found

    @app.post("/chats/{chat_id}/messages")
    def send_message(person: Person, chat_id: UUID, req: MessageRequest) -> dict:
        return send(person, req, chat_id, None, False)

    @app.delete("/chats/{chat_id}/messages/{message_id}")
    def drop_message(person: Person, chat_id: UUID, message_id: UUID) -> dict:
        with conn_factory() as conn:
            if not swarms(person).drop(conn, chat_id, message_id):
                raise HTTPException(status_code=409, detail="this message is no longer waiting")
        return {"ok": True}

    @app.post("/chats/{chat_id}/folder")
    def look_at_folder(person: Person, chat_id: UUID, body: FolderRequest | None = None) -> dict:
        with conn_factory() as conn, swarm_errors():
            return {"looked": swarms(person).look_at_folder(conn, chat_id, *((body.applied, body.undone) if body else ()))}

    @app.get("/chats/{chat_id}/documents")
    def documents(person: Person, chat_id: UUID) -> dict:
        with conn_factory() as conn, swarm_errors():
            return swarms(person).documents(conn, chat_id)

    @app.get("/chats/{chat_id}/documents/{version}")
    def document(person: Person, chat_id: UUID, version: str, path: str) -> Response:
        with conn_factory() as conn, swarm_errors():
            found = swarms(person).document(conn, chat_id, version, path)
        if found is None:
            raise HTTPException(status_code=404, detail="no such document")
        return Response(found, media_type="text/plain; charset=utf-8", headers={"X-Content-Type-Options": "nosniff"})

    @app.post("/chats/{chat_id}/fresh")
    def start_anew(person: Person, chat_id: UUID) -> dict:
        with conn_factory() as conn, swarm_errors():
            swarms(person).start_anew(conn, chat_id)
        return {"ok": True}

    @app.get("/agents/{agent_id}")
    def show_agent(person: Person, agent_id: UUID, request: Request) -> dict:
        t = now(request)
        with conn_factory() as conn, conn.transaction():
            conn.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY")   # one snapshot
            found = detail.agent(conn, person, agent_id, t)
        if found is None:
            raise HTTPException(status_code=404, detail="no such agent")
        return found

    @app.get("/agents/{agent_id}/files")
    def agent_files(person: Person, agent_id: UUID, path: str = Query("", max_length=1_000)) -> dict:
        with conn_factory() as conn:
            turn = peek.at_work(conn, person, agent_id)
        if turn is None or look is None:
            raise HTTPException(status_code=404, detail="this agent is not at work now")
        try:
            return {"attempt_id": str(turn), **look(turn, path)}
        except peek.Unseen as e:
            raise HTTPException(status_code=409, detail=str(e)) from None

    # ---- experiments ----

    def submit_run(request: dict, planned: dict, key: str) -> UUID:
        """The experiment driver's submission: the job must still be the one that was planned."""
        t = app.state.clock()
        try:
            with conn_factory() as conn:
                spec, _ = plan_job(conn, SubmitRequest(**request, idempotency_key=key), t)
                current = json.loads(json.dumps(experiments.pinned(spec)))
                changed = sorted(k for k in current.keys() | planned.keys() if current.get(k) != planned.get(k))
                if changed:
                    raise experiments.CannotStart("changed since the experiment was created: " + ", ".join(changed))
                return create_job(conn, spec, t)[0]
        except HTTPException as e:
            raise experiments.CannotStart(str(e.detail)) from None

    app.state.experiment_driver = experiments.Driver(conn_factory, submit_run, lambda: app.state.clock())

    def experiment_id(text: str, conn: psycopg.Connection) -> UUID:
        try:
            found = experiments.get(conn, UUID(text))
        except ValueError:
            found = conn.execute("SELECT id FROM experiments WHERE name = %s", (text,)).fetchone()
        if found is None:
            raise HTTPException(status_code=404, detail=f"unknown experiment {text}")
        return found["id"]

    @app.post("/experiments")
    def start_experiment(req: ExperimentRequest, request: Request) -> dict:
        t = now(request)
        names = list(strategies.STRATEGIES) if req.strategies is None else req.strategies
        with conn_factory() as conn:
            source = sources.get(conn, req.source)
            tasks = _check_experiment(req, names, source, config)
            seed = random.SystemRandom().getrandbits(48) if req.order_seed is None else req.order_seed
            sessions = req.max_sessions or min(config.limits.max_sessions, max(
                strategies.default_max_sessions(s, x.defaults.max_sessions) for s in names for x in tasks))
            common = {"sources": [req.source], "max_sessions": sessions} | {
                k: v for k in ("cap_usd", "reserve_usd", "ttl", "max_turns", "session_timeout", "idle_timeout")
                if (v := getattr(req, k)) is not None}
            planned = {}
            for x in tasks:            # every combination is checked before anything starts
                for s in names:
                    body = common | {"task_path": str(x.root.resolve()), "strategy": s}
                    planned[body["task_path"], s] = body, plan_job(conn, SubmitRequest(**body), t)[0]
            runs = [(task, repeat, s, *planned[task, s]) for task, repeat, s in
                    experiments.schedule([str(x.root.resolve()) for x in tasks], names, req.repeats, seed)]
            plan = {"name": req.name, "mode": req.mode, "source": source.name, "model": source.model,
                    "strategies": names, "tasks": [x.name for x in tasks], "repeats": req.repeats,
                    "runs": len(runs), "max_sessions": sessions, "order_seed": seed,
                    "cap_total_micros": sum(r[4].cap_micros for r in runs),
                    "longest_s": sum(r[4].settings["ttl_s"] for r in runs)}
            if req.dry_run:
                return plan | {"id": None}
            try:
                new = experiments.create(conn, name=req.name, mode=req.mode, source=source, strategies=names,
                                         repeats=req.repeats, seed=seed, runs=runs)
            except experiments.ExperimentConflict as e:
                raise HTTPException(status_code=409, detail=str(e)) from None
            return plan | {"id": str(new)}

    @app.get("/experiments")
    def list_experiments() -> dict:
        with conn_factory() as conn:
            rows = conn.execute("SELECT * FROM experiments ORDER BY created_at DESC, id").fetchall()
            return {"experiments": [experiment_report.brief(e, experiment_report.tries(conn, e)) for e in rows]}

    @app.get("/experiments/{eid}")
    def show_experiment(eid: str) -> dict:
        with conn_factory() as conn, conn.transaction():
            conn.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY")
            return experiment_report.full(conn, experiments.get(conn, experiment_id(eid, conn)))

    @app.post("/experiments/{eid}/{action}")
    def change_experiment(eid: str, action: str, request: Request) -> dict:
        with conn_factory() as conn:
            found = experiment_id(eid, conn)
            try:
                if action == "pause":
                    experiments.pause(conn, found)
                elif action == "resume":
                    experiments.resume(conn, found)
                elif action == "cancel":
                    experiments.cancel(conn, found, now(request))
                else:
                    raise HTTPException(status_code=404, detail=f"no such action {action!r}")
            except experiments.ExperimentConflict as e:
                raise HTTPException(status_code=409, detail=str(e)) from None
            return {"id": str(found), "state": experiments.get(conn, found)["state"]}

    @app.get("/sources")
    def list_sources(person: Person, request: Request) -> dict:
        with conn_factory() as conn:
            return {"sources": [_source(conn, config, s, now(request)) for s in sources.list_all(conn, person)],
                    "agent_image": config.agent_image}

    def signed_in(source: sources.Source) -> bool:
        if not image_exists(config.agent_image):
            raise _bad(f"image {config.agent_image} is not available locally; build it first")
        return logged_in(source.agent, sources.login_volume(config.instance, source.supplier), config.agent_image)

    @app.get("/logins/{agent}")
    def where_to_sign_in(person: Person, agent: str, name: str | None = None) -> dict:
        """Where `connect` lets the CLI store a login of this name, if it may be used."""
        try:
            source = sources.build(kind="subscription", agent=agent, model="-", name=name, tenant=person)
            with conn_factory() as conn:
                source = sources.resolve(conn, source)
        except sources.SourceConflict as e:
            raise HTTPException(status_code=409, detail=str(e)) from None
        except sources.SourceError as e:
            raise _bad(str(e)) from None
        return {"name": source.name, "volume": sources.login_volume(config.instance, source.supplier),
                "image": config.agent_image}

    @app.post("/terminal")
    def how_to_open_a_terminal(person: Person, req: TerminalRequest) -> dict:
        """What to run for a person's terminal (swarm.terminal). Nothing is started here."""
        if person == LOCAL:
            raise _bad("whoever runs swarmd has a terminal already; this is for the people it serves")
        if (req.folder is None) == (req.sign_in is None):
            raise _bad("give a folder or an agent to sign in to")
        if req.sign_in is not None:
            at = where_to_sign_in(person, req.sign_in)
            made = terminal.sign_in(config.instance, person, req.sign_in, at["volume"], at["image"], config.people_network, config.agents_slice)
        else:
            folder = _own_folder(req.folder, config.people, person)
            if folder is None:
                raise _bad("give a folder")
            with conn_factory() as conn:
                claude = next((s for s in sources.list_all(conn, person) if s.kind == "subscription" and s.agent == "claude"), None)
            try:
                made = terminal.shell(config.instance, person, folder, config.agent_image, config.people_network,
                                      sources.login_volume(config.instance, claude.supplier) if claude else logins.volume_name(config.instance, "claude", tenant=person),
                                      config.agents_slice)
            except ValueError as e:
                raise _bad(str(e)) from None
        return {"container": made.container, "prepare": made.prepare, "run": made.run}

    @app.post("/sources/{name}/check")
    def check_source(person: Person, name: str) -> dict:
        """Whether a subscription's CLI has a login stored. It asks the CLI offline, so a login that the
        provider has ended meanwhile still counts."""
        with conn_factory() as conn:
            source = sources.get(conn, name, person)
        if source is None:
            raise HTTPException(status_code=404, detail=f"no connected source named {name!r}")
        if source.kind != "subscription":
            raise _bad(f"{name} is not a subscription: it has no login to check")
        return {"name": name, "logged_in": signed_in(source)}

    def connect(req: ConnectRequest, t: datetime, person: str = LOCAL) -> dict:
        model = req.model or (_default_model(config, req.agent, req.kind == "subscription")
                              if req.kind != "endpoint" else None)
        try:
            source = sources.build(
                kind=req.kind, agent=req.agent, model=model, name=req.name, base_url=req.base_url,
                key_env=req.key_env, context_window=req.context_window, max_parallel=req.max_parallel,
                input_per_mtok=_price(req.input_usd_per_mtok, "input price"),
                output_per_mtok=_price(req.output_usd_per_mtok, "output price"), tenant=person)
        except sources.SourceError as e:
            raise _bad(str(e)) from None
        with conn_factory() as conn:
            try:
                source = sources.resolve(conn, source)
            except sources.SourceConflict as e:
                raise HTTPException(status_code=409, detail=str(e)) from None
        if source.kind == "subscription" and not signed_in(source):
            named = f" --name {source.name}" if source.name != source.agent else ""
            raise _bad(f"{source.name} is not logged in; run `{say} connect {source.agent}{named}`")
        with conn_factory() as conn:
            if source.kind == "api":
                _check_api_source(conn, config, config.rate_version, source.agent, source.supplier, source.model)
            try:
                sources.save(conn, source)
            except sources.SourceConflict as e:
                raise HTTPException(status_code=409, detail=str(e)) from None
            return _source(conn, config, source, t)

    @app.post("/sources")
    def connect_source(person: Person, req: ConnectRequest, request: Request) -> dict:
        return connect(req, now(request), person)

    local = connecting.Connector(conn_factory, lambda fields: connect(ConnectRequest(**fields), app.state.clock()),
                                 unreached)
    app.state.local_models = local

    @app.get("/local-models")
    def local_models() -> dict:
        last = local.last       # read first: "connected" must not come with a list from before it
        with conn_factory() as conn:
            connected = sources.list_all(conn)
        found = models.on_this_computer(connected)
        return found | _next_step(found, say) | {"connecting": last}

    @app.post("/local-models/connect", status_code=202)
    def connect_local_model(req: LocalModelRequest) -> dict:
        try:
            return local.start(req.tag)
        except ollama.OllamaError as e:
            raise _bad(str(e)) from None
        except sources.SourceConflict as e:
            raise HTTPException(status_code=409, detail=str(e)) from None

    @app.delete("/sources/{name}")
    def disconnect_source(person: Person, name: str) -> dict:
        with conn_factory() as conn:
            try:
                source = sources.remove(conn, name, person)
            except sources.SourceConflict as e:
                raise HTTPException(status_code=409, detail=str(e)) from None
        if source is None:
            raise HTTPException(status_code=404, detail=f"no connected source named {name!r}")
        return {"name": name, "login_volume": (sources.login_volume(config.instance, source.supplier)
                                               if source.kind == "subscription" else None)}

    def job_of(conn: psycopg.Connection, person: str, job_id: str) -> dict:
        """The job, if it is this person's."""
        job = jobs.get_job(conn, _job_uuid(job_id))
        if job is None or job["tenant"] != person:
            raise HTTPException(status_code=404, detail=f"unknown job {job_id}")
        return job

    @app.get("/jobs/{job_id}")
    def status(person: Person, job_id: str, request: Request) -> dict:
        with conn_factory() as conn:
            jid = job_of(conn, person, job_id)["id"]
            return job_status(conn, jid, now(request))

    @app.get("/jobs/{job_id}/detail")
    def job_detail(person: Person, job_id: str, request: Request) -> dict:
        t = now(request)
        with conn_factory() as conn, conn.transaction():
            conn.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY")   # one snapshot
            job = job_of(conn, person, job_id)
            jid = job["id"]
            out = job_status(conn, jid, t)
            try:
                task = load_task(Path(job["task_path"])) if job["task_path"] else None
            except (TaskError, OSError):
                task = None            # out["task_error"] says why
            return out | detail.job_detail(conn, job, task, objects, t)

    @app.get("/jobs/{job_id}/patches/{digest}")
    def job_patch(person: Person, job_id: str, digest: str) -> PlainTextResponse:
        with conn_factory() as conn:
            text = _patch(conn, job_of(conn, person, job_id)["id"], digest, objects).decode("utf-8", "replace")
        return PlainTextResponse(text, headers={"X-Content-Type-Options": "nosniff"})

    @app.get("/jobs/{job_id}/shots/{digest}")
    def job_shot(person: Person, job_id: str, digest: str) -> Response:
        """Only ever a picture: a page made by an agent was on the screen, so nothing in it may run here."""
        with conn_factory() as conn:
            jid = job_of(conn, person, job_id)["id"]
            data = card.shot(conn, jid, digest, objects)
        if data is None:
            raise HTTPException(status_code=404, detail=f"job {jid} has no picture {digest[:12]}")
        return Response(data, media_type="image/png", headers={"X-Content-Type-Options": "nosniff", "Content-Security-Policy": "default-src 'none'; sandbox"})

    def patched(person: str, job_id: str, digest: str) -> tuple[Task, bytes]:
        """The job's task, and its project with the patch applied."""
        with conn_factory() as conn:
            job = job_of(conn, person, job_id)
            patch = _patch(conn, job["id"], digest, objects)
        try:
            task = load_task(Path(job["task_path"]))
            if task.digest != job["task_digest"]:
                raise TaskError("the task changed after this swarm started")
            tree = detail.patched_tree(task, patch)
        except (TaskError, OSError, RuntimeError, TypeError) as e:
            raise HTTPException(status_code=404, detail=f"the project can no longer be read: {e}") from None
        if tree is None:
            raise HTTPException(status_code=404, detail="this patch does not apply to the project")
        return task, tree

    @app.get("/jobs/{job_id}/patches/{digest}/file")
    def job_file(person: Person, job_id: str, digest: str, path: str) -> PlainTextResponse:
        data = detail.file_in(patched(person, job_id, digest)[1], path)
        if data is None:
            raise HTTPException(status_code=404, detail=f"no file {path!r} in this result")
        if b"\0" in data[:8192]:
            raise HTTPException(status_code=415, detail="this is not a text file; download the project to open it")
        if len(data) > MAX_SHOWN_FILE:
            raise HTTPException(status_code=413, detail="this file is too large to show; download the project to open it")
        return PlainTextResponse(data.decode("utf-8", "replace"), headers={"X-Content-Type-Options": "nosniff"})

    @app.get("/jobs/{job_id}/patches/{digest}/project.zip")
    def job_project(person: Person, job_id: str, digest: str) -> Response:
        task, tree = patched(person, job_id, digest)
        return Response(detail.as_zip(tree, chats.slug(task.name)), media_type="application/zip",
                        headers={"X-Content-Type-Options": "nosniff"})

    @app.post("/jobs/{job_id}/cancel")
    def cancel(person: Person, job_id: str, request: Request) -> dict:
        with conn_factory() as conn:
            jid = job_of(conn, person, job_id)["id"]
            if not store.request_cancel(conn, jid, now(request)):
                raise HTTPException(status_code=409, detail=f"job {job_id} is already closed")
            return {"ok": True, "job_id": job_id, "state": jobs.get_job(conn, jid)["state"]}

    @app.get("/jobs/{job_id}/result")
    def result(person: Person, job_id: str) -> dict:
        with conn_factory() as conn:
            job = job_of(conn, person, job_id)
            jid = job["id"]
            if job["state"] != "closed":
                raise HTTPException(status_code=404, detail=f"job {job_id} is {job['state']}; no result yet")
            row = conn.execute("SELECT payload, signature FROM receipts WHERE job_id = %s", (jid,)).fetchone()
        receipt = None
        if row is not None:
            receipt = {"payload": row["payload"], "signature": row["signature"],
                       "public_key": row["payload"].get("public_key")}
        bundle = config.home / "results" / str(jid)
        return {"job_id": job_id, "outcome": job["outcome"], "reason": job["outcome_reason"],
                "bundle_path": str(bundle) if bundle.is_dir() else None, "receipt": receipt}

    ui = config.ui_dir or webui.ui_dir()

    @app.get("/")
    def ui_index():
        index = ui / "index.html"
        if not index.is_file():
            return PlainTextResponse(webui.NOT_BUILT, status_code=404)
        return FileResponse(index, headers={**webui.HEADERS, "Cache-Control": "no-cache"})

    @app.get("/assets/{name}")          # Vite puts every built file directly in assets/
    def ui_asset(name: str):
        file = ui / "assets" / name
        if name.startswith(".") or "\\" in name or not file.is_file():
            raise HTTPException(status_code=404, detail="no such file")
        return FileResponse(file, headers=webui.HEADERS)

    return app


def _check_experiment(req: ExperimentRequest, names: list[str], source: sources.Source | None,
                      config: ApiConfig) -> list[Task]:
    """The experiment's tasks, or a 400 saying what is wrong with the request."""
    if not req.name.strip() or len(req.name) > 100:
        raise _bad("an experiment needs a name of at most 100 characters")
    if req.mode not in experiments.MODES:
        raise _bad(f"mode must be one of {list(experiments.MODES)}, got {req.mode!r}")
    if source is None:
        raise _bad(f"no connected source named {req.source!r}")
    if source.kind == "subscription" and req.mode != experiments.TRIAL:
        raise _bad(f"{source.name} is a subscription: it can only be used in a trial, whose costs are estimates")
    if source.kind != "subscription" and req.mode == experiments.TRIAL:
        raise _bad(f"a trial runs on a subscription; {source.name} is metered, so leave trial mode off")
    if unknown := [s for s in names if s not in strategies.STRATEGIES]:
        raise _bad(f"strategies must be from {list(strategies.STRATEGIES)}, got {unknown}")
    if len(names) < 2 or len(set(names)) != len(names):
        raise _bad("an experiment compares at least two different strategies")
    if req.repeats < 1 or req.repeats * len(names) * len(req.task_paths) > experiments.MAX_RUNS:
        raise _bad(f"repeats must be at least 1 and the runs at most {experiments.MAX_RUNS}")
    if req.order_seed is not None and not 0 <= req.order_seed < 2 ** 63:
        raise _bad("order_seed must be between 0 and 2^63 - 1")
    tasks = [_load_task(p, config.task_roots) for p in req.task_paths]
    if not tasks or len({x.root.resolve() for x in tasks}) != len(tasks):
        raise _bad("an experiment needs at least one task, and each only once")
    if typed := [x.name for x in tasks if x.kind == "open"]:
        raise _bad(f"{typed[0]} has no hidden tests, so its results cannot be compared")
    return tasks


def _default_model(config: ApiConfig, agent: str | None, subscription: bool) -> str | None:
    return (config.subscription_models.get(agent) if subscription else None) or config.default_models.get(agent)


def _tasks(config: ApiConfig) -> list[dict]:
    """Task folders directly under the allowed roots; without any, under ./tasks of swarmd."""
    out = []
    for root in config.task_roots or (Path("tasks"),):
        root = Path(os.path.realpath(root))
        for toml in sorted(root.glob("*/task.toml")):
            try:
                t = _load_task(str(toml.parent), config.task_roots)
            except HTTPException:
                continue
            out.append({"path": str(t.root), "name": t.name, "kind": t.kind, "goal": detail.clip(t.prompt, 300),
                        "cap_micros": t.defaults.cap_micros, "ttl_s": t.defaults.ttl_s,
                        "max_sessions": t.defaults.max_sessions})
    return out


def _validate_new(conn: psycopg.Connection, config: ApiConfig, spec: jobs.JobSpec, task: Task,
                  image_exists: Callable[[str], bool]) -> None:
    """Spec §6 step 1: refuse impossible requests before anything is created."""
    if spec.cap_micros <= spec.grading_reserve_micros:
        raise _bad(f"cap {format_micros(spec.cap_micros)} must be above the grading reserve "
                   f"{format_micros(spec.grading_reserve_micros)}")
    if spec.cap_micros - spec.grading_reserve_micros < MIN_SESSION_HOLD_MICROS:
        raise _bad(f"cap leaves no headroom for a session: cap - reserve must be at least "
                   f"{format_micros(MIN_SESSION_HOLD_MICROS)}")
    if spec.settings.get("sources"):
        _validate_sources(conn, config, spec)
    elif spec.auth_mode == "api":
        _check_api_source(conn, config, spec.rate_card_version, spec.agent, SUPPLIERS[spec.agent], spec.model)
    elif spec.agent not in config.owner_token_agents:
        raise _bad(f"owner_subscription for {spec.agent} needs an owner token: set "
                   f"{OWNER_TOKEN_ENV[spec.agent]} in swarmd's environment")
    for image in (task.image, config.agent_image):
        if not image_exists(image):
            raise _bad(f"image {image} is not available locally; build it first")


def _check_api_source(conn: psycopg.Connection, config: ApiConfig, rate_version: str, agent: str,
                      supplier: str, model: str) -> None:
    if supplier not in config.api_key_suppliers:
        raise _bad(f"api mode for {agent} needs {KEY_ENV[supplier]} in swarmd's environment "
                   f"(the gateway has no {supplier} key)")
    if metering.load_rate(conn, rate_version, supplier, model) is None:
        raise _bad(f"rate card {rate_version} has no price for {supplier}/{model}; "
                   f"add it to the rate file and run `swarm rates seed`")


def _validate_sources(conn: psycopg.Connection, config: ApiConfig, spec: jobs.JobSpec) -> None:
    for js in spec.settings["sources"]:
        if js["kind"] == "api":
            _check_api_source(conn, config, spec.rate_card_version, js["agent"], js["supplier"], js["model"])
        elif js["kind"] == "endpoint":
            source = sources.by_supplier(conn, js["supplier"])
            if source is None:
                raise _bad(f"source {js['name']!r} changed while the job was being submitted; try again")
            if not _key_loaded(config, source):
                raise _bad(f"source {source.name!r} needs {source.key_env} in swarmd's environment: "
                           "set it and restart swarmd")
            # Its supplier id contains its prices, so this never conflicts with an earlier rate.
            metering.insert_rate(conn, spec.rate_card_version, source.supplier, source.model, source.rate)


def _next_step(found: dict, say: str) -> dict:
    """The command that helps when no model can be offered. `pebble-swarm setup` sets up the installed app, so
    for a swarmd run by hand in a checkout, which has a home of its own, it is Ollama's."""
    if say != "uv run swarm":
        return {"setup_command": f"{say} setup"}
    if found["state"] != "ready" or found["models"]:
        return {"setup_command": None}
    best = next(iter(models.fitting(models.machine_memory_gb())), None)
    if best is None:
        return {"setup_command": None, "message": "Ollama has no model yet, and none that we suggest fits this "
                                                  "computer's memory. A smaller one from ollama.com/library may work"}
    return {"setup_command": f"ollama pull {best.tag}",
            "message": f"Ollama has no model yet. {best.name} fits this computer: a download of "
                       f"{best.download_bytes / 1e9:.0f} GB"}


def _key_loaded(config: ApiConfig, s: sources.Source) -> bool:
    if s.kind == "api":
        return s.supplier in config.api_key_suppliers
    return s.key_env is None or s.key_env in config.endpoint_key_envs


def _source(conn: psycopg.Connection, config: ApiConfig, s: sources.Source, now: datetime) -> dict:
    until = metering.throttled_until(conn, s.supplier, now)
    return {"name": s.name, "kind": s.kind, "agent": s.agent, "model": s.model, "max_parallel": s.max_parallel,
            "base_url": s.base_url, "key_env": s.key_env, "key_loaded": _key_loaded(config, s),
            "context_window": s.context_window, "input_micros_per_mtok": s.input_per_mtok,
            "output_micros_per_mtok": s.output_per_mtok, "blocked_until": until.isoformat() if until else None}


def job_status(conn: psycopg.Connection, job_id: UUID, now: datetime) -> dict:
    job = jobs.get_job(conn, job_id)
    if job is None:
        raise HTTPException(status_code=404, detail=f"unknown job {job_id}")
    totals = ledger.totals(conn, job_id)
    job_srcs = sources.job_sources(job)
    blocked = sources.blocked_names(conn, job_srcs, now)
    out = {
        "job_id": str(job_id), "state": job["state"], "outcome": job["outcome"],
        "reason": job["outcome_reason"], "agent": job["agent"], "auth_mode": job["auth_mode"],
        "model": job["model"], "strategy": job["strategy"], "task_path": job["task_path"],
        "created_at": job["created_at"].isoformat(), "deadline": job["deadline"].isoformat(),
        "cancel_requested": job["cancel_requested_at"] is not None,
        "cap": int(job["cap_micros"]), "reserve_micros": int(job["grading_reserve_micros"]),
        "spent": totals.charges, "charged_micros": totals.charges, "absorbed_micros": totals.absorbed,
        "committed_micros": totals.committed,
        "sources": [{"name": s.name, "kind": s.kind, "agent": s.agent, "model": s.model, "roles": list(s.roles),
                     "blocked": s.name in blocked} for s in job_srcs],
        "baseline": None, "sessions": [], "running_sessions": 0, "best": None, "task_error": None,
        "links": {"self": f"/jobs/{job_id}", "cancel": f"/jobs/{job_id}/cancel",
                  "result": f"/jobs/{job_id}/result"},
    }
    try:
        task = load_task(Path(job["task_path"])) if job["task_path"] else None
    except (TaskError, OSError) as e:
        task, out["task_error"] = None, str(e)
    if task is None:
        return out
    from swarm import orchestrator, strategy   # pure; imported here so the API module stays light

    view = store.build_view(conn, job_id, task, now)
    if view.baseline is not None:
        b = view.baseline
        out["baseline"] = {"ok": b.ok, "check_seconds": b.check_seconds, "visible_tests": b.visible_tests}
    called, work = names.of_job(conn, job_id), orchestrator.without_replies(view)
    out["sessions"] = [_session(s) | {"name": called[s.attempt_id]} for s in work.sessions]
    out["running_sessions"] = work.running_attempts
    best = strategy.best_candidate(view)
    out["best"] = _session(best) if best is not None else None
    return out


def _session(s) -> dict:
    return {"attempt_id": str(s.attempt_id), "parent_digest": s.parent_digest, "patch_digest": s.patch_digest,
            "ended_by": s.ended_by, "cli_ok": s.cli_ok, "cost_micros": s.cost_micros,
            "screen_verdict": s.screen_verdict, "screen_metrics": s.screen_metrics, "lost": s.lost,
            "role": s.role, "lane": s.lane, "wave": s.wave, "source": s.source}


def default_config(settings: Settings, env=None) -> ApiConfig:
    """ApiConfig from the rate file and which secrets the environment holds (values unread)."""
    from swarm.rates import load_rate_file

    env = os.environ if env is None else env
    rf = load_rate_file()
    return ApiConfig(
        home=settings.home, rate_version=rf.version, default_models=rf.default_models,
        subscription_models=rf.subscription_models,
        api_key_suppliers=frozenset(s for s, var in KEY_ENV.items() if env.get(var)),
        owner_token_agents=frozenset(a for a, var in OWNER_TOKEN_ENV.items() if env.get(var)),
        api_token=load_or_create_api_token(settings.home),
        port=int(env.get("SWARM_API_PORT", DEFAULT_API_PORT)),
        limits=limits_from_env(env), task_roots=task_roots_from_env(env),
        instance=instance_id(settings.home, settings.database_url),
    )
