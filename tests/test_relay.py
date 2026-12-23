"""The relay between Docker's bridge and a model server on loopback (local models, package B)."""
from __future__ import annotations

import contextlib
import logging
import os
import socket
import sys
import threading
import time
import types
from ipaddress import ip_network

import pytest

from swarm import daemon, install, relay, service, sources
from tests.conftest import TEST_DATABASE_URL

LINUX = sys.platform == "linux"
AT = "127.0.0.2" if LINUX else "::1"        # stands for Docker's bridge; a Mac has only these two loopbacks
PEERS = ip_network(f"{AT}/8", strict=False) if LINUX else ip_network("::1/128")


def eventually(check, timeout=5.0):
    deadline = time.monotonic() + timeout
    while not (value := check()):
        assert time.monotonic() < deadline, "did not happen in time"
        time.sleep(0.02)
    return value


def listener(host="127.0.0.1", port=0):
    s = socket.socket(socket.AF_INET6 if ":" in host else socket.AF_INET)
    s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    s.bind((host, port))
    s.listen()
    s.settimeout(5)
    return s


def dial(port, host=AT):
    return socket.create_connection((host, port), timeout=5)


def opens(port):
    with contextlib.suppress(OSError):
        dial(port).close()
        return True
    return False


def read_all(s):
    out = b""
    while data := s.recv(65536):
        out += data
    return out


class Setup:
    """A relay whose connected endpoints and running servers the test decides."""

    def __init__(self, **kwargs):
        self.wanted: dict[int, tuple[str, ...]] = {}
        self.serving: set[int] = set()
        self.relay = relay.Relay(AT, kwargs.pop("peers", PEERS), lambda: self.wanted,
                                 serving=kwargs.pop("serving", lambda: self.serving), poll_s=0.02, **kwargs)
        self.relay.start()

    def add(self, port, hosts=("127.0.0.1",)):
        self.serving.add(port)
        self.wanted = {**self.wanted, port: hosts}


@pytest.fixture
def make():
    made = []

    def _make(**kwargs):
        made.append(Setup(**kwargs))
        return made[-1]
    yield _make
    for s in made:
        s.relay.stop()


@pytest.fixture
def server():
    with listener() as s:
        yield s


def through(setup, server):
    """A connection from a "container" and the server's end of it."""
    port = server.getsockname()[1]
    setup.add(port)
    client = eventually(lambda: _try(port))
    return client, server.accept()[0]


def _try(port):
    with contextlib.suppress(OSError):
        return dial(port)


def test_targets():
    assert relay.targets(["http://localhost:11434/v1", "http://127.0.0.1:1234/v1", "http://[::1]:8000",
                          "http://host.docker.internal:9/v1", "https://localhost/v1", None,
                          "https://api.example.com/v1", "http://192.168.1.4:11434/v1"]) == {
        11434: ("127.0.0.1", "::1"), 1234: ("127.0.0.1",), 8000: ("::1",), 9: ("127.0.0.1", "::1"),
        443: ("127.0.0.1", "::1")}
    assert relay.targets(["http://127.0.0.1:5/a", "http://localhost:5/b"]) == {5: ("127.0.0.1", "::1")}


def test_half_closed_both_ways_and_long_silence(make, server):
    client, conn = through(make(), server)
    with client, conn:
        client.sendall(b"question")
        client.shutdown(socket.SHUT_WR)
        assert read_all(conn) == b"question"        # the server sees the end of the request
        conn.sendall(b"first")
        assert client.recv(100) == b"first"
        time.sleep(0.5)                             # many polls; nothing cuts a silent stream
        big = b"x" * 5_000_000
        threading.Thread(target=lambda: (conn.sendall(big), conn.close())).start()
        assert read_all(client) == big


def test_a_client_that_leaves_is_noticed_by_the_server(make, server):
    client, conn = through(make(), server)
    with conn:
        client.close()
        assert conn.recv(1) == b""


def test_only_connected_ports_of_running_servers(make, server):
    setup, port = make(), server.getsockname()[1]
    setup.serving = {port}
    time.sleep(0.1)
    assert not opens(port)              # not connected
    client, conn = through(setup, server)
    with client, conn:
        setup.serving = set()           # stopped listening: its address must be free when it starts again
        eventually(lambda: not opens(port))
        with listener(AT, port):
            pass
        conn.sendall(b"still here")
        assert client.recv(100) == b"still here"
        setup.wanted = {}               # disconnected: also what is open ends
        assert client.recv(1) == b""


def test_a_server_that_is_down_only_ends_the_connection(make, server):
    setup, port = make(), server.getsockname()[1]
    setup.add(port)
    eventually(lambda: opens(port))
    server.close()
    with dial(port) as s:
        with contextlib.suppress(ConnectionResetError):
            assert s.recv(1) == b""
    assert opens(port)


