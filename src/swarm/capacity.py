"""What this computer can do now, measured instead of configured.

Three questions are answered here, for whatever computer it is and whatever else runs on it:

  may another agent start?      `Capacity.may_start`: is there memory for it beside what the running ones may still
                                take, and are the processors not already overloaded
  how large is its container?   `container`: its limits; not a reservation
  how large may a project be?   `project_room`: every agent holds a copy of it in memory

"This computer" is where Docker runs its containers: on a Mac that is a virtual machine with its own memory. It is
asked through /proc in a container of ours, which shows the whole machine, other people's containers included.
On a server agents can have a limit that they share (SWARM_AGENTS_SLICE): then only what is left of it counts.

What an agent needs is learned: a session reports how much memory its programs really took, and the next ones are
planned with that. If the machine cannot be asked, one agent at a time still runs.
"""
from __future__ import annotations

import logging
import os
import threading
import time
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any, Callable, Iterable, Mapping

import psycopg

log = logging.getLogger("swarm.capacity")

MB, GB = 10**6, 10**9
LOOK_S = 2.0                     # an answer is used again for this long
FIRST_GUESS = 1 * GB             # an agent's programs, until some have been measured
AT_LEAST = 400 * MB              # planned for an agent, however little the last ones took
LEARN_FROM = 10                  # newest measured sessions
MARGIN = 1.25                    # above the largest of them
COPY = 2.2                       # a project in an agent's memory: its files, and git's compressed copy of them
SETTLING_S = 30.0                # a new agent is not in the load average yet
LEAST_ROOM = 50 * MB             # a project of this size is taken by any computer
AGENTS_BESIDE = 2                # agents that must fit at once with the largest project
CGROUPS = Path("/sys/fs/cgroup")


@dataclass(frozen=True)
class Host:
    cpus: int
    memory: int
    free: int                    # memory that programs could still take
    load: float                  # processes that want a processor, averaged over a minute


@dataclass
class Usage:
    """The memory of one session, in bytes: its own thread writes it, the scheduler reads it."""
    need: int = 0                # planned
    now: int = 0
    programs: int = 0            # the most its programs took; files are left out, they follow the project

    def seen(self, stat: Mapping[str, int]) -> None:
        """Docker's memory numbers of its container. Cached files are not counted: the kernel takes them back."""
        programs, files = int(stat.get("anon", 0)), int(stat.get("shmem", 0))
        self.now, self.programs = programs + files, max(self.programs, programs)


@dataclass(frozen=True)
class Size:
    """The limits of a container."""
    cpus: float
    memory: int
    work: int                    # /work, which is in memory


def parse(proc: str, cpus: int) -> Host:
    """/proc/meminfo followed by /proc/loadavg."""
    kb = {k: int(v.split()[0]) for k, _, v in (line.partition(":") for line in proc.splitlines()) if v.strip().endswith("kB")}
    return Host(cpus, kb["MemTotal"] * 1024, kb["MemAvailable"] * 1024, float(proc.strip().splitlines()[-1].split()[0]))


def within(host: Host, group: Path) -> Host:
    """The part of the machine that a control group (cgroup v2) with a limit for its memory leaves."""
    most = (group / "memory.max").read_text().strip()
    if most == "max":
        return host
    kinds = dict(line.split() for line in (group / "memory.stat").read_text().splitlines())
    left = int(most) - int(kinds["anon"]) - int(kinds["shmem"])         # not cached files: the kernel takes them back
    return replace(host, memory=min(host.memory, int(most)), free=max(0, min(host.free, left)))


