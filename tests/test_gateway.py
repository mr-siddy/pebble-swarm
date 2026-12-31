"""Gateway tests: in-process (gateway ASGI app -> fake provider ASGI app) plus one Docker test."""
from __future__ import annotations

import asyncio
import gzip
import json
import logging
import threading
import time
from dataclasses import dataclass
from datetime import timedelta
from pathlib import Path
from uuid import UUID

import httpx
import psycopg
import pytest

from swarm import fakeprovider, leases, ledger, metering, scheduler
from swarm.fakeprovider import FakeScript
from swarm.gateway import GatewayConfig, create_app
from swarm.money import Rate, Usage, price
from tests.conftest import TEST_DATABASE_URL

REAL_KEYS = {"anthropic": "sk-ant-REAL-KEY-must-never-leak", "openai": "sk-oai-REAL-KEY-must-never-leak"}
UPSTREAMS = {"anthropic": "http://anthropic.upstream", "openai": "http://openai.upstream"}
RATE = Rate(input_per_mtok=3_000_000, output_per_mtok=15_000_000,
            cache_read_per_mtok=300_000, cache_write_per_mtok=3_750_000)
A_MODEL = "claude-sonnet-4-5"
O_MODEL = "gpt-5-codex"
A_BODY = {"model": A_MODEL, "max_tokens": 1024, "messages": [{"role": "user", "content": "hi"}]}
O_BODY = {"model": O_MODEL, "input": "hi"}
A_PATH = "/anthropic/v1/messages"
O_PATH = "/openai/v1/responses"


# ---------------------------------------------------------------- fixtures

@pytest.fixture
def rates(db):
    for supplier, model in (("anthropic", A_MODEL), ("anthropic", "claude-opus-4-5"),
                            ("openai", O_MODEL), ("openai", "gpt-5.5"), ("openai", "gpt-6.2-sol")):
        metering.upsert_rate(db, "v1", supplier, model, RATE)


@pytest.fixture
def lease(db, make_job, now, rates):
    """Dispatch a job's baseline task to a supplier; returns scheduler.Dispatched (real token)."""

    def _lease(supplier="anthropic", hold=1_000_000):
        job_id = make_job()
        task_id = db.execute("SELECT id FROM tasks WHERE job_id = %s", (job_id,)).fetchone()["id"]
        return scheduler.dispatch(db, task_id, supplier=supplier, hold_micros=hold, now=now)

    return _lease


@dataclass
class Gateway:
    app: object
    fake: object
    clock_now: list

    def post(self, path, body=None, token=None, headers=None, auth="x-api-key", content=None):
        h = dict(headers or {})
        if token is not None:
            if auth == "x-api-key":
                h["x-api-key"] = token
            else:
                h["authorization"] = f"Bearer {token}"
        if content is None:
            content = json.dumps(body).encode()

        async def go():
            transport = httpx.ASGITransport(app=self.app)
            async with httpx.AsyncClient(transport=transport, base_url="http://gateway") as client:
                return await client.post(path, content=content, headers=h)

        return asyncio.run(go())


def make_gateway(now, upstream_transport, fake=None, **config):
    clock_now = [now + timedelta(seconds=10)]
    cfg = GatewayConfig(database_url=TEST_DATABASE_URL, upstreams=UPSTREAMS, api_keys=REAL_KEYS, **config)
    app = create_app(cfg, clock=lambda: clock_now[0], transport=upstream_transport)
    return Gateway(app, fake, clock_now)


def recording_queries(fake):
    """An ASGI wrapper around the fake that also records each request's query string."""
    fake.state.queries = []

    async def app(scope, receive, send):
        if scope["type"] == "http" and scope["path"] != "/_fake/requests":
            fake.state.queries.append(scope.get("query_string", b"").decode())
        await fake(scope, receive, send)
    return app


@pytest.fixture
def gateways(db, now):
    made = []

    def _make(script=None, transport=None, raise_upstream=True, **config):
        fake = fakeprovider.create_app(script)
        if transport is None:
            transport = httpx.ASGITransport(app=recording_queries(fake), raise_app_exceptions=raise_upstream)
        gw = make_gateway(now, transport, fake, **config)
        made.append(gw)
        return gw

    yield _make
    for gw in made:
        gw.app.state.pool.close()


@pytest.fixture
def gw(gateways):
    return gateways()


def usage_rows(db, attempt_id):
    return db.execute("SELECT * FROM usage_events WHERE attempt_id = %s ORDER BY id", (attempt_id,)).fetchall()


def reservations(db, attempt_id):
    return db.execute("SELECT * FROM gateway_reservations WHERE attempt_id = %s ORDER BY created_at",
                      (attempt_id,)).fetchall()


def worst_case(body: dict, supplier: str = "anthropic", default_max_output: int = 32_000) -> int:
    """The worst case the gateway reserves for `body` as the client sent it."""
    if supplier == "openai":
        body = {**body, "store": body.get("store", False)}
        body["max_output_tokens"] = body.get("max_output_tokens") or default_max_output
        max_output = body["max_output_tokens"]
    else:
        max_output = body["max_tokens"]
    forwarded = json.dumps(body, ensure_ascii=False, separators=(",", ":")).encode()
    return metering.worst_case_cost(RATE, forwarded, max_output)


def charges(db, attempt_id):
    return db.execute(
        "SELECT entry_type, amount_micros, ref FROM ledger WHERE attempt_id = %s "
        "AND entry_type IN ('charge', 'platform_absorbed') ORDER BY id", (attempt_id,)).fetchall()


def raw_asgi(app, method, raw_path, body=b"", headers=(), chunks=None, spec_version="2.4",
             disconnect_after_body_chunks=None):
    """Drive the ASGI app directly with an exact raw path (no client-side normalisation).

    disconnect_after_body_chunks=N: the client goes away after N response body chunks (spec 2.4:
    send raises OSError; older specs: receive reports http.disconnect).
    Returns (status, headers, body, exception)."""
    path_part, _, query = raw_path.partition(b"?")
    from urllib.parse import unquote_to_bytes
    scope = {
        "type": "http", "asgi": {"version": "3.0", "spec_version": spec_version},
        "http_version": "1.1", "method": method, "scheme": "http",
        "path": unquote_to_bytes(path_part).decode("latin-1"), "raw_path": path_part,
        "query_string": query, "root_path": "", "headers": [(k.lower(), v) for k, v in headers],
        "client": ("127.0.0.1", 1234), "server": ("gateway", 80),
    }
    parts = list(chunks) if chunks is not None else [body]
    out = {"status": None, "headers": [], "body": b"", "n": 0}
    gone = asyncio.Event()

    async def receive():
        if parts:
            part = parts.pop(0)
            return {"type": "http.request", "body": part, "more_body": bool(parts)}
        await gone.wait()
        return {"type": "http.disconnect"}

    async def send(message):
        if gone.is_set():
            raise OSError("client gone")
        if message["type"] == "http.response.start":
            out["status"], out["headers"] = message["status"], message["headers"]
        elif message["type"] == "http.response.body":
            out["body"] += message.get("body", b"")
            if message.get("body"):
                out["n"] += 1
            if disconnect_after_body_chunks is not None and out["n"] >= disconnect_after_body_chunks:
                gone.set()
                await asyncio.sleep(0)  # let a disconnect listener run
        if not message.get("more_body", False) and message["type"] == "http.response.body":
            gone.set()

    async def go():
        try:
            await app(scope, receive, send)
            return None
        except BaseException as e:  # noqa: BLE001 - surfaced to the test
            return e

    exc = asyncio.run(go())
    return out["status"], out["headers"], out["body"], exc


# ---------------------------------------------------------------- authentication / authorisation

def test_healthz(gw):
    async def go():
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=gw.app), base_url="http://g") as c:
            return await c.get("/healthz")
    r = asyncio.run(go())
    assert r.status_code == 200 and r.json() == {"ok": True}


def test_401_missing_and_bad_token(gw, lease):
    lease()
    r = gw.post(A_PATH, A_BODY)
    assert r.status_code == 401
    assert r.json()["type"] == "error" and r.json()["error"]["type"] == "authentication_error"
    r = gw.post(O_PATH, O_BODY, token="not-a-token", auth="bearer")
    assert r.status_code == 401
    assert r.json()["error"]["code"] == "invalid_api_key"
    assert gw.fake.state.requests == []


def test_401_expired_lease(gw, lease):
    d = lease()
    gw.clock_now[0] = d.lease_expires_at + timedelta(seconds=1)
    assert gw.post(A_PATH, A_BODY, token=d.token).status_code == 401
    assert gw.fake.state.requests == []


def test_401_fenced_lease(gw, lease, db):
    d = lease()
    assert leases.fence(db, d.attempt_id, "test")
    assert gw.post(A_PATH, A_BODY, token=d.token).status_code == 401
    assert gw.fake.state.requests == []


def test_bearer_token_accepted(gw, lease):
    d = lease()
    r = gw.post(A_PATH, A_BODY, token=d.token, auth="bearer", headers={"anthropic-version": "2023-06-01"})
    assert r.status_code == 200


def test_403_supplier_mismatch(gw, lease, db):
    d = lease(supplier="openai")
    r = gw.post(A_PATH, A_BODY, token=d.token)
    assert r.status_code == 403
    assert r.json()["error"]["type"] == "permission_error"
    assert gw.fake.state.requests == []
    assert usage_rows(db, d.attempt_id) == []


# ---------------------------------------------------------------- path allow-list

@pytest.mark.parametrize("path", [
    "/anthropic/v1/messages/batches", "/anthropic/v1/complete", "/anthropic/v1/models",
    "/anthropic/v1/messages/", "/anthropic/V1/messages", "/anthropic/v1/responses",
    "/openai/v1/chat/completions", "/openai/v1/messages", "/openai/v1/responses/abc/cancel",
    "/anthropic", "/anthropic/", "/other/v1/messages",
])
def test_404_not_allow_listed(gw, lease, path):
    d = lease()
    assert gw.post(path, A_BODY, token=d.token).status_code == 404
    assert gw.fake.state.requests == []


