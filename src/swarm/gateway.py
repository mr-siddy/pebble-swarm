"""The metering gateway: the only service an agent container can reach (spec §7.3, §7.3a).

Agents call `/anthropic/v1/messages?beta=true` (Claude Code) or `/openai/v1/responses` (Codex)
with their lease token as the API key (`Authorization: Bearer`, or `x-api-key`). Per request:

1. Path, method and query are checked without touching the DB: the raw and decoded path must
   equal an allow-listed path exactly; Anthropic accepts only the query `beta=true`, OpenAI none.
2. The lease token is resolved (401; cached per token hash for LEASE_CACHE_TTL_S, see below) and
   the attempt's supplier must match the route (403).
3. The body is read with a size cap (413) and a total read timeout (408), then parsed, checked
   against gateway_policy's allow-lists and re-serialised in a worker thread behind a global
   limiter (400). The forwarded body is the canonical re-serialisation, so upstream sees exactly
   what was checked; OpenAI gets `store: false` and a default `max_output_tokens` if absent.
4. Metered paths: ONE DB transaction with the attempt row locked re-checks the attempt is current,
   reserves the worst-case cost against remaining hold minus unsettled reservations (402) with at
   most 4 requests in flight per attempt (429), and records lease progress. count_tokens is never
   pre-checked, never charged, records no progress and is rate-limited per attempt (429).
5. Headers are rebuilt from an allow-list and the real key is set. The response streams through
   with allow-listed headers; upstream 401/403 bodies are replaced with a generic error.
6. Metering when the response ends, fails, or the client disconnects (never while streaming), in
   one transaction that writes the usage row, its charge and the reservation's settlement:
   * complete usage with only priced dimensions -> its price;
   * anything else (incomplete stream, client disconnect, a body too large to parse, a 2xx without
     usage, a lost lease, a dimension we do not price) -> at least the reserved worst case,
     flagged estimated (unpriced dimensions are logged);
   * a non-2xx response or a request that never reached upstream -> released, no charge;
   * a gateway crash or DB failure leaves the reservation unsettled, and settlement (1d) charges
     it at worst case via metering.settle_stale_reservations.
   The idempotency key (usage_events.provider_request_id) is the reservation id: gateway-generated,
   one per upstream call. The provider's request id is stored as upstream_request_id.
7. While a response streams, the attempt is re-checked every LEASE_CHECK_INTERVAL_S; if it was
   fenced, the stream is cut (upstream closed) and charged at worst case.
8. Upstream 429s on metered paths record a supplier throttle (retry-after, capped at 300 s).

Lease cache window: a token's lease is cached for at most LEASE_CACHE_TTL_S (5 s). Metered
requests re-check the attempt inside the reservation transaction, so a fenced lease is refused
immediately there; only count_tokens (free, rate-limited) can pass with a lease fenced up to 5 s
earlier.

Body cap: the CLIs' requests measured 32-34 KB (Codex) and 88-90 KB (Claude Code) at the start of
a session and grow with the conversation: a full 200k/400k-token context is roughly 1-3 MB of
JSON and Claude Code inlines images (base64, resized) and PDFs. 8 MiB leaves room for that.
Larger bodies are not a money risk (the worst-case pre-check prices every 3 bytes as an input
token), and memory is bounded by the global parse limiter and uvicorn's limit_concurrency.

Logs never contain lease tokens, API keys or request/response bodies.
"""
from __future__ import annotations

import hashlib
import io
import json
import logging
import math
import os
import tarfile
import threading
import time
import uuid
from collections import OrderedDict, deque
from contextlib import asynccontextmanager
from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
from typing import Callable
from urllib.parse import unquote
from uuid import UUID

import anyio
import httpx
import psycopg
from fastapi import FastAPI
from starlette.requests import ClientDisconnect, Request
from starlette.responses import JSONResponse, Response, StreamingResponse

from swarm import db, leases, metering, resources, sources
from swarm.gateway_policy import (ALLOWED_QUERIES, ANTHROPIC_VERSIONS, FORWARD_REQUEST_HEADERS,
                                  FORWARD_RESPONSE_HEADERS, PolicyError, check_anthropic, check_betas,
                                  check_openai, drop_ask_user)
from swarm.leases import ActiveLease
from swarm.money import Rate, Usage
from swarm.usage_parse import ParsedUsage, StreamMeter, parse_response

log = logging.getLogger("swarm.gateway")

