"""Connected sources: the compute a user has given the swarm (see the connected-sources spec).

  subscription  the user's own CLI login (kept by the CLI in a Docker volume, never read by us). There can be
                several for one CLI, each with a name, a volume and limits of its own
  api           a provider API key held by the gateway
  endpoint      an OpenAI-Responses-compatible server (Ollama, LM Studio, vLLM, a hosted API), run
                through Codex and the gateway

A row never holds a secret: `key_env` is only the NAME of an environment variable of swarmd. A job
stores a snapshot of its sources in jobs.settings["sources"]; `job_sources` reads it (and describes
a job submitted with --agent as its one source). `choose` is pure.

A source belongs to one person, its `tenant` (swarm.people). Names are theirs too: two people can both have a `claude`, each with
a volume and limits of its own, because the person is a part of the supplier.
"""
from __future__ import annotations

import hashlib
import ipaddress
import re
from dataclasses import asdict, dataclass, replace
from itertools import zip_longest
from typing import Any, Iterable, Mapping
from urllib.parse import urlsplit

import psycopg

from swarm import crew, logins, metering
from swarm.agents import AGENTS, CliResult
from swarm.money import Rate
from swarm.people import LOCAL

KINDS = ("subscription", "api", "endpoint")
ROLES = ("plan", "work")
PROVIDERS = {"claude": "anthropic", "codex": "openai"}      # agent -> metered supplier
ONE_AT_A_TIME = ("codex",)       # OpenAI: do not share one login file across concurrent jobs
DEFAULT_PARALLEL = {"subscription": None, "api": None, "endpoint": 1}   # None: no limit; a local model serves one at a time
MIN_CONTEXT = 8_192
ENDPOINT_PREFIX = "endpoint:"
SUBSCRIPTION_PREFIX = "subscription:"
MIXED = "mixed"                  # jobs.agent / jobs.auth_mode when a job's sources differ
MANY = 1_000                     # stands for "no limit" where loads are compared
BLOCK_S = 900                    # how long a limited or logged-out subscription is left alone
USAGE_LIMIT, LOGIN_EXPIRED = "usage_limit", "login_expired"
MODEL_REFUSED, MODEL_UNAVAILABLE = "model_refused", "model_unavailable"      # the person's or the login's; the orchestrator's

_NAME = re.compile(r"[a-z0-9][a-z0-9-]{0,31}")
_ENV = re.compile(r"[A-Z][A-Z0-9_]{0,63}")
_RESERVED_ENV = re.compile(r"SWARM_.*|ANTHROPIC_.*|OPENAI_.*|CLAUDE_.*|CODEX_.*|PATH|HOME")
_LIMIT = re.compile(r"(usage|session|weekly|hourly|5-hour|rate|opus|sonnet) limit|hit your .{0,30}limit|"
                    r"limit reached|too many requests|\b429\b", re.I)
# claude 2.1.353: "There's an issue with the selected model (x). It may not exist or you may not have access to it."
# codex 0.179.0: "The 'x' model is not supported when using Codex with a ChatGPT account."
_NO_MODEL = re.compile(r"issue with the selected model|model is not supported when|\bmodel\b.{0,120}(does not exist|not have access)|"
                       r"not_found_error.{0,80}\bmodel\b|model_not_found", re.I | re.S)
_LOGIN = re.compile(r"not logged in|/login\b|log ?in again|sign in again|token (has )?expired|"
                    r"authentication_error|invalid (api key|bearer|authentication)|refresh token|\b401\b", re.I)


class SourceError(ValueError):
    """A source or source selection the user has to correct."""


class SourceConflict(SourceError):
    pass


