# Time Sense

**Can coding agents predict how long their own work will take?**

A model estimates how long a ticket will take. A fresh session of the same model then implements it without seeing the estimate. The clock runs from CLI launch to exit. A separate verifier grades the patch.

If work is still in progress at one, two or five minutes, two fresh sessions estimate the time left. One gets the ticket and elapsed time. The other also sees the commands, results and code changes available at the cutoff. Does seeing the work help?

## Run a ticket

Time Sense runs [SWE-bench Pro V2](tasks/swe-bench-pro-v2/). Browse the [runnable tickets across 11 repositories](tasks/swe-bench-pro-v2/cases.csv), including all 51 in the HARD-51 subset. With [uv](https://docs.astral.sh/uv/) and Docker, run these checks without a model.

```sh
uv run --locked python -m timesense list --hard
uv run --locked python -m timesense fetch
uv run --locked python -m timesense prepare openlibrary-00bec1e7
uv run --locked python -m timesense check openlibrary-00bec1e7
```

For a timed attempt, run `uv run --locked python -m timesense run openlibrary-00bec1e7 astra`. This uses your signed-in client and consumes quota. [Running the evaluator](docs/RUNNING.md) covers other models, scoring and export.

Run `uv run --locked python -m timesense export` to write forecasts and scores for your own attempts to `jobs/swe-bench-pro-v2/runs/`. Add [`--compare`](docs/RUNNING.md#compare-models-and-replays) for matched model scores and clock versus progress results.

[Follow one attempt through the code](timesense/README.md) or [review a saved trace](docs/QA.md).
