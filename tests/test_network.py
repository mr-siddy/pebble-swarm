"""swarm.network (package D): the internal network agents live on."""
from __future__ import annotations

from uuid import uuid4

import pytest
from docker.errors import NotFound

from swarm.network import INTERNAL_NETWORK, attach, ensure_internal_network, ensure_people_network, remove_network

pytestmark = pytest.mark.docker

LABELS = {"swarm": "1"}
PROBE = ("import socket, sys\n"
         "for host, port in [('1.1.1.1', 53), ('example.com', 80), ('8.8.8.8', 443)]:\n"
         "    try:\n"
         "        socket.create_connection((host, port), 3).close(); print('reached', host); sys.exit(1)\n"
         "    except OSError:\n"
         "        pass\n"
         "print('isolated')\n")


@pytest.fixture
def net(sandbox):
    name = f"swarm-pkgd-test-net-{uuid4().hex[:8]}"
    yield name
    remove_network(sandbox.client, name)


@pytest.fixture
def containers(sandbox):
    made = []

    def _run(image, cmd, network):
        c = sandbox.client.containers.run(image, cmd, detach=True, labels=LABELS, network=network,
                                          name=f"swarm-pkgd-test-c-{uuid4().hex[:8]}")
        made.append(c)
        return c

    yield _run
    for c in made:
        c.remove(force=True)


def test_internal_network_name():
    assert INTERNAL_NETWORK == "swarm-internal"


def test_ensure_creates_internal_network_idempotently(sandbox, net):
    assert ensure_internal_network(sandbox.client, net) == net
    assert ensure_internal_network(sandbox.client, net) == net
    found = [n for n in sandbox.client.networks.list(names=[net]) if n.name == net]
    assert len(found) == 1
    attrs = found[0].attrs
    assert attrs["Internal"] is True and attrs["Labels"].get("swarm") == "1"


def test_ensure_refuses_existing_non_internal_network(sandbox, net):
    sandbox.client.networks.create(net, driver="bridge", labels=LABELS)
    with pytest.raises(RuntimeError, match="not internal"):
        ensure_internal_network(sandbox.client, net)


def test_internal_network_has_no_egress(sandbox, task_image, net, containers):
    ensure_internal_network(sandbox.client, net)
    c = containers(task_image, ["python3", "-c", PROBE], net)
    assert c.wait(timeout=60)["StatusCode"] == 0, c.logs().decode()
    assert c.logs().decode().strip() == "isolated"


def test_attach_with_alias_is_reachable_on_the_internal_network(sandbox, task_image, net, containers):
    ensure_internal_network(sandbox.client, net)
    server = containers(task_image, ["python3", "-m", "http.server", "8787"], "bridge")
    attach(sandbox.client, net, server.name, ["gateway"])
    attach(sandbox.client, net, server.name, ["gateway"])  # idempotent
    probe = ("import time, urllib.request\n"
             "for _ in range(50):\n"
             "    try:\n"
             "        print(urllib.request.urlopen('http://gateway:8787/', timeout=2).status); break\n"
             "    except OSError:\n"
             "        time.sleep(0.2)\n")
    c = containers(task_image, ["python3", "-c", probe], net)
    c.wait(timeout=60)
    assert c.logs().decode().strip() == "200"
    server.reload()
    nets = server.attrs["NetworkSettings"]["Networks"]
    assert "gateway" in nets[net]["Aliases"] and "bridge" in nets


def test_remove_network_disconnects_and_is_idempotent(sandbox, task_image, net, containers):
    ensure_internal_network(sandbox.client, net)
    containers(task_image, ["sleep", "60"], net)
    remove_network(sandbox.client, net)
    with pytest.raises(NotFound):
        sandbox.client.networks.get(net)
    remove_network(sandbox.client, net)


ASK = ("import socket, sys\n"
       "try:\n"
       "    socket.create_connection((sys.argv[1], int(sys.argv[2])), 4).close(); print('reached')\n"
       "except OSError:\n"
       "    print('no')\n")


def test_people_reach_the_internet_but_not_each_other(sandbox, task_image, net, containers):
    def asks(network, host, port):
        c = containers(task_image, ["python3", "-c", ASK, host, str(port)], network)
        c.wait(timeout=60)
        return c.logs().decode().strip()

    def serves(network):
        c = containers(task_image, ["python3", "-m", "http.server", "8787"], network)
        for _ in range(50):
            if c.exec_run(["python3", "-c", ASK, "127.0.0.1", "8787"]).output.strip() == b"reached":
                break
        c.reload()
        return c.attrs["NetworkSettings"]["Networks"][network]["IPAddress"]
    assert ensure_people_network(sandbox.client, net) == ensure_people_network(sandbox.client, net) == net
    on_it, beside = serves(net), serves("bridge")
    assert asks("bridge", beside, 8787) == "reached"            # so the question itself works
    assert asks(net, on_it, 8787) == "no" and asks(net, beside, 8787) == "no" and asks("bridge", on_it, 8787) == "no"
    assert asks(net, "1.1.1.1", 443) == "reached"


def test_a_people_network_that_is_open_is_refused(sandbox, net):
    sandbox.client.networks.create(net, driver="bridge", labels=LABELS)
    with pytest.raises(RuntimeError, match="reach one another"):
        ensure_people_network(sandbox.client, net)
