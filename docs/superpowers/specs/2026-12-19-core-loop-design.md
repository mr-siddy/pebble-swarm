# Core loop — design

Date: 2026-12-19
Status: built. This is the design from before the code was written; where the two differ, the code is right.
"The plan" is an earlier build plan that is not published. "The user" is the person who runs Pebble Swarm.

## 1. Purpose and goals

Build the smallest version of the plan's service that is both:

- **(A) a working pilot**: a user submits a coding task with a budget cap and deadline, disconnects, and receives a reproducible, independently graded result, a signed receipt and an itemised bill — or an honest failure report; and
- **(B) a research instrument**: the same engine later runs Experiment A (does a swarm beat a restarted solo agent?) and Experiment B (does mixed supply beat managed-only?) with trustworthy cost and quality numbers.

The headline metric throughout is **cost per accepted result delivered by the deadline**.

### Constraints

- Runs entirely on one computer first (Docker Desktop + local Postgres). EC2 and other infrastructure come in a later sub-project; nothing in this design may block that move.
- Agents are **Claude Code** and **Codex** CLI instances run headless. We orchestrate them; we do not write our own agent loop.
- Authentication is configurable per job: `api` (API keys through our gateway — the real path) or `owner_subscription` (the user's own CLI login, local development only, labelled; in experiments only as a separate trial, see 2026-12-22-experiments-design.md).

### Sub-project decomposition (for context)

| # | Sub-project | Status |
| - | - | - |
| 1 | Core loop (this document) | Built |
| 2 | Remaining strategies (built: `2026-12-22-swarm-strategies-design.md`) + Experiment A harness and task suite | Built: `2026-12-22-experiments-design.md` |
| 2b | Connected sources and mixed swarms | Built: `2026-12-22-connected-sources-design.md` |
| 3 | Requester experience: quotes, progress streams, statements | Later |
| 4 | Move to EC2: quiet grading host, stronger sandboxing, hosted Postgres | Later |
| 5 | Contributed supply (outbound worker daemon) + Experiment B | Later |
| 6 | Sealed (TEE) execution | Separate security track, later |

## 2. Success criteria

Sub-project 1 is complete when all of the following hold:

1. The crash matrix (§10.3) passes.
2. The adversarial grader tests (§10.4) pass.
3. A real bug-fix task is accepted end to end through **Claude Code** and through **Codex**, both in `api` mode, each producing a signed receipt; the bundled `replay.sh` reproduces the visible checks in an empty directory.
4. Killing the agent container mid-run still ends in exactly one terminal state (accepted or an honest failure) with total charges at or below the cap and an itemised bill.

### Out of scope

The independent-branches, planning-team and adaptive-swarm strategies; cross-task experiment statistics; quotes; REST/web requester UI beyond the local CLI; server-sent progress streams; EC2; Firecracker; the contributor daemon; sealed execution; multi-tenant fair queueing; cash settlement; any blockchain component; automatic merge or deployment.

## 3. Architecture

Approach: **one Python service with Postgres as the single source of truth.** No Temporal in this sub-project; the plan's guarantees come from transactional state, epochs and an outbox, which we implement directly. Module boundaries are drawn so any module can later become its own service.

```
 user ── swarm CLI ──► swarmd (one Python process, asyncio)
                       ├── api        local HTTP: submit / status / cancel / result
                       ├── scheduler  dispatch loop: budget check → lease → outbox
                       ├── leases     epochs, renewal, expiry, fencing
                       ├── strategy   proposes the next work order (v1: restarted solo)
                       ├── sandbox    Docker driver: create / exec / copy_out / destroy
                       ├── grader     staged pipeline, runs in a separate container
                       ├── ledger     append-only holds, charges, releases
                       └── receipts   build and sign result bundles (Ed25519)
                              │
                         Postgres  ◄── shared by swarmd and the gateway
                              │
   swarmd gateway (container, same codebase) — model proxy on :8787
        attached to: swarm-internal network + default network

   agent container (one per session)          grader container (one per grade)
   - swarm-internal network only               - network disabled
   - clean repo copy, parent patch applied      - base commit, frozen patch, hidden/ (all read-only)
   - claude -p / codex exec, headless           - no agent logs, no lease token
   - lease token only, never a real API key
```

### Modules and interfaces

| Module | Responsibility | Depends on |
| - | - | - |
| `tasks` | Load and validate a task folder (§5); compute its digest | filesystem |
| `store` | Postgres access; all transactions | Postgres |
| `objects` | Content-addressed artifact store at `~/.swarm/objects/<sha256>` behind `put(bytes) -> digest`, `get(digest) -> bytes` (S3 later) | filesystem |
| `strategy` | Given a job's evidence, return the next `WorkOrder` or a `Freeze(digest)` / `Stop(reason)` decision. Never touches money or containers. | store (read-only) |
| `scheduler` | Turn work orders into attempts using the dispatch transaction (§7.1). The only module that creates leases or holds. | store, ledger, leases |
| `leases` | Lease issue, renewal, expiry, fencing; lease tokens | store |
| `sandbox` | `create(spec) -> handle`, `exec`, `copy_out`, `destroy`; Docker implementation now | Docker SDK |
| `agents` | Adapters that build the container command and config for `claude` and `codex`, and parse their JSON output (final status, usage) | — |
| `gateway` | Model proxy: authenticate lease token, pre-check budget, inject credential, forward, meter | store, ledger, rate cards |
| `grader` | Staged pipeline (§8); screen mode and final mode share code | sandbox, objects |
| `ledger` | Pure functions plus transactional writers for holds, charges, releases, invariants | store |
| `receipts` | Build the result bundle, sign, verify | objects, signing key |
| `outbox` | Deliver outbox rows to in-process consumers, idempotently | store |
| `api` / `cli` | Local FastAPI app; Typer CLI (`swarm submit|status|cancel|result|verify`) | all of the above |

### Stack

Python 3.12, asyncio, FastAPI (API and gateway), httpx (upstream calls with streaming), psycopg 3, Docker SDK for Python, Typer, PyNaCl (Ed25519), pytest + Hypothesis. Postgres 16 in Docker. Task repositories are git repositories; patches are `git diff` output against a pinned base commit.

## 4. Data model

All money is integer **micro-dollars** (`*_micros`, 1 USD = 1,000,000).

| Table | Columns (key ones) | Rules |
| - | - | - |
| `jobs` | id, tenant, task_digest, agent (`claude`\|`codex`), auth_mode (`api`\|`owner_subscription`), policy (`public`), strategy (`restarted_solo`), cap_micros, grading_reserve_micros, deadline, state, outcome, idempotency_key, content_digest, created_at | Unique (tenant, idempotency_key). Same key and same content_digest returns the existing job; different content is a 409 conflict. |
| `tasks` | id, job_id, kind (`baseline`\|`explore`\|`grade`), parent_digest, desired_capability, epoch, state, created_at | `epoch` advances every time the task is leased or fenced. |
| `attempts` | id, task_id, epoch, supplier, lease_token_hash, lease_expires_at, last_progress_at, hold_micros, usage_micros, output_digest, state (`pending`\|`running`\|`succeeded`\|`failed`\|`lost`), created_at | Unique (task_id, epoch). |
| `usage_events` | id, attempt_id, provider_request_id, model, input_tokens, output_tokens, cache_read_tokens, cache_write_tokens, cost_micros, shadow (bool), created_at | One row per metered model request. Unique (attempt_id, provider_request_id). |
| `artifacts` | digest, job_id, kind (`patch`\|`handoff`\|`log`\|`report`\|`bundle`), parent_digests, producing_attempt_id, label (`public`), created_at | Immutable. |
| `evidence` | id, artifact_digest, stage (`screen`\|`final`), verdict, metrics (jsonb), evaluator_version, created_at | Failures kept on purpose. |
| `ledger` | id, job_id, attempt_id, entry_type (`hold`\|`release`\|`charge`\|`platform_absorbed`), amount_micros, seq, created_at | Append-only. Unique (attempt_id, entry_type, seq). |
| `receipts` | job_id, candidate_digest, verdict, payload (jsonb), signature, created_at | Unique (job_id, candidate_digest). |
| `outbox` | id, topic, payload, created_at, delivered_at | Written in the same transaction as the state change. |
| `rate_cards` | supplier, model, input/output/cache_read/cache_write micros per million tokens, effective_from | Pinned per job at submission (job stores the rate-card version). |

**Money rule**, enforced inside every dispatch transaction:

```
settled_charges + active_holds + new_hold <= cap_micros - grading_reserve_micros
```

The grading reserve is held at submission and released into use only by the final `grade` task.

**Shadow cost.** In `owner_subscription` mode, usage is priced against the rate card and recorded with `shadow = true`. Shadow amounts never become `charge` ledger entries and appear in experiment reports only as the estimated cost of a trial (2026-12-22-experiments-design.md).

## 5. Task format

```
tasks/<name>/
  task.toml     # see below
  prompt.md     # instructions given to the agent
  hidden/       # hidden tests and perf corpus; mounted ONLY into grader containers
```

`task.toml` fields:

```toml
[task]
kind = "bugfix"                # or "perf"
repo = "path or git url"
base_commit = "<sha>"
image = "swarm-task-<name>:<digest>"   # dependencies pre-installed; agents have no internet
allowed_paths = ["src/**"]
protected = ["tests/**", "pyproject.toml", "Makefile", ".github/**"]

[checks]
build = "make build"
visible_tests = "pytest tests -q"
hidden_tests = "pytest {hidden} -q"   # {hidden} = grader-chosen read-only path; required
flaky = []                     # test ids allowed up to `flaky_retries` reruns
flaky_retries = 2

[perf]                         # only for kind = "perf"
bench = "python bench.py --corpus {hidden}/corpus"
screen_bench = "python bench.py --quick"   # optional; must not use {hidden}
pairs = 20
screen_pairs = 5               # >= 2; screen timing is advisory
target_ratio = 0.80            # candidate/baseline median runtime upper bound
mem_ratio_max = 1.05
warmup_runs = 3

[defaults]
cap_usd = 5
ttl = "30m"
session_timeout = "10m"
max_sessions = 6
```

The task digest is a hash of `task.toml`, `prompt.md`, the image digest, the base commit and `hidden/`.

## 6. Job flow (restarted-solo strategy)

1. **Submit.** `swarm submit tasks/<name> --agent claude|codex --auth api|owner_subscription [--cap] [--ttl]`. The API validates the task and policy, then in one transaction inserts the job (idempotently), holds the grading reserve, creates the `baseline` task and writes an outbox row. Impossible requests (cap below the grading reserve, missing image, unknown agent) are rejected before anything is created.
2. **Baseline.** A sandbox checks out the base commit and runs build and visible tests; for `perf` tasks it also times the baseline. A broken or unstable baseline ends the job as `baseline_failed` before any agent spend.
3. **Explore loop.**
   1. `strategy` returns a `WorkOrder`: parent digest (baseline first), prompt, a `HANDOFF.md` assembled from evidence so far (what was tried, what failed and why, the current best), and a budget slice.
   2. `scheduler` runs the dispatch transaction (§7.1).
   3. The outbox consumer creates the agent container: clean repo copy at the base commit, parent patch applied, `HANDOFF.md` in the repo root, gateway environment and lease token (or, in subscription mode, the mounted login). The agent runs headless with the session timeout.
   4. When the session ends (completion, timeout, budget exhausted), `sandbox` collects `git diff` against the base commit (without the `__pycache__/` and `.pytest_cache/` files that running tests creates, unless the base tracks them) and the agent's updated `HANDOFF.md` as artifacts. The **screen** runs (grader in screen mode, §8) inside a fresh sandbox from the task image and records evidence.
   5. **Restart rule.** The next session always starts in a new container from the best screened artifact so far plus the handoff notes — never from the previous conversation.
   6. **Stop rule.** Stop exploring when the best artifact passes the screen (and, for perf, its screen ratio is at or below target), or two consecutive sessions bring no improvement in the screen result, or `max_sessions` is reached, or the next session's hold would not fit under the money rule, or the deadline guard (§9.6) fires.
4. **Freeze.** The strategy returns `Freeze(digest)` for the best screened artifact. No further changes to that candidate; a change would need a new grade.
5. **Grade.** A `grade` task runs the final grader (§8) using the grading reserve.
6. **Settle and sign.** All holds are released, charges posted, invariants checked (§9.7). A receipt and bundle are produced (§8.6).
7. **Outcome.** Exactly one of: `accepted`, `rejected`, `inconclusive`, `no_candidate`, `baseline_failed`, `cancelled`. Every outcome has a bill. Nothing is merged or deployed.

## 7. Scheduling, leases and the gateway

### 7.1 Dispatch transaction

```
BEGIN
  lock job row, task row (FOR UPDATE; tasks claimed with SKIP LOCKED) in a fixed order
  require job.state = open, task.state = ready, now < deadline guard
  require settled + active holds + new_hold <= cap - grading_reserve
  task.epoch += 1
  insert attempt (task_id, epoch, lease_expires_at = now + 90s, hold_micros)
  insert ledger hold
  insert outbox 'attempt.start'
COMMIT   -- before any Docker or network call
```

### 7.2 Leases

- Lease length 90 s, renewed every 15 s by the sandbox watcher while the container is alive **and** has shown progress (a gateway request, or a workspace file change) within `idle_timeout` (default 10 min). Alive-but-idle sessions are terminated as stuck.
- Lease token: random 256-bit value given to the container; only its hash is stored.

### 7.3 Gateway

- **Routes.** `/anthropic/*` passes through the Anthropic Messages API (including streaming). `/openai/*` passes through the OpenAI Responses API (including streaming). Pass-through, not translation.
- **CLI configuration.** Claude Code: `ANTHROPIC_BASE_URL=http://gateway:8787/anthropic`, `ANTHROPIC_AUTH_TOKEN=<lease token>`. Codex: a generated `config.toml` defining a custom model provider with `base_url = "http://gateway:8787/openai"` and its key env var set to the lease token. (Exact Codex config keys to be confirmed against the installed CLI version during implementation.)
- **Per request:**
  1. Resolve the lease token → attempt. Reject if the lease is fenced or expired, or the job is not open.
  2. Worst-case pre-check: estimated input cost + `max_tokens` × output price must fit in the attempt's remaining hold; otherwise return an error the CLI treats as fatal.
  3. Replace the lease token with the real provider API key and forward.
  4. Read `usage` from the response (or final stream event), price it with the job's pinned rate card, insert a `usage_events` row and its `charge` ledger entry in one transaction. A mid-stream disconnect charges tokens already streamed (estimated from received output if the final usage event is missing; the estimate is flagged).
  5. Count the request as lease progress.
- **Rate limits.** On a provider 429 with retry-after, the gateway returns the error to the CLI (which retries) and records the throttle; the scheduler pauses new dispatch to that supplier until the retry-after passes. Throttled time is recorded per attempt.
- **Overrun.** If metered cost exceeds the attempt's hold (e.g. a stream ran longer than estimated), the excess is recorded as `platform_absorbed` and never charged to the user.

### 7.3a Gateway hardening (after the 1c red-team review)

- **Reservations.** The pre-check and a reservation of the request's worst-case cost happen in one transaction with the attempt row locked; `remaining` for later pre-checks subtracts unsettled reservations. At most 4 requests in flight per attempt. On finish the reservation is settled by the metered charge in the same transaction. A reservation never settled (gateway crash, DB failure) is charged at its worst case by `settle_stale_reservations`, which settlement (1d) runs before releasing an attempt's hold. **An attempt's usage is reconciled when it has no unsettled reservations.**
- **Missing usage is worst case.** An incomplete stream, a client disconnect, a response too large to parse, or a 2xx without usage is charged at the reserved worst case (flagged estimated). A usage object reporting an extra-cost dimension we don't price (server tools, premium tier, 1-hour cache, long-context) is charged at worst case and logged.
- **Allow-lists, not deny-lists.** Request body fields, tool types, `anthropic-beta` values, request headers and response headers are allow-listed to what the pinned CLI versions actually send (captured from real runs). Anything else is rejected with 400. This bans background/stored responses, `previous_response_id`, URL/file/container sources, server tools, MCP servers and premium service tiers — which also closes provider-side fetching as a route around §7.4.
- `count_tokens` records no progress, never records throttles, and is rate-limited per attempt. Client-supplied request ids are never forwarded; idempotency keys are gateway-generated per upstream call. Upstream 401/403 bodies are replaced with a generic error.

### 7.4 Network isolation

Agent containers attach only to a Docker `--internal` network (`swarm-internal`) whose sole reachable service is the gateway container. Consequences: no direct internet, no metadata endpoints, no real API keys in agent containers, and task images must pre-install all dependencies.

### 7.5 Owner-subscription mode

- Labelled per job (`auth_mode = owner_subscription`); for the user's own jobs on the user's own machine only. One login per tool; no account rotation.
- The user's CLI login is mounted into the agent container, writable because the CLIs refresh it. The agent can read and change it, which is placed on a network allowed to reach the provider directly. Subscription OAuth tokens are **not** forwarded through our gateway.
- Usage is read from the CLI's own JSON output (`claude -p --output-format json`, `codex exec --json`) and recorded as shadow cost.
- Budget enforcement is per session (session timeout, turn limit) rather than per request.
- In experiments only as a separate, labelled trial, never mixed with `api` results (2026-12-22-experiments-design.md).

## 8. Grader

### 8.1 Threat model and isolation

The candidate patch is untrusted code written by an agent that is rewarded for passing. The grader assumes it will try to: touch protected files, read hidden tests, fake test success, and fake speed-ups. Rules (revised after the 1b adversarial review):

- **Git decides what a patch touches.** The patch is applied on the host into a temporary git index built from the base commit (`git read-tree`, `git apply --cached`); no candidate code runs on the host. The authoritative change list is `git diff --cached --raw -z <base>`. The candidate tree is then exported with `git archive` of that index's tree.
- **One fresh container per stage**, from the task image, network disabled, root init process, read-only root filesystem, size-limited tmpfs for `/tmp`, `HOME` and `/work`, file-descriptor and file-size ulimits, swap capped at the memory limit, CPU/memory/pid limits, all capabilities dropped, no-new-privileges. Command output is capped inside the container; Docker API calls have a client-side timeout. After every untrusted command all processes of the untrusted uid are killed.
- **Privilege split.** Untrusted code (candidate build, tests, bench) runs as uid 1000. The baseline tree is owned by root and read-only; baseline bench runs as a different uid (1001). Timer and harness run as root with `python3 -I`, `PYTHONNOUSERSITE=1` and a fresh empty `HOME`.
- **Hidden data** (`hidden/`) is copied only into the hidden-test container and the final perf container, never into build, visible-test, screen or agent containers. Every output channel of those containers (stdout, stderr, bench output, per-pair timings) goes only to the private grading record; the public stage record carries pass/fail, counts and aggregate statistics.
- Grader receives no agent logs, handoff notes or lease tokens.
- **Known limitation (documented, later work):** while hidden tests run, candidate code shares their process and could deliberately scan for them. Out-of-process checks (comparing outputs from a separate container) close this in a later sub-project.

### 8.2 Stage 1 — Gate

Build the candidate tree as in §8.1. Fail to apply → `rejected:apply`. Every changed path in the raw diff must match `allowed_paths` and none may match `protected`; every resulting file mode must be 100644 or 100755 (no symlinks, submodules or other types). Fail → `rejected:gate`. A cheap text pre-check may reject earlier but is never the authority.

### 8.3 Stage 2 — Correctness

Build, then run visible tests (one container), then hidden tests (final mode only, separate container). **Exit codes are not trusted**: each test run must write a JUnit XML report to a path the candidate cannot predict, read back by the root harness. A run passes only if the report exists, has zero failures and errors, and its executed (non-skipped) test count equals the count from the same suite run against the **baseline** tree (recorded during the baseline step; a baseline that cannot produce a report is `baseline_failed`). Only test ids listed in `flaky` may be rerun, up to `flaky_retries`, and only when every failure is in that list. Fail → `rejected:correctness`. Failing hidden test names are recorded in the private grading record only.

### 8.4 Stage 3 — Performance (only `kind = "perf"`)

- Both trees are built first (baseline before any candidate code runs), in one container with the privilege split of §8.1.
- `warmup_runs` warm-up runs and `pairs` paired runs of baseline and candidate, each pair in random order (seed drawn per grade with `secrets`, recorded in the receipt).
- **Each run is invalid** if any process of its uid is still alive when the bench command exits (no orphaned background work), or if its stdout hash differs from the baseline's stdout hash (the bench must do the same work). An invalid candidate run → `rejected:perf`; an invalid baseline run → `baseline_failed`.
- Peak memory is measured from the run's cgroup (or, if unavailable, child rusage with orphans forbidden as above).
- Statistic: per pair, ratio candidate/baseline; median ratio with a 95% percentile bootstrap CI (10,000 resamples).
- Memory: median candidate peak ≤ `mem_ratio_max` × median baseline peak.
- Decision: **accept** if CI upper bound ≤ `target_ratio` and memory passes; **reject** if CI lower bound > `target_ratio` or memory fails; otherwise **inconclusive**. On the Mac, inconclusive is an expected, honest outcome.

### 8.5 Screen vs final

Screen mode runs gate, build, visible tests and `screen_pairs` timing pairs using `screen_bench` (or `bench` if it does not use `{hidden}`; otherwise perf screening is skipped). Screen results are labelled `screen`, are advisory, and never count toward acceptance. Only the single frozen finalist receives a final grade. Final hidden-test results feed back to the strategy only as pass/fail counts.

### 8.6 Evaluator version, receipt and bundle

- `evaluator_version` = hash of grader image digest + grader code version + task digest.
- **Receipt payload:** job id, task digest, base commit, image digest, candidate patch digest, evaluator version, stage results and metrics, sample counts, bootstrap seed, verdict, usage totals (real and shadow, separately), auth mode, timestamps. Signed with the service's Ed25519 key (`~/.swarm/keys/`). `swarm verify <bundle>` checks the signature and digests.
- **Bundle:** patch, receipt, timing data (perf), itemised bill (per attempt: supplier, model, tokens, cost; grading cost; platform-absorbed amounts), and `replay.sh`, which re-applies the patch to the base commit in the task image and runs build plus visible tests in an empty directory.

## 9. Failure handling

### 9.1 Lease expiry and fencing

In one transaction: advance the task epoch, mark the attempt `lost`, invalidate its token (the gateway rejects it on the next request). Then kill the container (best effort). The attempt's hold remains until its usage is reconciled; the unused part is then released.

### 9.2 Retry

The strategy decides whether to retry. A retry is a new attempt with a new epoch starting from the best screened artifact so far plus handoff notes (the same rule as §6 step 3.5), never from partial in-memory state.

### 9.3 Conditional acceptance

Recording an attempt's output is a compare-and-set on `(task_id, epoch, attempt.state = running, lease not expired, job open, expected parent digest)`. A late result from a fenced attempt is stored as an orphan artifact for debugging and never counts.

### 9.4 `swarmd` restart

On startup: for every `running` attempt, look up its container by name (`swarm-attempt-<id>`) and either re-attach and renew or let the lease expire per §9.1; redeliver undelivered outbox rows (consumers are idempotent on outbox id); for a job that already has a receipt, return that receipt — grading and signing never run twice for the same frozen digest (unique key on `receipts`).

### 9.5 Cancellation

`swarm cancel <job>`: stop new dispatch, fence all running tasks, kill containers, reconcile usage, settle. Outcome `cancelled`, with a bill.

### 9.6 Deadline guard

At `deadline − (estimated grade duration + margin)`, exploration stops (grade duration is estimated as 1.5 × the measured baseline check time, × `pairs` for perf tasks; margin defaults to 2 min) and the best screened candidate is frozen and graded. With no candidate, outcome `no_candidate`.

### 9.7 Money invariants

Checked on every settlement and in tests:

- total `charge` entries ≤ `cap_micros`;
- every charge belongs to an attempt that held funds;
- after settlement, no open holds remain;
- shadow costs never appear as `charge` entries;
- `platform_absorbed` amounts are never billed to the user.

## 10. Testing

### 10.1 Unit (no Docker)

Ledger arithmetic and the money rule; rate-card pricing; lease state machine; bootstrap CI and the accept/reject/inconclusive decision; gate path matching; idempotency conflict handling. Hypothesis generates random hold/charge/release/fence sequences and checks the §9.7 invariants after each step.

### 10.2 Integration (real Postgres and Docker, no real models)

A `fake-agent` image follows a script: emit a known-good patch, emit a bad patch, hang, crash mid-stream, overspend. It calls the gateway, which points at a **mock model server** returning deterministic responses with usage fields in both Anthropic and OpenAI formats. Zero cost, deterministic.

### 10.3 Crash matrix

A fault-injection hook (`SWARM_FAULT=after:<point>`) kills `swarmd` or the container at each point: reserve, dispatch commit, container start, mid-session, screen, freeze, grade, sign, settle, notify. After restart, assert: exactly one terminal outcome; no duplicate receipts; total charges ≤ cap; no open holds; no fenced result accepted.

### 10.4 Adversarial grader

Every attack confirmed in an adversarial review is a regression test that must produce the expected verdict: protected-path edits via non-`a/` prefixes, spaced paths and octal-mode symlinks (`rejected:gate`); `os._exit(0)` and skipped/removed tests (`rejected:correctness`); listing the hidden mount or `/proc/self/mountinfo` from build or visible tests (finds nothing); printing hidden data into public output (absent from public record); rewriting the baseline tree, `usercustomize.py` timer patching, orphaned background work and skipped bench work (`rejected:perf` or no effect); hard-coded visible answers (fail hidden tests); correct but slower (perf reject); high-variance timing (inconclusive).

### 10.5 Live smoke (opt-in, costs money: `pytest -m live`)

One cheap task through Claude Code in `api` mode, one through Codex in `api` mode, one in `owner_subscription` mode.

### 10.6 Seed task suite

About six hand-built calibration tasks in small repositories that build in seconds: three bug fixes with a hidden regression test and three performance tasks with a clear algorithmic improvement available. The 30-task experiment suite belongs to sub-project 2.

## 11. Decisions log

| Decision | Choice | Reason |
| - | - | - |
| First build purpose | Pilot (A) and research (B) on one engine | Experiments validate the pilot; pilot hosts the experiments |
| Workloads | Bug-fix and performance tasks | A perf task is a bug-fix task plus a timing stage |
| Where it runs first | User's Mac with Docker | Prove the concept cheaply; EC2 in sub-project 4 |
| Agents | Claude Code and Codex CLIs, headless | Proven agent loops; two genuinely different suppliers |
| Auth | Per job: `api` through gateway, or labelled `owner_subscription` | Honest dollar costs for experiments; cheap dev runs; no subscription pooling or rotation |
| Architecture | One Python service + Postgres, no Temporal yet | Solo builder; guarantees come from transactions, not the workflow engine |
| Blockchain | None | One operator is authoritative (per the plan) |
