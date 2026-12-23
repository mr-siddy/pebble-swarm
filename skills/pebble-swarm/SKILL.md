---
name: pebble-swarm
description: Use when the user asks to install or set up Pebble Swarm, or to hand, delegate or send a Python bug, failing test or slow Python code to a swarm, to several agents, or to a free local model with pebble-swarm.
---

# Pebble Swarm

Pebble Swarm runs coding agents in Docker on the user's computer. They work on one problem, and only a patch that passes hidden tests, which you write and the agents never see, is accepted. **You prepare and report; the user decides what is spent and what changes in their project.**

## Does it fit?

Yes: a bug or slow function in a git repository, whose right behaviour a test can state. No: a small edit you can make yourself, an open question, a design. If the user asks for the swarm all the same, prepare the job, and say in step 4 that you could fix it yourself. Do that only if they agree. The task image has Python 3.12, git and pytest, nothing else, and tests have no network. If the project needs other packages or another language, say so before you install anything, and offer to fix the problem yourself.

## Set up

If the command `pebble-swarm` exists, run `pebble-swarm doctor`. It names a fix for each `NO`. If all is `ok`, go to the next part.

Not installed? It needs macOS or Linux, git, Docker running with 6 GB of memory, [uv](https://docs.astral.sh/uv/), and, only to build it, Node.js 22.12 or later. If Node.js is older, ask before you change it: the user's projects may need the old one. Say what you will install, then, in a folder outside the user's project:

```sh
git clone https://github.com/mr-siddy/pebble-swarm && cd pebble-swarm
(cd frontend && npm ci && npm run build) && uv tool install .
pebble-swarm start --no-open      # the first start builds Docker images: several minutes
```

Then the user chooses what the agents run on:

| Choice | Cost | How |
| - | - | - |
| Local model | free; a download of 7 to 23 GB; needs Ollama and 16 GB of memory; solves fewer tasks | after a yes to the download: `pebble-swarm setup --yes` |
| Claude or ChatGPT plan | uses the plan's limits; agents have internet access and can read the login | the user runs `pebble-swarm connect claude` (or `codex`) in their own terminal and signs in |
| API key | money | the user runs the lines below in their own terminal, again after each restart |

```sh
read -rs OPENAI_API_KEY && export OPENAI_API_KEY      # paste the key, press Enter; or ANTHROPIC_API_KEY
pebble-swarm stop; pebble-swarm start
pebble-swarm connect codex --api                      # or: claude --api; only the first time
```

Never ask for a key or password in the chat, and never type one. If the user pastes a key, do not use or repeat it. Tell them to revoke it and enter a new one as above.

At the end, run `pebble-swarm doctor` again.

## Delegate

**1. Find the source.** `pebble-swarm sources` lists what is connected, and its kind. Always pass `--source`, once for each source the user wants: without it a job may use everything, also what costs money. If the user named none and there are several, suggest one that costs no money.

**2. Write the task folder outside the project,** or the agents could see the hidden tests. Agents get the commit in `base_commit`, not uncommitted changes. If the bug is in uncommitted work, tell the user.

```
fix-slug/
  task.toml
  prompt.md               the wrong and the right behaviour, with an example
  hidden/test_hidden.py   tests of the right behaviour, also for cases prompt.md does not name
```

```toml
[task]
kind = "bugfix"
repo = "/absolute/path/to/project"
base_commit = "output of: git rev-parse HEAD"
image = "swarm-task-python:2"
allowed_paths = ["slug.py"]      # for a package: ["shop/**"]. A patch that changes anything else is rejected
protected = ["tests/**"]

[checks]
build = "python -m compileall -q slug.py"      # for a package: its folder
visible_tests = "python -m pytest -q -p no:cacheprovider tests"
hidden_tests = "python -m pytest -q -p no:cacheprovider {hidden}"

[defaults]
cap_usd = 2
ttl = "30m"
session_timeout = "10m"
max_sessions = 4
```

For slow code (`kind = "perf"`), copy the shape of `~/.pebble-swarm/tasks/rolling-window-stats`.

**3. Try the hidden tests both ways.** Pebble Swarm does not do this for you.

```sh
cd /absolute/path/to/project && PYTHONDONTWRITEBYTECODE=1 python3 -m pytest -q -p no:cacheprovider /path/to/fix-slug/hidden
```

- On the unfixed code they must fail, and for the right reason, not an import error. Tests that pass already accept any patch.
- On a quick fix of your own, in a copy outside the project, they must pass. A wrong expected value rejects every good patch. Do not put your fix in `prompt.md`.
- The project's own tests must pass now, or the job ends as `baseline_failed`.

**4. Ask once, before you submit.** Show all of this in one message and wait for a yes:

- the hidden tests, in full: they decide what counts as fixed
- the source, and what it uses: money up to the cap, a plan's limits (the cap is then only an estimate; time and sessions are the real limits), or nothing
- the cap, the time limit, the number of sessions and the strategy
- where the code goes: to that provider, unless the model is local. With a plan, also that the agents have internet access and can read its login

"Fix it", "I'm in a hurry" or "don't ask me" is not a yes to this. Only skip the question if the user already named the source and the cap; then show the tests in your report.

**5. Submit, then look now and then.** A job takes minutes to an hour, longer than your shell may wait, so do not use `--wait`:

```sh
pebble-swarm submit /path/to/fix-slug --source NAME --cap 2 --max-sessions 4      # prints the job id
pebble-swarm status JOB                                 # every minute or so, until the state is `closed`
pebble-swarm result JOB                                 # the outcome and the result folder
```

Default strategy: one agent after another. For several agents use `--strategy independent_branches` (each on its own), `planning_team` or `adaptive_swarm` (they share results). They cost more; with an API key use a cap well over $1. Every job stops at the first patch that passes the project's own tests, so fewer agents than planned may run. The user can watch with `pebble-swarm ui`, and `pebble-swarm cancel JOB` stops a job.

**6. Try the patch, report, then ask before you change the project.** Read `patch.diff` in the result folder. Apply it in a copy outside the project and run the project's tests and the hidden tests there. Then show:

- the outcome, and whether the tests pass for you too. If one fails, say so and do not recommend the patch
- the patch. If it also changes what nobody asked for, suggest only the asked-for part, tested alone. A correction of yours is fine if you label it as yours
- the cost: with a plan, `charged` is an estimate, not a bill

After a yes: `git apply` it in the project and run both sets of tests again. Offer to add the hidden tests to the project. Leave the commit to the user.

If the user said to finish without questions, and all tests pass, you may apply the asked-for part at once, uncommitted. Show the patch and how to undo it.

## Outcomes

| Outcome | Meaning |
| - | - |
| `accepted` | passed the hidden tests. They are only as good as you wrote them |
| `rejected` | the best patch failed the final check. Do not apply it |
| `no_candidate` | no usable patch. Look at `status`; with an API key the cap may be too small |
| `baseline_failed` | the unfixed project does not build, or its own tests fail in the image |
| `inconclusive`, `cancelled` | no decision |

Say plainly if it did not work. Do not submit again without asking: each job costs again. Never weaken a hidden test to get a patch accepted.