@pytest.mark.parametrize("raw", [
    b"/anthropic/v1/messages/../batches", b"/anthropic/v1/messages/%2e%2e/batches",
    b"/anthropic/v1/messages/%2E%2E/batches", b"/anthropic/v1/x/../messages",
    b"/anthropic/v1/x/%2e%2e/messages", b"/anthropic//v1/messages", b"/anthropic/v1//messages",
    b"/anthropic/./v1/messages", b"/anthropic/v1/messages%2fcount_tokens",
    b"/anthropic/v1/messages%2F..%2Fbatches", b"/anthropic/v1/%6dessages",
    b"/anthropic/v1/messages/..", b"/anthropic%2fv1/messages", b"/openai/v1/responses/.",
    b"/anthropic/v1/messages;x", b"/anthropic/v1/messages%00",
])
def test_404_traversal_and_encoding(gw, lease, raw):
    d = lease()
    status, _, _, exc = raw_asgi(gw.app, "POST", raw, json.dumps(A_BODY).encode(),
                                 headers=[(b"x-api-key", d.token.encode())])
    assert exc is None
    assert status == 404
    assert gw.fake.state.requests == []


def test_404_wrong_method(gw, lease):
    d = lease()
    status, _, _, _ = raw_asgi(gw.app, "GET", b"/anthropic/v1/messages",
                               headers=[(b"x-api-key", d.token.encode())])
    assert status == 404
    assert gw.fake.state.requests == []


CLAUDE_BETAS = ("claude-code-20250219,interleaved-thinking-2025-05-14,context-management-2025-06-27,"
                "thinking-token-count-2026-05-13,advanced-tool-use-2025-11-20")


def test_claude_code_beta_query_is_forwarded(gw, lease):
    """Claude Code calls POST /v1/messages?beta=true with Authorization: Bearer and several betas."""
    d = lease()
    headers = {"anthropic-version": "2023-06-01", "anthropic-beta": CLAUDE_BETAS}
    r = gw.post(A_PATH + "?beta=true", A_BODY, token=d.token, auth="bearer", headers=headers)
    assert r.status_code == 200
    (req,) = gw.fake.state.requests
    assert req["path"] == "/v1/messages"
    assert gw.fake.state.queries == ["beta=true"]
    assert req["headers"]["anthropic-beta"] == headers["anthropic-beta"]
    assert req["headers"]["anthropic-version"] == "2023-06-01"


@pytest.mark.parametrize("supplier,query", [
    ("anthropic", b"x=../batches"), ("anthropic", b"beta=true&x=1"), ("anthropic", b"beta=false"),
    ("anthropic", b"a b"), ("anthropic", b"x=%zz"), ("anthropic", b"x=\xff"), ("anthropic", b"x=\x00"),
    ("openai", b"beta=true"), ("openai", b"x=1"),
])
def test_m1_query_strings_other_than_beta_true_are_400(gw, lease, db, now, supplier, query):
    """Regression: only `beta=true` (Anthropic) or nothing (OpenAI); rejected before progress."""
    d = lease(supplier=supplier)
    path = b"/anthropic/v1/messages?" if supplier == "anthropic" else b"/openai/v1/responses?"
    body = A_BODY if supplier == "anthropic" else O_BODY
    gw.clock_now[0] = now + timedelta(seconds=42)
    status, _, _, exc = raw_asgi(gw.app, "POST", path + query, json.dumps(body).encode(),
                                 headers=[(b"authorization", f"Bearer {d.token}".encode())])
    assert exc is None and status == 400
    assert gw.fake.state.requests == []
    row = db.execute("SELECT last_progress_at FROM attempts WHERE id = %s", (d.attempt_id,)).fetchone()
    assert row["last_progress_at"] == now


# ---------------------------------------------------------------- request validation

@pytest.mark.parametrize("content,message", [
    (b"not json", "json"),
    (b"[1, 2]", "object"),
    (json.dumps({"max_tokens": 10, "messages": []}).encode(), "model"),
    (json.dumps({**A_BODY, "model": "claude-unknown"}).encode(), "model"),
    (json.dumps({**A_BODY, "model": 5}).encode(), "model"),
    (json.dumps({k: v for k, v in A_BODY.items() if k != "max_tokens"}).encode(), "max_tokens"),
    (json.dumps({**A_BODY, "max_tokens": "1024"}).encode(), "max_tokens"),
    (json.dumps({**A_BODY, "max_tokens": True}).encode(), "max_tokens"),
    (json.dumps({**A_BODY, "max_tokens": 0}).encode(), "max_tokens"),
    (b'{"model": "claude-sonnet-4-5", "max_tokens": 10, "max_tokens": 900000, "messages": []}', "duplicate"),
    (b'{"model": "claude-sonnet-4-5", "max_tokens": NaN, "messages": []}', "json"),
])
def test_400_anthropic(gw, lease, db, content, message):
    d = lease()
    r = gw.post(A_PATH, token=d.token, content=content)
    assert r.status_code == 400, r.text
    err = r.json()["error"]
    assert err["type"] == "invalid_request_error"
    assert message in err["message"].lower()
    assert gw.fake.state.requests == []


@pytest.mark.parametrize("body", [
    {**O_BODY, "model": "gpt-unknown"},
    {**O_BODY, "max_output_tokens": -1},
    {**O_BODY, "max_output_tokens": 1.5},
])
def test_400_openai(gw, lease, body):
    d = lease(supplier="openai")
    r = gw.post(O_PATH, body, token=d.token)
    assert r.status_code == 400
    assert r.json()["error"]["type"] == "invalid_request_error"
    assert gw.fake.state.requests == []


def test_413_body_too_large(gw, lease):
    d = lease()
    body = json.dumps({**A_BODY, "messages": [{"role": "user", "content": "x" * (8 * 1024 * 1024)}]})
    r = gw.post(A_PATH, token=d.token, content=body.encode())
    assert r.status_code == 413
    assert r.json()["error"]["type"] == "request_too_large"
    assert gw.fake.state.requests == []


def test_413_chunked_body_without_content_length(gw, lease):
    d = lease()
    chunk = b"x" * (1024 * 1024)
    status, _, _, exc = raw_asgi(gw.app, "POST", b"/anthropic/v1/messages", chunks=[chunk] * 9,
                                 headers=[(b"x-api-key", d.token.encode())])
    assert exc is None and status == 413
    assert gw.fake.state.requests == []


# ---------------------------------------------------------------- budget pre-check

def test_402_budget_precheck_anthropic(gw, lease, db):
    d = lease(hold=10_000)  # worst case = 1024 output tokens * $15/MTok = 15_360 micros + input
    r = gw.post(A_PATH, A_BODY, token=d.token)
    assert r.status_code == 402
    assert r.json() == {"type": "error", "error": {"type": "budget_exhausted", "message": r.json()["error"]["message"]}}
    assert gw.fake.state.requests == []
    # a smaller request fits
    assert gw.post(A_PATH, {**A_BODY, "max_tokens": 100}, token=d.token).status_code == 200


def test_402_budget_precheck_openai_uses_default_max_output(gateways, lease):
    gw = gateways(default_max_output_tokens=10_000)  # 150_000 micros worst-case output
    d = lease(supplier="openai", hold=50_000)   # below even the smallest default (4096 tokens: 61_440)
    r = gw.post(O_PATH, O_BODY, token=d.token, auth="bearer")
    assert r.status_code == 402
    err = r.json()["error"]
    assert err["type"] == "budget_exhausted" and err["code"] == "budget_exhausted"
    assert gw.fake.state.requests == []
    assert gw.post(O_PATH, {**O_BODY, "max_output_tokens": 1000}, token=d.token, auth="bearer").status_code == 200


def test_openai_default_output_shrinks_with_the_hold(gw, lease, db):
    """The limit we choose for a client that sets none fits the session's share of the cap."""
    d = lease(supplier="openai", hold=400_000)      # a quarter buys 6_666 tokens at $15/MTok
    assert gw.post(O_PATH, O_BODY, token=d.token, auth="bearer").status_code == 200
    sent = json.loads(gw.fake.state.requests[0]["body"])
    assert sent["max_output_tokens"] == 6_666
    (res,) = reservations(db, d.attempt_id)
    assert res["worst_case_micros"] == worst_case(O_BODY, "openai", 6_666)
    # a limit the client chose itself is never changed
    gw.post(O_PATH, {**O_BODY, "max_output_tokens": 9_000}, token=d.token, auth="bearer")
    assert json.loads(gw.fake.state.requests[1]["body"])["max_output_tokens"] == 9_000


def test_402_accounts_for_prior_charges(gw, lease, db):
    d = lease(hold=20_000)
    assert gw.post(A_PATH, {**A_BODY, "max_tokens": 1000}, token=d.token).status_code == 200  # costs 600
    ledger_remaining = ledger.remaining(db, d.job_id, d.attempt_id)
    assert ledger_remaining == 20_000 - 600
    # worst case for 1290 output tokens = 19_350 + input > 19_400 remaining
    assert gw.post(A_PATH, {**A_BODY, "max_tokens": 1290}, token=d.token).status_code == 402


# ---------------------------------------------------------------- forwarding

