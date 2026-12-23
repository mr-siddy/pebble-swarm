"""Lets containers on Linux use a model server that listens only on this computer's loopback.

Containers reach the computer as host.docker.internal, which on Linux is the address of Docker's
bridge, where such a server does not listen. While swarmd runs, a Relay listens there on the ports of
the connected loopback endpoints and forwards to the same port on loopback. Docker Desktop does this
by itself. Accepted risk: any container on that bridge can use the model meanwhile.
"""
from __future__ import annotations

import asyncio
import contextlib
import errno
import functools
import logging
import socket
import sys
import threading
from collections.abc import Callable, Iterable
from ipaddress import IPv4Network, IPv6Network, ip_address, ip_network
from pathlib import Path
from urllib.parse import urlsplit

from swarm import sources

log = logging.getLogger("swarm.relay")

POLL_S = 1.0
CONNECT_S = 5.0
STOP_S = 2.0
MAX_CONNECTIONS = 64
_HOST = "import socket; print(socket.gethostbyname('host.docker.internal'))"


def targets(urls: Iterable[str | None]) -> dict[int, tuple[str, ...]]:
    """Port -> the loopback addresses to try, for those base URLs that name this computer."""
    out: dict[int, tuple[str, ...]] = {}
    for parts in (urlsplit(u) for u in urls if u):
        host = parts.hostname or ""
        if not sources._loopback(host):
            continue
        # a name says nothing about the address family; an address is meant literally
        hosts = ("127.0.0.1", "::1") if host in ("localhost", "host.docker.internal") else (host,)
        port = parts.port or (443 if parts.scheme == "https" else 80)
        out[port] = tuple(dict.fromkeys(out.get(port, ()) + hosts))
    return out


def bridge(client, container) -> tuple[str, IPv4Network | IPv6Network] | None:
    """Where to listen for `container` (the gateway) and which peers to accept, or None for no relay.

    The container is asked what `host-gateway` became: dockerd can be told another address. Only the
    bridge's own address is used, as another one could open the model to the network."""
    if sys.platform != "linux":
        return None
    info = client.info()
    if "Docker Desktop" in info.get("OperatingSystem", ""):
        return None
    if any("name=rootless" in o for o in info.get("SecurityOptions") or ()):
        log.info("relay: none with rootless Docker, whose bridge is not on this computer's network; its containers "
                 "reach a model server on loopback only if rootless Docker is configured to allow it")
        return None
    container.reload()
    net = container.attrs["NetworkSettings"]["Networks"].get("bridge") or {}
    seen = container.exec_run(["python", "-c", _HOST]).output.decode(errors="replace").strip()
    if not net.get("Gateway") or seen != net["Gateway"]:
        log.warning("relay: none, because host.docker.internal is %s in containers and Docker's bridge is %s; a local "
                    "model server must be reachable at the first address itself", seen, net.get("Gateway") or "missing")
        return None
    return seen, ip_network(f"{net['IPAddress']}/{net['IPPrefixLen']}", strict=False)


def local_servers() -> set[int]:
    """The TCP ports on which something listens on loopback or on all addresses. Read from /proc, as
    connecting every second would fill the queue of a server that takes one request at a time."""
    ports = set()
    for name in ("tcp", "tcp6"):
        with contextlib.suppress(FileNotFoundError):        # no IPv6
            for line in Path("/proc/net", name).read_text().splitlines()[1:]:
                _, local, _, state, *_ = line.split()
                if state != "0A":       # LISTEN
                    continue
                words, port = local.split(":")
                ip = ip_address(b"".join(int(words[i:i + 8], 16).to_bytes(4, sys.byteorder)
                                         for i in range(0, len(words), 8)))
                ip = getattr(ip, "ipv4_mapped", None) or ip
                if ip.is_loopback or ip.is_unspecified:
                    ports.add(int(port, 16))
    return ports


