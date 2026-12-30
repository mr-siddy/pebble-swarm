"""Fault injection for the crash matrix (spec §10.3).

`point(name)` is called right after each named step of the job runner. With
`SWARM_FAULT=after:<name>` the process dies there (`os._exit(137)`, like a SIGKILL: no cleanup,
no finally blocks); with `SWARM_FAULT_MODE=raise` it raises `FaultInjected` instead, so a test can
"crash" a runner in-process and start a new one on the same database.
"""
from __future__ import annotations

import os

# reserve: before the explore dispatch transaction (nothing written yet; kept as the "crash before
#   anything" control case). artifacts: in the session worker, after the patch/handoff objects and
#   job_artifacts rows are written, before finish_session. rehold: after the grading reserve is
#   re-held for a retried grade attempt, before the new grade task is opened.
POINTS = ("reserve", "dispatch_commit", "container_start", "mid_session", "artifacts", "screen", "freeze",
          "rehold", "grade", "sign", "settle", "notify")
# Only in a round of a project's swarm. merge: the parts are put together and stored, before finish_session.
ROUND_POINTS = ("merge",)
EXIT_CODE = 137


class FaultInjected(BaseException):
    """Raised at an armed fault point in raise mode.

    A BaseException, so `except Exception` recovery code in the runner cannot swallow it: a
    fault must behave like the process dying at that point.
    """

    def __init__(self, name: str) -> None:
        super().__init__(f"fault injected after {name}")
        self.name = name


def point(name: str) -> None:
    if name not in POINTS + ROUND_POINTS:
        raise ValueError(f"unknown fault point {name!r}")
    if os.environ.get("SWARM_FAULT") != f"after:{name}":
        return
    if os.environ.get("SWARM_FAULT_MODE") == "raise":
        raise FaultInjected(name)
    os._exit(EXIT_CODE)
