"""`pebble-swarm setup`: from an installed package to a free local model that has fixed a small bug.

Nothing is installed or started for the user except this app, and nothing is downloaded without a yes. The
model stays connected only if it passed a real job (tasks/first-check). While that runs, <home>/setup-source
names the source, so that a run that was killed is undone by the next one.
"""
from __future__ import annotations

import contextlib
import fcntl
import math
import os
import re
import shutil
import signal
import subprocess
import sys
import time
import uuid
from dataclasses import dataclass
from pathlib import Path

import httpx
import psycopg
import typer

from swarm import cli, doctor, install, models, ollama, service, sources
from swarm.config import APP

FILE = "setup-source"
TASK = cli.SETUP_TASK
# A local model is slow: a request may take 10 minutes (the gateway's limit) before anything is seen of it
LIMITS = {"session_timeout": "15m", "idle_timeout": "15m", "ttl": "40m", "max_sessions": 2}
WAIT_S = 3600.0             # the job ends itself long before; this is for a swarmd that hangs
LOST_S = 60.0               # how long swarmd may be unreachable while we wait
UNDO_S = 180.0              # ending a session takes the runner up to a poll and a container stop
GIVE_UP_S = 5.0             # the source is still in use, but not by our job
POLL_S = 1.0
REACH_S = 10.0              # on Linux, swarmd opens its relay within a second or two of connecting the source
SPARE_DISK = 5_000_000_000  # for the app's Docker images and room to work
OTHER_MEMORY_GB = 8         # Docker and the system, beside a model that is not in our list
MAC_APPS = (Path("/Applications/Ollama.app"), Path.home() / "Applications" / "Ollama.app")
AGAIN = f"then run `{APP} setup` again"

sleep = time.sleep          # tests replace it


class SetupError(RuntimeError):
    """The message is for the user."""


class _Unreachable(SetupError):
    pass


@dataclass(frozen=True)
class Option:
    tag: str
    size: int                   # bytes; 0: not known
    model: models.Model | None  # its entry in our list
    installed: bool
    doubt: str = ""             # why it may not run here: only a yes to exactly this takes it
    refusal: str = ""           # why it cannot be downloaded
    note: str = ""              # what else to know before choosing it

    @property
    def tested(self) -> str:
        return models.tested(self.tag)


def run(home: Path, *, yes: bool = False, tag: str | None = None, with_model: bool = True) -> None:
    if tag and not with_model:
        raise SetupError("give --model or --no-model, not both")
    if with_model and not yes and not interactive():
        raise SetupError("setup asks before it downloads a model, and this is not a terminal. Add --yes to take the "
                         "suggested model, or --yes --model TAG to choose one")
    connected = False           # whether a source that is not proven may be connected
    with _signals_as_ctrl_c():
        try:
            _check_docker()
            _check_app(home)
            with _pending(home) as pending:
                if left := pending.read():
                    connected = True
                    typer.echo(f"An earlier setup was cut off while it was checking {left}; undoing that first")
                    service.start(home, None, typer.echo)
                    _undo(left, True, None)
                    pending.write("")
                    connected = False
                if not with_model:
                    inst, _ = service.start(home, None, typer.echo)
                    typer.echo(f"The app runs on http://127.0.0.1:{inst.api_port}; `{APP} ui` opens it. `{APP} setup` "
                               f"gets a free local model, and\n`{APP} connect --help` lists everything else you can "
                               "connect.")
                    return
                _check_ollama()
                found = options()
                chosen = choose(found, tag, yes)
                if service.running(home):
                    with contextlib.suppress(_Unreachable):     # it is still starting
                        _connected_as(chosen.tag)               # is the name free?
                if not chosen.installed:
                    download(chosen)
                ready = ollama.prepare(chosen.tag, say=typer.echo)
                if warning := models.gpu_warning(ready):
                    typer.echo(f"warning: {warning}")
                service.start(home, None, typer.echo)
                service.install_tasks(home)     # an app that was running already may lack the task
                connected = True
                name = check(home, chosen, ready, pending, found)
        except (KeyboardInterrupt, typer.Abort):
            _tell(f"\nStopped{'' if connected else '; nothing was connected'}. What was downloaded is kept: "
                  f"`{APP} setup` goes on from there.")
            raise
    typer.echo(f"\nWhat next: open the app, or try a harder example\n"
               f"  {APP} ui\n"
               f"  {APP} submit tasks/invoice-rounding --source {name} --wait\n"
               f"You can also connect Claude, Codex or an API key: see `{APP} connect --help`.")