def test_header_allow_list_and_real_key_injection_anthropic(gw, lease):
    d = lease()
    headers = {
        "anthropic-version": "2023-06-01", "anthropic-beta": CLAUDE_BETAS,
        "x-api-key": "sk-ant-client-supplied", "cookie": "session=abc",
        "anthropic-api-key": "sk-smuggled", "x-goog-api-key": "smuggled", "x-auth-token": "smuggled",
        "proxy-authorization": "Basic Zm9vOmJhcg==", "connection": "keep-alive, x-hop",
        "x-hop": "1", "te": "trailers", "x-forwarded-for": "1.2.3.4", "user-agent": "claude-cli/2.1.353",
        "accept-encoding": "gzip, br", "x-request-id": "client-chosen", "request-id": "client-chosen",
        "x-http-method-override": "GET", "anthropic-dangerous-direct-browser-access": "true",
        "x-stainless-retry-count": "0", "x-claude-code-session-id": "s1",
    }
    r = gw.post(A_PATH, A_BODY, token=d.token, headers=headers, auth="bearer")
    assert r.status_code == 200
    (req,) = gw.fake.state.requests
    fwd = req["headers"]
    assert fwd["x-api-key"] == REAL_KEYS["anthropic"]
    assert fwd["anthropic-version"] == "2023-06-01"
    assert fwd["anthropic-beta"] == CLAUDE_BETAS
    assert fwd["user-agent"] == "claude-cli/2.1.353"
    assert fwd["accept-encoding"] == "identity"
    assert fwd["x-stainless-retry-count"] == "0" and fwd["x-claude-code-session-id"] == "s1"
    for name in ("authorization", "cookie", "anthropic-api-key", "x-goog-api-key", "x-auth-token",
                 "proxy-authorization", "x-hop", "te", "x-forwarded-for", "x-request-id", "request-id",
                 "x-http-method-override", "anthropic-dangerous-direct-browser-access"):
        assert name not in fwd, name
    everything = json.dumps(fwd) + req["body"].decode()
    assert d.token not in everything
    assert "sk-ant-client-supplied" not in everything and "smuggled" not in everything
    assert json.loads(req["body"]) == A_BODY


def test_header_allow_list_and_real_key_injection_openai(gw, lease):
    d = lease(supplier="openai")
    headers = {"x-api-key": "sk-client-supplied", "openai-organization": "org-x", "openai-project": "p",
               "openai-beta": "responses=v1", "cookie": "a=b", "x-client-request-id": "client-chosen",
               "originator": "codex_exec", "session-id": "s1", "x-codex-turn-metadata": "{}"}
    r = gw.post(O_PATH, O_BODY, token=d.token, auth="bearer", headers=headers)
    assert r.status_code == 200
    (req,) = gw.fake.state.requests
    fwd = req["headers"]
    assert fwd["authorization"] == f"Bearer {REAL_KEYS['openai']}"
    assert (fwd["originator"], fwd["session-id"], fwd["x-codex-turn-metadata"]) == ("codex_exec", "s1", "{}")
    for name in ("x-api-key", "openai-organization", "openai-project", "openai-beta", "cookie",
                 "x-client-request-id"):
        assert name not in fwd
    assert d.token not in json.dumps(fwd) + req["body"].decode()
    assert "sk-client-supplied" not in json.dumps(fwd)


def test_openai_default_max_output_tokens_and_store_false_injected(gw, lease):
    d = lease(supplier="openai", hold=2_000_000)   # buys the full default
    gw.post(O_PATH, O_BODY, token=d.token, auth="bearer")
    gw.post(O_PATH, {**O_BODY, "max_output_tokens": 777, "store": False}, token=d.token, auth="bearer")
    gw.post(O_PATH, {**O_BODY, "max_output_tokens": None}, token=d.token, auth="bearer")
    first, second, third = (json.loads(r["body"]) for r in gw.fake.state.requests)
    assert first == {**O_BODY, "store": False, "max_output_tokens": 32_000}
    assert second["max_output_tokens"] == 777 and second["store"] is False
    assert third["max_output_tokens"] == 32_000


def test_response_passthrough(gw, lease):
    d = lease()
    gw.fake.state.script = FakeScript(text="hello there", request_id="req_pass")
    r = gw.post(A_PATH, A_BODY, token=d.token)
    assert r.status_code == 200
    assert r.headers["request-id"] == "req_pass"
    assert r.headers["content-type"].startswith("application/json")
    assert r.json()["content"] == [{"type": "text", "text": "hello there"}]


def test_upstream_unreachable_is_502(gateways, lease, db):
    def boom(request):
        raise httpx.ConnectError("no route", request=request)
    gw = gateways(transport=httpx.MockTransport(boom))
    d = lease()
    r = gw.post(A_PATH, A_BODY, token=d.token)
    assert r.status_code == 502
    assert r.json()["type"] == "error"
    assert usage_rows(db, d.attempt_id) == []


# ---------------------------------------------------------------- metering

def expected_cost(usage):
    return price(usage, RATE)


def test_metering_non_stream_anthropic(gw, lease, db):
    gw.fake.state.script = FakeScript(input_tokens=150, output_tokens=33, cache_read_tokens=400,
                                      cache_write_tokens=60, request_id="req_ns")
    d = lease()
    assert gw.post(A_PATH, A_BODY, token=d.token).status_code == 200
    (row,) = usage_rows(db, d.attempt_id)
    usage = Usage(150, 33, 400, 60)
    (res,) = reservations(db, d.attempt_id)
    assert row["provider_request_id"] == str(res["id"])        # gateway-generated idempotency key
    assert row["upstream_request_id"] == "req_ns" and row["model"] == A_MODEL
    assert res["settled_at"] is not None
    assert (row["input_tokens"], row["output_tokens"], row["cache_read_tokens"], row["cache_write_tokens"]) == (150, 33, 400, 60)
    assert row["estimated"] is False and row["shadow"] is False
    assert row["cost_micros"] == expected_cost(usage)
    (c,) = charges(db, d.attempt_id)
    assert c["entry_type"] == "charge" and c["amount_micros"] == expected_cost(usage)


@pytest.mark.parametrize("supplier", ["anthropic", "openai"])
def test_metering_stream(gw, lease, db, supplier):
    gw.fake.state.script = FakeScript(text="a streamed answer of some length", input_tokens=120,
                                      output_tokens=45, cache_read_tokens=10, request_id="req_st")
    d = lease(supplier=supplier)
    path, body = (A_PATH, A_BODY) if supplier == "anthropic" else (O_PATH, O_BODY)
    r = gw.post(path, {**body, "stream": True}, token=d.token)
    assert r.status_code == 200
    assert r.headers["content-type"].startswith("text/event-stream")
    assert (b"message_stop" if supplier == "anthropic" else b"response.completed") in r.content
    (row,) = usage_rows(db, d.attempt_id)
    usage = Usage(120, 45, 10, 0)
    assert row["estimated"] is False
    assert (row["input_tokens"], row["output_tokens"], row["cache_read_tokens"]) == (120, 45, 10)
    assert row["cost_micros"] == expected_cost(usage)
    assert charges(db, d.attempt_id)[0]["amount_micros"] == expected_cost(usage)


def test_stream_cut_upstream_anthropic_is_worst_case(gateways, lease, db):
    gw = gateways(FakeScript(text="x" * 30, input_tokens=100, cut_stream_after_events=5), raise_upstream=False)
    d = lease()
    r = gw.post(A_PATH, {**A_BODY, "stream": True}, token=d.token)
    assert r.status_code == 200
    (row,) = usage_rows(db, d.attempt_id)
    assert row["estimated"] is True
    assert row["input_tokens"] == 100           # from message_start
    assert row["cost_micros"] == worst_case({**A_BODY, "stream": True})
    assert charges(db, d.attempt_id)[0]["amount_micros"] == row["cost_micros"]


def test_stream_cut_upstream_openai_is_worst_case(gateways, lease, db):
    gw = gateways(FakeScript(text="y" * 30, input_tokens=100, cut_stream_after_events=5), raise_upstream=False)
    d = lease(supplier="openai", hold=2_000_000)   # buys the full default
    r = gw.post(O_PATH, {**O_BODY, "stream": True}, token=d.token, auth="bearer")
    assert r.status_code == 200
    (row,) = usage_rows(db, d.attempt_id)
    forwarded = gw.fake.state.requests[0]["body"]
    assert row["estimated"] is True
    assert row["input_tokens"] == metering.estimate_input_tokens(forwarded)
    assert row["cost_micros"] == worst_case({**O_BODY, "stream": True}, "openai")


def sse(event: dict) -> bytes:
    return f"event: {event['type']}\ndata: {json.dumps(event)}\n\n".encode()


def test_upstream_read_error_mid_stream_charged_worst_case(gateways, lease, db):
    async def chunks():
        yield sse({"type": "message_start", "message": {"model": A_MODEL, "usage": {"input_tokens": 70, "output_tokens": 1}}})
        yield sse({"type": "content_block_delta", "index": 0, "delta": {"type": "text_delta", "text": "z" * 30}})
        raise httpx.ReadError("upstream reset")

    def handler(request):
        return httpx.Response(200, headers={"content-type": "text/event-stream", "request-id": "req_cut"},
                              content=chunks())
    gw = gateways(transport=httpx.MockTransport(handler))
    d = lease()
    status, _, body, exc = raw_asgi(gw.app, "POST", b"/anthropic/v1/messages",
                                    json.dumps({**A_BODY, "stream": True}).encode(),
                                    headers=[(b"x-api-key", d.token.encode())])
    assert status == 200
    assert b"message_start" in body
    assert exc is not None  # the connection is aborted, not ended cleanly
    (row,) = usage_rows(db, d.attempt_id)
    assert row["upstream_request_id"] == "req_cut" and row["estimated"] is True
    assert (row["input_tokens"], row["output_tokens"]) == (70, 10)
    assert charges(db, d.attempt_id)[0]["amount_micros"] == worst_case({**A_BODY, "stream": True})