def reserve(host: Host) -> int:
    """Always left free: for the database, the gateway and everything else on the machine."""
    return max(host.memory // 10, 512 * MB)


def container(host: Host | None, project: int, need: int = FIRST_GUESS) -> Size:
    """An agent may take half the machine, so that one large build does not fail, but never so much that the
    machine itself runs out. Memory it does not use stays free for others."""
    if host is None:
        return Size(2.0, 4 * GB, max(2 * GB, int(project * COPY * 2)))
    memory = max(min(host.memory // 2, 16 * GB), min(need * 2, host.memory * 3 // 4))
    return Size(float(max(1, min(host.cpus, max(2, host.cpus // 2)))), memory, max(min(memory // 2, 4 * GB), int(project * COPY * 2)))


def checks(host: Host | None) -> int:
    """How many checks run at once. Each may use two processors, and some of them measure speed: half the machine
    stays free of them."""
    return 2 if host is None else max(2, min(host.cpus // 4, host.memory // (4 * GB)))


def project_room(host: Host | None, disk_free: int, own_memory: int, programs: int = FIRST_GUESS) -> int:
    """The largest project, in bytes, with which AGENTS_BESIDE agents still fit. Half the machine counts as
    free, also when it is busy now: the project will be used for longer than that."""
    if host is None:
        fits = LEAST_ROOM
    else:
        free = max(host.free, host.memory // 2) - reserve(host)
        fits = int((free / AGENTS_BESIDE - programs) / COPY)
    # swarmd itself holds the tree while it sends it, and git keeps a copy on the disk
    return max(LEAST_ROOM, min(fits, own_memory // 16, disk_free // 10))


def own_memory() -> int:
    """Of the computer swarmd runs on."""
    return os.sysconf("SC_PAGE_SIZE") * os.sysconf("SC_PHYS_PAGES")


def learned(conn: psycopg.Connection, source: str | None = None) -> int:
    """What an agent's programs will take, from the newest measured sessions: of this source, else of all."""
    for only in (source, None):
        row = conn.execute(
            """
            SELECT max(m) AS most FROM (
              SELECT (a.result->>'programs_bytes')::bigint AS m FROM attempts a JOIN tasks t ON t.id = a.task_id
              WHERE t.kind = 'explore' AND a.result ? 'programs_bytes' AND (%s::text IS NULL OR t.source = %s)
              ORDER BY a.created_at DESC LIMIT %s) x
            """, (only, only, LEARN_FROM)).fetchone()
        if row["most"]:
            return max(int(row["most"] * MARGIN), AT_LEAST)
    return FIRST_GUESS


class Capacity:
    """Asks the machine, not more often than every LOOK_S."""

    def __init__(self, ask: Callable[[], str], cpus: Callable[[], int], clock: Callable[[], float] = time.monotonic,
                 group: Path | None = None) -> None:
        self._ask, self._cpus, self._clock, self._group = ask, cpus, clock, group
        self._lock = threading.Lock()
        self._host: Host | None = None
        self._at = float("-inf")

    @classmethod
    def of_docker(cls, client: Any, container_name: str, group: Path | None = None) -> "Capacity":
        def ask() -> str:
            code, out = client.containers.get(container_name).exec_run(["cat", "/proc/meminfo", "/proc/loadavg"])
            if code != 0:
                raise RuntimeError(f"cat exited {code}")
            return out.decode()
        return cls(ask, lambda: int(client.info()["NCPU"]), group=group)

    def host(self) -> Host | None:
        with self._lock:
            if self._clock() - self._at >= LOOK_S:
                try:
                    host = parse(self._ask(), self._host.cpus if self._host else self._cpus())
                    self._host = within(host, self._group) if self._group else host
                except Exception as e:  # noqa: BLE001 - an unknown machine gets one agent at a time
                    if self._host is not None:
                        log.warning("cannot see how busy this computer is: %r", e)
                    self._host = None
                self._at = self._clock()
            return self._host

    def more(self, need: int) -> int | None:
        """How many more agents there is memory for now, about; None if that is not known."""
        host = self.host()
        return None if host is None else max(1, (host.free - reserve(host)) // need)

    def why_not(self, need: int, running: Iterable[Usage], just_started: int = 0) -> str | None:
        """Why another agent that needs `need` bytes has to wait; None if it may start. One always may."""
        running = list(running)
        if not running:
            return None
        host = self.host()
        if host is None:
            return "this computer's free memory is not known, so one agent works at a time"
        if host.load + just_started >= host.cpus:
            return "the processors are busy"
        promised = sum(max(0, u.need - u.now) for u in running)
        if host.free - promised - reserve(host) < need:
            return "too little memory is free"
        return None
