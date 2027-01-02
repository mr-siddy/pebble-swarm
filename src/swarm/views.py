"""Read-only views shared by the strategy (pure) and the job runner.

The runner builds a `JobView` from the database; the strategy turns it into a `Decision`.
The strategy never touches money, containers or the database.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Mapping
from uuid import UUID

from swarm.crew import Kind, Mate, Want


@dataclass(frozen=True)
class SessionRecord:
    """One finished explore attempt, oldest first in `JobView.sessions`."""
    attempt_id: UUID
    parent_digest: str | None        # None = started from the base commit
    patch_digest: str | None         # None if the session produced no usable patch
    handoff: str                     # HANDOFF.md text the session left ("" if none)
    ended_by: str                    # completed | timeout | idle | lease_lost | error
    cli_ok: bool
    cost_micros: int                 # charged to this attempt
    screen_verdict: str | None       # grader screen verdict, None if not screened
    screen_metrics: dict[str, Any] = field(default_factory=dict)   # public screen stage details
    lost: bool = False               # attempt fenced / lost (crash, lease expiry)
    role: str = "work"               # work | plan | route | reply | proof | check | merge (only the patch of work and merge is kept)
    lane: int = 0                    # branch / planner / position in the wave
    wave: int = 0                    # adaptive_swarm: which wave
    source: str | None = None        # the connected source it ran on (swarm.sources)
    duration_s: float = 0.0
    said: str = ""                   # its final message
    agent: UUID | None = None        # the one of the project's agents whose turn it was (swarm.team)
    conflicts: tuple[str, ...] = ()  # role merge: files in which the parts do not fit together
    rebuild: str = ""                # role merge: the end of what the build printed, if it failed on the parts put together
    proof_digest: str | None = None  # the hidden tests it left (swarm.proof)
    documents: str | None = None     # role route: a patch with the design or the plan it wrote down (swarm.skills)


@dataclass(frozen=True)
class RunningSession:
    role: str = "work"
    lane: int = 0
    wave: int = 0
    parent_digest: str | None = None
    started_at: datetime | None = None
    agent: UUID | None = None
    attempt_id: UUID | None = None
    source: str | None = None


@dataclass(frozen=True)
class AgentView:
    """One of a project's agents, as the orchestrator knows it."""
    id: UUID
    name: str
    cli: str = ""
    goes_on: bool = False            # its conversation is kept: it remembers what it did
    on: str = ""                     # its kind (swarm.crew)
    # what it did in the rounds before this one, so that nothing here changes while a round runs
    tasks: tuple[str, ...] = ()      # its last ones in a few words, oldest first
    task: str = ""                   # the last one in full
    said: str = ""                   # its last words
    files: tuple[str, ...] = ()      # that its last patches changed, newest first
    notes: str = ""                  # HANDOFF.md of the last session that left one
    full: int | None = None          # how full its memory is, in percent of what it may grow to; None: not known
    area: tuple[str, ...] = ()       # file patterns it was given before


@dataclass(frozen=True)
class RoundView:
    """An earlier message and what came of it."""
    text: str
    to: str = ""                     # the agent it was for; "" the orchestrator
    work: tuple[tuple[str, str], ...] = ()     # who worked, and what they said at the end
    told: tuple[tuple[str, str], ...] = ()     # who was told what meanwhile
    ended: str = ""
    questions: tuple[str, ...] = ()  # the round ended with these, from the orchestrator to the person
    design: bool = False             # they are about a design or a plan that the two work out, so more may follow
    id: str = ""
    out: bool = False                # the person took its result out of the project again
    outs: frozenset[str] = frozenset()         # the rounds of which that was so when this one began


@dataclass(frozen=True)
class FindingView:
    """An entry of the project's log (swarm.findings)."""
    id: int
    label: str                       # unproven | failed | proven
    by: str                          # the agent's name
    text: str
    files: tuple[str, ...] = ()
    evidence: str = ""               # the command that shows it, and how that ended
    failed: bool = False             # it says what does not work, also once that is proven


@dataclass(frozen=True)
class SwarmView:
    """For a round of a project's swarm: the message, and everything that was before."""
    message: str
    to: AgentView | None = None      # the person wrote to this agent, not to the orchestrator
    orchestrator: AgentView | None = None
    agents: tuple[AgentView, ...] = ()
    rounds: tuple[RoundView, ...] = ()         # oldest first
    changed: tuple[str, ...] = ()    # files the person changed since the last round
    set_aside: bool = False          # earlier results that no longer fit to the folder are not in it
    told: tuple[tuple[str, str], ...] = ()     # what the person wrote to agents since this round began
    kinds: tuple[Kind, ...] = ()     # the agents that can be started
    picks: Mapping[str, Any] = field(default_factory=dict)     # the model the person chose for each kind
    room: int | None = None          # how many more agents this computer has memory for now, about
    first_new: int = 0               # the number (swarm.names) of the first agent that is new in this round
    unproven: tuple[tuple[str, str], ...] = ()     # what earlier rounds left unproven: the person's words, and why
    findings: tuple[FindingView, ...] = ()         # of before this round, the newest first
    owners: tuple[tuple[UUID | None, str, bool], ...] | None = None    # who does each part, why, and whether with a new conversation, as it
    #                                  was decided when the plan was taken (swarm.requirements.keep); None: not yet
    crew: tuple[Mate, ...] = ()      # the agents that the person named: then there are no others, and `agents` has those that build
    wishes: str = ""                 # how the person wants the orchestrator to work in this project (swarm.preferences) ...
    wishes_all: str = ""             # ... and in all of theirs
    wishes_gone: bool = False        # there are none now, but an earlier round had some


