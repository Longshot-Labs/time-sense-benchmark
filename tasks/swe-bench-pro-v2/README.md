# Time Sense on SWE-bench Pro V2

[Browse the runnable tickets](cases.csv) from [Scale AI’s 642-task public V2 release](https://github.com/scaleapi/SWE-bench_Pro-os/tree/66f92766bba642462d4bbe5479e83f91f9211862/v2). The catalog covers 11 repositories and keeps all 51 HARD-51 cases, omitting upstream non-HARD-51 tasks incompatible with offline UID-1000 execution (see `EXCLUDED` in [catalog.py](../../timesense/benchmarks/catalog.py)). Each row gives a short Time Sense ID, the original instance ID, a checksum of the task files and a link to the exact instruction. Rows marked `hard=1` form the HARD-51 subset.

These cases are public, so prior model exposure is possible. The upstream 642/642 control result measures reference patches. A model can still fail.

## Try one case without a model

Run these commands from the repository root with Git, [uv](https://docs.astral.sh/uv/) and Docker. Use a native Linux x86-64 host for comparable timings. Emulation can slow down local checks.

```sh
uv run --locked python -m timesense list
uv run --locked python -m timesense fetch
uv run --locked python -m timesense show openlibrary-00bec1e7
uv run --locked python -m timesense prepare openlibrary-00bec1e7
uv run --locked python -m timesense check openlibrary-00bec1e7
```

Use `list --hard` to select only HARD-51. Fetch downloads the pinned checkout once into `jobs/swe-pro-src` and verifies the catalog against Scale’s checksums. To regenerate the catalog from that checkout, run `uv run --locked python -m timesense.catalog`.

Prepare builds one task image from its upstream Dockerfile. Every image uses ripgrep 16.0.0 for `rg`. If the task has no `ruff` on its `PATH`, the shell falls back to Ruff 0.17.7. Rerun `prepare` to update an existing image.

The solver sees the original instruction and a writable checkout with a single commit. Hidden tests and the reference stay on the host. Check runs the unmodified V2 tests in fresh containers, first with an empty patch and then with the reference. To grade another patch, use `grade openlibrary-00bec1e7 --patch path/to/submission.patch`.

### Go tasks with missing modules

Some reference patches introduce dependencies missing from the upstream image. For example, Flipt needs new OpenTelemetry packages. To opt into downloading pinned public modules during setup, use the following commands.

```sh
uv run --locked python -m timesense prepare flipt-2ca5dfb3 --prefetch-go
uv run --locked python -m timesense check flipt-2ca5dfb3
```

This passes only module names and versions from the reference dependency changes to Go’s public proxy. The solver can see the installed packages, which may hint at the solution. Record this option with your run or omit it for strict comparisons. Both solver and verifier stay offline.

## Time a live attempt

The first command uses the [signed-in client](../../docs/RUNNING.md) and consumes model quota. Choose `astra`, `sol`, `neon`, `opus` or `deepseek`. The runner checks both controls before forecasting and reuses successful checks for the same image, grader and source. Repeat the command to resume, or add `--repeat 2` for another attempt.

```sh
uv run --locked python -m timesense run openlibrary-00bec1e7 astra
uv run --locked python -m timesense export
```

The clock runs from CLI launch to exit, including startup and shutdown. Image and workspace preparation, forecasts and external grading are excluded. Shell commands share the 45-minute session deadline. Runs still active at minutes 1, 2 and 5 get clock-only and progress replays after submission. Earlier saved runs retain their recorded `(2, 5)` checkpoints. Progress includes only results returned by the cutoff. Replays of older AGY trials still withhold output at the original 180-second client deadline.

Export checks the receipts and writes `forecasts.csv` and `summary.json` under `jobs/swe-bench-pro-v2/runs/`. Use the same `--jobs DIR` on run and export to isolate a cohort. The summary scores each client’s initial forecasts on its own attempts.

Time and probability forecasts may include commentary around a single JSON object. Older trials retain their original parsing rules.

- **Time error** uses passing submissions with a valid estimate. The object must contain only a positive, finite `minutes` number. If an attempt fails or times out, its elapsed seconds remain available and its verified time is blank.
- **Delivery** uses all scored attempts. A failed submission misses all three deadlines at 5, 15 and 45 minutes. Missing probability forecasts receive the standard 0.5 fallback.

## Protocol differences

This uses [Time Sense’s Docker runner](../../timesense/sandbox.py) with 2 CPUs, 4608 MiB, a 2 MiB patch limit and a 45-minute cutoff. A timeout counts as a failed delivery. Scale’s [locked protocol](https://github.com/scaleapi/SWE-bench_Pro-os/blob/66f92766bba642462d4bbe5479e83f91f9211862/v2/README.md#the-locked-protocol) allows 50 minutes and grades partial work. Compare these timings separately from leaderboard scores.

Both execution and verification are offline here. Known offline-incompatible upstream tasks are omitted in [catalog.py](../../timesense/benchmarks/catalog.py) (while `timesense fetch` still verifies all 642 upstream `SHA256SUMS` checksums). Other upstream verifiers may still fetch dependencies or need more than the runner’s 1,100-second verification limit; a failed control blocks that case before model use. Record any additional blocked IDs when reporting coverage.