async def _pump(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
    """One direction, until its end; the other may go on. No time limit: a model can think for long."""
    while data := await reader.read(65536):
        writer.write(data)
        await writer.drain()
    writer.write_eof()


class Relay:
    """Listens on `address`, in its own thread, on every port that `wanted` returns (see `targets`) and
    that a local server uses. Without the second condition the relay would hold the port when the user
    starts a server on all addresses, and that server could not start. Problems are logged once each."""

    def __init__(self, address: str, peers: IPv4Network | IPv6Network, wanted: Callable[[], dict[int, tuple[str, ...]]],
                 *, serving: Callable[[], set[int]] | None = None, poll_s: float | None = None,
                 max_connections: int = MAX_CONNECTIONS) -> None:
        if ip_address(address).is_unspecified:
            raise ValueError("the relay never listens on all addresses")
        self.address, self.peers, self.max_connections = address, peers, max_connections
        self._read, self._serving = wanted, serving or local_servers
        self._poll_s = POLL_S if poll_s is None else poll_s
        self._wanted: dict[int, tuple[str, ...]] = {}
        self._listeners: dict[int, asyncio.Server] = {}
        self._connections: dict[asyncio.Task, int] = {}
        self._said: set[object] = set()
        self._loop: asyncio.AbstractEventLoop | None = None
        self._stopping = asyncio.Event()
        self._thread = threading.Thread(target=self._run, name="swarm-relay", daemon=True)

    def start(self) -> None:
        self._loop = asyncio.new_event_loop()
        self._thread.start()

    def stop(self) -> None:
        """Close everything. Does not wait for a database that hangs."""
        if self._loop is None:
            return
        with contextlib.suppress(RuntimeError):     # it has ended already
            self._loop.call_soon_threadsafe(self._stopping.set)
        self._thread.join(STOP_S)

    def _once(self, key: object, level: int, message: str, *args: object) -> None:
        if key not in self._said:
            self._said.add(key)
            log.log(level, "relay: " + message, *args)

    def _run(self) -> None:
        try:
            with asyncio.Runner(loop_factory=lambda: self._loop) as runner:     # its exit ends the connections
                runner.run(self._main())
        except Exception:  # noqa: BLE001 - swarmd goes on without it
            log.warning("relay: stopped by an error", exc_info=True)

    async def _main(self) -> None:
        self._loop.set_exception_handler(lambda _, context: self._once(
            "loop", logging.WARNING, "%s: %r", context.get("message"), context.get("exception")))
        follow = asyncio.create_task(self._follow())
        try:
            await self._stopping.wait()
        finally:
            follow.cancel()
            for listener in self._listeners.values():
                listener.close()

    async def _follow(self) -> None:
        while True:
            try:
                wanted = await asyncio.to_thread(self._read)
                await self._sync(wanted, await asyncio.to_thread(self._serving) if wanted else set())
            except Exception as e:  # noqa: BLE001 - keep what is open, try again; its text may quote a database URL
                self._once("follow", logging.WARNING, "could not see which models are connected (%s); trying again",
                           type(e).__name__)
            await asyncio.sleep(self._poll_s)

    async def _sync(self, wanted: dict[int, tuple[str, ...]], serving: set[int]) -> None:
        self._wanted = wanted
        for port in self._listeners.keys() - (wanted.keys() & serving):
            self._listeners.pop(port).close()
        for task, port in self._connections.items():
            if port not in wanted:
                task.cancel()
        for port in (wanted.keys() & serving) - self._listeners.keys():
            try:
                self._listeners[port] = await asyncio.start_server(functools.partial(self._serve, port),
                                                                   self.address, port)
            except OSError as e:
                if e.errno == errno.EADDRINUSE:
                    self._once((port, e.errno), logging.INFO, "port %d on Docker's bridge (%s) is already in use. That "
                               "is right for a model server that listens on all addresses; otherwise containers reach "
                               "the other program instead of the model", port, self.address)
                else:
                    self._once((port, e.errno), logging.WARNING, "cannot listen on port %d of %s, so containers cannot "
                               "reach the model there: %s", port, self.address, e.strerror)
            else:
                self._once(port, logging.INFO, "containers reach the model server on port %d through %s", port,
                           self.address)

    async def _serve(self, port: int, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        peer = writer.get_extra_info("peername")
        if not peer or ip_address(peer[0]) not in self.peers:
            return writer.transport.abort()
        if len(self._connections) >= self.max_connections:
            self._once("limit", logging.WARNING, "more than %d connections at once; refusing the rest",
                       self.max_connections)
            return writer.transport.abort()
        task, server, ended = asyncio.current_task(), None, False
        self._connections[task] = port
        try:
            _keepalive(writer.get_extra_info("socket"))
            answers, server = await self._connect(port)
            async with asyncio.TaskGroup() as both:
                both.create_task(_pump(reader, server))
                both.create_task(_pump(answers, writer))
            ended = True
        except* OSError:        # the server is down, or one side broke off: the other sees its connection close
            pass
        finally:
            del self._connections[task]
            for w in filter(None, (writer, server)):
                w.close() if ended else w.transport.abort()

    async def _connect(self, port: int) -> tuple[asyncio.StreamReader, asyncio.StreamWriter]:
        error: OSError = ConnectionRefusedError()
        for host in self._wanted.get(port, ()):
            try:
                return await asyncio.wait_for(asyncio.open_connection(host, port), CONNECT_S)
            except OSError as e:
                error = e
        raise error


def _keepalive(sock: socket.socket) -> None:
    """Notice a container that vanished without closing. This never ends a connection that is only silent."""
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_KEEPALIVE, 1)
    if hasattr(socket, "TCP_KEEPIDLE"):
        sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_KEEPIDLE, 60)