GATEWAY_IMAGE = "swarm-gateway:1"
DEFAULT_PORT = 8787
MAX_BODY_BYTES = 8 * 1024 * 1024
BODY_READ_TIMEOUT_S = 60.0
MAX_BUFFERED_RESPONSE_BYTES = 32 * 1024 * 1024   # non-stream bodies kept for usage parsing
DEFAULT_RETRY_AFTER_S = 30.0
MAX_THROTTLE_S = 300.0
LEASE_CACHE_TTL_S = 5.0
LEASE_CACHE_SIZE = 10_000
RATE_CACHE_TTL_S = 60.0
LEASE_CHECK_INTERVAL_S = 3.0
COUNT_TOKENS_PER_MINUTE = 30
PARSE_CONCURRENCY = 2
REQUEST_POOL_SIZE = 8
METERING_POOL_SIZE = 4           # separate, so settlement never waits behind new requests
UPSTREAM_LIMITS = httpx.Limits(max_connections=256, max_keepalive_connections=32, keepalive_expiry=30)
UVICORN_LIMIT_CONCURRENCY = 256

# Upstream paths that may be forwarded, and whether each is metered.
ALLOWED_PATHS: dict[str, dict[str, bool]] = {
    "anthropic": {"v1/messages": True, "v1/messages/count_tokens": False},
    "openai": {"v1/responses": True},
}
# Failures that prove the request never reached upstream (nothing can have been billed).
NOT_SENT = (httpx.ConnectError, httpx.ConnectTimeout, httpx.PoolTimeout, httpx.UnsupportedProtocol)


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


@dataclass(frozen=True)
class GatewayConfig:
    database_url: str = field(repr=False)
    upstreams: dict[str, str]             # {"anthropic": "https://api.anthropic.com", "openai": "https://api.openai.com"}
    api_keys: dict[str, str] = field(repr=False)   # real keys; never logged, never returned
    # keys of connected endpoints, by the name of their environment variable (sources.key_env)
    endpoint_keys: dict[str, str] = field(default_factory=dict, repr=False)
    default_max_output_tokens: int = 32_000
    request_timeout_s: float = 600.0


# ---------------------------------------------------------------- database access

class _ConnectionPool:
    """A few autocommit psycopg connections used from worker threads, one short step at a time.
    Its own capacity limiter bounds the threads, so waiting happens in the event loop, not in
    worker threads (a busy request pool can't starve the metering pool of threads)."""

    def __init__(self, url: str, size: int) -> None:
        self._url = url
        self._idle: list[psycopg.Connection] = []
        self._lock = threading.Lock()
        self._limiter = anyio.CapacityLimiter(size)
        self._closed = False

    def _call(self, fn):
        with self._lock:
            conn = self._idle.pop() if self._idle else None
        if conn is None or conn.closed:
            conn = db.connect(self._url)
        try:
            return fn(conn)
        finally:
            healthy = (not conn.closed and not conn.broken
                       and conn.info.transaction_status == psycopg.pq.TransactionStatus.IDLE)
            with self._lock:
                if healthy and not self._closed:
                    self._idle.append(conn)
                    conn = None
            if conn is not None:
                conn.close()

    async def run(self, fn):
        return await anyio.to_thread.run_sync(self._call, fn, limiter=self._limiter)

    def close(self) -> None:
        with self._lock:
            self._closed = True
            idle, self._idle = self._idle, []
        for conn in idle:
            conn.close()


class _Pools:
    def __init__(self, url: str) -> None:
        self.requests = _ConnectionPool(url, REQUEST_POOL_SIZE)
        self.metering = _ConnectionPool(url, METERING_POOL_SIZE)

    def close(self) -> None:
        self.requests.close()
        self.metering.close()


class _TTLCache:
    def __init__(self, ttl: float, size: int) -> None:
        self.ttl, self.size = ttl, size
        self._items: OrderedDict = OrderedDict()

    def get(self, key):
        hit = self._items.get(key)
        if hit is None or hit[0] < time.monotonic():
            self._items.pop(key, None)
            return None
        return hit[1]

    def put(self, key, value) -> None:
        self._items[key] = (time.monotonic() + self.ttl, value)
        self._items.move_to_end(key)
        while len(self._items) > self.size:
            self._items.popitem(last=False)


# ---------------------------------------------------------------- errors

ANTHROPIC_TYPES = {400: "invalid_request_error", 401: "authentication_error", 403: "permission_error",
                   404: "not_found_error", 408: "timeout_error", 413: "request_too_large",
                   429: "rate_limit_error", 502: "api_error", 503: "api_error"}
OPENAI_CODES = {401: "invalid_api_key", 403: "permission_denied", 404: "not_found", 408: "timeout",
                413: "request_too_large", 429: "rate_limit_exceeded", 502: "upstream_error",
                503: "service_unavailable"}


