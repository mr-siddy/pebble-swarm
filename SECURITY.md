# Security

## Report a problem

Please do not open a public issue. Use GitHub's private form: <https://github.com/mr-siddy/pebble-swarm/security/advisories/new>. Say what you did, what happened and which version you have (`pebble-swarm --version`). Leave out real keys and logins.

## Supported versions

Only the newest release gets security fixes.

## What is protected, and what is not

Pebble Swarm is made for one person on their own computer. It treats the code that agents write as untrusted. It trusts you, your computer's administrator and anyone who may use Docker on it.

**Containers.** Agents and tests run in Docker containers as an ordinary user, with no added rights, a read-only system and limits on memory, processors and processes. They get a copy of the project, not your folders. A container is not a virtual machine: a flaw in Docker or the kernel could let code out. Only use projects and tasks you trust.

**Network.**

| Agent uses | Internet access | Can read |
| - | - | - |
| an API key | no, only our gateway (on Linux see below) | the project, a token for this one session |
| a local model | no, only our gateway (on Linux see below) | the project, a token for this one session |
| a subscription | **yes**, your local network and, with Docker Desktop, programs on your computer that listen only on 127.0.0.1 | the project **and the login** |

Tests run without any network. An agent with a subscription could send your code or your login elsewhere, for example because a file in the project tells it to. The project always goes to the provider of the model you chose.

**Packages.** The packages a project names (npm, Python) are installed in a container of their own. It has internet access and reaches the same places as an agent with a subscription. It gets the package files and `swarm.toml` commands, but no other file of the project and no login. Your `.npmrc` stays out, because it can hold a token: only a few settings such as `legacy-peer-deps` are read from it. The result is mounted read-only for agents and tests, so what a harmful package contains does run beside them. When an agent changes the package files, they are installed again to test its work. So what an agent writes there, such as a name or an address, reaches the internet, also from an agent that has no internet access itself.

**Agents can influence each other.** An agent can write to the other agents of the same project, and their answers come back to it. So what a bad file tells one agent can reach another one, also one with another login. This limits it: only words are sent, no files; at most 10 messages in a turn, of 4,000 characters; `swarmd` and not the agent says who sent them; the agent that gets them is told that they are from an agent and not from you, and that what you say comes first; one that is woken only to answer cannot change the project or write to others. An agent can still believe what it is told. Every message is kept with the round.

**Keys.** API keys are read from the environment of the terminal that starts the app. The app does not write them to a file and never gives them to an agent. They are in the environment of the gateway container, which exists only while the app runs. Anyone who may use Docker on your computer can read them there. Subscription logins are in Docker volumes, readable in the same way.

**The local API and web app** listen on 127.0.0.1 only. Every request that shows or changes anything needs a token, which is in `~/.pebble-swarm/api-token` and readable by you alone. Requests from other websites are refused. The link that `pebble-swarm ui` prints works once, within a minute. Anyone who has the token can make the app read any project folder that you can read; `SWARM_TASK_ROOTS` limits that to the folders you name.

**Several people on one server.** This is off unless `SWARM_PEOPLE` names a folder with one folder for each person. Then a program that holds the API token says with each request for whom it is (`X-Swarm-Person`). It has to check who its users are: `swarmd` believes it. `swarmd` then keeps people apart: logins, projects, agents, results and files of others answer as if they did not exist; a person can connect only logins of their own, not API keys or local models; a project has to be in their own folder; their agents cannot reach each other's containers over the network. A program can also ask how to open a terminal for a person (`POST /terminal`): a container without root or Docker, with limits, that has only the person's folder and their own Claude login. They still share one computer and one Docker: a flaw in Docker or in the kernel would break this. Packages with exactly the same package files are installed once and shared, read-only.

**Services on a Linux computer.** Without Docker Desktop, every agent can also reach programs on your computer that listen on all addresses (`0.0.0.0`), for example a development server or a database. They cannot reach programs that listen only on 127.0.0.1. Let such programs listen on 127.0.0.1, or block Docker's networks in your firewall.

**Local models on Linux.** Containers there cannot reach a program that listens only on 127.0.0.1, as Ollama does. So while the app runs and a local model is connected, it opens a small relay on Docker's own network address. Every container on Docker's default network can then use that model. The relay is not opened to your local network.

**Hidden tests** are never put in an agent's container. But a fix runs in the same process as the hidden tests that check it, so code written to cheat could look for them. Read a fix before you use it.

**Hidden tests of what you asked for** are written by an agent that builds nothing. The agents that build never see them: they hear only which requirement is not met, and what one can see when it is. In the app you can see what the writer did, because it is your computer. These tests run beside the project, not in its process: as another user, from files the project cannot open. A project cannot write their result itself. It can still

- see what a test asks of it, and answer only that, without doing the work. "Proven" means that what the test tried came out right;
- make a test fail to run. Then the requirement counts as not met or not proven, never as proven;
- attack the browser that opens its pages. Chromium runs without its own sandbox there, so a flaw in it could forge a result. There is no network in that container.

The tests come from a model. They can be wrong, or miss what you meant.

**Results** are signed with a key in `~/.pebble-swarm/keys`. `pebble-swarm verify` shows that a result was not changed after it was made on this computer. It does not show that the fix is good.

**The spending cap** is not a security limit. See [what it covers](README.md#spending-cap).
