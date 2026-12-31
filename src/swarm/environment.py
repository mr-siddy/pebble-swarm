"""What a project needs beside its own files: its packages, in a Docker volume that agents and the judge share, read-only.

`look` reads, from a project's files, a `Recipe`: what to install, which checks the project has (`npm run build`, `npm test`)
and how it is started. A `swarm.toml` in the project's top folder overrides each of these; all keys can be left out:

    install = ["npm ci --prefix frontend"]                 # run beside the package files, without the project's code
    checks = ["npm run build --prefix frontend"]           # exit status 0: fine
    start = "python3 -m chessapp.server 8000"
    url = "http://localhost:8000"

Only the one the round began with counts: an agent cannot bring its own commands.

`Environments.prepare` installs it, once for each content of the package files: in a container with internet, limits and a
time limit, as an ordinary user, with the package files and nothing else. So a harmful package finds neither the project nor a
login there. The volume `swarm-env-<instance>-<key>` belongs to root afterwards. Its row in `environments` is written last:
a volume without one is from an installation that was cut off, and is made again. If packages cannot be installed, work goes
on without them and `Env.reason` says why.

In the volume, under /opt/env: `project/`, the package files in the project's folders with `node_modules` beside them, and
`venv/`, Python packages on top of the image's own (so `python -m pytest` works with both). In a container `node_modules` of
the project is one link to that. It cannot be written to, so the folders where tools keep their caches are links to /tmp.

An `.npmrc` can hold a token or name a program to run, so it stays out. Only a few settings of it are passed on, those that say
how packages fit together (`_NPMRC`): from the person's folder, and from the tree.

Not covered: packages of the system (apt), npm workspaces, Yarn from version 2 on, Poetry without `[project]`, and what a
package's own scripts would make out of the project's code.
"""
from __future__ import annotations

import hashlib
import io
import json
import logging
import os
import re
import secrets
import shlex
import stat
import tarfile
import threading
import time
import tomllib
from collections.abc import Callable
from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit
from uuid import UUID

import psycopg
from psycopg.types.json import Jsonb

from swarm import resources
from swarm.chats import SKIP_DIRS
from swarm.db import connect
from swarm.people import beneath
from swarm.sandbox import RUNNER_UID, DockerSandbox, Mount, SandboxSpec, tar_bytes

log = logging.getLogger("swarm.environment")

ROOT, PROJECT, VENV = "/opt/env", "/opt/env/project", "/opt/env/venv"
VERSION = 1                             # of how things are installed: another one means new volumes
SCRIPT = Path(__file__).with_name("env_script.py").read_text()
SETTINGS = "swarm.toml"
DEEPEST = 3                             # folders above a package file
MAX_FILE = 10 * 1024 * 1024
MAX_FOLDERS = 8
NOT_THE_PROJECT = {"fixtures", "__fixtures__", "testdata", "test-data", "templates"}      # packages of examples, not of the project
INSTALL_S = 14 * 60                     # for everything; below the time limit of the Docker client
INSTALL_SIZE = 8 * 1024**3              # of a volume; more than that ends the installation
INSTALL_FILE = 4 * 1024**3
LOOK_S = 5.0
AGAIN_S = 600                           # a failed installation is not tried again before this
UNUSED_DAYS = 30
CLEAN_S = 24 * 3600
LOG_CHARS, REASON_CHARS = 4000, 300
PATH = "/usr/local/bin:/usr/bin:/bin"
UV, YARN, PNPM = "0.8.15", "1.22.22", {"6": "8.15.9", "9": "9.15.9"}      # by the version of the lock file
# what makes tests run is often in one of these groups
EXTRAS = ("dev", "test", "tests", "testing")
CHROMIUM_ARGS = ("--no-sandbox", "--disable-dev-shm-usage")

_REQUIREMENTS = re.compile(r"(requirements|constraints)[\w.-]*\.txt")
_NAMES = {"package.json", "package-lock.json", "npm-shrinkwrap.json", "pnpm-lock.yaml", "pnpm-workspace.yaml", "yarn.lock", "uv.lock", "pyproject.toml"}
# what npm and its like also listen to: a program to run scripts with, options of Node, a hook
_RC = {".npmrc", ".yarnrc", ".yarnrc.yml", ".pnpmfile.cjs"}
_BOOL = {"true", "false"}
_NPMRC = {"legacy-peer-deps": _BOOL, "strict-peer-deps": _BOOL, "engine-strict": _BOOL, "force": _BOOL, "ignore-scripts": _BOOL, "prefer-dedupe": _BOOL,
          "auto-install-peers": _BOOL, "strict-peer-dependencies": _BOOL, "shamefully-hoist": _BOOL, "hoist": _BOOL,
          "install-strategy": {"hoisted", "nested", "shallow"}, "node-linker": {"isolated", "hoisted"}}