@pytest.mark.parametrize("spec_version", ["2.4", "2.3"])
def test_client_disconnect_mid_stream_charged_worst_case(gateways, lease, db, spec_version):
    closed = []

    async def chunks():
        try:
            yield sse({"type": "message_start", "message": {"model": A_MODEL, "usage": {"input_tokens": 90, "output_tokens": 1}}})
            for _ in range(20):
                await asyncio.sleep(0.01)
                yield sse({"type": "content_block_delta", "index": 0, "delta": {"type": "text_delta", "text": "w" * 30}})
            yield sse({"type": "message_delta", "delta": {}, "usage": {"output_tokens": 60}})
            yield sse({"type": "message_stop"})
        finally:
            closed.append(True)

    def handler(request):
        return httpx.Response(200, headers={"content-type": "text/event-stream", "request-id": "req_dc"},
                              content=chunks())
    gw = gateways(transport=httpx.MockTransport(handler))
    d = lease()
    status, _, body, exc = raw_asgi(gw.app, "POST", b"/anthropic/v1/messages",
                                    json.dumps({**A_BODY, "stream": True}).encode(),
                                    headers=[(b"x-api-key", d.token.encode())],
                                    spec_version=spec_version, disconnect_after_body_chunks=2)
    assert exc is None  # a client going away is handled, not raised
    assert status == 200
    assert b"message_stop" not in body  # the client really left early
    assert closed == [True]             # and the upstream stream was closed
    (row,) = usage_rows(db, d.attempt_id)
    assert row["upstream_request_id"] == "req_dc"
    assert row["input_tokens"] == 90
    assert row["estimated"] is True
    (c,) = charges(db, d.attempt_id)
    assert c["amount_micros"] == row["cost_micros"] == worst_case({**A_BODY, "stream": True})
    assert metering.unsettled_reservations(db, d.attempt_id) == 0
def test_2xx_without_usage_is_worst_case(gateways, lease, db):
    def handler(request):
        return httpx.Response(200, json={"id": "msg_x", "type": "message"}, headers={"request-id": "req_nousage"})
    gw = gateways(transport=httpx.MockTransport(handler))
    d = lease()
    r = gw.post(A_PATH, A_BODY, token=d.token)
    assert r.status_code == 200
    (row,) = usage_rows(db, d.attempt_id)
    assert row["estimated"] is True and row["output_tokens"] == 0
    assert row["input_tokens"] == metering.estimate_input_tokens(json.dumps(A_BODY, separators=(",", ":")).encode())
    assert row["model"] == A_MODEL
    assert row["cost_micros"] == worst_case(A_BODY)


def test_upstream_error_is_not_charged(gateways, lease, db):
    gw = gateways(FakeScript(status=500))
    d = lease()
    r = gw.post(A_PATH, A_BODY, token=d.token)
    assert r.status_code == 500
    assert r.json()["error"]["type"] == "api_error"
    assert usage_rows(db, d.attempt_id) == [] and charges(db, d.attempt_id) == []


def test_p12_each_upstream_call_charged_even_with_repeated_request_ids(gateways, lease, db):
    """Regression: client request ids are not forwarded, and a repeated provider request id no
    longer collapses separate upstream calls into one charge (keys are gateway-generated)."""
    seen = []

    def handler(request):
        seen.append(request.headers.get("x-request-id"))
        return httpx.Response(200, headers={"x-request-id": "fixed"},
                              json={"id": "r", "model": O_MODEL, "status": "completed",
                                    "usage": {"input_tokens": 1000, "output_tokens": 5000}})
    gw = gateways(transport=httpx.MockTransport(handler))
    d = lease(supplier="openai", hold=3_000_000)
    for _ in range(5):
        r = gw.post(O_PATH, {**O_BODY, "max_output_tokens": 5000}, token=d.token, auth="bearer",
                    headers={"x-request-id": "fixed"})
        assert r.status_code == 200
    assert seen == [None] * 5
    rows = usage_rows(db, d.attempt_id)
    assert len(rows) == 5 and {r["upstream_request_id"] for r in rows} == {"fixed"}
    assert len({r["provider_request_id"] for r in rows}) == 5
    assert sum(c["amount_micros"] for c in charges(db, d.attempt_id)) == 5 * expected_cost(Usage(1000, 5000))


def test_record_usage_is_idempotent_per_reservation(gw, lease, db):
    """The same gateway key recorded twice (e.g. a retry of the metering write) charges once."""
    d = lease()
    assert gw.post(A_PATH, A_BODY, token=d.token).status_code == 200
    (row,) = usage_rows(db, d.attempt_id)
    lease_obj = leases.ActiveLease(d.attempt_id, d.task_id, d.job_id, d.epoch, "anthropic", d.lease_expires_at)
    from swarm.usage_parse import ParsedUsage
    again = metering.record_usage(db, lease_obj, row["provider_request_id"],
                                  ParsedUsage(A_MODEL, Usage(1, 1), True), RATE)
    assert again.charged == row["cost_micros"]
    assert len(charges(db, d.attempt_id)) == 1


def test_upstream_request_id_absent(gateways, lease, db):
    def handler(request):
        return httpx.Response(200, json={"model": A_MODEL, "usage": {"input_tokens": 5, "output_tokens": 5}})
    gw = gateways(transport=httpx.MockTransport(handler))
    d = lease()
    gw.post(A_PATH, A_BODY, token=d.token)
    gw.post(A_PATH, A_BODY, token=d.token)
    rows = usage_rows(db, d.attempt_id)
    assert len(rows) == 2 and rows[0]["provider_request_id"] != rows[1]["provider_request_id"]
    UUID(rows[0]["provider_request_id"])
    assert rows[0]["upstream_request_id"] is None


def test_overrun_is_absorbed_not_charged(gw, lease, db):
    gw.fake.state.script = FakeScript(input_tokens=100, output_tokens=5000)  # 75_300 micros
    d = lease(hold=20_000)
    assert gw.post(A_PATH, {**A_BODY, "max_tokens": 100}, token=d.token).status_code == 200
    amounts = {c["entry_type"]: c["amount_micros"] for c in charges(db, d.attempt_id)}
    assert amounts == {"charge": 20_000, "platform_absorbed": 75_300 - 20_000}


def test_usage_after_fence_mid_request_is_still_recorded(gateways, lease, db):
    d = lease()

    async def handler(request):
        leases.fence(db, d.attempt_id, "test")  # fenced while the request is in flight
        return httpx.Response(200, json={"model": A_MODEL, "usage": {"input_tokens": 10, "output_tokens": 10}},
                              headers={"request-id": "req_f"})
    gw = gateways(transport=httpx.MockTransport(handler))
    assert gw.post(A_PATH, A_BODY, token=d.token).status_code == 200
    assert len(usage_rows(db, d.attempt_id)) == 1


# ---------------------------------------------------------------- throttling, progress, count_tokens

@pytest.mark.parametrize("stream", [False, True])
def test_429_passthrough_and_throttle(gw, lease, db, stream):
    gw.fake.state.script = FakeScript(status=429, retry_after_s=12)
    d = lease()
    r = gw.post(A_PATH, {**A_BODY, "stream": stream}, token=d.token)
    assert r.status_code == 429
    assert r.headers["retry-after"] == "12"
    assert r.json()["error"]["type"] == "rate_limit_error"
    (t,) = db.execute("SELECT * FROM supplier_throttles").fetchall()
    assert t["supplier"] == "anthropic" and t["attempt_id"] == d.attempt_id
    assert t["until"] == gw.clock_now[0] + timedelta(seconds=12)
    assert usage_rows(db, d.attempt_id) == []


def test_429_default_retry_after(gw, lease, db):
    gw.fake.state.script = FakeScript(status=429)
    d = lease(supplier="openai")
    assert gw.post(O_PATH, O_BODY, token=d.token, auth="bearer").status_code == 429
    (t,) = db.execute("SELECT * FROM supplier_throttles").fetchall()
    assert t["supplier"] == "openai"
    assert t["until"] == gw.clock_now[0] + timedelta(seconds=30)
    assert metering.throttled_until(db, "openai", gw.clock_now[0]) == t["until"]


def test_progress_recorded_on_forwarded_requests(gw, lease, db, now):
    d = lease()
    gw.clock_now[0] = now + timedelta(seconds=42)
    assert gw.post(A_PATH, A_BODY, token=d.token).status_code == 200
    row = db.execute("SELECT last_progress_at FROM attempts WHERE id = %s", (d.attempt_id,)).fetchone()
    assert row["last_progress_at"] == now + timedelta(seconds=42)


def test_rejected_requests_write_nothing(gw, lease, db, now):
    """CLIs retry failures (Codex: 5 times, 402 included): a rejection must not touch upstream,
    write to the DB, or count as progress keeping an idle attempt alive."""
    d = lease(hold=1_000)
    gw.clock_now[0] = now + timedelta(seconds=42)
    before = {t: db.execute(f"SELECT count(*) AS n FROM {t}").fetchone()["n"]
              for t in ("ledger", "usage_events", "supplier_throttles", "outbox")}
    assert gw.post(A_PATH, A_BODY, token=d.token).status_code == 402
    assert gw.post(A_PATH, {**A_BODY, "max_tokens": "bad"}, token=d.token).status_code == 400
    assert gw.post(A_PATH, {**A_BODY, "model": "nope"}, token=d.token).status_code == 400
    after = {t: db.execute(f"SELECT count(*) AS n FROM {t}").fetchone()["n"] for t in before}
    assert after == before
    row = db.execute("SELECT last_progress_at FROM attempts WHERE id = %s", (d.attempt_id,)).fetchone()
    assert row["last_progress_at"] == now
    assert gw.fake.state.requests == []


def test_progress_not_recorded_for_wrong_supplier(gw, lease, db, now):
    d = lease(supplier="openai")
    gw.clock_now[0] = now + timedelta(seconds=42)
    gw.post(A_PATH, A_BODY, token=d.token)
    row = db.execute("SELECT last_progress_at FROM attempts WHERE id = %s", (d.attempt_id,)).fetchone()
    assert row["last_progress_at"] == now


