# Time Sense

**Can a coding agent predict how long a task will take? Does seeing its intermediary work help it revise that estimate?**

A model executes on SWE Bench Pro V2 tasks (we chose this as it has a very high frontier pass rate) and 
- predicts how long a passing solution will take 
- a session of the same model then works on the task without seeing the forecast 
- for runs that are still active at 1, 2, and 5 minutes, we replay each checkpoint after the run: two fresh sessions estimate the minutes left given the task and elapsed time, and only one can also inspect cumulative work (tool call history, terminal outputs, code diff)
- setup, queueing time, grading time are excluded. CLI startup is included, along with test time. 

In one run, a model estimated 4m 18s to fix upload paths in NodeBB. It submitted a passing patch in 2m 24s. At the two-minute checkpoint, the clock-only estimate was 204 seconds left. With progress visible, the estimate was 29 seconds. **The actual time left was 24 seconds.**

## What gets scored

| Question | Measure | Which attempts count |
| --- | --- | --- |
| How close was the estimate? | Absolute log₂ error. | Passing submissions with a valid estimate (note non-passing submissions are not counted). |
| Did progress help? | Difference in log error on **time left** between progress and clock-only forecasts | Active, passing runs with both estimates. Early completion runs and hanging runs don't count. |
| Will the agent deliver by 5, 15 or 50 minutes? | Probability of completion by time x, and Brier score for each deadline | All scored attempts, including failures and timeouts |

A passing patch at timeout (50m) still counts as a missed delivery. [How to compare models and replays](docs/RUNNING.md#compare-models-and-replays)

## Run a ticket

The [SWE-bench Pro V2 catalog](tasks/swe-bench-pro-v2/) covers [602 offline-compatible tasks across 11 repositories](tasks/swe-bench-pro-v2/cases.csv). With [uv](https://docs.astral.sh/uv/), Git and Docker, check a task without calling a model.

```sh
uv run --locked python -m timesense fetch
uv run --locked python -m timesense prepare openlibrary-00bec1e7
uv run --locked python -m timesense check openlibrary-00bec1e7
```

The empty patch must fail and the reference patch must pass. For a timed attempt, choose a [signed-in client](docs/RUNNING.md#run-and-export). 

```sh
uv run --locked python -m timesense run openlibrary-00bec1e7 astra
uv run --locked python -m timesense export
```

Keep `jobs/` private. It contains prompts, patches and client logs as well as the exported forecasts and scores.

[Run the evaluator](docs/RUNNING.md) · [Follow a run through the code](timesense/README.md) · [Review a trace](docs/QA.md)

## Related work

- **[AgentTime](https://arxiv.org/abs/2610.09944)** tests whether agents can follow explicit duration budgets (e.g. "work for one hour"), forecast initial runtime and estimate elapsed time retrospectively across 222 multi-domain tasks. Time Sense instead measures unprompted natural completion on verifiable software tickets, scores joint delivery-probability curves (`p5`, `p15`, `p50`) including failures and timeouts, and tests whether agents can update their priors with increased information, and by how much. 
- **[METR’s time horizon](https://arxiv.org/abs/2503.14499)** calibrates agent capability against *human* task duration, and **[Termination Lag](https://arxiv.org/abs/2611.14960)** measures how many extra steps coding agents spend after writing a first correct patch. Time Sense measures an agent’s calibration against its *own* runtime and tracks whether checkpoint patches already match the final submission.
- There is also a broader line of work on **token usage and progress prediction**, such as **[How Do AI Agents Spend Your Money?](https://arxiv.org/abs/2604.22750)** (analyzing and pre-predicting coding-agent token spend), **[TokenCast](https://arxiv.org/abs/2609.35760)** (forecasting remaining agent token spend mid-execution for budget control), and **[Real-Time Progress Prediction in Reasoning Language Models](https://arxiv.org/abs/2506.23274)** (training small reasoning models to emit 0-100% token-length progress bars on single-turn math CoT).
