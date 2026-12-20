# Time Sense

**Can a coding agent predict how long a task will take? Does seeing its work help it revise that estimate?**

A model reads a ticket and predicts how long a passing solution will take. A fresh session of the same model then works on the ticket without seeing the forecast. The clock includes CLI startup, edits and local tests. It excludes setup, queueing before launch and grading.

For runs still active at **1, 2 and 5 minutes**, Time Sense replays each checkpoint after the run. Two fresh sessions estimate the minutes left. Both see the ticket and elapsed time. Only one can inspect the commands, results and code changes available at that point.

## What gets scored

| Question | Measure | Which attempts count |
| --- | --- | --- |
| How close was the estimate? | Absolute log₂ error. An estimate twice or half the actual time has an error of one bit. | Passing submissions with a valid estimate |
| Did progress help? | Difference in error on **time left** between progress and clock-only forecasts | Active, passing runs with both estimates |
| Will the agent deliver by 5, 15 or 50 minutes? | Brier score for each deadline | All scored attempts, including failures and timeouts |

At 50 minutes the verifier grades the patch on disk. A passing patch at timeout still counts as a missed delivery. [How to compare models and replays](docs/RUNNING.md#compare-models-and-replays)

## Run a ticket

The [SWE-bench Pro V2 catalog](tasks/swe-bench-pro-v2/) covers [627 tickets across 11 repositories](tasks/swe-bench-pro-v2/cases.csv), including all 51 HARD-51 cases. With [uv](https://docs.astral.sh/uv/), Git and Docker, check a ticket without calling a model.

```sh
uv run --locked python -m timesense fetch
uv run --locked python -m timesense prepare openlibrary-00bec1e7
uv run --locked python -m timesense check openlibrary-00bec1e7
```

The empty patch must fail and the reference patch must pass. For a timed attempt, choose a [signed-in client](docs/RUNNING.md#run-and-export). The following example consumes Codex quota.

```sh
uv run --locked python -m timesense run openlibrary-00bec1e7 astra
uv run --locked python -m timesense export
```

Keep `jobs/` private. It contains prompts, patches and client logs as well as the exported forecasts and scores.

[Run the evaluator](docs/RUNNING.md) · [Follow a run through the code](timesense/README.md) · [Review a trace](docs/QA.md)

## Related work

- **[AgentTime](https://arxiv.org/abs/2610.09944)** tests whether agents can follow explicit duration budgets (e.g. "work for one hour"), forecast initial runtime and estimate elapsed time retrospectively across 222 multi-domain tasks. Time Sense instead measures unprompted natural completion on verifiable software tickets, scores joint delivery-probability curves (`p5`, `p15`, `p50`) including failures and timeouts, and isolates mid-task updating by pairing blind clock-only replays against replays that see frozen shell history and code diffs.
- **[SWE-Time](https://arxiv.org/abs/2611.12083)** benchmarks temporal reasoning over a repository’s Git history—tracing regressions backward to a first-bad commit and reasoning forward about how proposed changes affect later behavior. Time Sense studies execution time rather than repository history: how accurately a coding agent predicts and revises its own wall-clock time to a verified fix.
- **[METR’s time horizon](https://arxiv.org/abs/2503.14499)** calibrates agent capability against *human* task duration, and **[Termination Lag](https://arxiv.org/abs/2611.14960)** measures how many extra steps coding agents spend after writing a first correct patch. Time Sense measures an agent’s calibration against its *own* runtime and tracks whether checkpoint patches already match the final submission.
