# Sub-project 2, part 1: swarm strategies — design

Several agent sessions of one job run in parallel under one cap. The Experiment A harness, the task
suite and pricing decisions are not part of this document.

## Strategies (`src/swarm/strategies.py`, pure)

| `--strategy` | Sessions | What they know |
| - | - | - |
| `restarted_solo` (default) | One at a time, restarted from the best patch | Everything so far |
| `independent_branches` | Up to 4 from the base commit, equal shares | Nothing about each other |
| `planning_team` | Up to 4 planners (40% of the budget above the reserve, half the session timeout), then one implementer restarted like solo | Planners: only their own angle. Implementer: all plans |
| `adaptive_swarm` | Waves of 2: one continues the best tested patch, one starts a new approach from the base | All evidence and the last wave's notes |

- All strategies share the grader, cap, deadline, ranking and candidate rules.
- A candidate that passes the screen is frozen at once and the job's other sessions are stopped.
- Adaptive: after a wave without gain the next one starts from the runner-up; two in a row end the
  search. "Gain" is strictly better rank, the same rule as solo, not a test against measured noise.
- A planner's code changes are thrown away; only its HANDOFF.md is kept.
- `max_sessions` is a hard limit that includes planners. Without `--max-sessions`: solo uses the task's
  default, independent at least 4, planning 4 + the task's default, adaptive at least 8.

## Guarantees

- **Money:** each session's hold is committed before the next decision, so parallel sessions can never
  hold more than the cap together.
- **Stopping losers:** freezing, opening the grade task and fencing the other sessions are one
  transaction. Fenced output never counts; what a loser already spent is billed.
- **Recovery:** `role`, `lane` and `wave` are stored on the task, so a restart decides from the same facts.
- **Fairness:** jobs with fewer running sessions are offered a free slot first.

## Output limit per request

A request reserves its whole output limit, so small shares could afford one or two requests. The limit
is now what a quarter of the session's hold buys, between 4,096 and 32,000 tokens: set by the runner
for Claude Code and by the gateway for Codex (only when the client sets none). Applies to solo too.

## Limits

- `SWARM_MAX_PARALLEL_SESSIONS` (default 2) counts sessions across all jobs. Each agent container may
  use up to 4 GiB, so raise it only with Docker's memory.
- While a patch is being screened, the job starts no new sessions; those running continue.
- Screens of performance tasks run while other agents use the CPU, so their timings are noisier. The
  final grade runs after the job's own sessions are stopped, but other jobs may still be running.