MAX_NPMRC = 64 * 1024
_LOCAL = re.compile(r"\s*(-e|--editable)?[\s=]*(\.{1,2}(/|\[|\s|$)|file:)")
_CALLS = re.compile(r"\b(npm|npx|pnpm|yarn|npm-run-all|run-s|run-p)\b|\bnode\s+--run\b")
# a package that is not there, in what a program printed: a Python module; a module or a program of npm's
_NO_MODULE = re.compile(r"No module named '?([\w.]+)")
_NO_PACKAGE = re.compile(r"Cannot find (?:module|package) '[^'./]|Failed to resolve import \"[^\"./]|(?m:(?:^|: )[\w@-]+: (?:command )?not found$)")
# wrong on any computer, in contrast to what only this one lacks: a compiler, an answer, a private registry
_FAULT = re.compile(r"ETARGET|E404|EUSAGE|EJSONPARSE|ERESOLVE|No matching version|No solution found|was not found in the package registry|"
                    r"ERR_PNPM_OUTDATED_LOCKFILE|ERR_PNPM_NO_MATCHING_VERSION|lockfile needs to be updated|Couldn't (?:find|parse)")
_ONLY_HERE = re.compile(r"ENOTFOUND|EAI_AGAIN|ETIMEDOUT|ECONNRE|ENETUNREACH|network|name resolution|dns error|Connection|timed out|"
                        r"current Python version", re.I)


# ---------------------------------------------------------------- the recipe

@dataclass(frozen=True)
class Install:
    what: str                           # for people: the package files it is for
    folder: str                         # of the project, "." its top
    run: str


@dataclass(frozen=True)
class Check:
    name: str
    folder: str
    kind: str                           # build | test
    text: str                           # what it does: a patch that changes this proves nothing with it


@dataclass(frozen=True)
class Start:
    command: str
    url: str = ""                       # "": wherever it answers

    @property
    def port(self) -> int:
        """0: not known."""
        try:
            parts = urlsplit(self.url)
            return parts.port or {"http": 80, "https": 443}.get(parts.scheme, 0)
        except ValueError:
            return 0


@dataclass(frozen=True)
class Settings:
    """swarm.toml. None: not said there."""
    install: tuple[str, ...] | None = None
    checks: tuple[str, ...] | None = None
    start: Start | None = None
    problem: str = ""


@dataclass(frozen=True)
class Recipe:
    installs: tuple[Install, ...] = ()
    files: dict[str, bytes] = field(default_factory=dict)       # what the installation gets to see
    checks: tuple[Check, ...] = ()
    start: Start | None = None
    sources: tuple[str, ...] = ()       # folders in which Python finds the project's own modules
    notes: tuple[str, ...] = ()         # what is there and not supported

    def key(self, image: str) -> str:
        what = {"version": VERSION, "image": image, "run": [[i.folder, i.run] for i in self.installs],
                "files": {n: hashlib.sha256(data).hexdigest() for n, data in self.files.items()}}
        return hashlib.sha256(json.dumps(what, sort_keys=True).encode()).hexdigest()[:16]

    @property
    def empty(self) -> bool:
        return not (self.installs or self.checks or self.start or self.sources or self.notes)


def look(archive: bytes, settings: Settings | None = None, start: Start | None = None, folder: Path | None = None) -> Recipe:
    """The recipe of a project's tree (a tar, as `gate.tree_archive` makes it). `settings`: those that count instead of the
    ones in the tree. `start`: how it is started, if the settings do not say. `folder`: the person's own, for its `.npmrc`."""
    found, rc, python_in = _package_files(archive)
    settings = settings or read_settings(found.get(SETTINGS))
    installs, files, notes = _installs(found)
    if settings.install is not None:
        installs = [Install(SETTINGS, ".", run) for run in settings.install]
        files, notes = {n: _plain_package(data) if n.endswith("package.json") else data for n, data in found.items() if n != SETTINGS}, []
    for at in [n.rpartition("/")[0] or "." for n in files if n.rpartition("/")[2] == "package.json"]:
        if text := _harmless(_persons(folder, at) + b"\n" + rc.get(_join(at, ".npmrc"), b"")):
            files[_join(at, ".npmrc")] = text
    if settings.problem:
        notes.append(settings.problem)
    everywhere = {p.rpartition("/")[0] or "." for p in found} if settings.install is not None else {i.folder for i in installs}
    checks = _checks(found, rc, everywhere) if settings.checks is None else [
        Check(run, ".", "build" if "build" in run else "test", _text_of(run, found, rc)) for run in settings.checks]
    return Recipe(tuple(installs), files if installs else {}, tuple(checks), settings.start or start,
                  tuple(sorted(_join(at, "src") for at in python_in)), tuple(notes))


def settings_of(archive: bytes) -> Settings:
    return read_settings(_package_files(archive)[0].get(SETTINGS))