def interactive() -> bool:
    return sys.stdin.isatty()


@contextlib.contextmanager
def _signals_as_ctrl_c():
    """Closing the terminal (SIGHUP) or SIGTERM ends setup as Ctrl-C does, so it can tidy up."""
    def stop(*_):
        raise KeyboardInterrupt
    with _handling(stop, signal.SIGTERM, signal.SIGHUP):
        yield


@contextlib.contextmanager
def _handling(handler, *signals: signal.Signals):
    old = {s: signal.getsignal(s) for s in signals}
    try:
        for s, was in old.items():
            if was is not signal.SIG_IGN:       # as under nohup
                signal.signal(s, handler)
        yield
    finally:
        for s, was in old.items():
            signal.signal(s, was)


def _tell(text: str) -> None:
    """For messages while tidying up: the terminal may be gone."""
    with contextlib.suppress(OSError):
        typer.echo(text)


def _gb(size: float) -> str:
    return f"{size / 1e9:.1f} GB"


# ---------------------------------------------------------------- what must be there

def _check_docker() -> None:
    client = service.docker_client()
    with service.docker_errors("get an answer from Docker"):
        memory = client.info().get("MemTotal", 0)
    typer.echo("Docker is running")
    if memory < doctor.MIN_DOCKER_MEMORY * 0.93:        # Docker Desktop reports a little less than its setting
        typer.echo(f"warning: Docker has only {memory / 2**30:.1f} GiB of memory. Give it at least 6 GiB (Docker "
                   "Desktop: Settings, Resources)")


def _check_app(home: Path) -> None:
    """What would stop the app from starting shows now, not after a long download."""
    inst = install.read(home)
    if service.outdated(home):
        raise SetupError(f"the app was upgraded while it was running: {service.RESTART}, {AGAIN}")
    port = inst.api_port if inst else 8700
    if not service.running(home) and service._taken(port):
        raise SetupError(f"port {port} is used by another program. Choose another with `{APP} start --port "
                         f"{port + 1}`, {AGAIN}")
    try:            # not just looked up: a Mac without the developer tools has a `git` that only offers to install them
        git = subprocess.run(["git", "--version"], capture_output=True, timeout=30).returncode == 0
    except (OSError, subprocess.TimeoutExpired):
        git = False
    if not git:
        raise SetupError(f"git is not installed. Install it from https://git-scm.com/downloads, {AGAIN}")
    if url := os.environ.get("SWARM_DATABASE_URL"):
        service._check_database(inst, url)
    if inst and inst.external_url:
        try:
            psycopg.connect(inst.external_url, connect_timeout=5).close()
        except psycopg.Error as e:          # its text may quote the URL, which may hold a password
            raise SetupError("cannot connect to the database that SWARM_DATABASE_URL named at the first start "
                             f"({type(e).__name__}). Start it, {AGAIN}") from None


