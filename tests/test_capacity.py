"""What this computer can do now: measured numbers in, decisions out."""
from __future__ import annotations

import pytest

from swarm import capacity
from swarm.capacity import GB, MB, Capacity, Host, Usage, container, project_room

PROC = "MemTotal:        8024812 kB\nMemFree:          300000 kB\nMemAvailable:    4073392 kB\nHugePages_Total:       0\n2.48 2.64 3.01 1/1563 38\n"
LAPTOP, SERVER = Host(14, 8 * GB, 4 * GB, 2.0), Host(64, 256 * GB, 240 * GB, 3.0)


def machine(host: Host | None) -> Capacity:
    c = Capacity(lambda: "", lambda: 1)
    c.host = lambda: host        # type: ignore[method-assign]
    return c


def how_many(host: Host, need: int) -> int:
    """Agents that start one after the other; none of them has taken its memory yet."""
    c, running = machine(host), []
    while c.why_not(need, running) is None and len(running) < 1000:
        running.append(Usage(need=need))
    return len(running)


def test_the_machine_is_read_from_proc():
    h = capacity.parse(PROC, 14)
    assert (h.cpus, h.memory, h.free, h.load) == (14, 8024812 * 1024, 4073392 * 1024, 2.48)


def test_more_agents_run_on_a_larger_computer_and_one_on_any():
    assert how_many(LAPTOP, 1 * GB) == 3 and how_many(LAPTOP, 500 * MB) == 6
    assert how_many(SERVER, 1 * GB) > 100
    assert how_many(Host(2, 2 * GB, 100 * MB, 9.0), 1 * GB) == 1


def test_what_running_agents_may_still_take_is_not_given_away():
    c = machine(LAPTOP)
    assert c.why_not(1 * GB, [Usage(need=GB, now=GB)] * 5) is None              # they have it already
    assert "memory" in c.why_not(1 * GB, [Usage(need=GB)] * 3)
    assert "processors" in machine(Host(4, 64 * GB, 60 * GB, 4.2)).why_not(GB, [Usage()])
    assert "processors" in machine(Host(4, 64 * GB, 60 * GB, 1.0)).why_not(GB, [Usage()], just_started=3)


def test_an_unknown_machine_gets_one_agent_at_a_time():
    def broken():
        raise RuntimeError("no such container")
    c = Capacity(broken, lambda: 4)
    assert c.host() is None and c.why_not(GB, []) is None and "one agent" in c.why_not(GB, [Usage()])


def group(folder, most: str, anon: int, shmem: int, file: int = 0):
    folder.mkdir(exist_ok=True)
    (folder / "memory.max").write_text(most + "\n")
    (folder / "memory.stat").write_text(f"anon {anon}\nfile {file}\nshmem {shmem}\n")
    return folder


def test_agents_that_share_a_limit_get_no_more_than_that(tmp_path):
    whole = Host(2, 8 * GB, 7 * GB, 0.0)
    assert how_many(whole, 1 * GB) == 6
    inside = capacity.within(whole, group(tmp_path / "agents.slice", str(5 * GB), 0, 0))
    assert (inside.memory, inside.free) == (5 * GB, 5 * GB) and how_many(inside, 1 * GB) == 4
    # what the containers hold is gone; cached files are not
    used = capacity.within(whole, group(tmp_path / "agents.slice", str(5 * GB), 2 * GB, 1 * GB, file=2 * GB))
    assert used.free == 2 * GB
    # the machine itself may have less
    assert capacity.within(Host(2, 8 * GB, 1 * GB, 0.0), tmp_path / "agents.slice").free == 1 * GB
    assert capacity.within(whole, group(tmp_path / "agents.slice", "max", GB, 0)) == whole
    assert capacity.within(whole, group(tmp_path / "agents.slice", str(GB), 2 * GB, 0)).free == 0


def test_a_shared_limit_that_cannot_be_read_gives_one_agent_at_a_time(tmp_path):
    c = Capacity(lambda: PROC, lambda: 4, group=tmp_path / "no.slice")
    assert c.host() is None and c.why_not(GB, []) is None and "one agent" in c.why_not(GB, [Usage()])


def test_the_machine_is_not_asked_all_the_time():
    asked, now = [], [0.0]
    c = Capacity(lambda: asked.append(1) or PROC, lambda: 14, clock=lambda: now[0])
    c.host(), c.host()
    assert len(asked) == 1
    now[0] = 5.0
    c.host()
    assert len(asked) == 2


@pytest.mark.parametrize("host", [LAPTOP, SERVER, Host(2, 4 * GB, 1 * GB, 0.0), None])
@pytest.mark.parametrize("project", [0, 100 * MB, 400 * MB])
def test_a_container_holds_its_project_and_leaves_the_machine_room(host, project):
    need = 1 * GB + int(project * capacity.COPY)
    s = container(host, project, need)
    assert s.memory >= min(need, 4 * GB) and s.work >= project * 2 and s.cpus >= 1
    if host and need < host.memory * 0.75:
        assert s.memory <= host.memory * 0.75 and s.cpus <= host.cpus


def test_the_largest_project_follows_the_computer():
    disk = 500 * GB
    small, large = project_room(LAPTOP, disk, 38 * GB), project_room(SERVER, disk, 256 * GB)
    assert 100 * MB < small < 1 * GB < large
    assert project_room(LAPTOP, 1 * GB, 38 * GB) == 100 * MB          # a nearly full disk
    assert project_room(None, disk, 38 * GB) == project_room(Host(1, GB, 0, 0.0), disk, GB) == capacity.LEAST_ROOM


def test_memory_of_programs_is_told_from_files():
    u = Usage(need=GB)
    u.seen({"anon": 300_000_000, "file": 900_000_000, "shmem": 100_000_000})
    u.seen({"anon": 200_000_000, "file": 1, "shmem": 150_000_000})
    assert (u.now, u.programs) == (350_000_000, 300_000_000)


def test_checks_follow_the_computer():
    assert [capacity.checks(h) for h in (None, LAPTOP, SERVER)] == [2, 2, 16]
