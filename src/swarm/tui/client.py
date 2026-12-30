"""swarmd's HTTP API, for the terminal app."""
from __future__ import annotations

from typing import Any

import httpx

from swarm import cli
from swarm.install import InstallError


class ApiError(Exception):
    """A message for the user. `status` is None if swarmd did not answer at all."""

    def __init__(self, message: str, status: int | None = None) -> None:
        super().__init__(message)
        self.status = status


class Client:
    def __init__(self, transport: httpx.AsyncBaseTransport | None = None) -> None:
        self._transport = transport         # for tests

    async def call(self, method: str, path: str, **kwargs: Any) -> httpx.Response:
        """The address and token are read each time: starting the app the first time creates both."""
        try:
            async with httpx.AsyncClient(base_url=cli.api_url(), timeout=30.0, transport=self._transport) as c:
                r = await c.request(method, path, headers=cli._auth_headers(), **kwargs)
        except InstallError as e:           # the first start has not got that far
            raise ApiError(str(e)) from None
        except httpx.TransportError as e:
            raise ApiError(f"Pebble Swarm's service does not answer ({type(e).__name__})") from None
        if r.status_code >= 400:
            try:
                said = r.json()["detail"]
            except (ValueError, KeyError, TypeError):
                said = r.text
            raise ApiError(said if isinstance(said, str) else str(said), r.status_code)
        return r

    async def get(self, path: str) -> dict:
        return (await self.call("GET", path)).json()

    async def post(self, path: str, body: dict | None = None) -> dict:
        return (await self.call("POST", path, json=body)).json()

    async def delete(self, path: str) -> dict:
        return (await self.call("DELETE", path)).json()

    async def up(self) -> bool:
        try:
            await self.call("GET", "/healthz")
            return True
        except ApiError:
            return False

    async def patch(self, job: str, digest: str) -> bytes:
        return (await self.call("GET", f"/jobs/{job}/patches/{digest}")).content

    async def shot(self, job: str, digest: str) -> bytes:
        return (await self.call("GET", f"/jobs/{job}/shots/{digest}")).content