def read_settings(data: bytes | None) -> Settings:
    if data is None:
        return Settings()
    try:
        said = tomllib.loads(data.decode())
        for key in ("install", "checks"):
            if key in said and not (isinstance(said[key], list) and all(isinstance(x, str) and x.strip() for x in said[key])):
                raise ValueError(f"`{key}` must be a list of commands")
        for key in ("start", "url"):
            if key in said and not isinstance(said[key], str):
                raise ValueError(f"`{key}` must be a text")
        if unknown := sorted(set(said) - {"install", "checks", "start", "url"}):
            raise ValueError(f"unknown key `{unknown[0]}`")
    except (ValueError, RecursionError) as e:
        return Settings(problem=f"{SETTINGS} is not used: {str(e)[:REASON_CHARS]}")
    return Settings(*(tuple(said[k]) if k in said else None for k in ("install", "checks")),
                    Start(said["start"].strip(), said.get("url", "").strip()) if said.get("start", "").strip() else None)


def _join(folder: str, name: str) -> str:
    return name if folder == "." else f"{folder}/{name}"


def _package_files(archive: bytes) -> tuple[dict[str, bytes], dict[str, bytes], set[str]]:
    """The package files of a tree, its files in _RC, and the folders of Python projects that keep their modules in src/."""
    found, rc, src = {}, {}, set()
    with tarfile.open(fileobj=io.BytesIO(archive)) as tar:
        for m in tar:
            *folders, name = m.name.split("/")
            if name in _RC and len(folders) <= DEEPEST and not m.isdir():
                rc[m.name] = tar.extractfile(m).read() if m.isreg() else b"-> " + m.linkname.encode("utf-8", "surrogateescape")
            if not m.isreg() or SKIP_DIRS.intersection(folders) or not m.name.isprintable():
                continue
            if "src" in folders and name.endswith(".py"):
                src.add("/".join(folders[:folders.index("src")]) or ".")
            if (len(folders) <= DEEPEST and m.size <= MAX_FILE and not NOT_THE_PROJECT.intersection(folders)
                    and (name in _NAMES or _REQUIREMENTS.fullmatch(name) or m.name == SETTINGS)):
                found[m.name] = tar.extractfile(m).read()
    return found, rc, {at for at in src if _join(at, "pyproject.toml") in found}


def _persons(folder: Path | None, at: str) -> bytes:
    """The `.npmrc` in the person's folder: only for _harmless, and never kept."""
    if folder is None:
        return b""
    try:
        with beneath(folder) as there, open(there.open(f"{at}/.npmrc" if at not in ("", ".") else ".npmrc", os.O_NONBLOCK), "rb") as f:
            return f.read(MAX_NPMRC) if stat.S_ISREG(os.fstat(f.fileno()).st_mode) else b""
    except OSError:
        return b""


def _harmless(npmrc: bytes) -> bytes:
    """What of it is passed on. A later line counts more."""
    kept = {}
    for line in npmrc.decode("utf-8", "replace").splitlines():
        key, eq, value = (x.strip().strip("\"'") for x in line.partition("="))
        if (value if eq else "true") in _NPMRC.get(key, ()):
            kept[key] = value if eq else "true"
    return "".join(f"{k}={v}\n" for k, v in sorted(kept.items())).encode()


def _package(data: bytes) -> dict[str, Any]:
    try:
        out = json.loads(data)
    except (ValueError, RecursionError):
        return {}
    return out if isinstance(out, dict) else {}


def _plain_package(data: bytes) -> bytes:
    """Without the project's own scripts: their code is not there. A changed script then needs no new installation either."""
    package = _package(data)
    return json.dumps({k: v for k, v in package.items() if k not in ("scripts", "packageManager")}, sort_keys=True).encode() if package else data


def _toml(data: bytes) -> dict[str, Any]:
    try:
        return tomllib.loads(data.decode())
    except (ValueError, RecursionError):
        return {}


def _strings(value: object) -> list[str]:
    return [x for x in value if isinstance(x, str)] if isinstance(value, list) else []


def _installs(found: dict[str, bytes]) -> tuple[list[Install], dict[str, bytes], list[str]]:
    by_folder: dict[str, set[str]] = {}
    for path in sorted(found, key=lambda p: (p.count("/"), p)):
        at, _, name = path.rpartition("/")
        by_folder.setdefault(at or ".", set()).add(name)
    installs, files, notes = [], {}, []
    unlocked, workspaces, python = [], [], []
    for at, names in by_folder.items():
        if "package.json" in names:
            _node(at, names, found, installs, files, notes, unlocked, workspaces)
        if names & {"uv.lock", "pyproject.toml"} or any(_REQUIREMENTS.fullmatch(n) for n in names):
            python.append((at, names))
    if not installs and not notes:         # examples and tools often have one too, so only if there is nothing better
        for at in unlocked:
            installs.append(Install(_join(at, "package.json"), at, "npm install --no-package-lock --no-fund --no-audit"))
            files[_join(at, "package.json")] = _plain_package(found[_join(at, "package.json")])
    if len(installs) > MAX_FOLDERS:
        notes.append(f"more than {MAX_FOLDERS} folders with npm packages: only the first are installed")
        del installs[MAX_FOLDERS:]
    if one := _python(python, found, files, notes):
        installs.append(one)
    return installs, files, notes


