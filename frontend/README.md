# Pebble Swarm (web)

The web app of Pebble Swarm, in React and WebGL. To use the app, start with the [main README](../README.md); this page is for working on the web app.

```
cd frontend
npm ci
npm run build    # type-check and bundle to dist/, which the app serves and the Python package includes
npm test         # the job-to-world converter, the five steps, the chat, the local models and the experiment screen's numbers
```

## Your own swarms

```
uv run pebble-swarm start      # from the project folder; serves this page on 127.0.0.1:8700 and opens it signed in
uv run pebble-swarm ui         # opens it again, with a link that works once
```

[CONTRIBUTING.md](../CONTRIBUTING.md) shows how to keep this apart from an installed app, and how to run `swarmd` by hand.

Not signed in, the page shows an invented **sample swarm**, always labelled "Sample data". Signed
in, it shows real jobs: **Swarms** (`#jobs`) shows each with its five steps, starts and cancels them, and connects
compute. **A free model on this computer** lists the models Ollama already has, each with one button; it is
the first choice while nothing is connected. If Ollama is missing, too old or has no model, the page shows
the setup command to run; it downloads nothing itself. API keys and other model servers, or Ollama with your
own settings, are connected there too. A Claude Code or Codex subscription is connected in a terminal
(`pebble-swarm connect claude`; the page shows the exact command). Keys are never typed into the page: swarmd reads them from its
environment. A running swarm is read again every 2 seconds.

**Chat** (`#chat`) talks to a project's swarm in your own words. A project is either new and empty or
copied from a folder of yours, which is only read, and has one swarm. A message goes to its
orchestrator, or to the agent you choose. One to an agent that is working reaches it at once; any other
waits for the work in progress. Agents speak
in their own final messages, when they hand in work (`src/data/chat.ts`). A typed task has no
hidden tests: results are checked with the project's own tests, and shown as "untested" where
there are none. The backend side is `src/swarm/chats.py`.

**Experiments** (`#experiments`) compares the strategies on the same tasks: results so far, how
certain each difference is, and every run, which opens as a swarm. All numbers, verdicts and
cautions come from swarmd's report; the page works out none itself. Experiments are started in a terminal
(`pebble-swarm experiment start`), which shows the cost before asking.

To work on the page while the app runs: `npm run dev` (it forwards API calls to 8700, or
to `SWARM_API_URL`), then `uv run pebble-swarm ui --url http://127.0.0.1:5180`, or
the other address that it prints if that port is taken.

## Two worlds

The default world (`src/mine/`) is **one swarm**, yours or the sample, as a 3D island. Five steps
along the top (`src/data/steps.ts`) say how far it is and open its parts: **Task** (what was asked),
**Agents**, **Tests**, **Final grade** and **Outputs**: the final result with its files in the upper row,
everything made on the way (patches, plans, notes) in the lower one (`Outputs.tsx`, also used in the chat). Keys `1`–`5`
open them too.

Click a step, a building, a label, an agent or a patch, and the camera flies there and a card opens
beside it (`Cards.tsx`); `Esc` or **Back** returns. Drag moves across the island (from a label
too), right-drag or Shift-drag turns, scroll zooms; the buttons at the lower left swap what a drag
does, zoom, turn and reset. The **map** at the lower right (`MiniMap.tsx`) shows who is talking to whom at
the moment of the replay and where the camera is looking; everything on it can be clicked, and
**Enlarge** adds the list of messages. The timeline at the bottom replays the job, with
one labelled parcel at a time travelling between the places it names. **Follow the action** moves the camera along with it.

A strategy's lines of work are walled fields (in the sample, two proposals were not selected and lie
fallow), tested patches are standing stones with a green or red cap, platform services stand around the
shared results, and the final grader sits on its own mesa across a bridge. The merge station, the
shared grading queue and contributor machines exist only in the sample: the backend has none of them
yet, so real swarms do not show them. Subscription agents only report when they start and finish, so
the page says "working" in between and nothing more.

**The graphs** (`src/graph/`) show the same facts flat, as circles and lines. `#graph` (**World**) is
every swarm you have: a circle for each project, and for each task that belongs to none, larger with
more agents, a dot around it for every agent,
coloured by result or by strategy. `#graph-swarm` (**Graph**, beside **Island**) is the swarm that is
open: its agents, services, patches and model calls, and a line for every pair that exchanged messages.
`#graph-all` draws the invented network. Drag to move, scroll or pinch to zoom; the **View** panel has a
small overview whose frame can be dragged, and a search. New swarms and agents appear while you
watch, and the rest gives way a little. Circles are placed only by what they are joined to
(`embed.ts`); colour has no say in it. The colours are named on bars along the top, and what the swarms
run on stands on cards at the lower left; fine threads lead from both to the circles, and pointing at a
name shows only what hangs from it (`Anchors.tsx`). **Watch it grow** plays it from the start.

