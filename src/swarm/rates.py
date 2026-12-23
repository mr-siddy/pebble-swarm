"""The editable default rate card (rates/<version>.toml) and seeding it into `rate_cards`.

The default file says when and on which page each price was read. Providers change prices: check
them before real use (see the file's header). Prices are dollars per million tokens,
stored as integer micro-dollars per million tokens via metering.insert_rate. A version is
immutable once seeded: changing a price means writing a new version (a new `version = ...`).
"""
from __future__ import annotations

import os
import tomllib
from dataclasses import dataclass, field
from pathlib import Path

import psycopg

from swarm import metering, resources
from swarm.agents import AGENTS
from swarm.money import Rate, usd_to_micros

SUPPLIERS = {"claude": "anthropic", "codex": "openai"}   # agent -> metered supplier (gateway route)
RATES_DIR = resources.path("rates")
DEFAULT_RATE_FILE = RATES_DIR / "2026-12-23.2.toml"
_PRICES = {"input_usd_per_mtok": "input_per_mtok", "output_usd_per_mtok": "output_per_mtok",
           "cache_read_usd_per_mtok": "cache_read_per_mtok", "cache_write_usd_per_mtok": "cache_write_per_mtok"}
_REQUIRED = ("input_usd_per_mtok", "output_usd_per_mtok")


class RateFileError(ValueError):
    pass


@dataclass(frozen=True)
class RateFile:
    path: Path
    version: str
    default_models: dict[str, str]                  # agent -> model
    rates: dict[tuple[str, str], Rate]              # (supplier, model) -> rate
    subscription_models: dict[str, str] = field(default_factory=dict)   # where a plan needs another model


def rate_file_path() -> Path:
    return Path(os.environ.get("SWARM_RATE_FILE") or DEFAULT_RATE_FILE).expanduser()


def _price(entry: dict, key: str, where: str) -> int:
    value = entry.get(key, "0")
    if isinstance(value, bool) or not isinstance(value, (str, int, float)):
        raise RateFileError(f"{where}: {key} must be a dollar amount")
    try:
        return usd_to_micros(str(value))
    except ValueError as e:
        raise RateFileError(f"{where}: {key}: {e}") from None


def load_rate_file(path: Path | None = None) -> RateFile:
    path = Path(path) if path is not None else rate_file_path()
    try:
        data = tomllib.loads(path.read_text(encoding="utf-8"))
    except (OSError, tomllib.TOMLDecodeError, UnicodeDecodeError) as e:
        raise RateFileError(f"cannot read rate file {path}: {e}") from None
    version = data.get("version")
    if not isinstance(version, str) or not version.strip():
        raise RateFileError(f"{path}: version must be a non-empty string")
    table: dict[tuple[str, str], Rate] = {}
    for i, entry in enumerate(data.get("rates", [])):
        where = f"{path}: rates[{i}]"
        if not isinstance(entry, dict):
            raise RateFileError(f"{where}: must be a table")
        supplier, model = entry.get("supplier"), entry.get("model")
        if supplier not in SUPPLIERS.values() or not isinstance(model, str) or not model:
            raise RateFileError(f"{where}: needs supplier (one of {sorted(SUPPLIERS.values())}) and model")
        unknown = set(entry) - set(_PRICES) - {"supplier", "model"}
        if unknown:
            raise RateFileError(f"{where}: unknown key {sorted(unknown)[0]!r}")
        missing = [k for k in _REQUIRED if k not in entry]
        if missing:
            raise RateFileError(f"{where}: missing {missing[0]}")
        if (supplier, model) in table:
            raise RateFileError(f"{where}: duplicate rate for {supplier}/{model}")
        table[(supplier, model)] = Rate(**{name: _price(entry, key, where) for key, name in _PRICES.items()})
    defaults = data.get("default_models", {})
    if not isinstance(defaults, dict):
        raise RateFileError(f"{path}: [default_models] must be a table")
    for agent, model in defaults.items():
        if agent not in AGENTS:
            raise RateFileError(f"{path}: [default_models] names unknown agent {agent!r}")
        if (SUPPLIERS[agent], model) not in table:
            raise RateFileError(f"{path}: default model {model!r} for {agent} has no rate")
    plans = data.get("subscription_models", {})     # need no price: a plan is not billed per token
    if not isinstance(plans, dict) or not all(a in AGENTS and isinstance(m, str) and m for a, m in plans.items()):
        raise RateFileError(f"{path}: [subscription_models] must give a model name for {' or '.join(AGENTS)}")
    return RateFile(path, version, dict(defaults), table, dict(plans))


def seed(conn: psycopg.Connection, rf: RateFile) -> int:
    """Insert every rate of the file under its version (all or nothing); returns how many rows the
    file holds. Raises metering.RateConflict if the version already prices a model differently."""
    with conn.transaction():
        for (supplier, model), rate in rf.rates.items():
            metering.insert_rate(conn, rf.version, supplier, model, rate)
    return len(rf.rates)


def seed_if_missing(conn: psycopg.Connection, rf: RateFile) -> int:
    """Seed only if the database has no rows for this version (swarmd start). Returns rows written."""
    row = conn.execute("SELECT 1 FROM rate_cards WHERE version = %s LIMIT 1", (rf.version,)).fetchone()
    return 0 if row else seed(conn, rf)
