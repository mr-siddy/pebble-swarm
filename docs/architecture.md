# How it works

One background service, `swarmd`, runs everything on one computer. Postgres holds the state, so a crash or a restart loses no job. Work with untrusted code happens in Docker containers that are used once and removed.

```mermaid
flowchart LR
    you["You: terminal or web app"] -->|"127.0.0.1, with a token"| swarmd
    subgraph computer["Your computer"]
        swarmd["swarmd: API, runner, strategies"]
        ollama["Ollama (optional)"]
        subgraph docker["Docker"]
            db[("Postgres")]
            agent["Agent containers: Claude Code or Codex"]
            gateway["Gateway: checks and counts each model request"]
            grader["Grader containers: no network"]
        end
    end
    providers["Anthropic, OpenAI or another model server"]
    swarmd --> db
    swarmd -->|"project, notes"| agent
    agent -->|"patch, notes"| swarmd
    swarmd -->|"patch, tests"| grader
    agent -->|"API key or local model"| gateway
    agent -->|"subscription: directly"| providers
    gateway --> db
    gateway --> providers
    gateway --> ollama
```

## A project and its swarm

A project folder has one swarm: its agents, their logins and everything said about it. Each message leads to a round, which is a job as below, with one budget and one checked result.

1. A message is stored first. If it is for an agent that is working, that agent is told at once. Otherwise, if a round is open, the message waits, and `swarmd` starts it when the round ends.
2. The swarm looks at the folder again and merges what you changed there into its own copy. If you both changed the same lines, yours stay. The terminal app also says which results you put in or took out again with `/apply` and `/undo`: what was taken out is not told as done, and what it had proven is open again.
3. The orchestrator gets the message. It is an agent like the others, but its changes are thrown away, except for a design or a plan. It ends with a short plan that [`plans.py`](../src/swarm/plans.py) reads: answer, ask you up to three questions, give work to any number of agents, or let some try the same. Questions end the round, your answer starts the next one, and it cannot ask twice in a row, except while you work out a design or a plan.

   For that it has two skills of [Superpowers](https://github.com/obra/superpowers), which come with Pebble Swarm ([`skills.py`](../src/swarm/skills.py)). It uses them if you ask for a design or a plan, or if the task is big. It writes the design to `docs/superpowers/specs` and the plan to `docs/superpowers/plans`. These are the only changes of it that are kept: the agents that build start from them, and they go into your project even if nobody built anything, or the work failed or was stopped. They are not tested. Each version is also a commit in a folder of its own, `chats/<id>/superpowers` ([`library.py`](../src/swarm/library.py)): those that the orchestrator writes at once, and those that you or the agents change before the next round. Nothing is removed there, and the orchestrator gets the documents that the project no longer has.

   For each agent it can name a kind (Claude Code, Codex or another source), a model and an effort; what the person chose with `/model` wins ([`crew.py`](../src/swarm/crew.py)). An agent whose login is busy waits, and the others start.

   A plan for work lists what you asked for, in your own words, and says for each part which of that it has to meet, which files are its own and what it needs finished first (`"after"`). It also says what was assumed, and which names and formats several parts have to keep to. Code checks it: the words have to be in your message, every requirement needs a part, and no file belongs to two parts. A plan with a mistake goes back once, with the reasons. If the next one is wrong too, one agent gets your message as it is. The requirements are kept in a table ([`requirements.py`](../src/swarm/requirements.py)), the rest in `jobs.plan`. If only your own model server works, everything is one part.

   Agents that are there come first. The orchestrator is told what each one did last, which files it changed and how full its memory is. It starts a new one only if nobody has worked on these files or those who have are busy, and says why. If it asks for a new one for files that are mostly the work of an agent that is free, code gives the part to that agent ([`areas.py`](../src/swarm/areas.py)). An agent whose memory is nearly full keeps its name and starts a new conversation, with what it left itself. An agent can take over from others (`"from"`): it gets their last task, last words, changed files and notes in its prompt, and they do nothing for it. All of this is from before the round, so a restarted runner decides the same.
4. Each agent gets its own task. A part that needs others starts from their work once they have passed their tests; one of those that fails is repaired first. If it still fails after that, the part starts all the same and is told. A result of one agent that fails its check goes back to it, at most twice, the second time in a new conversation that is told what was tried.
5. Once all parts are over, code puts them together with git, each change once. What the project's build writes, such as a finished frontend in git, is left out of the parts and built anew from the whole. No agent is needed for this. Then, on the whole:

   - Where two parts changed the same lines, both versions stay in the file, and the agent whose files these are settles it. A result in which two versions are left is never good. If nobody settles it, the most parts that do fit are put together, or one is taken alone, so that you have something to look at. The card names what is left out, and the round has failed (`rejected:parts`).
   - A part that left nothing is asked for once more, on top of what the others did, unless others who did something have the same requirements and a test can show them. If still nothing comes of it, the card says that this was not done.
   - What fails goes back to one agent, at most twice: the one whose files do not fit or whose requirement failed, else the one whose files the failure names, else the one that changed most.
   - A checker looks for faults if several parts were put together, if something is not proven that a test could show, if the same requirement failed after two turns (also if the second changed nothing), or if the plan asks for it. It is new each time, no agent of the project, and of another kind than the maker if there is one. What it changes is thrown away ([`checking.py`](../src/swarm/checking.py)). A problem has to be a test: only if that fails on the result three times does the work go back. From then on it counts like the other hidden tests. All else it says is a risk on the card, and stops nothing. Only if a hidden test failed on two results does it see that test, and it can say that the test is wrong: then this test no longer counts, and results that failed by it are judged again. The requirement is unproven unless a test that a checker left with that or later shows it. There are at most two checks in a round. Without money or time for one, or if no login is free for ten minutes, the round goes on, and the card says so.

5. Together with the first builder, one more agent starts, if possible of another kind, with a tenth of the budget: it writes hidden tests of what you asked for ([`proof.py`](../src/swarm/proof.py)). It gets your words, the agreed names and the project as it was, but not the tasks or the work of the others, and nobody can write to it. Code tries its tests on the unchanged project three times: one for something new has to fail, one for something that must stay has to pass. What is of no use goes back to it once.

   A whole result that passes everything else is then held against these tests. One that fails is run twice more; if it then passes, it decides nothing. If a requirement is not met, the builder hears its number and what one can see when it is met, never the test. Each requirement ends as proven, failed or unproven, with the reason. What is unproven stays on the project's list until a later round proves it or you start anew. A round waits for the tests, but not for ever: without time or money, or if finished work has waited ten minutes for a login for them, it goes on, and all is unproven.

   If every try failed, the best one is kept, so that you can look at it and take it. The outcome is still a failure.

Agents last longer than their containers. The conversation that Claude Code or Codex keeps is copied out after each turn and put back before the next. To tell an agent something while it works, a small script in its container ([`talk_script.py`](../src/swarm/talk_script.py)) interrupts the CLI and goes on with your words.

A client can name the agents itself, with `crew` in `POST /chats` or a later message: one to eight, each with a name, what it is good at, how it is to work, a kind and a model. From the next round on the swarm has these and no others. The orchestrator gives them parts by name, several to one if that fits, which are then done one after the other; a plan that names somebody else goes back. What the person wrote about how an agent works is quoted at the end of its prompt, below its task and the rules. If one of them has `tests`, the turns that write hidden tests and check results have its name, kind, model and instructions; each is still a new conversation, and nobody can write to it. An agent that keeps its name keeps its memory, and one that is no longer named is retired.

A person can also say how the orchestrator is to work, always ([`preferences.py`](../src/swarm/preferences.py)): one text for a project, and one for all of theirs. A round keeps the two it began with. They are quoted below the orchestrator's rules and go to nobody else; what concerns the other agents it is told to write into their tasks. If its plan cannot be used, so that one agent gets the message as it is, they are not passed on.

Agents of a round can write to each other ([`talk.py`](../src/swarm/talk.py)). An agent runs `swarm-say NAME "text"` in its container, which leaves a file in an outbox. `swarmd` reads it, believes nothing in it and stores the message. `GET /jobs/{id}/detail` lists them all as `talk`, also those that have not arrived.

- An agent that works is told the same way as by you, but when no command of it runs, or after a minute.
- One that does not work is woken for a short turn of role `reply`. Its conversation goes on, what it changes is thrown away, and its final message is the answer. Such a turn costs like any other, but is no part of the round's work, and the round does not wait for it. It wakes nobody else.
- New agents get their names in the order of their parts, so the others know them before they start.

So one agent can influence another. [Security](../SECURITY.md) says what limits that.

Jobs from `submit` and experiments belong to no project. They have no orchestrator.

## The life of one job

1. **Submit.** The API checks the task folder, the cap and the sources, and stores the job. Its state is `open`.
2. **Baseline.** The grader builds the unchanged project and runs its tests. If that does not work, the job ends as `baseline_failed`, before any agent costs money.
3. **Sessions.** The job's strategy decides what to do next. For each session, the runner sets money aside and starts a new container with the project, the best patch so far and notes on earlier tries. When the agent ends, its changes are collected as a patch.
4. **Screen.** The grader applies each patch to a clean copy and runs the build and the visible tests. The result goes into the notes for the next session.
5. **Final grade.** The first patch that passes is frozen, or the best one when sessions, time or money run out. A typed request has no hidden tests, so there `adaptive_swarm` first lets both builders finish and has another agent, of the other kind if there is one, check the best patch and complete it. Now `grading`, the grader starts again in new containers and also runs the hidden tests: those of a prepared task, or those of what was asked for. If only you can tell whether something is right, it also takes a picture of the start page. For a speed task it also times the old and the new code against each other.
6. **Settle.** Unused money is released, the bill is added up and the result is signed (`settling`, then `closed`). The outcome is `accepted`, `rejected`, `inconclusive`, `no_candidate`, `baseline_failed` or `cancelled`.

Three rules hold it together:

- Money is set aside in the same database transaction that starts a session, and again for each request, so parallel sessions cannot set aside more than the cap together.
- A session holds a lease that has to be renewed. If it is lost, the session's results no longer count, so a job cannot end twice.
- git, not the agent, says what a patch changes. Files outside `allowed_paths` reject it.

## Main modules

All in [`src/swarm`](../src/swarm).

| Module | What it does |
| - | - |
| `app_cli.py`, `cli.py` | the commands; they talk to `swarmd` over HTTP |
| `tui/` | the terminal app that `pebble-swarm` alone opens; also over HTTP. It puts results that did not fail into the folder with `git apply` (`tui/patches.py`), which changes all files or none, and remembers which in `tui.json` (`tui/kept.py`). Its look is in `tui/theme.py`, the agent and graph views in `tui/views.py`, an agent's terminal in `tui/terminal.py`, the line you write on in `tui/prompt.py`, the column on the right with messages or files in `tui/side.py`, the graph view in `tui/graph.py`: its four columns, the lane beside the agents where the links between them run, and its drawing, a finished swarm as it was at some moment in `tui/replay.py` |
| `local_setup.py`, `ollama.py`, `models.py` | `setup` and local models |
| `service.py`, `install.py`, `doctor.py` | start, stop and check an installed app |
| `daemon.py`, `api.py`, `webui.py` | `swarmd`, its HTTP API, the web app's sign-in |
| `names.py` | what an agent is called: Flint, Opal, ..., or as the person named it |
| `detail.py` | What the web app draws: one swarm in full, and every swarm with its agents (`GET /world`) |
| `card.py` | What a result does of what was asked: proven, unproven or failed, and what was assumed. Only from stored facts. Both apps show it |
| `runner.py`, `strategies.py` | moves each job forward; decides on the next session |
| `attached.py` | images and files that come with a message: kept in the object store, put into each agent's container under `/work/attached`, outside the project |
| `orchestrator.py`, `team.py` | who does what, and when; the agents of a project |
| `plans.py`, `prompts.py`, `areas.py`, `requirements.py` | what a plan can say and what is wrong with it; what agents are told; whose files a pattern means; what was asked for in a round |
| `crew.py` | what agents can be with the connected logins: kinds, models, effort; whose choice counts; and the agents that a person named |
| `preferences.py` | how a person wants the orchestrator to work: for one project, and for all of theirs |
| `people.py` | several people on one `swarmd`, kept apart: whose logins, projects and results a request may see; off unless `SWARM_PEOPLE` is set |
| `terminal.py` | how a terminal for one of several people, or a CLI's sign-in, has to be run |
| `capacity.py` | measures the computer: how many agents fit, and how large a container and a project may be |
| `talk.py`, `say_script.py` | what agents write to each other: takes it, gives it to who works, and answers from who was woken; the command `swarm-say` |
| `session.py`, `agents.py`, `sandbox.py`, `talk_script.py` | runs one turn of an agent in one container, and tells it what you write meanwhile |
| `activity.py` | what each agent does, step by step, read from its CLI's output while it runs; only shown, never trusted |
| `peek.py`, `peek_script.py` | the files an agent has changed so far, read from its container while it works; only shown. It shows changed files of the project and nothing else, and blacks out what looks like a key |
| `vitals.py` | how each agent is doing: tokens, how full its context is, when its CLI compacts it, its container. From the CLI's output, and for Codex also from the record it keeps of its session. Only shown; what was not reported is left out |
| `grader.py`, `gate.py` | checks a patch |
| `proof.py`, `proof_script.py` | hidden tests of what was asked for: what counts as a proof, and what they run with |
| `gateway.py`, `gateway_policy.py`, `metering.py` | what agents may ask a model for, and what it costs |
| `scheduler.py`, `leases.py`, `ledger.py`, `settlement.py` | starting sessions, leases, money, closing a job |
| `receipts.py`, `bill.py` | the signed result |
| `chats.py`, `experiments.py` | a project's messages, its copy and its folder; comparing strategies |
| `tui/running.py` | runs a command in the user's folder, outside any container, each time only after they have seen it and agreed; says "Running" once its address answers |
| `relay.py` | lets containers on Linux reach a local model |
| `resources.py` | finds Dockerfiles, prices, tasks and the web app, in a checkout or an installed package |

The Dockerfiles are in [`images`](../images), the tables in [`schema.sql`](../src/swarm/schema.sql), the web app in [`frontend`](../frontend/README.md).

## Where to start reading

1. The text at the top of [`runner.py`](../src/swarm/runner.py): every step a job can take.
2. [`strategies.py`](../src/swarm/strategies.py): how the four fixed strategies differ. It has no input or output, so it is easy to follow and to test.
3. [`test_e2e_job.py`](../tests/test_e2e_job.py): a whole job, with a fake model.