def _check_ollama() -> None:
    try:
        found = ollama.version()
    except ollama.NotRunning:
        app = sys.platform == "darwin" and any(p.is_dir() for p in MAC_APPS)
        if app:
            fix = "Open the Ollama app"
        elif shutil.which("ollama"):
            fix = "Run `ollama serve` in another terminal"
        else:
            raise SetupError("Ollama is not installed. It is the free program that runs the model on this computer. "
                             f"Install it from https://ollama.com/download and start it, {AGAIN}") from None
        raise SetupError(f"Ollama is installed, but does not answer at {ollama.url()}. {fix}, {AGAIN}. "
                         f"{ollama.ELSEWHERE}") from None
    except ollama.TooOld as e:
        raise SetupError(f"{e}, {AGAIN}") from None
    typer.echo(f"Ollama {'.'.join(map(str, found))} is running")


def models_folder() -> Path:
    """Where Ollama keeps its models, as far as we can know: its server may have been started with other settings."""
    if given := os.environ.get("OLLAMA_MODELS"):
        return Path(given)
    service_home = Path("/usr/share/ollama")            # the Linux installer's own user
    if sys.platform.startswith("linux") and os.path.isdir(service_home):
        return service_home / ".ollama" / "models"
    return Path.home() / ".ollama" / "models"


def _free_bytes(folder: Path) -> int | None:
    while not os.path.exists(folder) and folder != folder.parent:
        folder = folder.parent
    try:
        return shutil.disk_usage(folder).free
    except OSError:
        return None


def _half_downloaded(folder: Path) -> int | None:
    """Bytes of interrupted downloads, which Ollama goes on with. The files have their final size from the
    start, so only the blocks in use count. None if we may not look: on Linux the folder is user ollama's."""
    blobs, total = folder / "blobs", 0
    try:
        for name in os.listdir(blobs):
            if name.endswith("-partial"):
                with contextlib.suppress(FileNotFoundError):        # just finished
                    total += (blobs / name).stat().st_blocks * 512
    except (FileNotFoundError, NotADirectoryError):
        pass
    except OSError:
        return None
    return total


# ---------------------------------------------------------------- choosing

def options() -> list[Option]:
    """Every model of our list and every installed one; first what fits, and of that what is already here."""
    memory, folder = models.machine_memory_gb(), models_folder()
    free = _free_bytes(folder)
    typer.echo(f"This computer has {memory:.0f} GB of memory"
               + (f" and {_gb(free)} of free disk space for models" if free is not None else ""))
    here = {ollama._canonical(m.name): m for m in ollama.installed()}
    fits = models.fitting(memory)
    out = []
    for m in [*fits, *(m for m in models.catalog() if m not in fits)]:
        have = here.pop(ollama._canonical(m.tag), None)
        doubt = "" if m in fits else _too_large(m.tag, m.memory_gb, memory)
        refusal, note = ("", "") if have else _room(m, free, folder)
        out.append(Option(m.tag, m.download_bytes, m, have is not None, doubt, refusal, note))
    out.sort(key=lambda o: (bool(o.doubt), not o.installed))
    for m in here.values():
        needed = math.ceil(m.size / 1e9) + OTHER_MEMORY_GB
        out.append(Option(m.name, m.size, None, True, _too_large(m.name, needed, memory) if needed > memory else ""))
    return out


def _too_large(tag: str, needed: int, memory: float) -> str:
    return (f"{tag} needs a computer with about {needed} GB of memory; this one has {memory:.0f} GB, so it may be "
            "very slow or not run at all")


def _room(m: models.Model, free: int | None, folder: Path) -> tuple[str, str]:
    """Why its download cannot fit on the disk, or else what makes that uncertain."""
    if free is None or m.download_bytes + SPARE_DISK <= free:
        return "", ""
    there = _half_downloaded(folder)
    if there is None:       # `download` stops it if Ollama's own numbers do not fit
        return "", (f"only {_gb(free)} are free on the disk, so this fits only if a part of it was already downloaded, "
                    f"which cannot be seen in {folder}")
    if m.download_bytes - there + SPARE_DISK <= free:
        return "", ""
    return (f"{m.tag} does not fit on the disk: it is a download of {_gb(m.download_bytes)} and {_gb(SPARE_DISK)} should "
            f"stay free, but only {_gb(free)} are free where Ollama keeps its models ({folder})"), ""