@dataclass(frozen=True)
class Source:
    name: str
    kind: str
    agent: str
    supplier: str
    model: str
    max_parallel: int | None         # None: no limit
    base_url: str | None = None
    key_env: str | None = None
    context_window: int | None = None
    input_per_mtok: int = 0          # endpoint prices, micro-dollars per million tokens
    output_per_mtok: int = 0
    tenant: str = LOCAL

    @property
    def rate(self) -> Rate:
        # no separate cache prices for endpoints: cached input is priced as input, never less
        return Rate(self.input_per_mtok, self.output_per_mtok, self.input_per_mtok, 0)


@dataclass(frozen=True)
class JobSource:
    name: str
    kind: str
    agent: str
    supplier: str
    model: str
    max_parallel: int | None         # None: no limit
    context_window: int | None = None
    roles: tuple[str, ...] = ROLES

    @property
    def subscription(self) -> bool:
        return self.kind == "subscription"

    @property
    def auth_mode(self) -> str:
        return "owner_subscription" if self.subscription else "api"


def is_endpoint(supplier: str) -> bool:
    return supplier.startswith(ENDPOINT_PREFIX)


# ---------------------------------------------------------------- building and storing

def _loopback(host: str) -> bool:
    if host in ("localhost", "host.docker.internal"):
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def clean_url(url: str | None, *, keyed: bool) -> str:
    """The endpoint's base URL (the part before /responses, usually ending in /v1)."""
    text = (url or "").strip().rstrip("/")
    try:
        parts = urlsplit(text)
        host, _ = parts.hostname, parts.port
    except ValueError:
        raise SourceError(f"base URL {url!r} is not valid") from None
    if parts.scheme not in ("http", "https") or not host:
        raise SourceError("an endpoint needs a base URL such as http://localhost:11434/v1")
    if parts.username or parts.password or parts.query or parts.fragment:
        raise SourceError("the base URL must not contain credentials, a query or a fragment")
    if keyed and parts.scheme != "https" and not _loopback(host):
        raise SourceError("an endpoint with a key needs an https base URL")
    return text


def container_url(url: str) -> str:
    """The URL as a container reaches it: this machine's loopback is host.docker.internal there."""
    parts = urlsplit(url)
    if not _loopback(parts.hostname or ""):
        return url
    port = f":{parts.port}" if parts.port else ""
    return f"{parts.scheme}://host.docker.internal{port}{parts.path}"


def build(*, kind: str, agent: str, model: str | None, name: str | None = None, base_url: str | None = None,
          key_env: str | None = None, context_window: int | None = None, max_parallel: int | None = None,
          input_per_mtok: int | None = None, output_per_mtok: int | None = None, tenant: str = LOCAL) -> Source:
    """A validated Source, or SourceError."""
    if kind not in KINDS:
        raise SourceError(f"kind must be one of {KINDS}")
    if tenant != LOCAL and kind != "subscription":     # keys and local models are those of the one who runs swarmd
        raise SourceError("only a login of your own can be connected here")
    if agent not in AGENTS:
        raise SourceError(f"agent must be one of {AGENTS}")
    if not model or len(model) > 200 or not model.isprintable():
        raise SourceError("a model name is required")
    if kind == "endpoint":
        if agent != "codex":
            raise SourceError("endpoints run in codex: Claude Code does not support other models")
        if not name:
            raise SourceError("an endpoint needs a name")
        if key_env is not None and (not _ENV.fullmatch(key_env) or _RESERVED_ENV.fullmatch(key_env)):
            raise SourceError(f"key variable {key_env!r} must be a plain name such as MY_API_KEY, not one that "
                              "belongs to swarm, Anthropic or OpenAI")
        base_url = clean_url(base_url, keyed=key_env is not None)
        if (input_per_mtok is None) != (output_per_mtok is None):
            raise SourceError("give both the input and the output price, or neither for a free endpoint")
        if input_per_mtok is None and key_env is not None:
            raise SourceError("an endpoint with a key needs its input and output prices (0 if it is free), "
                              "or the job's cap could not limit it")
        prices = (input_per_mtok or 0, output_per_mtok or 0)
        if min(prices) < 0:
            raise SourceError("prices must not be negative")
        if context_window is not None and context_window < MIN_CONTEXT:
            raise SourceError(f"the context window must be at least {MIN_CONTEXT} tokens")
        digest = hashlib.sha256(repr((base_url, key_env, model, prices)).encode()).hexdigest()[:12]
        supplier = f"{ENDPOINT_PREFIX}{name}:{digest}"
    else:
        if any(v is not None for v in (base_url, key_env, context_window, input_per_mtok, output_per_mtok)):
            raise SourceError("base URL, key variable, context window and prices apply only to endpoints")
        prices = (0, 0)
        name = name or (agent if kind == "subscription" else f"{agent}-api")
        supplier = _login_supplier(agent, name, tenant) if kind == "subscription" else PROVIDERS[agent]
    if not _NAME.fullmatch(name):
        raise SourceError(f"source name {name!r} must be lower-case letters, digits and dashes (at most 32)")
    single = kind == "subscription" and agent in ONE_AT_A_TIME
    parallel = (1 if single else DEFAULT_PARALLEL[kind]) if max_parallel is None else max_parallel
    if single and (parallel or 0) > 1:
        raise SourceError(f"one {agent} login runs one session at a time; connect another login with --name")
    if parallel is not None and parallel < 1:
        raise SourceError("parallel must be at least 1")
    return Source(name, kind, agent, supplier, model, parallel, base_url, key_env, context_window, *prices, tenant)