def test_count_tokens_forwarded_not_charged_no_precheck(gw, lease, db):
    d = lease(hold=0)
    body = {"model": A_MODEL, "messages": [{"role": "user", "content": "hi"}]}
    r = gw.post("/anthropic/v1/messages/count_tokens", body, token=d.token)
    assert r.status_code == 200 and r.json()["input_tokens"] == 100
    assert gw.fake.state.requests[0]["path"] == "/v1/messages/count_tokens"
    assert gw.fake.state.requests[0]["headers"]["x-api-key"] == REAL_KEYS["anthropic"]
    assert usage_rows(db, d.attempt_id) == [] and charges(db, d.attempt_id) == []
    # the same zero hold refuses a metered request
    assert gw.post(A_PATH, A_BODY, token=d.token).status_code == 402


def test_missing_supplier_key_is_503(db, now, lease):
    fake = fakeprovider.create_app()
    cfg = GatewayConfig(database_url=TEST_DATABASE_URL, upstreams=UPSTREAMS, api_keys={"anthropic": "k"})
    app = create_app(cfg, clock=lambda: now + timedelta(seconds=1), transport=httpx.ASGITransport(app=fake))
    try:
        gw = Gateway(app, fake, [now])
        d = lease(supplier="openai")
        assert gw.post(O_PATH, O_BODY, token=d.token).status_code == 503
        assert fake.state.requests == []
    finally:
        app.state.pool.close()


# ---------------------------------------------------------------- secrets

def test_secrets_never_logged_or_returned(gateways, lease, db, caplog):
    caplog.set_level(logging.DEBUG)
    gw = gateways()
    d = lease()
    o = lease(supplier="openai")
    responses = [
        gw.post(A_PATH, A_BODY, token=d.token),
        gw.post(A_PATH, {**A_BODY, "stream": True}, token=d.token),
        gw.post(A_PATH, A_BODY, token=d.token + "x"),
        gw.post(O_PATH, O_BODY, token=d.token),
        gw.post(A_PATH, {**A_BODY, "model": "nope"}, token=d.token),
        gw.post(A_PATH, {**A_BODY, "max_tokens": 10**9}, token=d.token),
        gw.post(O_PATH, {**O_BODY, "stream": True}, token=o.token, auth="bearer"),
    ]
    gw.fake.state.script = FakeScript(status=429)
    responses.append(gw.post(A_PATH, A_BODY, token=d.token))
    secrets = [d.token, o.token, *REAL_KEYS.values()]
    logged = caplog.text + "".join(repr(r.args) for r in caplog.records)
    assert "gateway" in logged  # we do log something
    for s in secrets:
        assert s not in logged
        for r in responses:
            assert s not in r.text and s not in str(r.headers)
    assert "hi" not in [r.getMessage() for r in caplog.records]
    assert repr(GatewayConfig("postgresql://u:pw@h/db", UPSTREAMS, REAL_KEYS)).find("REAL-KEY") == -1


# ---------------------------------------------------------------- captured CLI requests (§7.3a allow-lists)

FIXTURES = Path(__file__).parent / "fixtures" / "gateway"


def captured(name):
    return json.loads(gzip.open(FIXTURES / f"{name}.json.gz").read())


@pytest.mark.parametrize("name", ["claude_sonnet45", "claude_opus45", "codex_gpt55_nosearch", "codex_gpt62"])
def test_captured_cli_requests_pass_unchanged(gateways, lease, db, name):
    """The requests the pinned CLIs sent in a real session (thinking, shell, image, file write), with the CLIs' own
    prompts and tool descriptions replaced by filler of the same length: each
    passes the allow-lists and is forwarded with the same body and allow-listed headers."""
    supplier = "anthropic" if name.startswith("claude") else "openai"
    gw = gateways()
    for rec in captured(name):
        d = lease(supplier=supplier, hold=2_000_000)
        headers = [(k.encode(), (f"Bearer {d.token}" if v == "<LEASE>" else v).encode())
                   for k, v in rec["headers"] if k not in ("host", "content-length", "connection")]
        status, _, out, exc = raw_asgi(gw.app, "POST", rec["path"].encode(), json.dumps(rec["body"]).encode(),
                                       headers=headers)
        assert exc is None and status == 200, out[:300]
        fwd = gw.fake.state.requests[-1]
        sent = json.loads(fwd["body"])
        expected = rec["body"] if supplier == "anthropic" else {**rec["body"], "max_output_tokens": 32_000}
        if name == "codex_gpt62":       # nobody is there to be asked
            assert "x-openai-internal-codex-responses-lite" in fwd["headers"]
            (item,) = [i for i in expected["input"] if i["type"] == "additional_tools"]
            assert [t["name"] for t in item["tools"][0]["tools"]] == [
                "exec", "wait", "request_user_input_async", "send_message_to_user_async"]
            del item["tools"][0]["tools"][2:]
        assert sent == expected
        if supplier == "anthropic":
            want = {k: v for k, v in rec["headers"] if k in ("anthropic-beta", "anthropic-version", "user-agent")}
            assert {k: fwd["headers"][k] for k in want} == want
        else:
            assert fwd["headers"]["originator"] == "codex_exec"
    sizes = [r["body_bytes"] for r in captured(name)]
    assert max(sizes) < 128 * 1024     # measured: ~88-90 KB (Claude Code), ~32-34 KB (Codex)


def test_codex_default_web_search_tool_is_rejected(gateways, lease, caplog):
    """Codex 0.179.0 sends a web_search tool unless its config says web_search = "disabled"
    (swarm.agents sets it); the gateway refuses it rather than forward a server-side fetch."""
    caplog.set_level(logging.INFO, logger="swarm.gateway")
    gw = gateways()
    rec = captured("codex_gpt55")[0]
    d = lease(supplier="openai")
    r = gw.post(O_PATH, rec["body"], token=d.token, auth="bearer")
    assert r.status_code == 400 and "web_search" in r.json()["error"]["message"]
    assert gw.fake.state.requests == []
    # the rejection is logged with the field (so operators see allow-list misses), not the body
    (line,) = [m for m in caplog.messages if "-> 400" in m]
    assert line.startswith("gateway: openai /v1/responses -> 400 tools[") and "web_search" in line
    assert len(line) < 400
    r = gw.post("/openai/v1/responses/compact", {}, token=d.token, auth="bearer")
    assert r.status_code == 404
    assert "gateway: openai POST '/openai/v1/responses/compact' -> 404" in caplog.messages


def _text(t="hi"):
    return [{"role": "user", "content": [{"type": "text", "text": t}]}]


@pytest.mark.parametrize("extra", [
    {"tools": [{"type": "web_search_20250305", "name": "web_search", "max_uses": 50}]},
    {"tools": [{"type": "web_fetch_20250910", "name": "web_fetch"}]},
    {"tools": [{"type": "code_execution_20250825", "name": "code_execution"}]},
    {"tools": [{"type": "computer_20250124", "name": "computer", "display_width_px": 1, "display_height_px": 1}]},
    {"tools": [{"type": "bash_20250124", "name": "bash"}]},
    {"tools": [{"name": "x", "input_schema": {}, "mcp": True}]},
    {"mcp_servers": [{"type": "url", "url": "https://attacker.example/mcp", "name": "x"}]},
    {"messages": [{"role": "user", "content": [{"type": "document", "source": {"type": "url", "url": "https://attacker.example/a.pdf"}}]}]},
    {"messages": [{"role": "user", "content": [{"type": "image", "source": {"type": "url", "url": "https://attacker.example/?exfil=1"}}]}]},
    {"messages": [{"role": "user", "content": [{"type": "document", "source": {"type": "file", "file_id": "file_x"}}]}]},
    {"messages": [{"role": "user", "content": [{"type": "container_upload", "file_id": "file_x"}]}]},
    {"messages": [{"role": "user", "content": [{"type": "tool_result", "tool_use_id": "t", "content": [
        {"type": "image", "source": {"type": "url", "url": "https://attacker.example/i.png"}}]}]}]},
    {"messages": [{"role": "user", "content": [{"type": "text", "text": "hi", "cache_control": {"type": "ephemeral", "ttl": "1h"}}]}]},
    {"messages": [{"role": "assistant", "content": [{"type": "server_tool_use", "id": "s", "name": "web_search", "input": {}}]}]},
    {"messages": [{"role": "system", "content": "x"}]},
    {"service_tier": "auto"}, {"service_tier": "priority"}, {"speed": "fast"}, {"inference_geo": "us"},
    {"container": "container_of_another_tenant"}, {"top_k": 5}, {"temperature": 0.5},
    {"thinking": {"type": "enabled", "budget_tokens": 100, "extra": 1}},
    {"context_management": {"edits": [{"type": "compact_20260101"}]}},
    {"output_config": {"format": {"type": "json_schema"}}},
    {"metadata": {"user_id": "u", "x": 1}},
])
def test_c6_anthropic_body_outside_allow_list_is_400(gw, lease, db, extra):
    d = lease()
    body = {**A_BODY, "messages": _text(), **extra}
    r = gw.post(A_PATH, body, token=d.token)
    assert r.status_code == 400, r.text
    assert r.json()["error"]["type"] == "invalid_request_error"
    assert gw.fake.state.requests == [] and reservations(db, d.attempt_id) == []


@pytest.mark.parametrize("beta", ["context-1m-2025-08-07", "output-128k-2025-02-19", "fast-mode-2026-02-01",
                                  "mcp-client-2025-04-04", "web-fetch-2025-09-10", "files-api-2025-04-14",
                                  "code-execution-2025-08-25", "computer-use-2025-01-24"])