def _node(at: str, names: set[str], found: dict[str, bytes], installs, files, notes, unlocked, workspaces) -> None:
    if any(w == "." or at == w or at.startswith(w + "/") for w in workspaces):
        return
    package = _package(found[_join(at, "package.json")])
    if "workspaces" in package or "pnpm-workspace.yaml" in names:
        workspaces.append(at)
        notes.append(f"{_join(at, 'package.json')}: workspaces are not supported")
        return
    lock = next((n for n in ("npm-shrinkwrap.json", "package-lock.json", "pnpm-lock.yaml", "yarn.lock") if n in names), None)
    if lock is None:
        if any(package.get(k) for k in ("dependencies", "devDependencies", "optionalDependencies")):
            unlocked.append(at)
        return
    run = "npm ci --no-fund --no-audit"
    if lock == "pnpm-lock.yaml":
        version = re.match(rb"\s*lockfileVersion:\s*'?(\d+)", found[_join(at, lock)])
        pnpm = PNPM.get(version[1].decode()) if version else None
        if pnpm is None:
            notes.append(f"{_join(at, lock)}: this version of pnpm's lock file is not supported")
            return
        run = f"npx --yes pnpm@{pnpm} install --frozen-lockfile --store-dir {ROOT}/.cache/pnpm --package-import-method copy"
    elif lock == "yarn.lock":
        if b"\n__metadata:" in found[_join(at, lock)]:
            notes.append(f"{_join(at, lock)}: Yarn from version 2 on is not supported")
            return
        run = f"npx --yes yarn@{YARN} install --frozen-lockfile --non-interactive --ignore-engines --cache-folder {ROOT}/.cache/yarn"
    installs.append(Install(_join(at, lock), at, run))
    files[_join(at, "package.json")] = _plain_package(found[_join(at, "package.json")])
    files[_join(at, lock)] = found[_join(at, lock)]


def _python(folders: list[tuple[str, set[str]]], found: dict[str, bytes], files, notes) -> Install | None:
    """All of a project's Python packages go into one place, because its tests run with one Python."""
    lists, exports, what = [], [], []
    for at, names in folders:
        project = _toml(found.get(_join(at, "pyproject.toml"), b""))
        table = project.get("project") if isinstance(project.get("project"), dict) else {}
        if {"uv.lock", "pyproject.toml"} <= names:
            extras = [x for x in EXTRAS if x in (table.get("optional-dependencies") or {})]
            exports.append(f"(cd {shlex.quote(at)} && {ROOT}/.tool/bin/uv export -q --frozen --no-emit-workspace --no-hashes "
                           + "".join(f"--extra {x} " for x in extras) + "-o from-uv-lock.txt)")
            lists.append(_join(at, "from-uv-lock.txt"))
            what.append(_join(at, "uv.lock"))
            files |= {_join(at, n): found[_join(at, n)] for n in ("uv.lock", "pyproject.toml")}
        elif plain := sorted(n for n in names if n.startswith("requirements") and n.endswith(".txt")):
            # the project itself, which some name with `-e .`, is not there
            files |= {_join(at, n): "".join(x for x in found[_join(at, n)].decode("utf-8", "replace").splitlines(True) if not _LOCAL.match(x)).encode()
                      for n in names if _REQUIREMENTS.fullmatch(n)}
            lists += [_join(at, n) for n in plain]
            what += [_join(at, n) for n in plain]
        elif "pyproject.toml" in names:
            if not table and isinstance((project.get("tool") or {}).get("poetry"), dict):
                notes.append(f"{_join(at, 'pyproject.toml')}: Poetry without a [project] table is not supported")
            groups = [project.get("dependency-groups"), table.get("optional-dependencies")]
            wanted = _strings(table.get("dependencies")) + [x for g in groups if isinstance(g, dict) for name in EXTRAS for x in _strings(g.get(name))]
            if wanted:
                files[_join(at, "from-pyproject.txt")] = "".join(f"{' '.join(x.split())}\n" for x in dict.fromkeys(wanted)).encode()
                lists.append(_join(at, "from-pyproject.txt"))
                what.append(_join(at, "pyproject.toml"))
    if not lists:
        return None
    if exports:         # the members of a uv workspace are named in its lock file, and uv wants to see them
        files |= {n: data for n, data in found.items() if n.endswith("pyproject.toml")}
    return Install(", ".join(what), ".", " && ".join([
        f"python3 -m venv {ROOT}/.tool", f"{ROOT}/.tool/bin/pip install -q --disable-pip-version-check uv=={UV}",
        f"python3 -m venv --system-site-packages --without-pip {VENV}", *exports,
        f"{ROOT}/.tool/bin/uv pip install -q --python {VENV}/bin/python " + " ".join(f"-r {shlex.quote(x)}" for x in lists)]))