def _login_supplier(agent: str, name: str, tenant: str) -> str:
    return f"{SUBSCRIPTION_PREFIX}{agent}" + (f"@{tenant}" if tenant != LOCAL else "") + (f":{name}" if name != agent else "")


def _login(supplier: str) -> tuple[str, str, str]:
    """(agent, tenant, session)"""
    who, _, session = supplier.removeprefix(SUBSCRIPTION_PREFIX).partition(":")
    agent, _, tenant = who.partition("@")
    return agent, tenant or LOCAL, session


def belongs_to(source: JobSource, tenant: str) -> bool:
    """Whether work of this person may use the source."""
    return _login(source.supplier)[1] == tenant if uses_login_volume(source) else tenant == LOCAL


def login_volume(instance: str, supplier: str) -> str:
    """The Docker volume of a subscription. It follows the supplier, not the name: a login made when there was
    one for each CLI has the CLI's volume, whatever the user called it."""
    agent, tenant, session = _login(supplier)
    return logins.volume_name(instance, agent, session, tenant)


_FIELDS = tuple(Source.__dataclass_fields__)
_COLUMNS = ", ".join(_FIELDS)


def _row(row: Mapping[str, Any] | None) -> Source | None:
    return Source(**{f: row[f] for f in _FIELDS}) if row else None


def list_all(conn: psycopg.Connection, tenant: str = LOCAL) -> list[Source]:
    return [_row(r) for r in conn.execute(f"SELECT {_COLUMNS} FROM sources WHERE tenant = %s ORDER BY created_at, name", (tenant,)).fetchall()]


def get(conn: psycopg.Connection, name: str, tenant: str = LOCAL) -> Source | None:
    return _row(conn.execute(f"SELECT {_COLUMNS} FROM sources WHERE tenant = %s AND name = %s", (tenant, name)).fetchone())


def by_supplier(conn: psycopg.Connection, supplier: str) -> Source | None:
    return _row(conn.execute(f"SELECT {_COLUMNS} FROM sources WHERE supplier = %s LIMIT 1", (supplier,)).fetchone())


def _lock(conn: psycopg.Connection) -> None:
    conn.execute("LOCK TABLE sources IN SHARE ROW EXCLUSIVE MODE")


