<h1 align="center">
  <img src="https://github.com/mr-siddy/pebble-swarm/raw/main/docs/assets/banner.jpg" alt="Pebble Swarm: Open Decentral Swarm Intelligence for Humankind" width="100%">
</h1>

<p align="center">
  <a href="https://github.com/mr-siddy/pebble-swarm/raw/main/docs/assets/pebble-swarm-world.mp4"><img src="https://github.com/mr-siddy/pebble-swarm/raw/main/docs/assets/pebble-swarm-world.webp" alt="Video, 28 seconds: agents at work on an island, their patches being tested, then thousands of islands, which become a graph of all swarms and the graph of one" width="100%"></a>
  <br>
  <sub>An example run, then the aim: many swarms together. Click to download the full-size video (12 MB).</sub>
</p>

<p align="center">
  <img src="https://github.com/mr-siddy/pebble-swarm/raw/main/docs/assets/swarm-graph.webp" alt="The graph view of a sample network: 7,766 swarms as coloured circles joined by lines, with a bar for each colour along the top and the machines they run on at the lower left" width="100%">
  <br>
  <sub>The graph view, here with an invented sample network. Your own swarms appear in the same way under World.</sub>
</p>

## Let your coding agent do it

Claude Code and Codex can set up Pebble Swarm and hand it problems. Give yours the [skill](https://github.com/mr-siddy/pebble-swarm/blob/main/skills/pebble-swarm/SKILL.md):

```sh
# Claude Code
curl -fsSL --create-dirs -o ~/.claude/skills/pebble-swarm/SKILL.md https://github.com/mr-siddy/pebble-swarm/raw/main/skills/pebble-swarm/SKILL.md

# Codex
curl -fsSL --create-dirs -o ~/.agents/skills/pebble-swarm/SKILL.md https://github.com/mr-siddy/pebble-swarm/raw/main/skills/pebble-swarm/SKILL.md
```

Then start it again and ask, for example:

> Set up pebble-swarm, then use it to fix the rounding bug in `invoice.py`.

It is told to ask before it downloads a model, uses your plan or spends money, and to show you the patch. You sign in and enter API keys yourself. It suits Python projects that need only pytest.

## What it does

Pebble Swarm lets one or several coding agents (Claude Code, Codex, or Codex with a free model on your own computer) work on the same project. They run in Docker containers on your computer, write to each other and pass on what they tried and what failed. You say what you want. An agent that builds nothing writes hidden tests for it, which those that build never see, and at the end you read what is proven and what is not.

You can also hand over a bug or a slow program with [hidden tests of your own](#your-own-task). Then only a fix that passes them is accepted. Every job ends with a signed result: the patch, the checks and the bill.

### New in version 0.3.2

- **The orchestrator plans big tasks with you.** Ask it to brainstorm or to write a plan, or give it something big: it works out a design, then a plan, and nobody builds until you have approved both. It uses two skills of [Superpowers](https://github.com/obra/superpowers), which come with the app.
- **Plans are kept.** They are saved in your project, also if the work after them fails or is stopped. Every version that the orchestrator writes is kept in a folder of its own, and `/plans` lists them.
- **Programs get them too**: a round without a result can leave `documents` in `GET /jobs/{id}/detail`, and `GET /chats/{id}/documents` lists all versions.

This was tested with scripted answers, not with real models.

### Since version 0.3.1

- **Say once how the orchestrator is to work**, for one project or for all of yours: `/preferences Ask me before adding a package`. Programs can do the same. [Preferences for the orchestrator](#preferences-for-the-orchestrator)
- **The orchestrator has clearer instructions.** It begins with one agent and takes more only if the parts can be done on their own, so expect fewer agents than in 0.3.0. There is still no limit.

Both were tested with scripted answers, not with real models.

### Since version 0.3

- **Programs can name the agents**: up to eight, each with a name, instructions, a kind and a model. [Agents you name](#agents-you-name)
- **One server can serve several people**, each with their own logins, projects and results. It is off unless you set it up. [Several people on one server](#several-people-on-one-server)
- **A project's git settings can no longer start a command on your computer.** Before, git could run one when it looked for a missing object.

If you use Pebble Swarm alone in your terminal, everything else works as in 0.2. After the update, an older version cannot connect logins any more.

### Since version 0.2

- **Each result says what is proven.** You see it for every single thing you asked for, with what was assumed and what is a risk. [How a result is checked](#how-a-result-is-checked)
- **An unproven result goes into your folder, and says so.** One that failed waits until you type `/apply`.
- **Your project's packages are installed** (npm and Python), so that its own build, tests and start can be tried.
- **Code puts the work of several agents together**, not another agent, and a checker looks at the whole.
- **The orchestrator may ask you** if something important is open, and the agents keep a log of what works in your project and what does not.
- **ctrl+t** shows what the agents write to each other beside the chat, and the files of an agent beside its page.

The tests and the checker are turns of agents too, so a message can cost more than with earlier versions.

## Know this first

- **One computer.** The aim is a decentral network, but today everything runs on your own machine. People cannot share compute with each other yet.
- **Free local models are unproven here.** We have not tested any of the four models that setup suggests. Small models solve fewer tasks than Claude or Codex.
- **Only use code you trust.** Agents run in containers. With a Claude or ChatGPT subscription they also have internet access, can read that login and can reach other programs on your computer. With an API key or a local model they have none of this, with one exception on Linux ([details](https://github.com/mr-siddy/pebble-swarm/blob/main/SECURITY.md)).
- **The example tasks are examples, not a benchmark.** Their hidden tests are in this repository.
- **No real model has used version 0.2 or 0.3 yet,** neither from Claude or Codex nor from Ollama. We tested it with scripted answers. So nobody knows yet how good the hidden tests of a real model are, how often a checker is right, and what it all costs. Several people with real logins, or many at once, were not tested either.
- **Also not tested by us:** Windows, and Linux by hand. Our automatic tests run on Linux.
- **The spending cap is only as right as the prices it uses.** See [what the cap covers](#spending-cap).

## What you need

- macOS or Linux
- [Docker](https://docs.docker.com/get-docker/), running, with at least 6 GB of memory (Docker Desktop: Settings, Resources)
- [git](https://git-scm.com/downloads) and [uv](https://docs.astral.sh/uv/getting-started/installation/), which installs the app and gets Python 3.12 or later if you do not have it
- About 5 GB of free disk for the app's Docker images and room to work, about 1 GB more for a browser if your project shows web pages, the packages of your projects, and 7 to 23 GB for a local model
- For a local model: [Ollama](https://ollama.com/download) 0.13.3 or later, running, and a computer with at least 16 GB of memory (an estimate)

## Install

From PyPI (once published; it is not there yet):

```sh
uv tool install pebble-swarm
```

From a checkout, which also needs [Node.js](https://nodejs.org/) 22.12 or later with npm to build the web app:

```sh
git clone https://github.com/mr-siddy/pebble-swarm
cd pebble-swarm
(cd frontend && npm ci && npm run build)
uv tool install .
```

If your shell does not find `pebble-swarm` afterwards, run `uv tool update-shell` and open a new terminal.

## In your terminal

```sh
cd your-project
pebble-swarm
```

This opens the terminal app, and starts the background service if it is not running. Type `/login` to sign in to Claude Code or Codex, then type what you want done. You see each agent's steps while it works.

A folder has one swarm. Every message goes to its **orchestrator**, which answers you or gives the work to one agent or to several. The agents stay: each remembers what it did before, also when you open the app again. To talk to one agent, open it (tab, then enter) and write there, or start your message with its name: `@Flint use cents`. An agent that is working is told at once; it stops what it does and goes on with your words. Other messages wait until the work in progress is done. `/new` starts anew, with agents that know nothing of what was said; your files stay.

An agent that is there already comes first. The orchestrator starts a new one only if nobody fits, those who fit are busy, or their memory is nearly full. Any agent can take over from another one, and starts from what that one did. While they work, agents also write to each other, for example to agree on a name, or to ask one that worked earlier. Waking one for an answer costs a short turn. They also share a log of what they found out about your project, above all what does not work. It stays when you type `/new`. This was tested with scripted answers, not yet with real models.

The orchestrator decides how many agents a message needs, whether they are Claude Code or Codex, and which model and effort each one gets. `/model` lets you decide instead: for the orchestrator, for all Claude or all Codex agents, or for one agent. `/model orchestrator opus high` does it in one line, and `m` on an agent in the Agents view opens the same choice. It counts from the next turn, and what you chose always wins. With another model an agent remembers what was said; if it moves between Claude and Codex it starts a new conversation and is told what happened before. Your plan decides which models you may use: if it refuses one, you are told.

To give agents a file, type `@` and choose it. `@~/` and `@/` find files outside the project; agents get a copy of those. On a Mac, ctrl+v pastes an image: a screenshot, or a file you copied in Finder. You can also drag an image into the terminal. A message can carry 20 MB, and files that look like secrets are refused. What an agent can do with an image depends on its model: a local model may not see images at all.

If your message leaves something open that matters, the orchestrator may ask you, at most three questions; what you answer is the next message. Otherwise it decides, and tells you what it assumed.

For a big task, or if you ask for it ("brainstorm this with me", "write a plan"), it works out a design with you first, and then a plan. Nobody builds until you have approved both; say "just build it" if you do not want that. Both are saved in your project, in `docs/superpowers/specs` and `docs/superpowers/plans`, and the agents work from them. They are part of the changes, so `/diff` shows them and `/undo` takes them out. They come into your project even if the work after them fails or is stopped.

Pebble Swarm also keeps them in a folder of its own, `~/.pebble-swarm/chats/<id>/superpowers`, which is a git repository. Every version that the orchestrator writes is kept there, and what you or the agents changed since is added with your next message. Nothing is deleted there. `/plans` lists them and says where that folder is. The orchestrator can read those that are no longer in your project.

It uses two skills of [Superpowers](https://github.com/obra/superpowers) for this, and they come with Pebble Swarm.

Agents work on a copy of the folder, without files that look like secrets. At the end of each message you see what the result does of what you asked: what is proven, what is not, and what was assumed. [How a result is checked](#how-a-result-is-checked) says what these words mean. The result is put into your folder, also if something is unproven, but never over something you changed in the meantime. One that failed its checks, or could not be checked to the end, waits until you type `/apply`. `/undo` takes the last result out again and `/diff` shows it. If you would rather decide each time, type `/apply ask` once; then your files change only when you type `/apply`.

To see your project work, ask for it: `start the server`. An agent says how to start it, Pebble Swarm shows you the whole command, and only if you agree it runs in your folder, **on your computer and not in a container**. It says "Running" once the address answers. `/stop` ends it, and so does closing the app. `/run` asks again, and `/run npm start` runs a command of your own.

Closing the app does not stop a swarm: open it in the same folder to see how it went.

### The three views

Tab goes from one to the next. The pictures show the real app with an example project. The models' answers in them are scripted, so token counts and prices are not typical. They were made shortly before the columns that ctrl+t opens.

**Chat**: say what to do, watch the agents, and read the result. ctrl+t opens a column on the right with what the agents, the orchestrator and you tell each other, as it is said.

<p align="center">
  <img src="https://github.com/mr-siddy/pebble-swarm/raw/main/docs/assets/terminal-chat.webp" alt="The Chat view. Flint, a Claude Code agent, and Opal, a Codex agent, worked on a message with three wishes. The summary below says that two are proven and one, Keep it simple, is unproven, what was assumed, a risk the checker named, and that the changes are in the folder" width="100%">
</p>

**Agents**: your projects, the agents of one, and the terminal of the chosen one, live: its task, the commands it runs and what they print. Also its tokens, how full its context is and when it is compacted, its model, and its container. Enter opens an agent, with a line to write to it. There, ctrl+t opens a column with the files it changed, also while it works, and shows one in full with the changed lines marked. You see the agents that work now or worked last; all earlier ones are in one line at the bottom, which `e` opens.

<p align="center">
  <img src="https://github.com/mr-siddy/pebble-swarm/raw/main/docs/assets/terminal-agents.webp" alt="The Agents view in three columns: the project, its agents, with model, tokens, context and memory of Opal, and the terminal of Opal, which asked Flint a question, got the answer and is running the tests" width="100%">
</p>

**Graph**: everything from left to right: your projects, each with its orchestrator, their agents, and what each one did. Agents that have to do with each other are joined by a line beside them: who talked to whom, who handed over, and who went on from whose changes. What they said is in their boxes, and in full below for the agent you choose. While a swarm works you see its messages travel along these lines, both ways. Earlier agents are in the same line at the bottom; one that is asked something or hands over is in the graph too, dimmed, until the next work begins.

<p align="center">
  <img src="https://github.com/mr-siddy/pebble-swarm/raw/main/docs/assets/terminal-graph.webp" alt="The Graph view: the project with its orchestrator, which is checking Flint's changes, the agent that wrote the hidden tests, and Opal. A line beside the agents joins Opal and Flint. Their question and answer are in the boxes of both, and the newest messages are below" width="100%">
</p>

### How a result is checked

1. **What you asked for.** The orchestrator takes your message apart into single wishes, in your own words. For each one it says how it can be shown: by a test, or only by you looking at it ("make it prettier").
2. **Your project's packages** are installed once, in a container of their own, and again when its package files change: npm, Python (`uv.lock`, `requirements.txt`, `pyproject.toml`), and simple pnpm and Yarn 1 projects. So `npm run build`, your tests and your app can run without internet access. What worked before and fails with the result keeps it out.
3. **Hidden tests.** While the agents work, another one that does not see their work writes tests for your wishes. A test for something new counts only if it fails on the project as it was; one for something that must stay has to pass there. The agents that build never see it: they are told which wish is not met, and what should be there.
4. **Parts of several agents** are put together by code. If they do not fit, the agent whose files they are repairs it.
5. **A checker** looks at the whole when parts were put together, or when a test could have shown something and did not. What only you can judge does not need one. It cannot change the result. What it finds counts only if a test shows it; anything else is told to you as a risk.

| The result says | It means |
| - | - |
| Proven | hidden tests for every wish pass, and so do your project's own checks |
| Unproven | nothing failed, but at least one wish has no test that shows it. It is in your folder: look at it, and write what should change |
| Failed | a hidden test, a build or a test that worked before fails. It is not in your folder; `/apply` puts it in anyway |
| Not checked | time ran out or the check broke down. It waits for `/apply`, too |

If you write to one agent directly, or choose a fixed way to work with `/mode`, nobody takes your message apart. Then there are no hidden tests: your project's own checks still run, but the result is unproven at best.

Proven is as good as the tests are. They are written by a model from your words, and can miss something. All of this was tested with scripted answers, not yet with real models.

If Pebble Swarm does not find out how your project is built or started, put a `swarm.toml` in its folder. Each line can be left out:

```toml
install = ["npm ci --prefix frontend"]          # sees the package files, not your code
checks = ["npm run build --prefix frontend"]
start = "python3 -m shop.server 8000"
url = "http://localhost:8000"
```

Packages of the system (apt), npm workspaces, Yarn 2 or later and Poetry without a `[project]` table are not supported yet.

### Commands in the terminal app

Type `/` in the chat to see them all; tab completes a name.

| Command | What it does |
| - | - |
| **Agents and models** | |
| `/model` | choose the model and effort of the orchestrator, of all Claude or Codex agents, or of one agent. In one line: `/model orchestrator opus high`, `/model Flint sonnet`, `/model codex auto` |
| `/preferences` | say how the orchestrator is to work, always: `/preferences Ask me before adding a package` for this project, `/preferences all Use at most three agents` for all your projects. Without words it shows them; `/preferences clear` and `/preferences all clear` take them away |
| `/mode` | choose how the agents work together; the orchestrator decides unless you change it |
| `/agents`, `/graph` | open these views |
| **Your files** | |
| `/diff` | show what the last result changed |
| `/plans` | list the designs and plans of this project, with all their versions |
| `/shots` | open the screenshots of the last result, if it has any |
| `/undo` | take the last result out of your folder again |
| `/apply` | put a waiting result into your folder, also one that failed its checks. `/apply ask` makes every result wait for this, `/apply auto` ends that |
| `/run` | start the project on your computer with the command an agent suggested, after asking you. `/run npm start` does the same with a command of your own |
| **The conversation** | |
| `/stop` | stop the working swarm, or what `/run` started. If both are going, it asks which |
| `/new` | start anew, with agents that know nothing of what was said; your files stay |
| `/resume` | go on with an earlier conversation that has no folder; only if you opened the app in your home folder or above it |
| **Logins** | |
| `/login` | sign in to Claude Code or Codex. `/login claude work` adds another account and calls it `work` |
| `/logins` | list your logins and models, and whether they are signed in |
| `/use` | choose which logins the swarm may use: `/use claude work`, or `/use all` |
| **The app** | |
| `/web` | open the web app in your browser, signed in |
| `/help` | list the commands and keys |
| `/quit` | leave; a working swarm goes on |

On an agent's own page only `/diff` and `/stop` work.

### Keys in the terminal app

| Where | Key | What it does |
| - | - | - |
| Everywhere | tab | next view: chat, agents, graph |
| | ctrl+o | show every step, or only the newest |
| Chat | enter, ctrl+j | send; new line |
| | `@Flint` | write to this agent, also while it works |
| | `@file` | give the agents a file or folder |
| | ctrl+v | paste an image or a copied file (Mac) |
| | ctrl+t | the messages between the agents, beside the chat; pgup and pgdn scroll them |
| | ↑ ↓ | earlier messages |
| | shift+tab | another way for the agents to work together |
| | esc | close the messages; stop the swarm |
| | ctrl+c | clear what you typed; twice on an empty line: leave |
| Agents | ↑ ↓ ← → | choose an agent; change the column |
| | enter | open the agent, to write to it |
| | f | open the agent with its files |
| | m, g | choose its model; show the graph |
| Agents, Graph | e | open the earlier agents, or close them |
| An agent's page | ↑ ↓ ← → | scroll; go to the next agent |
| | ctrl+d | show its changes |
| | ctrl+t | the files it changed, also while it works; enter opens one, ← goes back to the list |
| Graph | arrows | go from box to box |
| | space, + and - | open or close a box; whole levels |
| | enter | open the agent, with all of its work |
| | m, r, a | all messages with the agents' notes; replay a finished swarm; the Agents view |
| All but Chat | shift+tab | the view before |
| | esc | back |

## Your first swarm, with a free local model

```sh
pebble-swarm setup
```

This lists models and says which suit your computer, asks before it downloads one, starts the app and gives the model a very small bug to fix. The first start builds Docker images and takes several minutes. If the model passes, setup prints its name. Use it for a harder example:

```sh
pebble-swarm submit tasks/invoice-rounding --source NAME --wait
pebble-swarm ui
```

`ui` opens the web app, signed in, where you can watch each step. If something does not work, `pebble-swarm doctor` says what is wrong and how to fix it.

## With Claude or Codex

**A subscription.** The sign-in happens in your terminal, and the login stays in a Docker volume on your computer. Agents can read it and have internet access. Check that your plan's terms allow this use.

```sh
pebble-swarm start
pebble-swarm connect claude
pebble-swarm submit tasks/invoice-rounding --source claude --wait
```

For Codex: `pebble-swarm connect codex`. It uses `gpt-6.2-sol`, which paid ChatGPT plans offer; `--model` chooses another.

**Several logins.** Give each one a name. Each has its own login and its own limits:

```sh
pebble-swarm connect claude --name claude-2
pebble-swarm sources --check          # what is connected, and which logins are missing
pebble-swarm disconnect claude-2      # also deletes that login from this computer
```

A Claude login runs as many agents as are needed (`--parallel` sets a limit). A Codex login runs one at a time, because OpenAI does not allow its login file to be used by several at once; more Codex work waits for its turn, or connect a second Codex account of yours. If a login reaches its plan's limit, its work waits or goes to something else you connected, but never to another login of the same provider. Use only accounts of your own.

**An API key.** This costs money. The app reads the key only when it starts, from the terminal that starts it:

```sh
export ANTHROPIC_API_KEY=...          # or OPENAI_API_KEY
pebble-swarm stop
pebble-swarm start
pebble-swarm connect claude --api     # or: codex --api
pebble-swarm submit tasks/invoice-rounding --source claude-api --cap 2 --wait
```

With an OpenAI key, `--model gpt-6.2-sol` chooses a newer model that costs less than the default.

Without `--source`, a job may use everything you have connected, also what costs money.

**More than one agent.** With `submit`, one agent works at a time by default, and the next one starts from the best result and notes so far. `--strategy` chooses another way:

| Strategy | What happens |
| - | - |
| `restarted_solo` | the default |
| `independent_branches` | up to four agents, each on its own; the first result that passes wins, else the best one |
| `planning_team` | up to four agents write plans, then one builds from them |
| `adaptive_swarm` | rounds of two agents that share all results. In Chat and the terminal app, both finish; then another agent, of the other kind if you connected Claude and Codex, checks the best result against your request and completes it |

In Chat and the terminal app the orchestrator decides instead, unless you choose one of these.

How many agents run at once depends on your computer: another one starts when Docker has free memory for it and the processors are not busy. To set an upper limit, stop the app and start it with, for example, `SWARM_MAX_PARALLEL_SESSIONS=2 pebble-swarm start`. When one of your logins is busy, a free one takes its turn; work meant for a plan never moves to something that may cost money. A local model serves one at a time.

With an API key, the agents share the job's cap. Use well over $1 for the last three: in our check with a cap of $1, some agents had too little for a single request.

## Your own task

The quickest way is **Chat** in the web app: say what you want and name a folder. It has the same swarm there as in the terminal, and you can write to the orchestrator or to one agent. The app works on a private copy and never changes the folder. Results are [checked](#how-a-result-is-checked) in the same way as in the terminal, and you see the same summary. Files that git ignores and files whose names look like secrets are left out; the agents and the model's provider can read all the others. If the project is too large for the memory your computer can give to agents, large files that git does not track are left out too, and the app tells you.

A message in Chat may use everything you have connected. If any of it costs money, the line below the message says how much it may cost: $5, unless you change it there.

For a fix that hidden tests must confirm, make a task folder:

```
slug-task/
  task.toml
  prompt.md                    what the agent is told
  hidden/test_hidden_slug.py   tests the agent never sees
  repo/                        your project, a git repository
    slug.py
    tests/test_slug.py
```

`repo/slug.py` has the bug, and `hidden/test_hidden_slug.py` tests for it:

```python
def slug(title):
    return title.lower().replace(" ", "-")
```

```python
from slug import slug


def test_many_spaces():
    assert slug("  Hello   World ") == "hello-world"
```

`repo/tests/test_slug.py` is a test the agent sees. A fix must not break it:

```python
from slug import slug


def test_two_words():
    assert slug("Hello World") == "hello-world"
```

`prompt.md`:

```
slug("Hello   World") returns "hello---world". It should return "hello-world": one dash
between words, and none at the ends. Fix slug.py.
```

`task.toml`, with the commit that `git -C repo rev-parse HEAD` prints:

```toml
[task]
kind = "bugfix"
repo = "repo"                    # or an absolute path
base_commit = "PUT THE COMMIT HERE"
image = "swarm-task-python:3"    # Python 3.12, Node 22, git and pytest
allowed_paths = ["slug.py"]      # a fix may change only these
protected = ["tests/**"]

[checks]
build = "python -m compileall -q slug.py"
visible_tests = "python -m pytest -q -p no:cacheprovider tests"
hidden_tests = "python -m pytest -q -p no:cacheprovider {hidden}"

[defaults]
cap_usd = 1
ttl = "30m"
session_timeout = "10m"
max_sessions = 2
```

Then `pebble-swarm submit slug-task --wait`. At the end it prints the folder with the result; `patch.diff` there is the fix. Before you share that folder, know that `replay.sh` in it names the path of your project. Nothing is merged into your project: apply it yourself with `git apply`.

Test commands must run pytest, and there is no network while tests run. A task that needs more packages is not supported well yet: unlike in Chat and the terminal app, they are not installed for it. The [example tasks](https://github.com/mr-siddy/pebble-swarm/tree/main/tasks) also show tasks for making code faster (`kind = "perf"`).

## Spending cap

Every job has a cap: `--cap`, or `cap_usd` in `task.toml`, or $5. It can be at most $50, and $0.50 of it is held back for the final grade unless you set `--reserve`.

- Before each request to a paid API, the app sets aside an estimate of the most it could cost. If that does not fit in what is left, the request is not sent.
- Costs are counted with the prices in [`rates/`](https://github.com/mr-siddy/pebble-swarm/tree/main/rates), not with your provider's bill. **Compare them with your provider's page before you spend money.** If a real price is higher, you pay more than the cap. To use other prices, copy the file, give it a new `version`, and set `SWARM_RATE_FILE` to its path each time you start the app.
- The estimate counts one token for every three bytes, and dense text can need more. If a request costs more than was set aside for it, the job shows the rest as "absorbed". Your provider still bills it to you.
- **Subscriptions are not covered.** Their use counts against your plan's limits, and the job only shows an estimate.
- A model server you connect without prices counts as free.
- An experiment has a cap for each run, not for the whole. It shows the total before it starts.

As a second limit, set one in your provider's account too.

## Use it from your own program

`swarmd`, the background service, has an HTTP API at `http://127.0.0.1:8700`. Every request needs the token in `~/.pebble-swarm/api-token`. Who has the token can use your logins, so keep it secret. The calls are in [`api.py`](https://github.com/mr-siddy/pebble-swarm/blob/main/src/swarm/api.py).

### Agents you name

Send `crew` with a message, and the project's swarm has these agents and no others. This starts a project with one agent that builds and one that tests. It needs a connected Claude and a connected Codex, and uses your plans:

```sh
curl http://127.0.0.1:8700/chats \
  -H "Authorization: Bearer $(cat ~/.pebble-swarm/api-token)" \
  -H "Content-Type: application/json" \
  -d '{
    "id": "'$(uuidgen)'",
    "folder": "'"$PWD"'",
    "text": "Round prices to whole cents",
    "crew": [
      {"name": "Big Jade", "about": "Changes code", "instructions": "Keep changes small.", "kind": "claude"},
      {"name": "Cobalt", "about": "Writes hard tests", "instructions": "Think of empty input.", "kind": "codex", "tests": true}
    ]
  }'
```

- `about` is for the orchestrator, which gives out the work. `instructions` are for the agent itself.
- `kind`, and `model` if you want a certain one, are from `GET /models`.
- One agent can have `tests`: it writes the hidden tests and checks results, and builds nothing.
- Send `crew` again with a later message to change it. Who keeps the name keeps their memory.

The terminal app shows these names, and you can write to those that build, but it cannot set up a crew.

### Preferences for the orchestrator

What `/preferences` sets in the terminal app, your program can set too. A text has at most 12,000 characters, and `""` clears it.

| Call | What it does |
| --- | --- |
| `GET /chats/{id}/preferences` | `{"text": "...", "all": "..."}`: for this project, and for all projects |
| `POST /chats/{id}/preferences` with `{"text": "..."}` | sets those for this project |
| `GET /preferences`, `POST /preferences` with `{"text": "..."}` | the same for all projects |
| `"preferences": "..."` in `POST /chats` or `POST /chats/{id}/messages` | sets those for this project together with a message |

They are there since 0.3.1. An older version refuses a message with `preferences`, so ask first: `GET /healthz` says the `version`, and before 0.3.1 it says none.

They count from the next round on; one that already runs keeps what it began with. Only the orchestrator reads them, and they never count as part of a request. What concerns the other agents, such as "answer in German", it is told to write into their tasks. It is told to put them before its own rules on how many agents to start and when to ask or to check, but no code enforces them. They do not change spending limits, tests or how results are checked. A message sent directly to an agent does not go through the orchestrator, so they do not count there. Tested with scripted answers, not with real models.

### Several people on one server

This is for a program that serves a team, on the same computer. Make a folder with one folder for each person, and name it when you start:

```sh
SWARM_PEOPLE=/srv/people SWARM_MAX_PER_PERSON=2 pebble-swarm start
```

With each request the program then says for whom it is, for example `X-Swarm-Person: ann`. **It has to check itself who somebody is.** `swarmd` believes it.

- **Each person has their own** logins, projects, agents and results. What belongs to others looks as if it did not exist. Projects have to be inside the person's folder, here `/srv/people/ann/`.
- **Packages are shared.** Projects with the same package files use the same installation, which agents can only read. So it is made once, whoever needs it first.
- **Logins** are plans of their own. API keys and local models stay with the one who runs the server.
- **Limits:** `SWARM_MAX_PER_PERSON` is how many agents of one person work at once. On Linux with systemd, `SWARM_AGENTS_SLICE=agents.slice` puts all agents under the memory limit of that slice, which has to exist.
- **Terminals:** `POST /terminal` answers with the commands that open one for a person, or sign them in to Claude or Codex.

All of them share one computer and one Docker. [Security](https://github.com/mr-siddy/pebble-swarm/blob/main/SECURITY.md) says what that means.

## Stop, update, uninstall

```sh
pebble-swarm stop      # keeps everything; `pebble-swarm start` goes on
```

Update:

```sh
pebble-swarm stop
uv tool upgrade pebble-swarm      # in a checkout: git pull, build the web app again, then: uv tool install --reinstall .
pebble-swarm start
```

Uninstall. **This deletes your jobs, results and logins.** Run it in this order:

```sh
pebble-swarm stop
ID=$(sed 's/.*"id": "\([0-9a-f]*\)".*/\1/' ~/.pebble-swarm/install.json)
docker rm -f pebble-swarm-$ID-postgres
docker volume rm -f pebble-swarm-$ID-pg
docker volume ls -q -f name=swarm-login-$ID- | xargs -r docker volume rm -f
docker volume ls -q -f name=swarm-env-$ID- | xargs -r docker volume rm -f
docker network ls -q -f name=pebble-swarm-$ID- | xargs -r docker network rm
docker image rm pebble-swarm-gateway:$ID
rm -rf ~/.pebble-swarm
uv tool uninstall pebble-swarm
```

If nothing else on your computer uses them, also remove the shared images: `docker image rm swarm-task-python:3 postgres:16`, and the images that `docker image ls` shows as `pebble-swarm-agent`, `pebble-swarm-web` and `pebble-swarm-agent-web`. To end a subscription login everywhere, use the provider's website.

Local models stay in Ollama. `ollama list` shows them. Remove both the model and the copy whose name starts with `pebble-`, because they share their files:

```sh
ollama rm pebble-gpt-oss-20b-64k gpt-oss:20b      # for example
```

## Commands in your shell

`pebble-swarm` alone opens the terminal app, which has [commands of its own](#commands-in-the-terminal-app). `pebble-swarm COMMAND --help` shows a command's options.

| Command | What it does |
| - | - |
| `setup` | get a free local model and check it |
| `start`, `stop` | run the app in the background, or end it |
| `doctor` | find problems and say how to fix them |
| `ui` | open the web app, signed in |
| `connect`, `sources`, `disconnect` | add, list or remove models and logins |
| `submit` | start a job |
| `status`, `cancel`, `result` | follow, end or read a job |
| `verify` | check that a result was not changed |
| `experiment` | compare the strategies on the same tasks |
| `tasks seed`, `rates seed` | rebuild the example projects; load a price file |

Two more commands are installed: `swarm` (the same without `setup`, `start`, `stop` and `doctor`) and `swarmd` (the background service). You do not need them.

## Where your data is

| Place | What |
| - | - |
| `~/.pebble-swarm` | settings, example tasks, results, chats, logs, the signing key |
| Docker volume `pebble-swarm-ID-pg` | the database: jobs, costs, connected sources |
| Docker volumes `swarm-login-ID-claude`, `-codex` | subscription logins |
| Docker volumes `swarm-env-ID-…` | the packages of your projects; removed after 30 days without use |

`ID` is in `~/.pebble-swarm/install.json`. Set `SWARM_HOME` to use another folder. The app itself sends no usage data. Your code goes to the model you choose, so with Claude, Codex or an API it leaves your computer.

## More

- [How it works](https://github.com/mr-siddy/pebble-swarm/blob/main/docs/architecture.md)
- [Contributing](https://github.com/mr-siddy/pebble-swarm/blob/main/CONTRIBUTING.md)
- [Security](https://github.com/mr-siddy/pebble-swarm/blob/main/SECURITY.md)
- [The web app](https://github.com/mr-siddy/pebble-swarm/blob/main/frontend/README.md)

## Licence

[Apache-2.0](https://github.com/mr-siddy/pebble-swarm/blob/main/LICENSE). Licences of other people's work in it: [THIRD_PARTY_LICENSES.md](https://github.com/mr-siddy/pebble-swarm/blob/main/THIRD_PARTY_LICENSES.md). Claude Code and Codex are not part of this repository; they are downloaded when the app builds its Docker image.
