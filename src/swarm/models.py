"""The local models we suggest (models/catalog.toml), what fits a machine, and a model as a source."""
from __future__ import annotations

import os
import re
import tomllib
from collections.abc import Iterable
from dataclasses import dataclass

from swarm import ollama, resources, sources


@dataclass(frozen=True)
class Model:
    tag: str                # Ollama's name for it
    name: str
    licence: str
    licence_url: str        # the maker's own page
    download_bytes: int
    memory_gb: int          # least memory of the machine, with Docker and the system
    tested: str             # "": not tested by us; else what was measured, on what, and when


def catalog() -> list[Model]:
    data = tomllib.loads(resources.path("models", "catalog.toml").read_text(encoding="utf-8"))
    return [Model(**entry) for entry in data["models"]]


def machine_memory_gb() -> float:
    return os.sysconf("SC_PAGE_SIZE") * os.sysconf("SC_PHYS_PAGES") / 2**30


def fitting(memory_gb: float) -> list[Model]:
    """Tested models first, then the largest that fits; 7% is allowed for, as systems report less than is built in."""
    fits = [m for m in catalog() if m.memory_gb * 0.93 <= memory_gb]
    return sorted(fits, key=lambda m: (not m.tested, -m.memory_gb, -m.download_bytes))


def ours(tag: str) -> Model | None:
    """The model of our list that `tag` names, in any spelling Ollama accepts."""
    return next((m for m in catalog() if ollama.derived_name(m.tag) == ollama.derived_name(tag)), None)


def tested(tag: str) -> str:
    """What we measured with this model, or "" if we have not tested it."""
    return m.tested if (m := ours(tag)) else ""


def gpu_warning(ready: ollama.Ready) -> str:
    if ready.gpu_share >= 0.99:         # Ollama rounds
        return ""
    where = f"only {ready.gpu_share:.0%} of the model is in GPU memory" if ready.gpu_share else "the model runs without a GPU"
    return f"{where}, so it will be slow. Closing other programs or a smaller model helps"


def source_name(tag: str) -> str:
    """At most 32 characters, different for each model, and always readable for the ones we suggest."""
    names = {re.sub(r"[^a-z0-9]+", "-", m.tag): m.tag for m in catalog()}
    for name, suggested in names.items():
        if tag == suggested:
            return name
    name = ollama.slug(tag, 32)
    return f"{name[:28]}-own" if name in names else name


def source_fields(ready: ollama.Ready, tag: str) -> dict:
    """The body for POST /sources."""
    return {"kind": "endpoint", "agent": "codex", "name": source_name(tag), "model": ready.model,
            "base_url": f"{ollama.url()}/v1", "context_window": ready.context, "max_parallel": 1}


def source_of(connected: Iterable[sources.Source], tag: str) -> sources.Source | None:
    """The source that runs this model on this Ollama, under whatever name and context it was connected."""
    here = sources.container_url(f"{ollama.url()}/v1")          # one spelling for localhost and 127.0.0.1
    return next((s for s in connected if s.base_url and sources.container_url(s.base_url) == here
                 and s.model == ollama.derived_name(tag, s.context_window or ollama.CONTEXT)), None)


def on_this_computer(connected: list[sources.Source]) -> dict:
    """What GET /local-models says: the models Ollama has, the ones to try first at the top."""
    try:
        ollama.version()
        found = ollama.installed()
    except ollama.OllamaError as e:
        # Another program on the port, or an address we refuse, counts as not running: there is no Ollama we
        # can use where we look, and the message says why. "ready" or "too_old" would claim that there is one.
        return {"state": "too_old" if isinstance(e, ollama.TooOld) else "not_running", "message": str(e), "models": []}
    fits = [m.tag for m in fitting(machine_memory_gb())]
    pairs = [(local, ours(local.name)) for local in found]
    # what fits, best first; then ours that do not fit, tested first; then the rest as Ollama lists them
    pairs.sort(key=lambda p: (2, 0) if p[1] is None else (0, fits.index(p[1].tag)) if p[1].tag in fits
               else (1, not p[1].tested))
    return {"state": "ready", "message": None, "models": [
        {"tag": local.name, "name": m.name if m else local.name, "size_bytes": local.size,
         "licence": m.licence if m else None, "tested": m.tested if m else None,
         "suggested": m is not None and m.tag in fits, "memory_gb": m.memory_gb if m else None,
         "connected": source_of(connected, local.name) is not None} for local, m in pairs]}