def resolve(conn: psycopg.Connection, source: Source) -> Source:
    """`source` as it can be saved: a subscription connected before keeps its login. SourceConflict if the
    name or the login belongs to another source."""
    old = get(conn, source.name, source.tenant)
    if old is not None and (old.kind, old.agent) != (source.kind, source.agent):
        raise SourceConflict(f"a source named {source.name!r} already exists; disconnect it or choose another name")
    if source.kind != "subscription":
        return source
    if old is not None:
        return replace(source, supplier=old.supplier)
    if other := by_supplier(conn, source.supplier):
        raise SourceConflict(f"this {source.agent} login is already connected as {other.name!r}; choose another "
                             "name with --name")
    return source


def save(conn: psycopg.Connection, source: Source) -> None:
    """Add a source, or update the one with the same name and kind; connecting again also clears a
    block (the user has just logged in again)."""
    with conn.transaction():
        _lock(conn)
        source, old = resolve(conn, source), get(conn, source.name, source.tenant)
        if old is not None and is_endpoint(old.supplier) and old.supplier != source.supplier:
            refuse_in_use(conn, source.name)
        values = asdict(source)
        conn.execute(
            f"INSERT INTO sources ({_COLUMNS}) VALUES ({', '.join(f'%({f})s' for f in _FIELDS)}) "
            f"ON CONFLICT (tenant, name) DO UPDATE SET {', '.join(f'{f} = EXCLUDED.{f}' for f in _FIELDS)}", values)
        if source.kind == "subscription":
            conn.execute("DELETE FROM supplier_throttles WHERE supplier = %s", (source.supplier,))
        conn.execute("UPDATE sources SET refused = '[]' WHERE tenant = %s AND name = %s", (source.tenant, source.name))      # it may be another plan now


def remove(conn: psycopg.Connection, name: str, tenant: str = LOCAL) -> Source | None:
    with conn.transaction():
        _lock(conn)
        source = get(conn, name, tenant)
        if source is not None:
            refuse_in_use(conn, name, tenant)
            conn.execute("DELETE FROM sources WHERE tenant = %s AND name = %s", (tenant, name))
        return source


def refuse_in_use(conn: psycopg.Connection, name: str, tenant: str = LOCAL) -> None:
    row = conn.execute(
        "SELECT id FROM jobs WHERE tenant = %s AND state <> 'closed' AND settings->'sources' @> "
        "jsonb_build_array(jsonb_build_object('name', %s::text)) LIMIT 1", (tenant, name)).fetchone()
    if row:
        raise SourceConflict(f"source {name!r} is used by job {row['id']}, which has not finished")


# ---------------------------------------------------------------- a job's sources

def select(available: list[Source], wanted: Iterable[str] | None, strategy: str) -> list[JobSource]:
    """The job's sources for `--source` values ("name" or "role=name"); None or empty = all."""
    known = {s.name: s for s in available}
    roles: dict[str, set[str]] = {}
    for item in wanted or ():
        role, sep, name = item.partition("=")
        if not sep:
            role, name = "", item
        elif role not in ROLES:
            raise SourceError(f"{item!r}: the role must be one of {ROLES}")
        if name not in known:
            raise SourceError(f"no connected source named {name!r} (connected: {', '.join(known) or 'none'})")
        roles.setdefault(name, set()).update([role] if role else ROLES)
    if not wanted:
        roles = {name: set(ROLES) for name in known}
    if not roles:
        raise SourceError("nothing is connected yet: connect a model or subscription first (`connect --help` lists them), "
                          "or name an agent with --agent")
    needed = ROLES if strategy == "planning_team" else ("work",)
    for role in needed:
        if not any(role in r for r in roles.values()):
            raise SourceError(f"strategy {strategy} needs a source for role {role!r}")
    out = []
    for name, r in roles.items():
        if not r & set(needed):
            raise SourceError(f"strategy {strategy} has no {'/'.join(sorted(r))} sessions for source {name!r}")
        s = known[name]
        out.append(JobSource(s.name, s.kind, s.agent, s.supplier, s.model, s.max_parallel, s.context_window,
                             tuple(x for x in ROLES if x in r)))
    return out


def snapshot(chosen: list[JobSource]) -> list[dict[str, Any]]:
    return [{**asdict(s), "roles": list(s.roles)} for s in chosen]


