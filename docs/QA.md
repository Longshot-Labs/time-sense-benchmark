# Review a Time Sense run

Pick one row in `forecasts.csv` and open the directory named by its `id` under [the jobs directory](RUNNING.md#run-and-export). Use the saved verifier verdict. Keep the run private, including commands, diffs and client logs.

## Reconstruct the timeline

| Check | Evidence in the run directory |
| --- | --- |
| Same ticket | Compare `build/prompt.txt` with the request inside both `initial/` prompts. Check the model, CLI version and requested effort against `trial.json`. |
| Blind worker | Both initial calls must end before the build starts. The worker gets the ticket in a fresh session without either prediction. Check `sandbox.json` and the tools actually used in `build/private/`. |
| Build time | Compare `build/receipt.json` with `submission.json`. When present, `shell_sha256` covers the entire `build/events.jsonl`, including commands after the final checkpoint. Count CLI launch through exit, including local checks. Exclude queueing before launch, grading and offline forecasts. |
| Verdict | Match the submitted patch hash to the one in `verdict.json`. Check the outcome against the required tests. For a timeout, the verifier grades the frozen patch. Even if it passes, the worker missed the deadline. |

## Replay a cutoff by hand

Use `m1/` only if the build exceeded 60 seconds, `m2/` only if it exceeded 120 and `m5/` only if it exceeded 300. Earlier `(2, 5)` trials keep only `m2/` and `m5/`. An early snapshot can exist even when the worker submitted before the cutoff.

1. Read the clock and progress prompts. Both get the same elapsed time. Only progress gets `evidence.txt`. Neither gets the original prediction, final duration or verdict. Each probability call can see its own preceding time estimate.
2. Pair starts and finishes by ID in `build/events.jsonl`. The replay numbers commands in start order. A command starting at 119.6 seconds and ending at 121.1 belongs in the two-minute history as pending. Its result must be absent from both the preview and `progress/*/private/outputs.json`. Check actual lookups in `progress/*/events.jsonl`, including retries. For a partial read, apply `offset` and `limit` to the masked result in characters, starting at zero. Older requests use `ID:offset`. If the receipt has a `replay_inline_limit`, a longer reply with no requested limit returns 8,000 characters and the next offset. Follow that offset in the masked text, excluding the continuation message.
3. Compare the client log with the shell record. A client can save a result to a file and open only a few lines. Separate what the shell returned, what the worker opened and what the replay read. Flag any extra information that could change the estimate.
4. Check the capture interval in `snapshot.json`. A usable `working.patch` must finish by the cutoff. Distinguish an empty diff from an unavailable one.

## Explain a miss

Compare both estimates with `observed_seconds / 60 - at` on passing runs. If the patch already matched the submission, use `shell_seconds_remaining` and the command log to identify compilation, test retries or other work. Commands can overlap the agent’s own work.

A pass at 301 seconds misses the five-minute deadline and meets the 15- and 50-minute deadlines. Failures and timeouts retain elapsed seconds, leave `verified_minutes` blank and miss all three.

For each question, start with the original directory and follow numbered retries in order. Stop at the first `parsed.json`, even if it records an invalid answer. Compare its value and receipt with `answer.txt`, `receipt.json` and `forecast.json`.

An invalid time leaves the error blank. Scoring substitutes 0.5 for a missing probability. A transport failure before submission needs its own record.

Report `case ID · model · expected → observed · file and timestamp`. Mark a check unverified if its evidence is missing. Preserve the original run when reproducing a fault.