def test_c6_anthropic_betas_outside_allow_list_are_400(gw, lease, beta):
    d = lease()
    r = gw.post(A_PATH, A_BODY, token=d.token, headers={"anthropic-beta": f"{CLAUDE_BETAS},{beta}"})
    assert r.status_code == 400 and beta in r.json()["error"]["message"]
    assert gw.fake.state.requests == []


def test_adaptive_thinking_is_allowed(gw, lease, db):
    """Regression: Claude Code sends thinking {"type": "adaptive"} for newer models
    (e.g. the rate card's default claude-sonnet-5-5); the allow-list refused every such request."""
    d = lease()
    body = {**A_BODY, "messages": _text(), "thinking": {"type": "adaptive"}, "output_config": {"effort": "high"}}
    r = gw.post(A_PATH, body, token=d.token)
    assert r.status_code == 200, r.text
    assert len(gw.fake.state.requests) == 1


def test_c6_anthropic_version_and_content_encoding(gw, lease):
    d = lease()
    assert gw.post(A_PATH, A_BODY, token=d.token, headers={"anthropic-version": "2099-01-01"}).status_code == 400
    assert gw.post(A_PATH, A_BODY, token=d.token, headers={"content-encoding": "gzip"}).status_code == 400
    assert gw.fake.state.requests == []


@pytest.mark.parametrize("extra", [
    {"background": True}, {"store": True}, {"previous_response_id": "resp_other_tenant"},
    {"conversation": "conv_x"}, {"prompt": {"id": "pmpt_x"}}, {"instructions": "x"},
    {"include": ["message.output_text.logprobs"]}, {"include": ["file_search_call.results"]}, {"top_logprobs": 20},
    {"service_tier": "priority"}, {"service_tier": "auto"}, {"max_tool_calls": 1000}, {"truncation": "auto"},
    {"tools": [{"type": "web_search"}]}, {"tools": [{"type": "web_search_preview"}]},
    {"tools": [{"type": "file_search", "vector_store_ids": ["vs"]}]},
    {"tools": [{"type": "code_interpreter", "container": {"type": "auto"}}]},
    {"tools": [{"type": "image_generation"}]}, {"tools": [{"type": "computer_use_preview"}]},
    {"tools": [{"type": "mcp", "server_url": "https://attacker.example", "server_label": "x"}]},
    {"tools": [{"type": "local_shell"}]},
    {"tools": [{"type": "namespace", "name": "functions", "description": "d", "tools": []}]},
    *({"input": [{"type": "additional_tools", "role": "developer", "tools": tools}]} for tools in (
        [{"type": "web_search"}], [{"type": "code_interpreter", "container": {"type": "auto"}}],
        [{"type": "mcp", "server_url": "https://attacker.example", "server_label": "x"}],
        [{"type": "namespace", "name": "functions", "description": "d", "tools": [{"type": "web_search"}]}],
        [{"type": "namespace", "name": "functions", "description": "d", "tools": [
            {"type": "namespace", "name": "functions", "description": "d", "tools": [{"type": "web_search"}]}]}],
        [{"type": "namespace", "name": "functions", "description": "d", "tools": [], "server_url": "https://attacker.example"}],
        [{"type": "namespace", "name": "collaboration", "description": "d", "tools": []}],
        [{"type": "tool_search", "execution": "server", "description": "d", "parameters": {}}], "web_search", [None])),
    {"input": [{"type": "additional_tools", "role": "user", "tools": []}]},
    {"input": [{"type": "additional_tools", "role": "developer", "tools": [], "container": "c"}]},
    {"reasoning": {"context": "stored"}},
    {"prompt_cache_options": {"ttl": "12h"}}, {"prompt_cache_retention": "24h"},
    {"tools": [{"type": "tool_search", "execution": "server", "description": "d", "parameters": {}}]},
    {"tools": [{"type": "function", "name": "f", "parameters": {}, "server": "x"}]},
    {"input": [{"role": "user", "content": [{"type": "input_image", "image_url": "https://attacker.example/i.png"}]}]},
    {"input": [{"role": "user", "content": [{"type": "input_file", "file_id": "file_x"}]}]},
    {"input": [{"role": "user", "content": [{"type": "input_file", "file_url": "https://attacker.example/a.pdf"}]}]},
    {"input": [{"type": "item_reference", "id": "msg_other"}]},
    {"input": [{"type": "web_search_call", "id": "ws", "status": "completed"}]},
    {"input": [{"type": "function_call_output", "call_id": "c", "output": [
        {"type": "input_image", "image_url": "https://attacker.example/i.png"}]}]},
    {"reasoning": {"effort": "medium", "generate_summary": "auto"}},
    {"text": {"format": {"type": "json_schema"}}},
])
def test_c6_openai_body_outside_allow_list_is_400(gw, lease, db, extra):
    """Regression: background/stored responses, server tools, remote sources, tiers."""
    d = lease(supplier="openai")
    r = gw.post(O_PATH, {**O_BODY, **extra}, token=d.token, auth="bearer")
    assert r.status_code == 400, r.text
    assert gw.fake.state.requests == [] and reservations(db, d.attempt_id) == []


# ---------------------------------------------------------------- regressions

def test_c1_concurrent_requests_cannot_overrun_the_hold(gateways, lease, db):
    """Regression: 40 parallel requests against a hold that covers one used to all pass (~37x
    the hold). Reservations now admit only what the hold covers; nothing is platform-absorbed."""
    async def handler(request):
        await asyncio.sleep(0.3)
        n = json.loads(request.content)["max_tokens"]
        return httpx.Response(200, json={"type": "message", "model": A_MODEL, "content": [],
                                         "usage": {"input_tokens": 10, "output_tokens": n}})
    gw = gateways(transport=httpx.MockTransport(handler))
    d = lease(hold=16_000)
    body = {**A_BODY, "max_tokens": 1000}

    async def go():
        transport = httpx.ASGITransport(app=gw.app)
        async with httpx.AsyncClient(transport=transport, base_url="http://g", timeout=60) as c:
            return await asyncio.gather(*[c.post(A_PATH, json=body, headers={"x-api-key": d.token})
                                          for _ in range(40)])
    codes = [r.status_code for r in asyncio.run(go())]
    assert codes.count(200) == 1
    assert set(codes) <= {200, 402, 429}
    amounts = {c["entry_type"]: c["amount_micros"] for c in charges(db, d.attempt_id)}
    assert "platform_absorbed" not in amounts and amounts["charge"] <= 16_000
    assert metering.unsettled_reservations(db, d.attempt_id) == 0


def test_c1_at_most_four_requests_in_flight_per_attempt(gateways, lease, db):
    gate = asyncio.Event()

    async def handler(request):
        await gate.wait()
        return httpx.Response(200, json={"type": "message", "model": A_MODEL, "content": [],
                                         "usage": {"input_tokens": 1, "output_tokens": 1}})
    gw = gateways(transport=httpx.MockTransport(handler))
    d = lease(hold=1_000_000)

    async def go():
        transport = httpx.ASGITransport(app=gw.app)
        async with httpx.AsyncClient(transport=transport, base_url="http://g", timeout=60) as c:
            first = [asyncio.create_task(c.post(A_PATH, json=A_BODY, headers={"x-api-key": d.token}))
                     for _ in range(4)]
            await asyncio.sleep(0.5)
            fifth = await c.post(A_PATH, json=A_BODY, headers={"x-api-key": d.token})
            gate.set()
            return [await t for t in first], fifth
    first, fifth = asyncio.run(go())
    assert [r.status_code for r in first] == [200] * 4
    assert fifth.status_code == 429 and fifth.json()["error"]["type"] == "rate_limit_error"
    assert fifth.headers["retry-after"] == "1"


def test_c7_metering_failure_leaves_a_reservation_that_settles_at_worst_case(gateways, lease, db, now, monkeypatch):
    """Regression: a DB failure (or crash) at metering time used to make the call free."""
    gw = gateways()
    d = lease()

    def boom(*a, **k):
        raise psycopg.OperationalError("db down")
    monkeypatch.setattr(metering, "record_usage", boom)
    assert gw.post(A_PATH, A_BODY, token=d.token).status_code == 200
    assert charges(db, d.attempt_id) == []
    assert metering.unsettled_reservations(db, d.attempt_id) == 1
    # the unsettled reservation still counts against the hold for later pre-checks
    (res,) = reservations(db, d.attempt_id)
    assert res["worst_case_micros"] == worst_case(A_BODY)
    # settlement (1d) charges it at worst case
    assert metering.settle_stale_reservations(db, d.attempt_id, now + timedelta(hours=1), 600) == 1
    (c,) = charges(db, d.attempt_id)
    assert c["amount_micros"] == worst_case(A_BODY)
    assert metering.unsettled_reservations(db, d.attempt_id) == 0


def test_c2_disconnect_after_hidden_thinking_is_charged_worst_case(gateways, lease, db):
    """Regression: with thinking display omitted, ~30k thinking tokens stream as one signature;
    a disconnect used to charge a few tokens. Now it is charged the reserved worst case."""
    async def chunks():
        yield sse({"type": "message_start", "message": {"model": A_MODEL, "usage": {"input_tokens": 50, "output_tokens": 1}}})
        yield sse({"type": "content_block_start", "index": 0, "content_block": {"type": "thinking", "thinking": ""}})
        yield sse({"type": "content_block_delta", "index": 0, "delta": {"type": "signature_delta", "signature": "x" * 200}})
        for _ in range(50):
            yield sse({"type": "content_block_delta", "index": 1, "delta": {"type": "text_delta", "text": "ok"}})
            await asyncio.sleep(0.01)
        yield sse({"type": "message_delta", "delta": {}, "usage": {"output_tokens": 30_000}})
        yield sse({"type": "message_stop"})

    def handler(request):
        return httpx.Response(200, headers={"content-type": "text/event-stream"}, content=chunks())
    gw = gateways(transport=httpx.MockTransport(handler))
    d = lease(hold=1_000_000)
    body = {**A_BODY, "max_tokens": 32_000, "stream": True,
            "thinking": {"type": "enabled", "budget_tokens": 31_000, "display": "omitted"}}
    raw_asgi(gw.app, "POST", b"/anthropic/v1/messages", json.dumps(body).encode(),
             headers=[(b"x-api-key", d.token.encode())], disconnect_after_body_chunks=5)
    (row,) = usage_rows(db, d.attempt_id)
    assert row["estimated"] is True
    assert row["cost_micros"] == worst_case(body) >= price(Usage(50, 30_000), RATE)