def common(values: Iterable[str]) -> str:
    distinct = set(values)
    return distinct.pop() if len(distinct) == 1 else MIXED


def job_sources(job: Mapping[str, Any]) -> list[JobSource]:
    stored = (job.get("settings") or {}).get("sources")
    if stored:
        return [JobSource(**{**s, "roles": tuple(s["roles"])}) for s in stored]
    # submitted with --agent: one source, limited only by the runner's own parallel limit
    kind = "subscription" if job["auth_mode"] == "owner_subscription" else "api"
    return [JobSource(job["agent"], kind, job["agent"], PROVIDERS[job["agent"]], job.get("model") or "", 1_000)]


def uses_login_volume(source: JobSource) -> bool:
    """False for --agent X --auth owner_subscription, which uses a token from the environment."""
    return source.subscription and source.supplier.startswith(SUBSCRIPTION_PREFIX)


def mixed(sources: list[JobSource]) -> list[JobSource]:
    """In turn one of each kind of agent, so that two Claude logins do not keep a Codex one waiting."""
    kinds: dict[str, list[JobSource]] = {}
    for s in sources:
        kinds.setdefault(s.agent, []).append(s)
    return [s for row in zip_longest(*kinds.values()) for s in row if s is not None]


def choose(sources: list[JobSource], role: str, turn: int, blocked: set[str], running: Mapping[str, int],
           other_than: str | None = None) -> JobSource | None:
    """The source for the next session, or None to wait. `turn` (lane + wave) rotates over the
    sources allowed for `role`; blocked ones are passed over.
    A busy one's turn goes to the one with the most room, but never from a plan to something that may cost
    money: then it is waited for.
    A blocked subscription's turn never goes to another login of the same CLI: that would get round the
    provider's limit. The other login still has its own turns.
    `other_than`: the source whose work is to be checked. Another kind of agent does it if one is free, but not
    one that may cost money when the maker's did not."""
    maker = next((s for s in sources if s.name == other_than), None)
    if maker is not None:
        others = [s for s in sources if s.agent != maker.agent and (s.subscription or s.kind == maker.kind)]
        if other := choose(others, role, turn, blocked, running):
            return other
    allowed = mixed([s for s in sources if role in s.roles])
    limited: set[str] = set()
    for i in range(len(allowed)):
        s = allowed[(turn + i) % len(allowed)]
        if s.name in blocked:
            if s.subscription:
                limited.add(s.agent)
        elif not (s.subscription and s.agent in limited):
            break
    else:
        return None

    def load(x: JobSource) -> float:
        return running.get(x.name, 0) / (x.max_parallel or MANY)
    if load(s) < 1:
        return s
    free = [x for x in allowed if load(x) < 1 and x.name not in blocked and (x.subscription or x.kind == s.kind)
            and not (x.subscription and x.agent in limited)]
    return min(free, key=load, default=None)


def busy(s: JobSource, running: Mapping[str, int]) -> bool:
    return s.max_parallel is not None and running.get(s.name, 0) >= s.max_parallel


def another(sources: list[JobSource], maker: str | None, blocked: set[str], running: Mapping[str, int]) -> JobSource | None:
    """The source for one who tests the work of `maker`: another kind of agent, else another login, else the same one. The rules
    of `choose` for money and limits hold, so None can mean to wait."""
    own = next((s for s in sources if s.name == maker), None)
    if own is None:
        return choose(sources, "work", 0, blocked, running)
    logins = [s for s in sources if s.agent == own.agent and s.name != own.name and (s.subscription or s.kind == own.kind)] if own.name not in blocked else []
    kinds = [s for s in sources if s.agent != own.agent and (s.subscription or s.kind == own.kind)]
    return choose(kinds, "work", 0, blocked, running) or choose(logins, "work", 0, blocked, running) or choose(sources, "work", 0, blocked, running)