def error_response(supplier: str, status: int, message: str, etype: str | None = None,
                   headers: dict | None = None) -> JSONResponse:
    """An error shaped like the supplier's own, so the CLI reports it sensibly."""
    if supplier == "anthropic":
        body = {"type": "error", "error": {"type": etype or ANTHROPIC_TYPES.get(status, "api_error"),
                                           "message": message}}
    else:
        otype = etype or ("invalid_request_error" if status < 500 else "server_error")
        body = {"error": {"message": message, "type": otype, "param": None,
                          "code": etype or OPENAI_CODES.get(status)}}
    return JSONResponse(body, status_code=status, headers=headers)


class _Reject(Exception):
    def __init__(self, status: int, message: str, etype: str | None = None,
                 headers: dict | None = None) -> None:
        super().__init__(message)
        self.status, self.message, self.etype, self.headers = status, message, etype, headers


# ---------------------------------------------------------------- request helpers

def allowed_path(scope, supplier: str) -> str | None:
    """The allow-listed upstream path this request names, or None.

    Both the raw (undecoded) and decoded path must be exactly `/<supplier>/<allowed path>`, so
    percent-encoding, dot segments, doubled slashes or any other variation is rejected rather than
    normalised. The query string is not part of the match (see ALLOWED_QUERIES).
    """
    raw = scope.get("raw_path")
    raw_text = raw.split(b"?", 1)[0].decode("latin-1") if raw else scope.get("path", "")
    decoded = scope.get("path", "")
    prefix = f"/{supplier}/"
    for candidate in ALLOWED_PATHS[supplier]:
        want = prefix + candidate
        if raw_text == want and decoded == want and unquote(raw_text) == want:
            return candidate
    return None


def lease_token(headers) -> str | None:
    """`Authorization: Bearer` (what Claude Code and Codex send), else `x-api-key`."""
    scheme, _, value = headers.get("authorization", "").partition(" ")
    if scheme.lower() == "bearer" and value.strip():
        return value.strip()
    token = headers.get("x-api-key", "").strip()
    return token or None


def forward_headers(headers, supplier: str, api_key: str | None) -> dict[str, str]:
    """Allow-listed client headers plus the real credential. Client-supplied credentials, request
    ids, cookies, hop-by-hop and encoding headers are never forwarded."""
    allowed = FORWARD_REQUEST_HEADERS[supplier]
    out = {name.lower(): value for name, value in headers.items() if name.lower() in allowed}
    out["accept-encoding"] = "identity"   # bodies must stay readable for metering
    out["content-type"] = "application/json"
    if supplier == "anthropic":
        out["x-api-key"] = api_key
    elif api_key:           # a local endpoint may need none
        out["authorization"] = f"Bearer {api_key}"
    return out


def response_headers(headers) -> dict[str, str]:
    return {k: v for k, v in headers.items() if k.lower() in FORWARD_RESPONSE_HEADERS}


def _no_duplicates(pairs):
    obj = {}
    for k, v in pairs:
        if k in obj:
            raise ValueError(f"duplicate key {k!r}")
        obj[k] = v
    return obj


def _no_constants(name):
    raise ValueError(f"invalid json constant {name}")


def parse_body(raw: bytes) -> dict:
    """Strict JSON: duplicate keys are refused so upstream cannot read a different max_tokens."""
    try:
        obj = json.loads(raw, object_pairs_hook=_no_duplicates, parse_constant=_no_constants)
    except (ValueError, RecursionError) as e:
        if "duplicate key" in str(e):
            raise _Reject(400, "request body has a duplicate key") from None
        raise _Reject(400, "request body is not valid json") from None
    if not isinstance(obj, dict):
        raise _Reject(400, "request body must be a json object")
    return obj


def _positive_int(value) -> bool:
    return isinstance(value, int) and not isinstance(value, bool) and value >= 1


@dataclass(frozen=True)
class _Prepared:
    model: str
    forwarded: bytes
    max_output: int
    defaulted: bool = False         # the client set no output limit: ours, still adjustable


def prepare(raw: bytes, supplier: str, path: str, default_max_output_tokens: int) -> _Prepared:
    """Parse, check against the allow-lists and re-serialise a request body (CPU-bound: run it in
    a worker thread)."""
    body = parse_body(raw)
    model = body.get("model")
    if not isinstance(model, str) or not model:
        raise _Reject(400, "model: a model name is required")
    metered = ALLOWED_PATHS[supplier][path]
    max_output, defaulted = 0, False
    try:
        if supplier == "anthropic":
            check_anthropic(body, count_tokens=not metered)
            if metered:
                max_output = body.get("max_tokens")
                if not _positive_int(max_output):
                    raise _Reject(400, "max_tokens: a positive integer is required")
        else:
            body.setdefault("store", False)
            drop_ask_user(body)
            check_openai(body)
            max_output = body.get("max_output_tokens")
            if max_output is None:
                max_output = body["max_output_tokens"] = default_max_output_tokens
                defaulted = True
            elif not _positive_int(max_output):
                raise _Reject(400, "max_output_tokens: must be a positive integer")
    except PolicyError as e:
        raise _Reject(400, str(e)) from None
    forwarded = json.dumps(body, ensure_ascii=False, separators=(",", ":")).encode()
    return _Prepared(model, forwarded, max_output, defaulted)