def _describe(o: Option) -> str:
    size = "size not known" if not o.size else _gb(o.size) + ("" if o.installed else " download")
    parts = ["already installed, " + size if o.installed else size]
    if o.model:
        parts.append(f"licence {o.model.licence}")
    return ", ".join([*parts, o.tested or "not tested by us"])


def choose(found: list[Option], tag: str | None, yes: bool) -> Option:
    typer.echo("A small model on your own computer is free, but it solves fewer tasks than Claude or Codex.")
    wanted = _named(found, tag) if tag else None
    good = [o for o in found if o.model and not o.doubt and not o.refusal]
    suggested = next((o for o in good if not o.note), good[0] if good else None)
    if yes:
        o = wanted or suggested
        if o is None:
            raise SetupError(f"no model of our list fits this computer. {found[0].refusal or _smallest(found).doubt}. "
                             f"To use a model all the same, run `{APP} setup --model TAG` without --yes")
        if o.refusal or o.doubt:
            raise SetupError(o.refusal or f"{o.doubt}. To use it all the same, run this without --yes")
        typer.echo(f"Using {o.tag}: {_describe(o)}{f'; {o.note}' if o.note else ''}")
        return o
    while True:
        o = wanted or _ask(found, suggested)
        if wanted:
            typer.echo(f"{o.tag}: {_describe(o)}{f'; {o.note}' if o.note else ''}")
        wanted = None
        if _agreed(o):
            return o


def _smallest(found: list[Option]) -> Option:
    return min((o for o in found if o.model), key=lambda o: o.model.memory_gb)


def _named(found: list[Option], tag: str) -> Option:
    name = ollama._canonical(tag)
    return next((o for o in found if ollama._canonical(o.tag) == name), None) or Option(
        tag, 0, None, False, f"{tag} is not in our list, so we do not know how large it is or whether it runs here; "
                             f"`ollama pull {tag}` downloads it")


def _ask(found: list[Option], suggested: Option | None) -> Option:
    typer.echo("\nModels you can use:")
    for n, o in enumerate(found, 1):
        note = "   <- suggested" if o is suggested else ""
        typer.echo(f"  {n}  {o.tag:<22} {_describe(o)}{note}")
        if text := o.refusal or o.doubt or o.note:
            typer.echo(f"     {'':<22} {text}")
    default = str(found.index(suggested) + 1) if suggested else None
    while True:
        answer = typer.prompt("Which one? A number, or q to stop", default=default).strip().lower()
        if answer in ("q", "quit"):
            raise typer.Abort()
        if answer.isdecimal() and 1 <= int(answer) <= len(found):
            return found[int(answer) - 1]
        typer.echo(f"Please give a number from 1 to {len(found)}, or q")


def _agreed(o: Option) -> bool:
    if o.refusal:
        typer.echo(o.refusal)
        return False
    if o.doubt and not typer.confirm(f"{o.doubt}. Use it all the same?", default=False):
        return False
    return o.installed or not o.size or typer.confirm(f"Download {_gb(o.size)} now?", default=True)


# ---------------------------------------------------------------- progress

class Line:
    """Progress on one updating line in a terminal. Elsewhere a line of its own, only when `key` changes."""

    def __init__(self) -> None:
        self.live, self.key, self.at, self.open = sys.stdout.isatty(), None, 0.0, False

    def show(self, text: str, key: object) -> None:
        new, self.key = key != self.key, key
        if not self.live:
            if new:
                typer.echo(text)
        elif new or time.monotonic() - self.at >= 0.2:
            self._draw(text)
            self.at = time.monotonic()

    def _draw(self, text: str) -> None:
        width = shutil.get_terminal_size().columns - 1
        typer.echo("\r" + text[:width].ljust(width), nl=False)
        self.open = True

    def end(self, text: str = "") -> None:
        if self.open:
            self._draw(text)
            typer.echo()
        elif text:
            typer.echo(text)
        self.open = False