def test_connection_limit(make, server, caplog):
    setup = make(max_connections=1)
    client, conn = through(setup, server)
    with client, conn:
        for _ in range(3):
            with dial(server.getsockname()[1]) as extra, contextlib.suppress(ConnectionResetError):
                assert extra.recv(1) == b""
        client.sendall(b"a")
        assert conn.recv(1) == b"a"
    assert caplog.text.count("connections at once") == 1


def test_only_containers_of_the_bridge(make, server):
    setup, port = make(peers=ip_network("172.17.0.0/16")), server.getsockname()[1]
    setup.add(port)
    with eventually(lambda: _try(port)) as s, contextlib.suppress(ConnectionResetError):
        assert s.recv(1) == b""
    server.settimeout(0.2)
    with pytest.raises(TimeoutError):
        server.accept()


def test_a_port_in_use_is_left_alone_and_taken_when_free(make, server, caplog):
    setup, port = make(), server.getsockname()[1]
    with listener(AT, port) as other:
        with caplog.at_level(logging.INFO):
            setup.add(port)
            eventually(lambda: "already in use" in caplog.text)
            time.sleep(0.2)
        assert caplog.text.count("already in use") == 1
        with dial(port), other.accept()[0]:
            pass
    client, conn = through(setup, server)
    client.close(), conn.close()


def test_errors_are_logged_once_and_do_not_end_it(make, server, caplog):
    broken = [True]

    def serving():
        if broken[0]:
            raise RuntimeError("no")
        return {server.getsockname()[1]}
    setup = make(serving=serving)
    setup.add(server.getsockname()[1])
    eventually(lambda: "RuntimeError" in caplog.text)
    time.sleep(0.2)
    assert caplog.text.count("RuntimeError") == 1
    broken[0] = False
    client, conn = through(setup, server)
    client.close(), conn.close()


def test_stop_is_prompt_with_open_connections_and_a_stuck_database(make, server):
    setup = make()
    client, conn = through(setup, server)
    stuck = threading.Event()
    setup.relay._serving = lambda: stuck.wait(8) and set()
    time.sleep(0.1)
    t0 = time.monotonic()
    setup.relay.stop()
    assert time.monotonic() - t0 < 3
    stuck.set()
    with client, conn, contextlib.suppress(ConnectionResetError):
        assert client.recv(1) == b""
    assert not opens(server.getsockname()[1])
    setup.relay.stop()              # twice is fine
    relay.Relay(AT, PEERS, dict).stop()     # and so is one that never ran


def test_never_on_all_addresses():
    for address in ("0.0.0.0", "::"):
        with pytest.raises(ValueError):
            relay.Relay(address, PEERS, dict)


@pytest.mark.skipif(not LINUX, reason="/proc")
def test_servers_on_this_machine():
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
        s.connect(("192.0.2.1", 9))         # sends nothing; only chooses this machine's own address
        own = s.getsockname()[0]
    with listener("127.0.0.1") as a, listener("::1") as b, listener("0.0.0.0") as c, listener(own) as d:
        found = relay.local_servers()
        assert {s.getsockname()[1] for s in (a, b, c)} <= found and d.getsockname()[1] not in found


@pytest.mark.skipif(not LINUX, reason="needs a third loopback address")
def test_a_server_only_on_ipv6_loopback(make):
    with listener("::1") as server:
        port = server.getsockname()[1]
        setup = make(serving=relay.local_servers)
        setup.add(port, ("127.0.0.1", "::1"))
        with eventually(lambda: _try(port)) as client, server.accept()[0] as conn:
            conn.sendall(b"six")
            assert client.recv(3) == b"six"


# ---- where to listen

def docker_like(monkeypatch, *, system="Ubuntu 24.04", security=(), seen="172.18.0.1", gateway="172.18.0.1",
                platform="linux"):
    monkeypatch.setattr(relay.sys, "platform", platform)
    client = types.SimpleNamespace(info=lambda: {"OperatingSystem": system, "SecurityOptions": list(security)})
    container = types.SimpleNamespace(
        reload=lambda: None, exec_run=lambda cmd: types.SimpleNamespace(exit_code=0, output=f"{seen}\n".encode()),
        attrs={"NetworkSettings": {"Networks": {
            "bridge": {"Gateway": gateway, "IPAddress": "172.18.0.7", "IPPrefixLen": 16}}}})
    return client, container


def test_the_bridge_is_what_the_container_sees(monkeypatch):
    assert relay.bridge(*docker_like(monkeypatch)) == ("172.18.0.1", ip_network("172.18.0.0/16"))


@pytest.mark.parametrize("case", [
    {"platform": "darwin"}, {"system": "Docker Desktop"}, {"security": ["name=seccomp", "name=rootless"]},
    {"seen": "192.168.1.10"},       # dockerd --host-gateway-ip: listening there could open the model to the network
    {"seen": "", "gateway": ""}])
def test_no_relay(monkeypatch, case):
    assert relay.bridge(*docker_like(monkeypatch, **case)) is None


