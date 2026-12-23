"""Load and validate a task folder: task.toml + prompt.md + hidden/.

Kinds: `bugfix` and `perf` are prepared tasks with hidden tests. `open` is a task somebody typed
(swarm.chats): it has no hidden tests, any file may change, and it is judged by the project's own
tests only (see swarm.grader)."""
from __future__ import annotations

import hashlib
import re
import tomllib
from dataclasses import dataclass
from pathlib import Path

from swarm.money import usd_to_micros

KINDS = ("bugfix", "perf", "open")
HIDDEN_PLACEHOLDER = "{hidden}"  # replaced by the grader with a random path to a root-owned copy
_DURATION = re.compile(r"(\d+)([smh])")
_COMMIT = re.compile(r"[0-9a-f]{7,40}")


class TaskError(ValueError):
    pass


def parse_duration(text: str) -> int:
    """'90s' / '10m' / '1h' -> seconds."""
    m = _DURATION.fullmatch(text.strip())
    if not m:
        raise TaskError(f"invalid duration: {text!r}")
    return int(m.group(1)) * {"s": 1, "m": 60, "h": 3600}[m.group(2)]


@dataclass(frozen=True)
class Checks:
    build: str
    visible_tests: str
    hidden_tests: str                # "" for an open task: it has none
    flaky: tuple[str, ...]
    flaky_retries: int


@dataclass(frozen=True)
class PerfSpec:
    bench: str
    screen_bench: str | None
    pairs: int
    screen_pairs: int
    target_ratio: float
    mem_ratio_max: float
    warmup_runs: int


@dataclass(frozen=True)
class Defaults:
    cap_micros: int
    ttl_s: int
    session_timeout_s: int
    max_sessions: int


@dataclass(frozen=True)
class Task:
    root: Path
    name: str
    kind: str
    repo: str
    base_commit: str
    image: str
    allowed_paths: tuple[str, ...]
    protected: tuple[str, ...]
    checks: Checks
    perf: PerfSpec | None
    defaults: Defaults
    prompt: str
    digest: str


_ALLOWED = {
    "task": {"kind", "repo", "base_commit", "image", "allowed_paths", "protected"},
    "checks": {"build", "visible_tests", "hidden_tests", "flaky", "flaky_retries"},
    "perf": {"bench", "screen_bench", "pairs", "screen_pairs", "target_ratio", "mem_ratio_max",
             "warmup_runs"},
    "defaults": {"cap_usd", "ttl", "session_timeout", "max_sessions"},
}


def _table(data: dict, name: str, *, required: bool = False) -> dict:
    t = data.get(name)
    if t is None:
        if required:
            raise TaskError(f"missing [{name}] table")
        return {}
    if not isinstance(t, dict):
        raise TaskError(f"[{name}] must be a table")
    unknown = sorted(set(t) - _ALLOWED[name])
    if unknown:
        raise TaskError(f"unknown key {unknown[0]!r} in [{name}]")
    return t


def _get(table: dict, key: str, where: str, default=None):
    if key not in table:
        if default is None:
            raise TaskError(f"missing [{where}].{key}")
        return default
    return table[key]


def _str(table: dict, key: str, where: str, default=None) -> str:
    v = _get(table, key, where, default)
    if not isinstance(v, str) or not v.strip():
        raise TaskError(f"[{where}].{key} must be a non-empty string, got {v!r}")
    return v


def _str_list(table: dict, key: str, where: str, default=None) -> tuple[str, ...]:
    v = _get(table, key, where, default)
    if not isinstance(v, list) or not all(isinstance(x, str) and x for x in v):
        raise TaskError(f"[{where}].{key} must be a list of non-empty strings, got {v!r}")
    return tuple(v)


def _int(table: dict, key: str, where: str, default=None) -> int:
    v = _get(table, key, where, default)
    if isinstance(v, bool) or not isinstance(v, int):
        raise TaskError(f"[{where}].{key} must be an integer, got {v!r}")
    return v


def _number(table: dict, key: str, where: str, default=None) -> float:
    v = _get(table, key, where, default)
    if isinstance(v, bool) or not isinstance(v, (int, float)):
        raise TaskError(f"[{where}].{key} must be a number, got {v!r}")
    return float(v)


def _duration(table: dict, key: str, where: str, default: str) -> int:
    seconds = parse_duration(_str(table, key, where, default))
    if seconds <= 0:
        raise TaskError(f"[{where}].{key} must be > 0")
    return seconds


def _micros(table: dict, key: str, where: str, default: str) -> int:
    v = _get(table, key, where, default)
    if isinstance(v, bool) or not isinstance(v, (str, int, float)):
        raise TaskError(f"[{where}].{key} must be a dollar amount, got {v!r}")
    try:
        micros = usd_to_micros(str(v))
    except (ValueError, ArithmeticError) as e:
        raise TaskError(f"[{where}].{key} is not a valid dollar amount: {v!r}") from e
    if micros <= 0:
        raise TaskError(f"[{where}].{key} must be > 0")
    return micros


CACHE_DIRS = {"__pycache__", ".pytest_cache"}


def _is_cache(rel: Path) -> bool:
    """Python/pytest caches that appear when hidden tests are run locally; never task content."""
    return rel.suffix == ".pyc" or any(part in CACHE_DIRS for part in rel.parts)