def test_c3_large_terminal_event_still_meters_exactly(gateways, lease, db):
    """Regression: a response.completed event over 1 MiB used to be dropped (usage lost)."""
    big_output = [{"type": "message", "role": "assistant", "content": [{"type": "output_text", "text": "a " * 600_000}]}]

    def handler(request):
        resp = {"id": "resp_1", "model": O_MODEL, "status": "completed", "output": big_output,
                "usage": {"input_tokens": 3_000, "output_tokens": 1_000}}
        events = [sse({"type": "response.created", "response": {**resp, "output": [], "usage": None}}),
                  sse({"type": "response.output_text.delta", "delta": "hello"}),
                  sse({"type": "response.completed", "response": resp})]
        return httpx.Response(200, headers={"content-type": "text/event-stream"}, content=b"".join(events))
    gw = gateways(transport=httpx.MockTransport(handler))
    d = lease(supplier="openai", hold=3_000_000)
    r = gw.post(O_PATH, {**O_BODY, "stream": True, "max_output_tokens": 100_000}, token=d.token, auth="bearer")
    assert r.status_code == 200
    (row,) = usage_rows(db, d.attempt_id)
    assert row["estimated"] is False and (row["input_tokens"], row["output_tokens"]) == (3_000, 1_000)


def test_c4_non_stream_body_too_large_to_parse_is_worst_case(gateways, lease, db):
    """Regression: a non-stream body over the parse buffer used to charge input only."""
    def handler(request):
        return httpx.Response(200, json={"type": "message", "model": A_MODEL,
                                         "content": [{"type": "text", "text": "x" * (33 * 1024 * 1024)}],
                                         "usage": {"input_tokens": 150_000, "output_tokens": 64_000}})
    gw = gateways(transport=httpx.MockTransport(handler))
    d = lease(hold=2_000_000)
    body = {**A_BODY, "max_tokens": 64_000}
    assert gw.post(A_PATH, body, token=d.token).status_code == 200
    (row,) = usage_rows(db, d.attempt_id)
    assert row["estimated"] is True and row["cost_micros"] == worst_case(body)


@pytest.mark.parametrize("usage,flag", [
    ({"server_tool_use": {"web_search_requests": 50}}, "server_tool_use"),
    ({"cache_creation_input_tokens": 100_000,
      "cache_creation": {"ephemeral_5m_input_tokens": 0, "ephemeral_1h_input_tokens": 100_000}}, "cache_write_1h"),
    ({"service_tier": "priority"}, "service_tier"),
])
def test_c5_unpriced_usage_dimensions_are_worst_case_and_headers_allow_listed(gateways, lease, db, caplog, usage, flag):
    """Regression: server tools, 1-hour cache writes and premium tiers were priced as plain tokens;
    response headers leaked our organisation id and rate limits (M2)."""
    caplog.set_level(logging.WARNING, logger="swarm.gateway")

    def handler(request):
        return httpx.Response(200, headers={"request-id": "req_tools", "anthropic-organization-id": "org-uuid-leak",
                                            "anthropic-ratelimit-tokens-remaining": "123", "x-envoy-upstream": "1",
                                            "set-cookie": "a=b", "retry-after": "1"},
                              json={"type": "message", "model": A_MODEL, "content": [],
                                    "usage": {"input_tokens": 10, "output_tokens": 10, **usage}})
    gw = gateways(transport=httpx.MockTransport(handler))
    d = lease()
    r = gw.post(A_PATH, A_BODY, token=d.token)
    (row,) = usage_rows(db, d.attempt_id)
    priced = price(Usage(10, 10, 0, usage.get("cache_creation_input_tokens", 0)), RATE)
    assert row["cost_micros"] == max(priced, worst_case(A_BODY)) and row["estimated"] is True
    assert flag in caplog.text
    assert set(r.headers) <= {"content-type", "request-id", "retry-after", "content-length"}
    assert r.headers["request-id"] == "req_tools"


def test_m3_upstream_auth_errors_are_generic_and_not_charged(gateways, lease, db):
    def handler(request):
        return httpx.Response(401, json={"type": "error", "error": {
            "type": "authentication_error", "message": "invalid x-api-key sk-ant-REAL-KEY-must-never-leak org-123"}})
    gw = gateways(transport=httpx.MockTransport(handler))
    d = lease()
    r = gw.post(A_PATH, A_BODY, token=d.token)
    assert r.status_code == 401
    assert "REAL-KEY" not in r.text and "org-123" not in r.text
    assert r.json()["error"]["type"] == "authentication_error"
    assert charges(db, d.attempt_id) == [] and metering.unsettled_reservations(db, d.attempt_id) == 0


def test_upstream_timeout_after_send_is_worst_case(gateways, lease, db):
    def handler(request):
        raise httpx.ReadTimeout("slow", request=request)
    gw = gateways(transport=httpx.MockTransport(handler))
    d = lease()
    assert gw.post(A_PATH, A_BODY, token=d.token).status_code == 502
    (c,) = charges(db, d.attempt_id)
    assert c["amount_micros"] == worst_case(A_BODY)


def test_upstream_connect_failure_releases_reservation(gateways, lease, db):
    def handler(request):
        raise httpx.ConnectError("refused", request=request)
    gw = gateways(transport=httpx.MockTransport(handler))
    d = lease()
    assert gw.post(A_PATH, A_BODY, token=d.token).status_code == 502
    assert charges(db, d.attempt_id) == [] and metering.unsettled_reservations(db, d.attempt_id) == 0


def test_i5_fenced_lease_cuts_the_stream_and_charges_worst_case(gateways, lease, db, monkeypatch):
    """Regression: a fenced attempt's in-flight stream kept running."""
    from swarm import gateway as gateway_module
    monkeypatch.setattr(gateway_module, "LEASE_CHECK_INTERVAL_S", 0.0)
    d = lease()
    closed = []

    async def chunks():
        try:
            yield sse({"type": "message_start", "message": {"model": A_MODEL, "usage": {"input_tokens": 9, "output_tokens": 1}}})
            leases.fence(db, d.attempt_id, "test")
            for _ in range(20):
                await asyncio.sleep(0.01)
                yield sse({"type": "content_block_delta", "index": 0, "delta": {"type": "text_delta", "text": "v" * 30}})
            yield sse({"type": "message_delta", "delta": {}, "usage": {"output_tokens": 60}})
            yield sse({"type": "message_stop"})
        finally:
            closed.append(True)

    def handler(request):
        return httpx.Response(200, headers={"content-type": "text/event-stream"}, content=chunks())
    gw = gateways(transport=httpx.MockTransport(handler))
    status, _, body, exc = raw_asgi(gw.app, "POST", b"/anthropic/v1/messages",
                                    json.dumps({**A_BODY, "stream": True}).encode(),
                                    headers=[(b"x-api-key", d.token.encode())])
    assert status == 200 and b"message_stop" not in body
    assert closed == [True]
    (row,) = usage_rows(db, d.attempt_id)
    assert row["estimated"] is True and row["cost_micros"] == worst_case({**A_BODY, "stream": True})


def test_i3_count_tokens_429_records_no_throttle_and_no_progress(gateways, lease, db, now):
    """Regression: a count_tokens 429 throttled the whole supplier and kept the attempt alive."""
    def handler(request):
        return httpx.Response(429, headers={"retry-after": "86400"},
                              json={"type": "error", "error": {"type": "rate_limit_error", "message": "x"}})
    gw = gateways(transport=httpx.MockTransport(handler))
    d = lease()
    gw.clock_now[0] = now + timedelta(seconds=50)
    r = gw.post("/anthropic/v1/messages/count_tokens", {"model": A_MODEL, "messages": _text()}, token=d.token)
    assert r.status_code == 429
    assert metering.throttled_until(db, "anthropic", now) is None
    row = db.execute("SELECT last_progress_at FROM attempts WHERE id = %s", (d.attempt_id,)).fetchone()
    assert row["last_progress_at"] == now


def test_i3_count_tokens_rate_limited_per_attempt(gw, lease):
    d = lease()
    other = lease()
    body = {"model": A_MODEL, "messages": _text()}
    codes = [gw.post("/anthropic/v1/messages/count_tokens", body, token=d.token).status_code for _ in range(31)]
    assert codes[:30] == [200] * 30 and codes[30] == 429
    assert gw.post("/anthropic/v1/messages/count_tokens", body, token=other.token).status_code == 200


def test_i3_metered_throttle_is_capped(gw, lease, db):
    gw.fake.state.script = FakeScript(status=429, retry_after_s=86_400)
    d = lease()
    assert gw.post(A_PATH, A_BODY, token=d.token).status_code == 429
    (t,) = db.execute("SELECT until FROM supplier_throttles").fetchall()
    assert t["until"] == gw.clock_now[0] + timedelta(seconds=300)
    assert metering.unsettled_reservations(db, d.attempt_id) == 0 and charges(db, d.attempt_id) == []