@dataclass(frozen=True)
class QuestionView:
    """What an agent wrote to one that does not work, and nobody has answered (swarm.talk)."""
    id: UUID
    by: UUID                         # the session that asks
    name: str                        # its agent
    to: AgentView
    text: str
    tries: int = 0                   # how often somebody was woken for it


@dataclass(frozen=True)
class BaselineRecord:
    ok: bool
    check_seconds: float             # wall time of build + visible tests on the base tree
    visible_tests: int | None
    detail: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class ProofView:
    """The hidden tests of a round (swarm.proof), once they have been tried on the unchanged project."""
    digest: str | None               # None: nobody could write them
    states: Mapping[int, str] = field(default_factory=dict)      # requirement -> "ready" | why it can prove nothing
    wrong: Mapping[int, str] = field(default_factory=dict)       # those whose test can be put right, and what is wrong: only for who wrote it
    started: bool = False            # the unchanged project could be started


@dataclass(frozen=True)
class JobView:
    job_id: UUID
    kind: str                        # task kind: bugfix | perf | open
    prompt: str                      # task prompt.md
    perf_pairs: int                  # [perf].pairs, 0 for bugfix
    cap_micros: int
    grading_reserve_micros: int
    committed_micros: int            # ledger committed (holds - releases), includes the reserve
    deadline: datetime
    now: datetime
    max_sessions: int
    session_timeout_s: int
    baseline: BaselineRecord | None
    sessions: tuple[SessionRecord, ...]
    running_attempts: int            # explore attempts currently running
    cancel_requested: bool
    strategy: str = "restarted_solo"
    running: tuple[RunningSession, ...] = ()   # the running_attempts, one entry each
    swarm: SwarmView | None = None   # None: the job belongs to no project
    width: int = 2                   # agents in a wave of adaptive_swarm
    waiting: frozenset[tuple[int, int]] = frozenset()     # (wave, lane) that cannot start now: their login is busy
    given_up: frozenset[tuple[int, int]] = frozenset()    # those of them that waited as long as they may, and are not needed
    asked: tuple[QuestionView, ...] = ()       # oldest first
    held: frozenset[UUID] = frozenset()        # agents that cannot be woken now: their login is busy
    answering: frozenset[UUID] = frozenset()   # agents that are in a reply (set by swarm.orchestrator)
    proof: ProofView | None = None   # None: not written, or not tried yet
    writer: str = ""                 # why the one who writes them cannot start now: busy | blocked (its login)


@dataclass(frozen=True)
class WorkOrder:
    parent_digest: str | None        # artifact digest of the patch to start from; None = base
    prompt: str
    handoff: str                     # HANDOFF.md content for the new session
    hold_micros: int
    role: str = "work"
    lane: int = 0
    wave: int = 0
    session_timeout_s: int | None = None       # None = the job's session timeout
    other_than: str | None = None    # a source whose work this checks: another kind of agent is better
    brief: str = ""                  # what it is asked to do, in a few words for people
    task: str = ""                   # the same in full, if the orchestrator wrote it
    notes_from: tuple[UUID, ...] = ()          # the sessions whose notes are in `handoff`
    agent: UUID | None = None        # who does it; None: a new agent
    again: str = ""                  # the prompt if that agent's conversation goes on, instead of `prompt`
    join: tuple[str, ...] = ()       # start from these patches put together, instead of `parent_digest`
    starts: tuple[str | None, ...] = ()        # and what each of them started from; None = base (chats.merged_patch)
    want: Want = Want()              # kind, model and effort the orchestrator asked for
    handed: tuple[tuple[UUID, str], ...] = ()  # the agents whose earlier work it takes over, and what each last did
    why: str = ""                    # why the orchestrator wants a new agent
    nth: int | None = None           # the number of an agent that is new in this round: the others were told its name
    names: tuple[str, ...] = ()      # whom it can write to
    answers: UUID | None = None      # role reply: the message it is woken for
    asker: str = ""                  # and who wrote that
    fresh: bool = False              # its agent starts a new conversation, under the same name
    area: tuple[str, ...] = ()       # file patterns that are its own
    requirements: tuple[int, ...] = ()         # what it has to meet
    after: tuple[int, ...] = ()      # lanes it waited for
    log: str = ""                    # the project's log (swarm.findings): "" none of it | read | write, which is both
    findings: tuple[int, ...] = ()   # the entries of the log that are in its prompt
    about: tuple[str, ...] = ()      # the files its task is about: it hears at once what others find to fail there
    proofs: tuple[int, ...] = ()     # role check: requirements whose hidden tests it may see, because they failed twice


@dataclass(frozen=True)
class Merge:
    """Put these patches together by code. The result is an attempt like a session's, of task kind `merge` and role `merge`."""
    patches: tuple[str, ...]
    wave: int
    lane: int
    starts: tuple[str | None, ...] = ()        # like WorkOrder.starts
    said: str = ""                   # what those who made them said at the end, for the person


@dataclass(frozen=True)
class Freeze:
    digest: str                      # patch artifact to grade in final mode


@dataclass(frozen=True)
class Stop:
    reason: str                      # no_candidate | cancelled


@dataclass(frozen=True)
class Wait:
    """Nothing to do now (e.g. a session is still running)."""


Decision = WorkOrder | Merge | Freeze | Stop | Wait
