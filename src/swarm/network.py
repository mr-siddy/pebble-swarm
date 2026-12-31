"""Docker networks for agent sessions (spec §7.4).

API-mode agents attach only to `swarm-internal`, a Docker `--internal` bridge: no route out of
the host, so it reaches only what is attached to it — the gateway, under the alias `gateway` — and,
on native Linux, services of the host that listen on every address (see SECURITY.md). Owner-subscription sessions use a normal bridge instead (their CLIs talk to the
provider directly). Those of several people (swarm.people) use `swarm-people`, where containers reach the internet but not
one another.
"""
from __future__ import annotations

from docker.errors import APIError, NotFound

INTERNAL_NETWORK = "swarm-internal"
PEOPLE_NETWORK = "swarm-people"
ALONE = {"com.docker.network.bridge.enable_icc": "false"}       # no container reaches another one
LABELS = {"swarm": "1"}


def _get(client, name: str):
    """The network called exactly `name` (the Docker name filter matches substrings), or None."""
    for n in client.networks.list(names=[name]):
        if n.name == name:
            return client.networks.get(n.id)
    return None


def ensure_internal_network(client, name: str = INTERNAL_NETWORK) -> str:
    """Create `name` as an internal bridge if missing; returns the network name.

    Raises RuntimeError if a network of that name exists but is not internal: attaching agents
    to it would give them egress."""
    net = _get(client, name)
    if net is None:
        try:
            net = client.networks.create(name, driver="bridge", internal=True, labels=LABELS,
                                         check_duplicate=True)
        except APIError as e:
            if e.status_code != 409:   # created concurrently by another process
                raise
            net = _get(client, name)
    if not net.attrs.get("Internal"):
        raise RuntimeError(f"network {name!r} exists but is not internal")
    return name


def ensure_people_network(client, name: str = PEOPLE_NETWORK) -> str:
    """Create `name`, with a way out but none from one container to another, if missing. RuntimeError if it exists and is different."""
    net = _get(client, name)
    if net is None:
        try:
            net = client.networks.create(name, driver="bridge", options=ALONE, labels=LABELS, check_duplicate=True)
        except APIError as e:
            if e.status_code != 409:
                raise
        net = _get(client, name)
    if not ALONE.items() <= (net.attrs.get("Options") or {}).items():
        raise RuntimeError(f"network {name!r} exists but lets containers reach one another")
    return name


def attach(client, network: str, container: str, aliases: list[str]) -> None:
    """Connect `container` to `network` reachable as `aliases`. Idempotent: an existing
    attachment is replaced so the aliases are exactly the ones given."""
    net = client.networks.get(network)
    c = client.containers.get(container)
    if network in (c.attrs.get("NetworkSettings", {}).get("Networks") or {}):
        net.disconnect(c, force=True)
    net.connect(c, aliases=list(aliases))


def remove_network(client, name: str) -> None:
    """Disconnect everything from `name` and remove it; missing networks are ignored."""
    net = _get(client, name)
    if net is None:
        return
    for cid in (net.attrs.get("Containers") or {}):
        try:
            net.disconnect(cid, force=True)
        except (NotFound, APIError):
            pass
    try:
        net.remove()
    except NotFound:
        pass
