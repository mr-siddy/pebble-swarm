"""Serving the web UI from swarmd, and signing a browser in.

Signing in. A browser cannot read <home>/api-token, and the token must not end up in a URL or
the browser's history. So `swarm ui` (which holds the token) asks for a one-time code, valid for a
minute, and opens `http://127.0.0.1:8700/#connect=<code>`. The page trades the code for a session
token of its own and sends that as `Authorization: Bearer`, like the CLI. The part after `#` is
never sent to a server, and the code is useless once traded.

Not a cookie, on purpose: cookies for 127.0.0.1 go to every port, so any other development server
on this machine would receive it. The page keeps the token in its own origin's storage instead.

Sessions live in memory: they end with swarmd, or after SESSION_S.

The static files carry no data and need no token. They come from $SWARM_UI_DIR, or
frontend/dist of this checkout.
"""
from __future__ import annotations

import hashlib
import os
import secrets
import threading
import time
from collections.abc import Callable
from pathlib import Path

from swarm import resources

CODE_S = 60
SESSION_S = 12 * 3600
MAX_LIVE = 100
CSP = ("default-src 'none'; script-src 'self'; style-src 'self' 'unsafe-inline'; font-src 'self' data:; "
       "img-src 'self' data: blob:; connect-src 'self' data: blob:; worker-src 'self' blob:; "
       "base-uri 'none'; form-action 'none'; frame-ancestors 'none'")
HEADERS = {"Content-Security-Policy": CSP, "X-Content-Type-Options": "nosniff", "Referrer-Policy": "no-referrer"}
NOT_BUILT = ("The web UI is not built yet. Run:  cd frontend && npm install && npm run build\n"
             "Then reload this page.\n")


class Sessions:
    """One-time codes and the browser sessions they become. Only hashes are kept."""

    def __init__(self, clock: Callable[[], float] = time.monotonic) -> None:
        self._clock = clock
        self._lock = threading.Lock()
        self._codes: dict[str, float] = {}
        self._sessions: dict[str, float] = {}

    def new_code(self) -> str:
        return self._add(self._codes, CODE_S)

    def redeem(self, code: str) -> str | None:
        """A session token for an unused, unexpired code; None otherwise."""
        with self._lock:
            until = self._codes.pop(_hash(code), None)
        return self._add(self._sessions, SESSION_S) if until is not None and until > self._clock() else None

    def valid(self, token: str) -> bool:
        with self._lock:
            until = self._sessions.get(_hash(token))
        return until is not None and until > self._clock()

    def _add(self, live: dict[str, float], ttl: float) -> str:
        value, now = secrets.token_urlsafe(32), self._clock()
        with self._lock:
            for k in [k for k, until in live.items() if until <= now]:
                del live[k]
            while len(live) >= MAX_LIVE:
                del live[min(live, key=live.__getitem__)]
            live[_hash(value)] = now + ttl
        return value


def _hash(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8", "surrogatepass")).hexdigest()


def ui_dir(env=None) -> Path:
    env = os.environ if env is None else env
    if env.get("SWARM_UI_DIR"):
        return Path(env["SWARM_UI_DIR"]).expanduser()
    return resources.path("frontend", "dist")


def is_static(method: str, path: str) -> bool:
    return method in ("GET", "HEAD") and (path == "/" or path.startswith("/assets/"))