def _script(package: dict[str, Any], names: set[str]) -> dict[str, Any]:
    """What these scripts of a package do."""
    scripts = package.get("scripts") if isinstance(package.get("scripts"), dict) else {}
    whole = {f"{when}{n}": scripts.get(f"{when}{n}") for n in names for when in ("pre", "", "post")}
    if _CALLS.search(json.dumps(whole)):         # it may call the others
        whole = scripts
    return {"scripts": whole, "config": package.get("config")}


def _around(at: str, found: dict[str, bytes], rc: dict[str, bytes]) -> dict[str, Any]:
    """What else decides how npm runs a script in this folder, there and in the folders above it: with `workspaces` in one
    of those, npm takes the settings from there."""
    out: dict[str, Any] = {}
    for up in ["/".join(at.split("/")[:n]) or "." for n in range(at.count("/") + 2)]:
        out |= {_join(up, n): hashlib.sha256(rc[_join(up, n)]).hexdigest() for n in _RC if _join(up, n) in rc}
        if spaces := _package(found.get(_join(up, "package.json"), b"")).get("workspaces"):
            out[_join(up, "package.json")] = spaces
    return out


def _text_of(run: str, found: dict[str, bytes], rc: dict[str, bytes]) -> str:
    """What a check of swarm.toml does: with npm that is also what the scripts say that it names."""
    if not _CALLS.search(run):
        return run
    packages = {n: _package(data) for n, data in found.items() if n.rpartition("/")[2] == "package.json"}
    named = {n: {k for k in p["scripts"] if re.search(rf"(?<![\w-]){re.escape(k)}(?![\w-])", run)} for n, p in packages.items() if isinstance(p.get("scripts"), dict)}
    if not any(named.values()):         # `npm t`, say
        named = {n: set(packages[n]["scripts"]) for n in named}
    around: dict[str, Any] = {}
    for n in packages:
        around |= _around(n.rpartition("/")[0] or ".", found, rc)
    return json.dumps([run, {n: _script(packages[n], names) for n, names in named.items() if names}, around], sort_keys=True)


def _checks(found: dict[str, bytes], rc: dict[str, bytes], installed: set[str]) -> list[Check]:
    out = []
    for path in sorted((p for p in found if p.rpartition("/")[2] == "package.json"), key=lambda p: (p.count("/"), p)):
        at, package = path.rpartition("/")[0] or ".", _package(found[path])
        scripts = package.get("scripts")
        if not isinstance(scripts, dict) or at not in installed and any(package.get(k) for k in ("dependencies", "devDependencies")):
            continue
        for script, name in (("build", "npm run build"), ("test", "npm test")):
            run = scripts.get(script)
            if not isinstance(run, str) or not run.strip() or "no test specified" in run:
                continue
            out.append(Check(name, at, script, json.dumps([_script(package, {script}), _around(at, found, rc)], sort_keys=True)))
    return out[:2 * MAX_FOLDERS]


# ---------------------------------------------------------------- the environment

@dataclass(frozen=True)
class Env:
    """A recipe, and what became of it."""
    recipe: Recipe
    key: str = ""                       # "": there was nothing to install
    ok: bool = True
    reason: str = ""                    # what is missing, for people
    volume: str | None = None
    digest: str | None = None           # of the volume's content
    folders: tuple[str, ...] = ()       # of the project, with `node_modules` in the volume
    python: bool = False
    log: str = ""
    failed: bool = False                # an installation did; `ok` is also False for what is not supported

    @property
    def fault(self) -> bool:
        """The package files themselves are wrong: it would fail on any computer."""
        return not self.ok and not _ONLY_HERE.search(self.log) and _FAULT.search(self.log) is not None

    def lacks(self, base: Env | None) -> tuple[bool, frozenset[str]]:
        """What is missing here and is not missing without the patch, because an installation failed: (Python packages, the
        folders without their npm packages). What is only not supported (`Recipe.notes`) is no part of it."""
        def missing(env: Env | None) -> tuple[bool, set[str]]:
            python, folders = False, set()
            for i in env.recipe.installs if env else ():
                if i.what == SETTINGS:          # nobody knows what it was to install
                    if env.failed:
                        python, folders = True, folders | {c.folder for c in env.recipe.checks}
                elif VENV in i.run:
                    python = not env.python
                elif i.folder not in env.folders:
                    folders.add(i.folder)
            return python, folders
        (python, folders), (before, known) = missing(self), missing(base)
        return python and not before, frozenset(folders - known)

    def facts(self) -> dict[str, Any]:
        return {"key": self.key, "ok": self.ok, "reason": self.reason, "digest": self.digest}

    def mounts(self) -> tuple[Mount, ...]:
        return (Mount(Path(self.volume), ROOT),) if self.volume else ()

    def there(self, sandbox: DockerSandbox) -> Env:
        """Without the volume if somebody removed it: Docker would make an empty one of that name."""
        return self if self.volume is None or _volume(sandbox.client, self.volume) else replace(
            self, volume=None, folders=(), python=False, ok=False, failed=True, reason="the installed packages were removed")

    def variables(self, tree: str, path: str = PATH) -> dict[str, str]:
        """For the commands of a container in which the project is at `tree`."""
        out = {"npm_config_update_notifier": "false"}
        if self.volume and self.python:
            out |= {"PATH": f"{VENV}/bin:{path}", "VIRTUAL_ENV": VENV}
        if self.recipe.sources:
            out["PYTHONPATH"] = ":".join(f"{tree}/{s}" for s in self.recipe.sources)
        return out

    def place(self, sandbox: DockerSandbox, handle: str, tree: str, uid: int = RUNNER_UID) -> None:
        """Link the packages into the project at `tree`. Before anything untrusted has run in the container."""
        if self.volume and self.folders:
            script(sandbox, handle, "place", tree, str(uid), *self.folders)