def download(o: Option) -> None:
    folder, line, start = models_folder(), Line(), None
    largest = 0

    def progress(status: str, done: int, total: int) -> None:
        nonlocal start, largest
        if total > largest:         # Ollama names the files one by one, so a model may turn out larger
            largest, free = total, _free_bytes(folder)
            if free is not None and total - done > free:
                raise SetupError(f"{o.tag} does not fit on the disk: {_gb(total - done)} are still to download, but only "
                                 f"{_gb(free)} are free where Ollama keeps its models ({folder})")
        if not total:
            return line.show(f"Downloading {o.tag}", key=0)
        size, now = max(total, o.size), time.monotonic()
        start = start or (now, done)
        speed = (done - start[1]) / (now - start[0]) if now - start[0] > 5 else 0
        left = f", about {_time((size - done) / speed)} left" if speed > 0 else ""
        line.show(f"Downloading {o.tag}: {done / size:.0%} of {_gb(size)}{left}", key=10 * done // size)

    try:
        ollama.pull(o.tag, progress)
    except BaseException:
        with contextlib.suppress(OSError):
            line.end()
        raise
    line.end(f"Downloaded {o.tag}")


def _time(seconds: float) -> str:
    m, s = divmod(int(seconds), 60)
    return f"{m // 60} h {m % 60} min" if m >= 60 else f"{m} min {s:02} s" if m else f"{s} s"


# ---------------------------------------------------------------- swarmd

def _request(method: str, path: str, **kwargs) -> httpx.Response:
    try:
        with cli.http_client() as c:
            return c.request(method, path, headers=cli._auth_headers(), **kwargs)
    except httpx.TransportError as e:
        raise _Unreachable(f"the app stopped answering ({type(e).__name__}); `{APP} doctor` says more") from None


def _detail(r: httpx.Response) -> str:
    try:
        return str(r.json()["detail"])
    except (ValueError, KeyError, TypeError):
        return f"the app answered with status {r.status_code}"


def _api(method: str, path: str, **kwargs) -> dict:
    r = _request(method, path, **kwargs)
    if r.status_code >= 400:
        raise SetupError(_detail(r))
    return r.json()


class _Pending:
    """The name of the source this setup has connected and not yet proven; empty if there is none."""

    def __init__(self, f) -> None:
        self._f = f

    def read(self) -> str:
        self._f.seek(0)
        return self._f.read().strip()

    def write(self, name: str) -> None:
        self._f.seek(0)
        self._f.truncate()
        self._f.write(name)
        self._f.flush()


@contextlib.contextmanager
def _pending(home: Path):
    home.mkdir(mode=0o700, parents=True, exist_ok=True)
    with open(home / FILE, "a+", encoding="utf-8") as f:
        if not service._flock(f, fcntl.LOCK_EX):
            raise SetupError(f"another `{APP} setup` is already running")
        yield _Pending(f)


# ---------------------------------------------------------------- the check

def _connected_as(tag: str) -> tuple[str, bool]:
    """The source for this model, and whether it is connected already. Refused if its name belongs to another."""
    here, model = sources.container_url(f"{ollama.url()}/v1"), ollama.derived_name(tag)
    rows = _api("GET", "/sources")["sources"]
    for s in rows:
        if s["model"] == model and s["base_url"] and sources.container_url(s["base_url"]) == here:
            return s["name"], True
    name = models.source_name(tag)
    if any(s["name"] == name for s in rows):
        raise SetupError(f"a source called {name} is already connected, with another model, context or address. Remove "
                         f"it with `{APP} disconnect {name}`, {AGAIN}")
    return name, False


def check(home: Path, o: Option, ready: ollama.Ready, pending: _Pending, found: list[Option]) -> str:
    """Connect the model and give it a real job. Returns the source's name; if the job is not accepted, or
    on any other way out, the source is disconnected again, unless it was there before."""
    fields = models.source_fields(ready, o.tag)
    name, before = _connected_as(o.tag)
    ours, job = not before, None
    try:
        if ours:
            pending.write(name)         # first: a run killed right after the request must be undone too
            _api("POST", "/sources", json=fields)
        _check_reached(home, fields["base_url"])
        typer.echo(f"Checking {o.tag} with a real job: it has to fix a small bug. A local model may take several minutes")
        started = time.monotonic()
        job = _api("POST", "/jobs", json={"task_path": str(home / "tasks" / TASK), "sources": [name], **LIMITS,
                                          "idempotency_key": f"setup-{uuid.uuid4()}"})["job_id"]
        d = _watch(job)
        if d["outcome"] == "accepted":
            pending.write("")
            typer.echo(f"It works: {o.tag} fixed the bug and its fix passed the hidden tests "
                       f"({_time(time.monotonic() - started)}). It is connected as {name}.")
            return name
        raise SetupError(_failure(o, ready, d, job, found))
    except BaseException:
        with _handling(signal.SIG_IGN, signal.SIGINT, signal.SIGTERM, signal.SIGHUP):
            try:
                _undo(name, ours, job)
                pending.write("")
            except SetupError as e:         # why the check failed must not be lost
                _tell(f"warning: {e}")
        raise


def _check_reached(home: Path, url: str) -> None:
    """Agents run in containers. If those cannot reach the model, say so now instead of after a failed job."""
    client, inst, start = service.docker_client(), install.read(home), time.monotonic()
    while not service.reaches(client, inst, url):
        if time.monotonic() - start > REACH_S:
            raise SetupError(f"containers cannot reach the model at {url}. {doctor._unreached(inst, url)}")
        sleep(POLL_S)


def _watch(job: str) -> dict:
    line, start = Line(), time.monotonic()
    answered = start
    try:
        while True:
            now = time.monotonic()
            try:
                d = _api("GET", f"/jobs/{job}/detail")
                answered = now
            except _Unreachable:
                if now - answered > LOST_S:
                    raise
            else:
                if d["state"] == "closed":
                    return d
                phase, note = _phase(d)
                line.show(f"  {_time(now - start)}: {phase}{note}", key=(phase, int(now - start) // 120))
            if now - start > WAIT_S:
                raise SetupError(f"the check did not end within an hour; `{APP} doctor` says more")
            sleep(POLL_S)
    finally:
        with contextlib.suppress(OSError):
            line.end()


def _tries(d: dict) -> list[dict]:
    return [a for a in d["attempts"] if a["kind"] == "explore"]


def _phase(d: dict) -> tuple[str, str]:
    tries = _tries(d)
    if any(a["state"] == "running" for a in tries):
        calls = sum(1 for c in tries[-1]["calls"] if c["ended_at"])
        return f"the model is working, try {len(tries)} of {d['max_sessions']}", f" (answers so far: {calls})" if calls else ""
    if d["state"] != "open":
        return "running the hidden tests on the fix", ""
    return ("looking at what the model did" if tries else "running the project's tests before the fix"), ""


MODEL, SLOW, ELSE = "the model", "too slow", "something else"


def explain(d: dict) -> tuple[str, str]:
    """Why the check was not accepted, and whose fault that is: MODEL, SLOW or ELSE."""
    tries, outcome = _tries(d), d["outcome"]
    if outcome == "cancelled":
        return "the check was cancelled", ELSE
    if d["reason"] == "deadline_passed" or tries and tries[-1]["ended_by"] in ("timeout", "idle"):
        return "the model was too slow to finish in time on this computer", SLOW
    if not tries or outcome not in ("no_candidate", "rejected"):
        return f"the check itself could not run here ({d['reason']})", ELSE
    last = tries[-1]
    said = _plain(last["summary"] or last["error"] or "")
    if not last["cli_ok"]:
        if not any(a["calls"] for a in tries):
            return _no_answer(), ELSE       # not `said`: Codex calls any failing server "high demand"
        return f"the coding agent stopped with an error: {said or 'no reason given'}", MODEL
    if not last["patch_digest"]:
        return "the model did not change the code" + (f'. It said: "{said}"' if said else ""), MODEL
    return "the model changed the code, but the bug is still there or the tests fail", MODEL


def _no_answer() -> str:
    try:
        ollama.version()
    except ollama.OllamaError:
        return "Ollama stopped answering during the check. Start it again"
    return ("the coding agent got no answer from the model. Ollama is running, so either it failed on the request "
            "(its log says so) or a container cannot reach it (on Linux, a firewall may block that)")


def _plain(text: str) -> str:
    """A model's words on one short line, without control characters, which a terminal would obey."""
    text = re.sub(r"\x1b\[[0-9;?]*[A-Za-z]", "", text)
    text = " ".join("".join(c if c.isprintable() else " " for c in text).split())
    return text if len(text) <= 200 else text[:200].rstrip() + "..."


def _failure(o: Option, ready: ollama.Ready, d: dict, job: str, found: list[Option]) -> str:
    why, fault = explain(d)
    note = {MODEL: "the same model again: small models do not succeed every time",
            SLOW: "the same model again, after closing other programs", ELSE: "the check again"}[fault]
    tries = [(f"{APP} setup --model {o.tag}", note)]
    if fault == ELSE:
        tries.insert(0, (f"{APP} doctor", "looks for problems of the app and Docker"))
    else:
        others = (x for x in found if x.model and x.tag != o.tag and not x.doubt and not x.refusal
                  and (fault == MODEL or x.size < o.size))
        if other := next(others, None):
            tries.append((f"{APP} setup --model {other.tag}", f"{'another' if fault == MODEL else 'a smaller'} model"))
    tries.append((f"{APP} status {job}", "what happened in the check"))
    width = max(len(command) for command, _ in tries)
    return "\n".join([f"{o.tag} did not pass the check: {why}", "What you can try:",
                      *(f"  {command:<{width}}   {what}" for command, what in tries),
                      f"To free the disk space of {o.tag}: `ollama rm {ready.model} {o.tag}`"])


def _undo(name: str, ours: bool, job: str | None) -> None:
    """Cancel the check, and disconnect the source if this setup connected it. A job that somebody else gave
    the source meanwhile is not touched; then the source has to stay."""
    if not ours:
        if job:
            with contextlib.suppress(SetupError):
                _request("POST", f"/jobs/{job}/cancel")     # 409: it is closed
        return _tell(f"{name} stays connected, as it was before this setup")
    start, cancelled, told = time.monotonic(), set(), False
    while True:
        try:
            running = _checks_of(name)
            for j in running - cancelled:
                _request("POST", f"/jobs/{j}/cancel")
                cancelled.add(j)
            r = _request("DELETE", f"/sources/{name}")
        except SetupError as e:
            raise SetupError(f"{name} could not be disconnected: {e}. The next `{APP} setup` does it") from None
        if r.status_code in (200, 404):
            return _tell(f"{name} was disconnected again")
        if time.monotonic() - start >= (UNDO_S if running else GIVE_UP_S):
            raise SetupError(f"{name} could not be disconnected: {_detail(r)}. Run `{APP} disconnect {name}` later")
        if running and not told:
            _tell("Stopping the check; this can take a minute")
            told = True
        sleep(POLL_S)


def _checks_of(name: str) -> set[str]:
    """The unfinished check jobs on this source. Asked for, not remembered: the request that made one may have
    been interrupted before its answer."""
    unfinished = [j["job_id"] for j in _api("GET", "/jobs")["jobs"] if j["name"] == TASK and j["state"] != "closed"]
    return {j for j in unfinished if [s["name"] for s in _api("GET", f"/jobs/{j}")["sources"]] == [name]}