def test_swarmd_goes_on_without_a_relay_that_fails(monkeypatch, caplog):
    def fails(*_):
        raise RuntimeError("Docker went away")
    monkeypatch.setattr(relay, "bridge", fails)
    assert daemon.start_relay(None, None, "") is None and "Docker went away" in caplog.text
    monkeypatch.setattr(relay, "bridge", lambda *_: None)
    assert daemon.start_relay(None, None, "") is None


def test_swarmd_relays_what_is_connected(monkeypatch, db, server):
    port = server.getsockname()[1]
    monkeypatch.setattr(relay, "bridge", lambda *_: (AT, PEERS))
    monkeypatch.setattr(relay, "local_servers", lambda: {port})
    monkeypatch.setattr(relay, "POLL_S", 0.02)
    r = daemon.start_relay(None, None, TEST_DATABASE_URL)
    try:
        time.sleep(0.2)
        assert not opens(port)
        sources.save(db, sources.build(kind="endpoint", agent="codex", model="m", name="local",
                                       base_url=f"http://localhost:{port}/v1"))
        eventually(lambda: opens(port))
        db.execute("SELECT pg_terminate_backend(pid) FROM pg_stat_activity "
                   "WHERE datname = current_database() AND pid <> pg_backend_pid()")
        sources.remove(db, "local")
        eventually(lambda: not opens(port))
    finally:
        r.stop()


def test_cleanup_stops_the_relay_then_the_gateway(monkeypatch):
    events = []

    def stop():
        events.append("relay")
        raise RuntimeError("no")
    monkeypatch.setattr(daemon, "stop_gateway", lambda *_: events.append("gateway"))
    started = daemon.Started(None, None, None, daemon.DaemonOptions(), None, "i", types.SimpleNamespace(stop=stop))
    with contextlib.suppress(RuntimeError):
        started.cleanup()
    assert events == ["relay", "gateway"]


# ---- for real: a "swarmd" in the network of Docker's host, and a gateway container on the bridge

PREFIX = os.environ.get("SWARM_E2E_PREFIX", "swarm-relay-test") + "-relay"
IMAGE = f"{PREFIX}:1"
ON_HOST = """
import sys, threading, http.server, socket
from ipaddress import ip_network
from swarm import relay
class V6(http.server.ThreadingHTTPServer):
    address_family = socket.AF_INET6
class H(http.server.BaseHTTPRequestHandler):
    def do_GET(self):
        self.send_response(401); self.end_headers(); self.wfile.write(b"ok")
at, peers, *urls = sys.argv[1:]
wanted = relay.targets(urls)
four, six, unconnected = (int(u.split(":")[2].split("/")[0]) for u in urls)
del wanted[unconnected]
servers = [http.server.ThreadingHTTPServer(("127.0.0.1", p), H) for p in (four, unconnected)] + [V6(("::1", six), H)]
for s in servers:
    threading.Thread(target=s.serve_forever, daemon=True).start()
r = relay.Relay(at, ip_network(peers), lambda: wanted)
r.start()
print("ready", flush=True)
threading.Event().wait()
"""


@pytest.mark.docker
def test_a_container_reaches_loopback_servers_on_linux(tmp_path, monkeypatch):
    from swarm.gateway import build_image

    client = service.docker_client()
    inst = install.create(tmp_path, 8700)
    build_image(client, IMAGE)
    default = client.networks.get("bridge").attrs["IPAM"]["Config"][0]["Gateway"]
    ports = [install.free_port() for _ in range(3)]
    urls = [f"http://localhost:{p}/v1" for p in ports]
    made = []
    try:
        gateway = client.containers.run(
            IMAGE, ["sleep", "120"], name=f"{PREFIX}-gateway", detach=True,
            extra_hosts={"host.docker.internal": default},
            labels={"swarm": "1", "swarm.role": "gateway", daemon.INSTANCE_LABEL: inst.id})
        made.append(gateway)
        # this Docker may be Docker Desktop, whose Linux machine does the same as any other
        monkeypatch.setattr(relay.sys, "platform", "linux")
        monkeypatch.setattr(client, "info", lambda: {"OperatingSystem": "Linux"})
        at, peers = relay.bridge(client, gateway)
        assert at == default
        assert not service.reaches(client, inst, urls[0])
        host = client.containers.run(IMAGE, ["python", "-c", ON_HOST, at, str(peers), *urls], name=f"{PREFIX}-host",
                                     detach=True, network_mode="host", labels={"swarm": "1"})
        made.append(host)
        eventually(lambda: b"ready" in host.logs(), 20)
        eventually(lambda: service.reaches(client, inst, urls[0]), 10)      # 127.0.0.1; "401" is an answer
        assert service.reaches(client, inst, urls[1])                       # ::1
        assert not service.reaches(client, inst, urls[2])                   # runs, but is not connected
    finally:
        for c in made:
            c.remove(force=True)
        client.images.remove(IMAGE)
