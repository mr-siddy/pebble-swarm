# Experiments — design

Runs the same tasks with each strategy and reports which one is worth its cost.

    swarm experiment start tasks/* --source claude --trial      # on a subscription
    swarm experiment start tasks/* --source claude-api          # metered
    swarm experiment list | show NAME [--json] | pause NAME | resume NAME | cancel NAME

`start` first prints the number of runs, the most they can cost and take, and asks.

## Two modes, never mixed

| | `trial` | `api` |
| - | - | - |
| Runs on | A connected subscription | An API key or endpoint, through the gateway |
| Cost | Estimated: reported usage at list price | From the ledger |
| Cap per run | Not enforced on spend; sessions and time are the limits | Enforced per call |

The mode belongs to the experiment, is checked against the source, and is shown on every report. This
replaces the core-loop rule that subscription results are kept out of experiment reports: they are allowed,
in a trial only.

## Fairness

- One source per experiment, so one model. Mixed sources would give strategies different models.
- For a task, every strategy gets the same cap, deadline and session limit. The session limit defaults to the
  largest default of the compared strategies.
- One run at a time, and only while no other job is open. A job the user starts meanwhile is allowed; the
  report says how many runs it touched.
- Random order: tasks within a repeat, strategies within a task. Whole repeats follow each other, so an
  experiment stopped early is still balanced.
- Each run's job is pinned at creation. If the task, source, prices or limits change, the experiment pauses.

`repeats` is not a random seed: the agents have none to set.

## What counts

Every result counts, failures included, unless something other than the strategy disturbed the run:

| Disturbance | Then |
| - | - |
| Usage limit or expired login (subscription) | Repeat the run; pause until `resume` |
| Broken baseline or grader, task folder changed, no session reached the model, job cancelled by hand | Repeat the run; pause until `resume` |
| swarmd restarted, computer slept or stalled for 2 minutes | Repeat the run; carry on |

Whether a run is repeated never depends on whether it was accepted. Interrupted tries, with their cost, are
listed apart. An API rate limit is waited out inside the run, and the report counts such runs. A trial does
not resume by itself, so it does not keep knocking on a limited subscription.

## Report

- Cost per accepted result: the cost of all counted runs, divided by those accepted before the deadline.
- Accepted within 25, 50, 75 and 100% of the time limit and of the cap (equal deadline, equal spend).
- Against `restarted_solo`: difference in acceptance and ratio of cost per accepted, over pairs both ran, with
  95% bootstrap intervals that resample whole tasks.
- No verdict before the experiment is done, and no interval or verdict below 10 tasks. No cost verdict if a trial session reported no usage
  (a CLI stopped at its time limit reports none).

The web page (`#experiments`) shows the same report, every run (each opens as a swarm), and pause, resume and
cancel. Starting stays in the terminal.

## Limits

- The six example tasks can only show that the harness works. A real comparison needs about 30 tasks and 3 repeats.
- Strategies that work in parallel get at most `SWARM_MAX_PARALLEL_SESSIONS` (default 2) and the source's own
  `--parallel`. This affects their times.
- An API account that runs out of credit part-way through a run spoils that run; the next one pauses.
- The tests of this tool use scripted sessions and a fake provider, not real models.