def fit_output(prepared: _Prepared, rate, hold_micros: int) -> _Prepared:
    """Lower an output limit we chose ourselves to what suits the session's hold."""
    limit = metering.output_limit(rate, hold_micros, prepared.max_output)
    if not prepared.defaulted or limit >= prepared.max_output:
        return prepared
    body = json.loads(prepared.forwarded)
    body["max_output_tokens"] = limit
    forwarded = json.dumps(body, ensure_ascii=False, separators=(",", ":")).encode()
    return _Prepared(prepared.model, forwarded, limit, True)


def retry_after_seconds(headers, now: datetime) -> float:
    value: float | None = None
    try:
        if headers.get("retry-after-ms"):
            value = float(headers["retry-after-ms"]) / 1000
        elif headers.get("retry-after"):
            text = headers["retry-after"].strip()
            try:
                value = float(text)
            except ValueError:
                value = (parsedate_to_datetime(text) - now).total_seconds()
    except (ValueError, TypeError, OverflowError):
        value = None
    if value is None or not math.isfinite(value) or value < 0:
        return DEFAULT_RETRY_AFTER_S
    return min(value, MAX_THROTTLE_S)


def attempt_is_current(conn, attempt_id: UUID) -> bool:
    row = conn.execute(
        """
        SELECT 1 FROM attempts a JOIN tasks t ON t.id = a.task_id JOIN jobs j ON j.id = a.job_id
        WHERE a.id = %s AND a.state = 'running' AND a.epoch = t.epoch AND j.state = 'open'
        """,
        (attempt_id,),
    ).fetchone()
    return row is not None


# ---------------------------------------------------------------- metering of one response

class _Meter:
    def __init__(self, supplier: str, sse: bool, forwarded_body: bytes, model: str) -> None:
        self.supplier = supplier
        self.body = forwarded_body
        self.model = model
        self.stream = StreamMeter(supplier) if sse else None
        self.buffer: list[bytes] | None = []
        self.size = 0
        self.cut = False          # the response did not run to its end (disconnect, error, lease lost)

    def feed(self, chunk: bytes) -> None:
        if self.stream is not None:
            self.stream.feed(chunk)
        elif self.buffer is not None:
            self.size += len(chunk)
            if self.size > MAX_BUFFERED_RESPONSE_BYTES:
                self.buffer = None
            else:
                self.buffer.append(chunk)

    def result(self) -> ParsedUsage:
        """Always a ParsedUsage, recorded under the request's model; complete only if the
        response ran to its end and carried final usage."""
        if self.stream is not None:
            parsed = self.stream.result()
        else:
            parsed = parse_response(self.supplier, b"".join(self.buffer)) if self.buffer is not None else None
        estimated_input = metering.estimate_input_tokens(self.body)
        if parsed is None:
            return ParsedUsage(self.model, Usage(input_tokens=estimated_input), complete=False)
        usage = parsed.usage
        if not parsed.complete and usage.input_tokens == 0:
            usage = replace(usage, input_tokens=estimated_input)
        return ParsedUsage(self.model, usage, parsed.complete and not self.cut, parsed.unpriced)


class _LeaseLost(Exception):
    pass


class _ProxiedResponse(StreamingResponse):
    """Streams the upstream body through; `finish` runs once when the response ends, fails, or the
    client disconnects (shielded from cancellation, so metering always completes)."""

    def __init__(self, content, finish, **kwargs) -> None:
        super().__init__(content, **kwargs)
        self._finish = finish

    async def __call__(self, scope, receive, send) -> None:
        try:
            await super().__call__(scope, receive, send)
        except ClientDisconnect:
            log.info("gateway: client disconnected mid-response")  # not an application error
        except _LeaseLost:
            pass   # response cut on purpose; the server closes the connection
        finally:
            with anyio.CancelScope(shield=True):
                await self._finish()


# ---------------------------------------------------------------- app