def compute_digest(root: Path) -> str:
    """sha256 over task.toml, prompt.md and every file under hidden/ (path + content).

    task.toml already pins repo, base commit and image, so they are covered too.
    """
    h = hashlib.sha256()

    def feed(label: str, data: bytes) -> None:
        h.update(label.encode())
        h.update(len(data).to_bytes(8, "big"))
        h.update(data)

    feed("task.toml", (root / "task.toml").read_bytes())
    feed("prompt.md", (root / "prompt.md").read_bytes())
    hidden = root / "hidden"
    for p in sorted(hidden.rglob("*")):
        if p.is_file() and not _is_cache(p.relative_to(hidden)):
            feed("hidden/" + p.relative_to(hidden).as_posix(), p.read_bytes())
    return h.hexdigest()


def load_task(root: Path) -> Task:
    root = Path(root)
    toml_path, prompt_path, hidden = root / "task.toml", root / "prompt.md", root / "hidden"
    if not toml_path.is_file():
        raise TaskError(f"{toml_path} not found")
    prompt = prompt_path.read_text(encoding="utf-8") if prompt_path.is_file() else ""
    if not prompt.strip():
        raise TaskError(f"{prompt_path} missing or empty")

    try:
        data = tomllib.loads(toml_path.read_bytes().decode("utf-8"))
    except (tomllib.TOMLDecodeError, UnicodeDecodeError) as e:
        raise TaskError(f"invalid {toml_path}: {e}") from e
    unknown = sorted(set(data) - set(_ALLOWED))
    if unknown:
        raise TaskError(f"unknown top-level key {unknown[0]!r}")

    t = _table(data, "task", required=True)
    kind = _str(t, "kind", "task")
    if kind not in KINDS:
        raise TaskError(f"[task].kind must be one of {KINDS}, got {kind!r}")
    if kind != "open" and not hidden.is_dir():
        raise TaskError(f"{hidden} directory not found")
    if kind == "open" and hidden.exists():
        raise TaskError("an open task has no hidden tests: remove hidden/ or use another kind")
    base_commit = _str(t, "base_commit", "task")
    if not _COMMIT.fullmatch(base_commit):
        raise TaskError(f"[task].base_commit is not a hex commit: {base_commit!r}")
    allowed = _str_list(t, "allowed_paths", "task")
    if not allowed:
        raise TaskError("[task].allowed_paths must not be empty")

    c = _table(data, "checks", required=True)
    checks = Checks(
        build=_str(c, "build", "checks"),
        visible_tests=_str(c, "visible_tests", "checks"),
        hidden_tests=_str(c, "hidden_tests", "checks") if kind != "open" else "",
        flaky=_str_list(c, "flaky", "checks", []) if "flaky" in c else (),
        flaky_retries=_int(c, "flaky_retries", "checks", 2),
    )
    if kind == "open" and "hidden_tests" in c:
        raise TaskError("an open task has no hidden tests: remove [checks].hidden_tests")
    if kind != "open" and HIDDEN_PLACEHOLDER not in checks.hidden_tests:
        raise TaskError(f"[checks].hidden_tests must reference {HIDDEN_PLACEHOLDER} (the hidden-test mount)")
    if checks.flaky_retries < 0:
        raise TaskError("[checks].flaky_retries must be >= 0")

    perf = None
    if kind == "perf":
        p = _table(data, "perf", required=True)
        perf = PerfSpec(
            bench=_str(p, "bench", "perf"),
            screen_bench=_str(p, "screen_bench", "perf") if "screen_bench" in p else None,
            pairs=_int(p, "pairs", "perf", 20),
            screen_pairs=_int(p, "screen_pairs", "perf", 5),
            target_ratio=_number(p, "target_ratio", "perf"),
            mem_ratio_max=_number(p, "mem_ratio_max", "perf", 1.05),
            warmup_runs=_int(p, "warmup_runs", "perf", 3),
        )
        if perf.pairs < 2 or not 2 <= perf.screen_pairs <= perf.pairs:
            raise TaskError("[perf] needs 2 <= screen_pairs <= pairs")
        if not 0 < perf.target_ratio < 2:
            raise TaskError("[perf].target_ratio must be in (0, 2)")
        if perf.mem_ratio_max <= 0:
            raise TaskError("[perf].mem_ratio_max must be > 0")
        if perf.screen_bench and HIDDEN_PLACEHOLDER in perf.screen_bench:
            raise TaskError("[perf].screen_bench must not use {hidden}: screens have no hidden data")
        if perf.warmup_runs < 0:
            raise TaskError("[perf].warmup_runs must be >= 0")
    elif "perf" in data:
        raise TaskError("[perf] table is only allowed when kind = 'perf'")

    d = _table(data, "defaults")
    defaults = Defaults(
        cap_micros=_micros(d, "cap_usd", "defaults", "5"),
        ttl_s=_duration(d, "ttl", "defaults", "30m"),
        session_timeout_s=_duration(d, "session_timeout", "defaults", "10m"),
        max_sessions=_int(d, "max_sessions", "defaults", 6),
    )
    if defaults.max_sessions < 1:
        raise TaskError("[defaults].max_sessions must be >= 1")

    return Task(
        root=root,
        name=root.resolve().name,
        kind=kind,
        repo=_str(t, "repo", "task"),
        base_commit=base_commit,
        image=_str(t, "image", "task"),
        allowed_paths=allowed,
        protected=_str_list(t, "protected", "task", []) if "protected" in t else (),
        checks=checks,
        perf=perf,
        defaults=defaults,
        prompt=prompt,
        digest=compute_digest(root),
    )