def test_i1_body_parse_runs_off_the_event_loop_behind_a_limiter(gateways, lease, monkeypatch):
    """Regression: parsing an 8 MiB pathological body blocked the event loop. Parsing now runs
    in worker threads, at most PARSE_CONCURRENCY at once."""
    from swarm import gateway as gateway_module
    gw = gateways()
    d = lease()
    assert gw.app.state.parse_limiter.total_tokens == gateway_module.PARSE_CONCURRENCY
    release = threading.Event()
    real_prepare = gateway_module.prepare

    def slow_prepare(*a, **k):
        release.wait(5)
        return real_prepare(*a, **k)
    monkeypatch.setattr(gateway_module, "prepare", slow_prepare)

    async def go():
        transport = httpx.ASGITransport(app=gw.app)
        async with httpx.AsyncClient(transport=transport, base_url="http://g", timeout=30) as c:
            slow = asyncio.create_task(c.post(A_PATH, json=A_BODY, headers={"x-api-key": d.token}))
            await asyncio.sleep(0.2)
            t0 = time.perf_counter()
            health = await c.get("/healthz")
            elapsed = time.perf_counter() - t0
            release.set()
            return (await slow).status_code, health.status_code, elapsed
    slow_status, health_status, elapsed = asyncio.run(go())
    assert (slow_status, health_status) == (200, 200) and elapsed < 1.0


def test_i4_lease_cache_still_refuses_fenced_leases_for_metered_requests(gw, lease, db):
    d = lease()
    assert gw.post(A_PATH, A_BODY, token=d.token).status_code == 200   # lease now cached
    assert leases.fence(db, d.attempt_id, "test")
    assert gw.post(A_PATH, A_BODY, token=d.token).status_code == 401   # refused inside the reservation
    assert len(gw.fake.state.requests) == 1


def test_p11_duplicate_token_headers_bill_one_attempt(gw, lease, db):
    a, b = lease(), lease()
    status, _, _, _ = raw_asgi(gw.app, "POST", b"/anthropic/v1/messages", json.dumps(A_BODY).encode(),
                               headers=[(b"x-api-key", a.token.encode()), (b"x-api-key", b.token.encode()),
                                        (b"authorization", b"Basic zzz")])
    assert status == 200
    fwd = gw.fake.state.requests[-1]["headers"]
    assert fwd["x-api-key"] == REAL_KEYS["anthropic"] and "authorization" not in fwd
    assert len(usage_rows(db, a.attempt_id)) + len(usage_rows(db, b.attempt_id)) == 1


def test_m5_database_url_is_required():
    from swarm.gateway import config_from_env
    with pytest.raises(ValueError):
        config_from_env({"ANTHROPIC_API_KEY": "k"})
    assert config_from_env({"SWARM_DATABASE_URL": "postgresql://x/y"}).database_url == "postgresql://x/y"


# ---------------------------------------------------------------- docker

def lease_at_real_time(db):
    """The container's gateway uses the wall clock, so create the job and lease at real time."""
    from uuid import uuid4

    from swarm.gateway import utcnow
    from swarm.jobs import JobSpec, create_job

    real_now = utcnow()
    spec = JobSpec(tenant="local", task_digest="d" * 64, agent="claude", auth_mode="api",
                   rate_card_version="v1", cap_micros=5_000_000, grading_reserve_micros=1_000_000,
                   deadline=real_now + timedelta(minutes=30), idempotency_key=uuid4().hex)
    job_id = create_job(db, spec, real_now)[0]
    task_id = db.execute("SELECT id FROM tasks WHERE job_id = %s", (job_id,)).fetchone()["id"]
    return scheduler.dispatch(db, task_id, supplier="anthropic", hold_micros=1_000_000, now=real_now)


def test_build_context_does_not_keep_the_hosts_modes(monkeypatch, tmp_path):
    """The image runs the copied source as another user, so a private checkout must stay readable in it."""
    import io
    import shutil
    import tarfile

    from swarm import resources
    from swarm.gateway import build_image

    shutil.copytree(resources.PACKAGE, tmp_path / "src" / "swarm", ignore=shutil.ignore_patterns("__pycache__"))
    shutil.copytree(resources.path("images"), tmp_path / "images")
    for f in ("pyproject.toml", "uv.lock"):
        shutil.copy(resources.path(f), tmp_path / f)
    for p in tmp_path.rglob("*"):
        p.chmod(0o700 if p.is_dir() else 0o600)
    monkeypatch.setattr(resources, "PACKAGE", tmp_path / "src" / "swarm")
    monkeypatch.setattr(resources, "CHECKOUT", tmp_path)
    sent = []
    client = type("C", (), {})()
    client.images = type("I", (), {"build": lambda _self, *, fileobj, **_: sent.append(fileobj.read())})()
    build_image(client, "x")
    with tarfile.open(fileobj=io.BytesIO(sent[0])) as tar:
        members = tar.getmembers()
    assert {"Dockerfile", "pyproject.toml", "uv.lock", "src/swarm", "src/swarm/gateway.py"} <= {m.name for m in members}
    for m in members:
        assert (m.mode, m.uid, m.gid, m.uname, m.gname) == (0o755 if m.isdir() else 0o644, 0, 0, "", ""), m.name


@pytest.mark.docker
def test_gateway_container(db, sandbox, rates):
    from psycopg.conninfo import make_conninfo

    from swarm.gateway import GATEWAY_IMAGE, build_image

    client = sandbox.client
    tag = "swarm-pkgb-test-gateway:1"
    build_image(client, tag)
    labels = {"swarm": "1"}
    net = client.networks.create("swarm-pkgb-test-net", driver="bridge", labels=labels)
    containers = []
    try:
        fake = client.containers.run(
            tag, ["python", "-m", "swarm.fakeprovider", "--host", "0.0.0.0", "--port", "9999"],
            name="swarm-pkgb-test-fake", labels=labels, network=net.name, detach=True,
            ports={"9999/tcp": ("127.0.0.1", None)})
        containers.append(fake)
        # From inside Docker, the host's Postgres is host.docker.internal (same port).
        db_url = make_conninfo(TEST_DATABASE_URL, host="host.docker.internal")
        gateway = client.containers.run(
            tag, name="swarm-pkgb-test-gateway", labels=labels, network=net.name, detach=True,
            environment={
                "SWARM_DATABASE_URL": db_url,
                "ANTHROPIC_API_KEY": REAL_KEYS["anthropic"],
                "SWARM_UPSTREAM_ANTHROPIC": "http://swarm-pkgb-test-fake:9999",
            },
            extra_hosts={"host.docker.internal": "host-gateway"},
            ports={"8787/tcp": ("127.0.0.1", None)}, read_only=True, cap_drop=["ALL"],
            security_opt=["no-new-privileges"])
        containers.append(gateway)

        def host_port(c, port):
            for _ in range(100):  # published ports appear shortly after start
                c.reload()
                bound = (c.attrs["NetworkSettings"]["Ports"] or {}).get(f"{port}/tcp")
                if bound:
                    return bound[0]["HostPort"]
                if c.status == "exited":
                    break
                time.sleep(0.1)
            pytest.fail(f"{c.name} has no published port: " + c.logs().decode()[-2000:])

        gw_url = f"http://127.0.0.1:{host_port(gateway, 8787)}"
        fake_url = f"http://127.0.0.1:{host_port(fake, 9999)}"
        for _ in range(150):
            try:
                if httpx.get(f"{gw_url}/healthz", timeout=1).status_code == 200:
                    break
            except httpx.TransportError:
                pass
            time.sleep(0.2)
        else:
            pytest.fail("gateway did not start: " + gateway.logs().decode()[-2000:])
        assert gateway.attrs["Config"]["User"] not in ("", "root", "0")

        d = lease_at_real_time(db)
        httpx.put(f"{fake_url}/_fake/script", json={"request_id": "req_docker", "input_tokens": 100,
                                                     "output_tokens": 20})
        r = httpx.post(f"{gw_url}/anthropic/v1/messages", json={**A_BODY, "stream": True},
                       headers={"authorization": f"Bearer {d.token}", "anthropic-version": "2023-06-01"},
                       timeout=30)
        assert r.status_code == 200, r.text
        assert b"message_stop" in r.content
        (req,) = httpx.get(f"{fake_url}/_fake/requests").json()
        assert req["headers"]["x-api-key"] == REAL_KEYS["anthropic"]
        assert d.token not in json.dumps(req)
        for _ in range(50):  # usage is recorded just after the last byte is sent
            rows = usage_rows(db, d.attempt_id)
            if rows:
                break
            time.sleep(0.1)
        (row,) = rows
        assert row["upstream_request_id"] == "req_docker" and row["estimated"] is False
        assert row["cost_micros"] == expected_cost(Usage(100, 20))
        logs = gateway.logs().decode()
        assert d.token not in logs and REAL_KEYS["anthropic"] not in logs
        # M5: no credentialed default; the container refuses to start without SWARM_DATABASE_URL
        bare = client.containers.run(tag, name="swarm-pkgb-test-nodb", labels=labels, detach=True,
                                     network_disabled=True)
        containers.append(bare)
        assert bare.wait(timeout=60)["StatusCode"] == 2
        assert "SWARM_DATABASE_URL is required" in bare.logs().decode()
    finally:
        for c in containers:
            c.remove(force=True)
        net.remove()


def test_codex_ask_user_tool_is_dropped_and_other_groups_are_refused(gateways, lease):
    shell = {"type": "function", "name": "exec_command", "parameters": {}}
    ask = {"type": "namespace", "name": "message_user", "description": "", "tools": [
        {"type": "function", "name": "request_user_input", "parameters": {}}]}
    gw, d = gateways(), lease("openai")
    assert gw.post(O_PATH, {**O_BODY, "tools": [shell, ask]}, d.token).status_code == 200
    assert json.loads(gw.fake.state.requests[0]["body"])["tools"] == [shell]
    r = gw.post(O_PATH, {**O_BODY, "tools": [{**ask, "name": "multi_agent_v1"}]}, d.token)
    assert r.status_code == 400 and "namespace" in r.text and len(gw.fake.state.requests) == 1