def create_app(config: GatewayConfig, clock: Callable[[], datetime] = utcnow,
               transport: httpx.AsyncBaseTransport | None = None) -> FastAPI:
    pools = _Pools(config.database_url)
    parse_limiter = anyio.CapacityLimiter(PARSE_CONCURRENCY)
    lease_cache = _TTLCache(LEASE_CACHE_TTL_S, LEASE_CACHE_SIZE)
    rate_cache = _TTLCache(RATE_CACHE_TTL_S, 1_000)
    count_calls: dict[UUID, deque] = {}
    client = httpx.AsyncClient(
        transport=transport, limits=UPSTREAM_LIMITS,
        timeout=httpx.Timeout(config.request_timeout_s, connect=min(30.0, config.request_timeout_s)),
        follow_redirects=False, trust_env=False,
    )

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        yield
        await client.aclose()
        pools.close()

    app = FastAPI(title="swarm gateway", docs_url=None, redoc_url=None, openapi_url=None, lifespan=lifespan)
    app.router.redirect_slashes = False
    app.state.pool = pools
    app.state.client = client
    app.state.config = config
    app.state.parse_limiter = parse_limiter

    @app.get("/healthz")
    async def healthz() -> dict:
        return {"ok": True}

    # ---- steps

    async def authorise(token: str, supplier: str, now: datetime) -> tuple[ActiveLease, str]:
        key = hashlib.sha256(token.encode()).hexdigest()
        cached = lease_cache.get(key)
        if cached is None:
            def step(conn):
                lease = leases.resolve_token(conn, token, now)
                if lease is None:
                    return None, None
                row = conn.execute("SELECT rate_card_version FROM jobs WHERE id = %s", (lease.job_id,)).fetchone()
                return lease, row["rate_card_version"]
            try:
                cached = await pools.requests.run(step)
            except Exception:
                log.exception("gateway: database error while authorising")
                raise _Reject(503, "gateway unavailable") from None
            lease_cache.put(key, cached)
        lease, rate_version = cached
        if lease is None or lease.lease_expires_at <= now:
            log.info("gateway: %s -> 401 invalid or expired lease", supplier)
            raise _Reject(401, "invalid, expired or revoked lease token")
        # a connected endpoint speaks the OpenAI Responses API, so its sessions use that route
        if lease.supplier != supplier and not (supplier == "openai" and sources.is_endpoint(lease.supplier)):
            log.info("gateway: %s -> 403 attempt %s belongs to %s", supplier, lease.attempt_id, lease.supplier)
            raise _Reject(403, f"this lease is not valid for {supplier}")
        return lease, rate_version

    async def read_body(request: Request) -> bytes:
        declared = request.headers.get("content-length")
        if declared is not None:
            try:
                too_big = int(declared) > MAX_BODY_BYTES
            except ValueError:
                raise _Reject(400, "invalid content-length") from None
            if too_big:
                raise _Reject(413, f"request body exceeds {MAX_BODY_BYTES} bytes")
        chunks, size = [], 0
        try:
            with anyio.fail_after(BODY_READ_TIMEOUT_S):
                async for chunk in request.stream():
                    size += len(chunk)
                    if size > MAX_BODY_BYTES:
                        raise _Reject(413, f"request body exceeds {MAX_BODY_BYTES} bytes")
                    chunks.append(chunk)
        except TimeoutError:
            raise _Reject(408, "request body was not received in time") from None
        except ClientDisconnect:
            raise _Reject(400, "client disconnected") from None
        return b"".join(chunks)

    async def endpoint_for(name: str) -> sources.Source:
        hit = rate_cache.get(name)
        if hit is None:
            try:
                hit = await pools.requests.run(lambda conn: sources.by_supplier(conn, name))
            except Exception:
                log.exception("gateway: database error while reading an endpoint")
                raise _Reject(503, "gateway unavailable") from None
            if hit is None:
                raise _Reject(503, "this endpoint is no longer connected")
            rate_cache.put(name, hit)
        return hit

    def rate_step(rate_version: str, supplier: str, model: str):
        key = (rate_version, supplier, model)

        def load(conn) -> Rate | None:
            rate = rate_cache.get(key)
            if rate is None:
                rate = metering.load_rate(conn, rate_version, supplier, model)
                if rate is not None:
                    rate_cache.put(key, rate)
            return rate
        return load

    def count_tokens_allowed(attempt_id: UUID) -> bool:
        calls = count_calls.setdefault(attempt_id, deque())
        mono = time.monotonic()
        while calls and calls[0] <= mono - 60:
            calls.popleft()
        if len(calls) >= COUNT_TOKENS_PER_MINUTE:
            return False
        calls.append(mono)
        if len(count_calls) > LEASE_CACHE_SIZE:   # forget idle attempts
            for k in [k for k, v in count_calls.items() if not v or v[-1] <= mono - 60]:
                count_calls.pop(k, None)
        return True

    # ---- request handling

    async def proxy(request: Request, supplier: str) -> Response:
        path = allowed_path(request.scope, supplier)
        if path is None or request.method != "POST":
            # e.g. an endpoint a CLI needs that is not allow-listed (Codex's /responses/compact)
            log.info("gateway: %s %s %r -> 404", supplier, request.method, request.url.path[:200])
            return error_response(supplier, 404, "not found")
        try:
            return await _proxy(request, supplier, path)
        except _Reject as r:
            if r.status == 400:   # an allow-list or format rejection: name the field, never the body
                log.info("gateway: %s /%s -> 400 %s", supplier, path, r.message[:300])
            return error_response(supplier, r.status, r.message, r.etype, r.headers)

    async def _proxy(request: Request, supplier: str, path: str) -> Response:
        query = request.scope.get("query_string", b"")
        if query not in ALLOWED_QUERIES[supplier]:
            raise _Reject(400, "query parameters are not allowed through this gateway")
        encoding = request.headers.get("content-encoding", "identity").strip().lower()
        if encoding != "identity":
            raise _Reject(400, "compressed request bodies are not supported")
        if supplier == "anthropic":
            version = request.headers.get("anthropic-version")
            if version is not None and version not in ANTHROPIC_VERSIONS:
                raise _Reject(400, f"anthropic-version {version!r} is not allowed through this gateway")
            try:
                for value in request.headers.getlist("anthropic-beta"):
                    check_betas(value)
            except PolicyError as e:
                raise _Reject(400, str(e)) from None
        token = lease_token(request.headers)
        if token is None:
            raise _Reject(401, "missing api key")
        now = clock()
        lease, rate_version = await authorise(token, supplier, now)

        raw = await read_body(request)
        base, api_key = config.upstreams[supplier].rstrip("/") + "/" + path, config.api_keys.get(supplier)
        needs_key, max_output = True, config.default_max_output_tokens
        if sources.is_endpoint(lease.supplier):
            ep = await endpoint_for(lease.supplier)
            base = sources.container_url(ep.base_url) + path.removeprefix("v1")   # base_url ends in /v1
            api_key, needs_key = config.endpoint_keys.get(ep.key_env or ""), ep.key_env is not None
            if ep.context_window:
                max_output = min(max_output, ep.context_window // 4)
        prepared = await anyio.to_thread.run_sync(prepare, raw, supplier, path, max_output,
                                                  limiter=parse_limiter)
        del raw
        metered = ALLOWED_PATHS[supplier][path]
        if needs_key and not api_key:
            raise _Reject(503, f"supplier {lease.supplier} is not configured on this gateway")

        reservation: metering.Reservation | None = None
        if metered:
            load_rate = rate_step(rate_version, lease.supplier, prepared.model)

            def reserve_step(conn):
                rate = load_rate(conn)
                if rate is None:
                    return None, None, prepared
                req = prepared
                if req.defaulted:
                    hold = conn.execute("SELECT hold_micros FROM attempts WHERE id = %s",
                                        (lease.attempt_id,)).fetchone()["hold_micros"]
                    req = fit_output(req, rate, int(hold))
                worst = metering.worst_case_cost(rate, req.forwarded, req.max_output)
                res = metering.try_reserve(conn, lease, worst, model=req.model, now=now)
                if res.id is not None:
                    leases.record_progress(conn, lease.attempt_id, now)
                return rate, res, req
            try:
                rate, reservation, prepared = await pools.requests.run(reserve_step)
            except Exception:
                log.exception("gateway: database error while reserving")
                raise _Reject(503, "gateway unavailable") from None
            if rate is None:
                raise _Reject(400, f"model: {prepared.model!r} is not on this job's rate card")
            if reservation.refused == "lease":
                raise _Reject(401, "invalid, expired or revoked lease token")
            if reservation.refused == "in_flight":
                raise _Reject(429, f"at most {metering.MAX_IN_FLIGHT_PER_ATTEMPT} requests may be in flight "
                                   "per attempt", headers={"retry-after": "1"})
            if reservation.refused == "budget":
                log.info("gateway: %s /%s -> 402 attempt %s worst case %d > available %d", supplier, path,
                         lease.attempt_id, reservation.worst_case, reservation.available)
                raise _Reject(402, f"budget exhausted: this request could cost up to {reservation.worst_case} "
                                   f"micro-dollars but the attempt has {reservation.available} available",
                              "budget_exhausted")
        else:
            try:
                rate = await pools.requests.run(rate_step(rate_version, supplier, prepared.model))
            except Exception:
                log.exception("gateway: database error while pricing")
                raise _Reject(503, "gateway unavailable") from None
            if rate is None:
                raise _Reject(400, f"model: {prepared.model!r} is not on this job's rate card")
            if not count_tokens_allowed(lease.attempt_id):
                raise _Reject(429, f"at most {COUNT_TOKENS_PER_MINUTE} token counts per minute per attempt",
                              headers={"retry-after": "10"})

        return await forward(request, supplier, path, lease, prepared, rate, reservation, api_key, query,
                             base)

    async def forward(request, supplier, path, lease, prepared, rate, reservation, api_key, query,
                      base) -> Response:
        url = httpx.URL(base)
        if query:
            url = url.copy_with(query=query)
        upstream_request = client.build_request(
            "POST", url, headers=forward_headers(request.headers, supplier, api_key), content=prepared.forwarded)
        rid = reservation.id if reservation is not None else None
        try:
            upstream = await client.send(upstream_request, stream=True)
        except Exception as e:  # noqa: BLE001 - any failure to reach upstream is a 502
            log.warning("gateway: %s /%s attempt %s upstream failed (%s)", supplier, path, lease.attempt_id,
                        type(e).__name__)
            if rid is not None:
                if isinstance(e, NOT_SENT):
                    await _release(lease, rid)
                else:   # it may have been processed and billed: worst case
                    meter = _Meter(supplier, False, prepared.forwarded, prepared.model)
                    meter.buffer = None
                    await _record(lease, rid, None, meter.result(), rate, reservation.worst_case)
            raise _Reject(502, "upstream provider unreachable") from None

        status = upstream.status_code
        log.info("gateway: %s /%s attempt %s model %s -> %d", supplier, path, lease.attempt_id,
                 prepared.model, status)
        if status == 429 and rid is not None:
            await _throttle(lease.supplier, lease, upstream.headers)
        if status in (401, 403):
            await upstream.aclose()
            if rid is not None:
                await _release(lease, rid)
            log.error("gateway: upstream %s rejected the gateway's credentials (%d)", supplier, status)
            return error_response(supplier, status, "the upstream provider refused this gateway's credentials")

        ok = 200 <= status < 300
        meter = (_Meter(supplier, upstream.headers.get("content-type", "").startswith("text/event-stream"),
                        prepared.forwarded, prepared.model) if rid is not None and ok else None)
        upstream_id = upstream.headers.get("request-id") or upstream.headers.get("x-request-id")
        done = False

        async def chunks():
            next_check = time.monotonic() + LEASE_CHECK_INTERVAL_S
            try:
                async for chunk in upstream.aiter_bytes():
                    if meter is not None:
                        meter.feed(chunk)
                        if time.monotonic() >= next_check:
                            next_check = time.monotonic() + LEASE_CHECK_INTERVAL_S
                            if not await _still_current(lease):
                                meter.cut = True
                                log.warning("gateway: attempt %s was fenced mid-response; cutting it",
                                            lease.attempt_id)
                                raise _LeaseLost()
                    yield chunk
            except httpx.HTTPError as e:
                log.warning("gateway: %s /%s attempt %s upstream stream failed (%s)", supplier, path,
                            lease.attempt_id, type(e).__name__)
                raise

        completed = False

        async def body():
            nonlocal completed
            async for chunk in chunks():
                yield chunk
            completed = True

        async def finish() -> None:
            nonlocal done
            if done:
                return
            done = True
            try:
                await upstream.aclose()
            except Exception:  # noqa: BLE001
                log.warning("gateway: error closing upstream response")
            if rid is None:
                return
            if meter is None:   # non-2xx: nothing billed
                await _release(lease, rid)
                return
            if not completed:
                meter.cut = True
            await _record(lease, rid, upstream_id, meter.result(), rate, reservation.worst_case)

        return _ProxiedResponse(body(), finish, status_code=status, headers=response_headers(upstream.headers))

    async def _still_current(lease: ActiveLease) -> bool:
        try:
            return await pools.requests.run(lambda conn: attempt_is_current(conn, lease.attempt_id))
        except Exception:
            log.exception("gateway: lease check failed")
            return True   # don't cut on our own DB trouble; the reservation still bounds the cost

    async def _throttle(supplier: str, lease: ActiveLease, headers) -> None:
        now = clock()
        until = now + timedelta(seconds=retry_after_seconds(headers, now))
        try:
            await pools.metering.run(lambda conn: metering.record_throttle(conn, supplier, until, lease.attempt_id))
            log.info("gateway: %s throttled until %s (attempt %s)", supplier, until.isoformat(), lease.attempt_id)
        except Exception:
            log.exception("gateway: failed to record throttle")

    async def _release(lease: ActiveLease, rid: UUID) -> None:
        try:
            await pools.metering.run(lambda conn: metering.release_reservation(conn, lease.attempt_id, rid))
        except Exception:
            log.exception("gateway: reservation %s not released (it will settle at worst case)", rid)

    async def _record(lease: ActiveLease, rid: UUID, upstream_id: str | None, parsed: ParsedUsage,
                      rate: Rate, worst_case: int) -> None:
        exact = parsed.complete and not parsed.unpriced
        if parsed.unpriced:
            log.warning("gateway: attempt %s usage reports unpriced %s; charging worst case",
                        lease.attempt_id, ",".join(parsed.unpriced))
        min_cost = 0 if exact else worst_case
        if not exact:
            parsed = replace(parsed, complete=False)
        try:
            result = await pools.metering.run(lambda conn: metering.record_usage(
                conn, lease, str(rid), parsed, rate, reservation_id=rid,
                upstream_request_id=upstream_id, min_cost=min_cost))
        except ValueError as e:
            log.error("gateway: usage for attempt %s not recorded: %s", lease.attempt_id, e)
            return
        except Exception:
            log.exception("gateway: usage for attempt %s not recorded (reservation %s stays unsettled)",
                          lease.attempt_id, rid)
            return
        u = parsed.usage
        log.info("gateway: metered attempt %s model %s in=%d out=%d cache_r=%d cache_w=%d charged=%d "
                 "absorbed=%d estimated=%s", lease.attempt_id, parsed.model, u.input_tokens, u.output_tokens,
                 u.cache_read_tokens, u.cache_write_tokens, result.charged, result.absorbed, not exact)

    async def anthropic(request: Request) -> Response:
        return await proxy(request, "anthropic")

    async def openai(request: Request) -> Response:
        return await proxy(request, "openai")

    # Every method is routed here so that non-POST requests get the supplier-shaped 404.
    methods = ["GET", "HEAD", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"]
    app.add_route("/anthropic/{path:path}", anthropic, methods=methods)
    app.add_route("/openai/{path:path}", openai, methods=methods)
    return app


# ---------------------------------------------------------------- image and entry point

def build_image(client, tag: str = GATEWAY_IMAGE) -> str:
    """Build images/gateway/Dockerfile from a minimal context (Dockerfile, pyproject, lock, our code).
    The gateway runs that code as another user, so the host's modes and owners are not kept."""
    def ours(t: tarfile.TarInfo) -> tarfile.TarInfo | None:
        parts = t.name.split("/")
        if "__pycache__" in parts or "_bundle" in parts or t.name.endswith(".pyc"):
            return None
        t.mode = 0o755 if t.isdir() else 0o644
        t.uid, t.gid, t.uname, t.gname = 0, 0, "", ""
        return t

    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w") as tar:
        tar.add(resources.path("images", "gateway", "Dockerfile"), arcname="Dockerfile", filter=ours)
        tar.add(resources.path("pyproject.toml"), arcname="pyproject.toml", filter=ours)
        tar.add(resources.path("uv.lock"), arcname="uv.lock", filter=ours)
        tar.add(resources.PACKAGE, arcname="src/swarm", filter=ours)
    buf.seek(0)
    client.images.build(fileobj=buf, custom_context=True, tag=tag, rm=True, forcerm=True)
    return tag


def config_from_env(env=None) -> GatewayConfig:
    """Config from the environment. SWARM_DATABASE_URL is required (no credentialed default)."""
    env = os.environ if env is None else env
    database_url = env.get("SWARM_DATABASE_URL")
    if not database_url:
        raise ValueError("SWARM_DATABASE_URL is required")
    keys = {s: env[v] for s, v in (("anthropic", "ANTHROPIC_API_KEY"), ("openai", "OPENAI_API_KEY")) if env.get(v)}
    return GatewayConfig(
        database_url=database_url,
        upstreams={
            "anthropic": env.get("SWARM_UPSTREAM_ANTHROPIC", "https://api.anthropic.com"),
            "openai": env.get("SWARM_UPSTREAM_OPENAI", "https://api.openai.com"),
        },
        api_keys=keys,
        endpoint_keys=json.loads(env.get("SWARM_ENDPOINT_KEYS") or "{}"),
    )


def main() -> None:
    import uvicorn

    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")
    for noisy in ("httpx", "httpcore"):
        logging.getLogger(noisy).setLevel(logging.WARNING)
    try:
        config = config_from_env()
    except ValueError as e:
        log.error("gateway: %s", e)
        raise SystemExit(2) from None
    port = int(os.environ.get("PORT", DEFAULT_PORT))
    log.info("gateway: starting on port %d; suppliers with keys: %s", port, sorted(config.api_keys))
    uvicorn.run(create_app(config), host=os.environ.get("HOST", "0.0.0.0"), port=port, access_log=False,
                server_header=False, proxy_headers=False, log_level="info",
                limit_concurrency=UVICORN_LIMIT_CONCURRENCY, timeout_keep_alive=30)


if __name__ == "__main__":
    main()