**A sample network of many** (a link on the Swarms page, or `#all`) shows an invented network as three
stacked strata of packed cubes (`src/strata/`), like layers of earth: **demand** on top, one cube per
swarm in bands by trust policy (largest swarms on the surface, smaller ones beneath, warmer
cubes holding more compute); **control** in the middle, with the scheduler's 32 shards, the grader
bank (one lit cube per ten graders) and the pile of 1,412 finalists waiting; **supply** as bedrock,
one cube per rack of 250 machines in pool bands. Lease flows arc from each policy band over the
control ledge to the pools allowed to serve it. Where the camera is focused, close in, the swarm cubes turn to glass and
the small world inside each one shows; outside that region the layer stays solid earth colours
(focus radius and strength follow the zoom, see `focus` in `Strata.tsx`). Nothing else about a
swarm is shown until its cube is clicked: the cube pulls up and that swarm's world rises above it. For parser-opt-v1 that is the
real world in miniature; for another tenant it is an island drawn only from the network aggregate.
Other tenants are never named.

The billion-session network world (`src/world/`) is kept unchanged and opens with
`?world=network`. Other swarms are not shown in the default world.

## The network world

Three terraces, back to front: the **demand plateau** (every swarm, coloured by trust policy,
shaped by how it works), the **control ledge** (scheduler shards, the grader bank and the
queue of frozen finalists), and the **supply plain** (racks of contributed and managed machines).
Lease arcs join swarms to the machines that serve them.

Zoom levels: network → swarm (colony map, pipeline) → community (artifact lineage) → agent
(turn-by-turn timeline). Keys `1`–`4` jump between them, `Esc` goes up.

Lenses decide what a viewer may see, and the rule lives in the shaders, not only in the panel:
a requester sees their own swarms' agents and leases, and everyone else's as density only.
Sealed and owner-only swarms are density only for every lens, operators included.

## How it scales to a billion sessions

- **Grains.** One GPU point stands for many sessions. The network buffer holds about a million
  points (≈1,070 sessions each); flying close to a swarm builds a second buffer for that swarm
  alone, down to one grain per session. The scale readout always says what a grain is worth.
- **Instancing.** ~7,800 swarms are six instanced draw calls (one per landform); ~4,000 racks,
  480 grader pillars and 1,412 queue tokens are instanced too.
- **GPU animation.** Grain motion, fenced-lease blinking and lease pulses run in vertex shaders,
  so the CPU does no per-frame work for them.
- **Picking without raycasting meshes.** Clicks hit the terrace height functions analytically,
  then a spatial hash finds the swarm.

## Where the data comes from

Every view of a swarm draws a `SwarmModel` (`src/data/model.ts`). Two things make one:

- `src/data/live.ts` turns a job read from swarmd (`GET /jobs/{id}/detail`) into a model. It is
  pure and uses recorded facts only: attempts, test evidence, model calls and events.
- `src/data/sample.ts` is the invented parser-opt-v1.

`src/state/session.ts` signs in, polls and puts the current model in the store; components read it
with `useSwarm()`. `src/mine/layout.ts` places a model's agents and stones; what already stands
never moves when a swarm grows. The network views use the seeded aggregate in `source.ts` and
`network.ts`; the backend has no network to report.

## Layout

| Path | Contents |
| - | - |
| `src/mine/` | The default world: one swarm as an island, its cards, map and outputs |
| `src/data/` | API calls, turning a job into a model, the sample, the chat and the experiment numbers |
| `src/graph/` | The graphs: what is drawn (`world.ts`, `swarm.ts`), where it goes (`embed.ts`), the camera and the drawing |
| `src/strata/` | The sample network of many |
| `src/archipelago/` | An earlier view of the network; the sample network uses its shapes, names and switch |
| `src/world/` | Canvas, camera rig, terraces, landforms, grains, flows, labels, shaders |
| `src/views/` | Chat, swarms, experiments, patches, and the 2D views: colony map, pipeline, lineage, agent timeline |
| `src/ui/` | Top bar, navigator, detail panel, scale readout |
| `src/state/` | Store and hash routing (`store.ts`), signing in and polling (`session.ts`), connecting local models |
| `test/` | Tests of the parts without 3D, run by `npm test` |
