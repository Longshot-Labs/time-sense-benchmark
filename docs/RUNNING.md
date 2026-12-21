# Run Time Sense

Time Sense uses SWE-bench Pro V2 for every live attempt. Install [uv](https://docs.astral.sh/uv/getting-started/installation/), Git and Docker. Use native x86-64 Linux for comparable timings. Each active container gets two CPUs and 4,608 MiB of memory. Emulation and overlapping builds can change elapsed times.

## Prepare and check a ticket

From a source checkout, Time Sense stores downloads and run records in the checkout’s `jobs/` directory. With a wheel installation, it uses `jobs/` under the current directory. Run each step from the same directory.

```sh
uv sync --locked
source .venv/bin/activate
python -m timesense list
python -m timesense fetch
python -m timesense show openlibrary-00bec1e7
python -m timesense prepare openlibrary-00bec1e7
python -m timesense check openlibrary-00bec1e7
```

The host downloads the pinned tasks, prepares images and connects to model providers. The solver’s workspace and the separate verifier each run with Docker networking disabled. [Repository-specific setup](../tasks/swe-bench-pro-v2/overlays/) runs when building the image.

`check` makes no model calls. It requires the empty submission to fail a behavioral test and the reference patch to pass. See the [benchmark guide](../tasks/swe-bench-pro-v2/) for dependencies and coverage limits.

## Run and export

On a shared account, Time Sense uses `~/.timesense-worker.lock` to run one preparation, forecast, build, grade or replay at a time across checkouts. The build clock excludes lock waits.

The worker receives the ticket without the initial forecast. The clock starts at CLI launch and stops at CLI exit. Checkpoints at minutes 1, 2 and 5 and the 50-minute limit include CLI startup and local builds or tests. Workspace preparation, offline forecasts and external grading are excluded.

Each forecast call has a separate 10-minute limit across all models. A silent shell command can use the rest of the 50-minute build window. The runner disables Claude Code’s additional 30-minute idle timeout for its own sessions.

Choose a signed-in CLI below. A run uses your subscription for the initial forecasts, a fresh build and any replay forecasts. The runner never tops up an account.

| Name | CLI | Requested model | Reasoning effort |
| --- | --- | --- | --- |
| astra | codex | gpt-6.3-astra | `model_reasoning_effort="high"` |
| sol | codex | gpt-6.2-sol | `model_reasoning_effort="high"` |
| neon | agy | gemini-4-neon-high | Selected by the `-high` suffix |
| opus | claude | claude-opus-5-5 | `--effort high` |
| deepseek | opencode | opencode-go/deepseek-v4.1-flash | `--variant high` |

Every forecast, build and replay requests `high`. The export records `requested_effort` in `forecasts.csv` and rejects runs with mixed effort settings. Models can still use different numbers of reasoning tokens.

The runner finds each CLI on `PATH` or in `~/.local/bin`. Set `CODEX_BIN`, `AGY_BIN`, `CLAUDE_BIN` or `OPENCODE_BIN` to select a specific executable.

Install the full Codex distribution, including its bundled `codex-code-mode-host` executable. For Neon over SSH on Linux, sign in with `agy login` under the account that runs the evaluator. The CLI can reuse its local sign-in from a temporary home outside the workspace. Its settings, history and project rules stay separate.

For `deepseek`, sign in to OpenCode Go and check that `opencode models opencode-go` lists the model. Run `python -m timesense run openlibrary-00bec1e7 deepseek`. Each call uses a temporary home and session database. The CLI reports usage without independently confirming the served model revision.

```sh
python -m timesense run openlibrary-00bec1e7 astra
python -m timesense export
```

The runner reuses controls when the image, grader and source match. Each jobs directory accepts one submission per ticket, agent and repeat. Resume with the same checkout and configuration. Use a separate `--jobs DIR` for a different setup or a debugging run.

**Keep the jobs directory private.** The default is `jobs/swe-bench-pro-v2/runs`. Progress prompts mask selected quoted values such as passwords and API keys. Logs, patches and historical prompts retain the original text.

### Read the export

`forecasts.csv` lists each estimate. `summary.json` groups results by agent. Time error uses passing submissions with a valid estimate. A time forecast must contain one JSON object with a single positive, finite `minutes` number. The parser accepts surrounding prose. Invalid time estimates leave the error blank. The scorer substitutes 0.5 for missing probabilities. Failures and timeouts miss all three deadlines. Verdicts identify the graded patch by SHA-256.

Each forecast row repeats the build’s token counts. Count each build once. New runs include cache reads in input totals. For example, 40 fresh tokens and 300 cache reads give `build_input_tokens=340` and `build_cached_input_tokens=300`. Re-exporting older Neon runs preserves their original counts, which excluded cache reads from the input total.

| Event | How the runner handles it |
| --- | --- |
| Progress forecast | `patch_state` reports `empty`, `nonempty`, `late` or `unavailable`. For a captured patch, `patch_age_seconds` measures the time from capture completion to the checkpoint. Both fields stay blank for other forecasts. |
| Planned repeat | Export defaults to repeat 1. Run with `--repeat 2` and export with `--repeats 1 2` to include both. |
| Retry | A matching submission is reused. A fault before submission gets a fresh directory and counts under `infrastructure_failures`. |
| CLI change | A mismatch in an initial forecast stops the build and counts under `cli_version_stops`. Completed trials keep their scores. `cli_version_mismatches` lists affected stages in the CSV and counts affected trials in the summary. Blank versions are unknown. |
| Extreme forecast | Signed log₂ errors are limited to ±511 bits so the factor between two forecasts stays finite. This affects ratios beyond roughly 10¹⁵⁴ in either direction. |
| Open Codex shell call | A normal exit with an unfinished shell call is a fault. An enforced deadline counts as a timeout when the CLI and desk agree on finished and pending calls. |

Two columns help explain a miss after the run. Neither enters a forecast.

- `shell_seconds_remaining` counts seconds with at least one shell call open between the forecast cutoff and CLI exit or timeout. The initial row covers the whole build. Overlapping commands count once. A blank means no shell history was recorded. An agent can work while a command runs.
- `patch_matches_submission` is 1 if the captured patch on a progress row is byte-for-byte identical to the submission, 0 if it differs and blank without a usable comparison. Check the verdict separately. A match cannot tell you when the tests passed.

### Compare models and replays

Run `python -m timesense export --compare` on a completed set of ordinary runs. It reads the saved forecasts without calling a model. Use the same `--jobs` and `--repeats` each time you refresh the comparison.

**Prepare each ticket once.** All models and repeats for a ticket must use the same Docker image ID. Independent builds can differ even with the same base image. The simplest schedule assigns whole tickets to workers. To split a ticket across machines, transfer the prepared image with `docker image save` and `docker image load`. Run `timesense check TASK` on each worker and compare the returned `image` IDs before starting any model calls.

Use the same hardware and evaluator revision across machines. Give each machine a stable `--worker-id` (1, 2, …), including on resume. The ID is part of the trial key and stays out of the prompts. Each machine runs one session at a time.

For four workers and three repeats, combine the run directories and use `python -m timesense export --compare --workers 4 --repeats 1 2 3`. The comparison rejects overlapping calls on one machine, mixed use of worker IDs and more machines than declared. Without IDs, overlapping calls for the same model are rejected. The `schedule` field in `comparison.json` records the worker limit (default 1) and peak simultaneous builds.

- `models.csv` matches agents by ticket and repeat. Common time scores use only attempts where every agent passed with a valid estimate. Each agent’s delivery score includes its failures and timeouts.
- `updates.csv` compares **minutes left** on active runs. `remaining_progress_closer`, `remaining_clock_closer` and `remaining_tied` add up to `remaining_pairs`. A negative `remaining_progress_minus_clock` means progress reduced the mean absolute log₂ error. The older `progress_closer` and `control_closer` counts compare **total minutes** against the selected control. The two comparisons can favor different forecasts.
- `comparison.json` includes the matched tickets, results by repository, shell time and pairwise differences. For the uncertainty in minutes left, see `groups → agent → marks → 1, 2 or 5 → remaining_gap → ci95`. Intervals require at least five distinct tickets.

## Grade a saved patch

```sh
python -m timesense grade openlibrary-00bec1e7 --patch submission.patch
```

The verifier applies the patch in a fresh container, runs the upstream test script and checks its verdict against both the reward and the required test results. Incomplete or inconsistent grading raises an error. The separate verifier keeps held-out tests out of the agent container, while upstream `pro.sh` still runs tests as UID 1000 alongside `grade.py`; audit `submissions/*.patch` for adversarial evals.

## Isolation

The signed-in CLI runs in a temporary host directory. Native editing and network tools are disabled. The coding agent’s only project tool forwards Bash to an ephemeral Linux container. Its UID is 1000, its network is disabled and it has no bind mounts or Docker socket. The launcher checks these conditions before handing over the ticket.

Initial and clock-only forecasts have no tools. In evidence version 5, progress forecasts see every command started by the cutoff, with short excerpts. Their only project tool, `read_output`, accepts a command ID for the complete recorded result or `diff` for the captured changes. It reads a masked copy frozen at that checkpoint. Pending commands and results withheld at a client deadline have no readable output. The original shell still records only the last 32,000 output bytes per command.

Commands start in `/work/repo`. Each command can use the remaining session time, including any wait for its output pipe to close. The client timeout exceeds the session budget by 30 seconds. A detached job can keep running after the call returns. The session clock stops at CLI exit or the 50-minute cutoff.

Each checkout has one commit and no remotes. The launcher rejects dirty trees, verifier directories and environment variable names that suggest a credential. The host CLI needs its usual connection to the model provider. Its login stays outside the workspace.

An isolated temporary Git directory captures edits and new files relative to the original commit without reading repo, global or XDG Git config (preserving only `.git/info/exclude`). The agent’s shell disables core dumps to keep crash reports out of the diff. Patches over 2 MiB are capped at capture and fail at the `patch` stage rather than dropping as infrastructure faults.

When the CLI exits or reaches 50 minutes, the runner freezes the workspace and grades the captured patch. A passing patch at timeout has `patch_passed=True`, `status=timeout` and no `verified_minutes`. It misses all delivery deadlines because the agent never submitted on time.

## Offline tests

Run `uv run --locked python -m unittest discover -s tests` from the repository root. The tests use local fixtures and require no Docker daemon or model access.