def own_modules(*archives: bytes) -> set[str]:
    """What an `import` can mean of a project's own files."""
    out: set[str] = set()
    for archive in archives:
        with tarfile.open(fileobj=io.BytesIO(archive)) as tar:
            out |= {part.removesuffix(".py") for m in tar for part in m.name.split("/")}
    return out


def for_lack(said: str, lacks: tuple[bool, bool], own: set[str]) -> bool:
    """Whether a program that printed this did not find a package. `lacks`: (Python, npm) packages could not be installed."""
    python, npm = lacks
    return python and any(n.split(".")[0] not in own for n in _NO_MODULE.findall(said)) or npm and _NO_PACKAGE.search(said) is not None


def script(sandbox: DockerSandbox, handle: str, *args: str, **kw: Any) -> bytes:
    return sandbox.root(handle, ["python3", "-I", "-c", SCRIPT, *args], **kw)


def _volume(client, name: str):
    """The volume if it is one of ours. An empty one that Docker made for a mount has no labels."""
    from docker.errors import NotFound

    try:
        volume = client.volumes.get(name)
    except NotFound:
        return None
    return volume if (volume.attrs.get("Labels") or {}).get("swarm.role") == "env" else None


class Environments:
    """The volumes of one instance. Used from several threads; there is one runner for each instance."""

    def __init__(self, sandbox: DockerSandbox, database_url: str, instance: str,
                 clock: Callable[[], datetime] = lambda: datetime.now(timezone.utc)) -> None:
        self.sandbox, self.database_url, self.instance, self.clock = sandbox, database_url, instance, clock
        self._guard = threading.Lock()
        self._locks: dict[str, threading.Lock] = {}
        self._cleaned = float("-inf")

    def name(self, key: str) -> str:
        return f"swarm-env-{self.instance}-{key}"

    def prepare(self, recipe: Recipe, image: str, chat_id: UUID | None = None, *, install: bool = True) -> Env:
        """Never raises because of packages: what could not be installed is said in the result. `install` False: only what is there."""
        noted = Env(recipe, ok=not recipe.notes, reason="; ".join(recipe.notes)[:REASON_CHARS])
        if not recipe.installs:
            return noted
        key = recipe.key(image)
        if not install:
            row = self._row(key)
            env = self._env(recipe, row).there(self.sandbox) if row else None
            again = self._row(key) if env and env.volume else row       # the volume may be a new one that is being filled
            if row and again and again["created_at"] == row["created_at"]:
                return env
            return replace(noted, key=key, ok=False, failed=True, reason="the packages are not installed yet")
        with self._guard:
            lock = self._locks.setdefault(key, threading.Lock())
        try:
            with lock:
                row = self._row(key)
                if row is None or not self._usable(row):
                    row = self._make(recipe, key, image, chat_id, row)
                return self._env(recipe, row).there(self.sandbox)
        except psycopg.Error:
            raise
        except Exception as e:  # noqa: BLE001 - Docker trouble: work goes on without the packages
            log.warning("environment %s could not be prepared: %r", key, e)
            return replace(noted, key=key, ok=False, failed=True, reason="the packages could not be installed: Docker did not do its part")

    def _row(self, key: str) -> dict | None:
        with connect(self.database_url) as conn:
            return conn.execute("UPDATE environments SET used_at = %s WHERE key = %s RETURNING *", (self.clock(), key)).fetchone()

    def _usable(self, row: dict) -> bool:
        if row["volume"] and _volume(self.sandbox.client, row["volume"]) is None:
            return False
        return row["ok"] or self.clock() - row["created_at"] < timedelta(seconds=AGAIN_S)

    @staticmethod
    def _env(recipe: Recipe, row: dict) -> Env:
        made = row["recipe"]
        reasons = [*([made["reason"]] if made["reason"] else []), *recipe.notes]
        return Env(recipe, row["key"], row["ok"] and not recipe.notes, "; ".join(reasons)[:2 * REASON_CHARS], row["volume"], row["digest"],
                   tuple(made["folders"]), made["python"], row["log"], failed=not row["ok"])

    def _make(self, recipe: Recipe, key: str, image: str, chat_id: UUID | None, row: dict | None) -> dict:
        from docker.errors import APIError, NotFound

        volume, t0 = self.name(key), time.monotonic()
        try:                            # of an installation that was cut off or failed in part, or an empty one that Docker made
            self.sandbox.client.volumes.get(volume).remove()
        except NotFound:
            pass
        except APIError:
            if row is None or not row["volume"]:
                raise
            return row                  # what was installed in part is in use now, so there is no other try yet
        with connect(self.database_url) as conn:        # before there is a volume again: its row would call it complete
            conn.execute("DELETE FROM environments WHERE key = %s", (key,))
        self.sandbox.client.volumes.create(volume, labels={"swarm": "1", "swarm.role": "env", "swarm.instance": self.instance})
        failed, there = self._install(recipe, key, image, volume)
        works = bool(there["folders"] or there["python"])
        if not works:
            self.sandbox.client.volumes.get(volume).remove()
        log.info("environment %s: %s in %.0f s, %d MB", key, "ready" if not failed else "not complete", time.monotonic() - t0, there["bytes"] // 10**6)
        made = {"installs": [{"what": i.what, "folder": i.folder, "run": i.run} for i in recipe.installs],
                "files": {n: hashlib.sha256(data).hexdigest() for n, data in recipe.files.items()}, "image": image,
                "folders": there["folders"], "python": there["python"], "reason": "; ".join(reason for reason, _ in failed)}
        with connect(self.database_url) as conn:
            return conn.execute(
                "INSERT INTO environments (key, chat_id, recipe, volume, digest, ok, log, created_at, used_at) "
                "VALUES (%(k)s, %(c)s, %(r)s, %(v)s, %(d)s, %(ok)s, %(l)s, %(now)s, %(now)s) ON CONFLICT (key) DO UPDATE SET recipe = EXCLUDED.recipe, "
                "volume = EXCLUDED.volume, digest = EXCLUDED.digest, ok = EXCLUDED.ok, log = EXCLUDED.log, created_at = EXCLUDED.created_at, "
                "used_at = EXCLUDED.used_at RETURNING *",
                {"k": key, "c": chat_id, "r": Jsonb(made), "v": volume if works else None, "d": there["digest"] if works else None,
                 "ok": not failed, "l": "\n".join(text for _, text in failed)[-LOG_CHARS:], "now": self.clock()}).fetchone()

    def _install(self, recipe: Recipe, key: str, image: str, volume: str) -> tuple[list[tuple[str, str]], dict]:
        """([(what failed, for people; the end of what it printed)], what is in the volume)."""
        until, failed = time.monotonic() + INSTALL_S, []
        handle = self.sandbox.create(SandboxSpec(
            image=image, name=f"swarm-env-{key}-{secrets.token_hex(4)}", network="bridge", mounts=(Mount(Path(volume), ROOT, read_only=False),),
            memory="3g", pids_limit=1024, tmp_size="1g", home_exec=True, background=True, largest_file=INSTALL_FILE, labels={"swarm.role": "env"}))
        try:
            self.sandbox.put_tree(handle, PROJECT, tar_bytes(recipe.files, RUNNER_UID), RUNNER_UID)
            for folder in {i.folder for i in recipe.installs} - {"."}:       # with a swarm.toml there may be no package file
                self.sandbox.root(handle, ["install", "-d", "-o", str(RUNNER_UID), "-g", str(RUNNER_UID), f"{PROJECT}/{folder}"])
            self.sandbox.root(handle, ["install", "-d", "-o", str(RUNNER_UID), "-g", str(RUNNER_UID), f"{ROOT}/.cache", f"{ROOT}/.tool", VENV])
            env = {"npm_config_cache": f"{ROOT}/.cache/npm", "npm_config_update_notifier": "false", "npm_config_fetch_retry_maxtimeout": "10000",
                   "UV_CACHE_DIR": f"{ROOT}/.cache/uv", "UV_LINK_MODE": "copy", "UV_PYTHON_DOWNLOADS": "never", "PIP_CACHE_DIR": f"{ROOT}/.cache/pip"}
            if any(i.what == SETTINGS for i in recipe.installs):         # its commands find a `pip` that installs into the right place
                failed += self._run(handle, Install("Python", ".", f"python3 -m venv --system-site-packages {VENV}"), env, until)
                env |= {"PATH": f"{VENV}/bin:{PATH}", "VIRTUAL_ENV": VENV}
            for one in recipe.installs:
                failed += self._run(handle, one, env, until)
            if not any(VENV in i.run or i.what == SETTINGS for i in recipe.installs):
                self.sandbox.root(handle, ["rm", "-rf", VENV])
            self.sandbox.root(handle, ["rm", "-rf", f"{ROOT}/.cache", f"{ROOT}/.tool"])
            return failed, json.loads(script(self.sandbox, handle, "close"))
        finally:
            self.sandbox.destroy(handle)

    def _run(self, handle: str, one: Install, env: dict[str, str], until: float) -> list[tuple[str, str]]:
        """What went wrong. An installation in parts: if one fails, the packages of the others are still of use."""
        over, done = [], threading.Event()

        def watch() -> None:
            while not done.wait(LOOK_S):
                try:
                    if int(self.sandbox.root(handle, ["du", "-s", "-B1", ROOT]).split()[0]) > INSTALL_SIZE:
                        over.append(True)
                        self.sandbox.kill_uid(handle, RUNNER_UID)
                        return
                except Exception:  # noqa: BLE001 - files come and go while it is counted
                    continue
        watcher = threading.Thread(target=watch, name="swarm-env-size", daemon=True)
        watcher.start()
        try:
            r = self.sandbox.exec(handle, one.run, max(1, int(until - time.monotonic())), f"{PROJECT}/{one.folder}", env=env)
        finally:
            done.set()
            watcher.join()
        if r.ok and not over:
            return []
        said = (r.stdout + "\n" + r.stderr).strip()
        why = (f"more than {INSTALL_SIZE // 1024**3} GB" if over else "it took too long" if r.timed_out else "too little memory" if r.oom_killed else _first_error(said))
        if one.what != SETTINGS:
            self.sandbox.root(handle, ["rm", "-rf", VENV if VENV in one.run else f"{PROJECT}/{one.folder}/node_modules"])
        return [(f"the packages of {one.what} could not be installed: {why}"[:REASON_CHARS], said[-LOG_CHARS:])]

    def clean(self) -> int:
        """Remove the volumes that nobody used for UNUSED_DAYS, and those without a row, whose installation was cut off.
        At most once a day; a volume that a container has is left alone, because Docker refuses."""
        from docker.errors import APIError

        with self._guard:
            if time.monotonic() - self._cleaned < CLEAN_S:
                return 0
            self._cleaned = time.monotonic()
        with connect(self.database_url) as conn:
            conn.execute("DELETE FROM environments WHERE used_at < %s", (self.clock() - timedelta(days=UNUSED_DAYS),))
        removed, ours = 0, re.compile(re.escape(self.name("")) + r"[0-9a-f]{16}")
        for volume in self.sandbox.client.volumes.list(filters={"label": ["swarm.role=env", f"swarm.instance={self.instance}"]}):
            if not ours.fullmatch(volume.name):
                continue
            key = volume.name.rpartition("-")[2]
            with self._guard:
                lock = self._locks.setdefault(key, threading.Lock())
            if not lock.acquire(blocking=False):        # it is being made now
                continue
            try:
                with connect(self.database_url) as conn:
                    if conn.execute("SELECT 1 FROM environments WHERE key = %s AND volume IS NOT NULL", (key,)).fetchone():
                        continue
                volume.remove()
                removed += 1
            except APIError as e:
                log.info("volume %s stays: %s", volume.name, e)
            finally:
                lock.release()
        return removed


def _first_error(said: str) -> str:
    lines = [x.strip() for x in said.splitlines() if x.strip()]
    lines = [re.sub(r"^npm (error|ERR!)( code)?\s*|^[×x│╰─▶\s]+|^error:\s*", "", x) for x in lines if not x.startswith("npm warn")]
    at = next((i for i, x in enumerate(lines) if re.search(r"error|fail|not |cannot|could|no ", x, re.I)), 0)
    why = lines[at:at + 4 if lines[at].endswith(":") else at + 1] if lines else ["it said nothing"]         # uv says it below that line
    return " ".join(" ".join(why).split())


# ---------------------------------------------------------------- how a project is started

def start_of(conn: psycopg.Connection, chat_id: UUID | None) -> Start | None:
    """How the project of this chat is started, if that has worked in a container before."""
    row = conn.execute("SELECT starts FROM chats WHERE id = %s", (chat_id,)).fetchone() if chat_id else None
    said = row["starts"] if row else {}
    return Start(said["command"], said.get("url") or "") if said.get("command") else None


def keep_start(conn: psycopg.Connection, chat_id: UUID, start: Start) -> None:
    """Call this once `Grader.starts` has seen it work."""
    conn.execute("UPDATE chats SET starts = %s WHERE id = %s", (Jsonb({"command": start.command, "url": start.url}), chat_id))


# ---------------------------------------------------------------- images

def images(web: bool, judge: str, agent: str) -> tuple[str, str]:
    """(the judge's, the agents') images. `web`: the pair with Chromium, for a project that serves a page."""
    if not web:
        return judge, agent
    return (resources.image_tag("pebble-swarm-web", "images/web", "images/task-python"),
            resources.image_tag("pebble-swarm-agent-web", "images/agent", "images/web", "images/task-python"))


def ensure_web_images(client, judge: str) -> bool:
    """Build the pair with Chromium if it is missing: about 1 GB, and several minutes. True if anything was built."""
    from docker.errors import ImageNotFound

    web_judge, web_agent = images(True, judge, "")
    built = False
    for image, folder, base in ((web_judge, "web", judge), (web_agent, "agent", web_judge)):
        try:
            client.images.get(image)
        except ImageNotFound:
            log.info("building image %s (once; downloads a browser)", image)
            client.images.build(path=str(resources.path("images", folder)), tag=image, rm=True, buildargs={"BASE_IMAGE": base})
            built = True
    return built