def of_kind(sources: list[JobSource], kind: str, role: str, turn: int, blocked: set[str], running: Mapping[str, int]) -> JobSource | None:
    """The source for an agent that is to be of this kind (swarm.crew), or None to wait. If its limit is reached, another kind
    of agent does it, by the rules of `choose`."""
    mine = [s for s in sources if crew.kind_of(s) == kind]
    if not mine:
        return choose(sources, role, turn, blocked, running)
    found = choose(mine, role, turn, blocked, running)
    if found or any(s.name not in blocked and busy(s, running) for s in mine):
        return found
    return choose([s for s in sources if s.agent != mine[0].agent and (s.subscription or s.kind == mine[0].kind)], role, turn, blocked, running)


def of_agent(sources: list[JobSource], name: str, blocked: set[str], running: Mapping[str, int]) -> JobSource | None:
    """The source on which an agent that has a conversation goes on, or None to wait: its own one, as long as there is
    one. If that has reached its limit, or is not one of `sources`, another kind of agent takes over its work, never
    another login of the same CLI and nothing that may cost money when its own did not."""
    own = next((s for s in sources if s.name == name), None)
    if own is None:
        return choose(sources, "work", 0, blocked, running)
    if own.name not in blocked:
        return None if busy(own, running) else own
    return choose([s for s in sources if s.agent != own.agent and (s.subscription or s.kind == own.kind)], "work", 0, blocked, running)


def blocked_names(conn: psycopg.Connection, sources: list[JobSource], now) -> set[str]:
    return {s.name for s in sources if metering.throttled_until(conn, s.supplier, now) is not None}


def refused_model(cli: CliResult, ended_by: str, exit_code: int) -> bool:
    """Whether the CLI gave up at once because its login may not use the model."""
    return not cli.ok and ended_by == "completed" and exit_code != 0 and bool(_NO_MODEL.search(cli.summary[:600]))


def refuse_model(conn: psycopg.Connection, name: str, model: str, tenant: str = LOCAL) -> None:
    """Remember it, so that the orchestrator does not ask for it again."""
    conn.execute("UPDATE sources SET refused = refused || to_jsonb(%(m)s::text) WHERE tenant = %(t)s AND name = %(n)s AND NOT refused ? %(m)s", {"t": tenant, "m": model, "n": name})


def allow_model(conn: psycopg.Connection, name: str, model: str, tenant: str = LOCAL) -> None:
    """It worked: the plan may have changed since."""
    conn.execute("UPDATE sources SET refused = refused - %(m)s WHERE tenant = %(t)s AND name = %(n)s AND refused ? %(m)s", {"t": tenant, "m": model, "n": name})


def refused(conn: psycopg.Connection, tenant: str = LOCAL) -> dict[str, list[str]]:
    return {r["name"]: r["refused"] for r in conn.execute("SELECT name, refused FROM sources WHERE tenant = %s", (tenant,)).fetchall()}


def kinds(conn: psycopg.Connection, sources: list[Any], rate_version: str, now, tenant: str = LOCAL) -> tuple[crew.Kind, ...]:
    """What agents can be with these sources."""
    priced = {(r["supplier"], r["model"]) for r in conn.execute("SELECT supplier, model FROM rate_cards WHERE version = %s", (rate_version,)).fetchall()}
    return crew.kinds(sources, refused=refused(conn, tenant), blocked=blocked_names(conn, sources, now), priced=priced)


def block_reason(cli: CliResult, ended_by: str, exit_code: int) -> str | None:
    """Why a subscription CLI gave up, if it was its plan's limit or its login. Only a CLI that ended
    by itself with an error counts, and only the start of its message: the agent's own words about,
    say, a rate limiter in the code must not block the source."""
    if cli.ok or ended_by != "completed" or exit_code == 0:
        return None
    text = cli.summary[:300]
    if _LIMIT.search(text):
        return USAGE_LIMIT
    return LOGIN_EXPIRED if _LOGIN.search(text) else None
