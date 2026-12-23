"""Connecting a local model from the web app. Loading one takes minutes, longer than a browser waits, so a
thread does it and GET /local-models says how it goes. One at a time; only the last one is remembered."""
from __future__ import annotations

import logging
import threading
from collections.abc import Callable
from datetime import datetime, timezone

import psycopg
from fastapi import HTTPException

from swarm import models, ollama, sources

log = logging.getLogger("swarm.connecting")

STOP_S = 2.0        # how long stop() waits for a write that has already begun


class Connector:
    """`save` connects a source from the body of POST /sources, with that route's own checks. `unreached` says why
    containers cannot reach a base URL, or ""; None where there is no gateway to ask."""

    def __init__(self, conn_factory: Callable[[], psycopg.Connection], save: Callable[[dict], dict],
                 unreached: Callable[[str], str] | None = None) -> None:
        self._conn, self._save, self._unreached = conn_factory, save, unreached
        self._busy = threading.Lock()
        self._writing = threading.Lock()
        self._stopped = False
        self.stopping: Callable[[], bool] = lambda: False       # swarmd: whether its shutdown has begun
        self.last: dict | None = None       # replaced as a whole, so a reader needs no lock

    def start(self, tag: str) -> dict:
        """Refuse at once what can be known at once (SourceConflict, OllamaError), or begin."""
        if not self._busy.acquire(blocking=False):
            raise sources.SourceConflict("another model is still being connected; try again when it is done")
        try:
            ollama.version()
            if not any(ollama.derived_name(m.name) == ollama.derived_name(tag) for m in ollama.installed()):
                raise ollama.OllamaError(f"the model {tag!r} is not installed on this computer")
            known = models.ours(tag)
            ours = known.tag if known else tag          # its name in our list gives the source's name
            old = self._free(ours)
            begun = {"tag": tag, "state": "loading", "message": None, "source": None,
                     "started_at": datetime.now(timezone.utc).isoformat()}
            self.last = begun
            # a daemon thread: swarmd exits without waiting for the model
            threading.Thread(target=self._run, args=(ours, old), name="swarm-connect", daemon=True).start()
        except BaseException:
            self._busy.release()
            raise
        return begun        # not self.last, which the thread may have replaced already

    def stop(self) -> None:
        """Nothing is written to the database after this."""
        self._stopped = True
        if self._writing.acquire(timeout=STOP_S):
            self._writing.release()

    def _free(self, tag: str) -> sources.Source | None:
        """The source this model already has, if any. Refused before the model is loaded: a source some job is
        using, and a name that belongs to something else the user connected."""
        with self._conn() as conn:
            old = models.source_of(sources.list_all(conn), tag)
            name = old.name if old else models.source_name(tag)
            taken = sources.get(conn, name)
            if taken and not old and taken.model != ollama.derived_name(tag):
                raise sources.SourceConflict(f"a source named {name!r} already exists, with another model; disconnect "
                                             "it first")
            sources.refuse_in_use(conn, name)
        return old

    def _run(self, tag: str, old: sources.Source | None) -> None:
        try:
            done = self._connect(tag, old)
        except (ollama.OllamaError, sources.SourceError) as e:
            done = {"state": "failed", "message": str(e)}
        except HTTPException as e:
            done = {"state": "failed", "message": str(e.detail)}
        except Exception:  # noqa: BLE001 - the page must not wait for ever
            log.exception("connecting %s failed", tag)
            done = {"state": "failed", "message": "the model could not be connected; swarmd's log says why"}
        if done:
            self.last = {**self.last, **done}
        self._busy.release()

    def _connect(self, tag: str, old: sources.Source | None) -> dict | None:
        ready = ollama.prepare(tag, (old and old.context_window) or ollama.CONTEXT)
        with self._writing:
            if self._stopped or self.stopping():
                return None
            with self._conn() as conn:      # again: it may have been connected or disconnected meanwhile
                now = models.source_of(sources.list_all(conn), tag)
            name, url = (now.name, now.base_url) if now else (
                (made := self._save(models.source_fields(ready, tag)))["name"], made["base_url"])
        said = [models.gpu_warning(ready)]
        if self._unreached:
            try:
                said.append(self._unreached(url))
            except Exception:  # noqa: BLE001 - the model is connected; only the check failed
                log.warning("could not check whether containers reach %s", url, exc_info=True)
                said.append("whether containers reach it could not be checked")
        return {"state": "connected", "source": name,
                "message": ". ".join(s[0].upper() + s[1:] for s in said if s) or None}
