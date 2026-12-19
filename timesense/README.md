# Follow one attempt

Start with [`run()` in runner.py](runner.py). It resumes a sealed submission at grading or replay. A completed attempt returns immediately.

| Step | Where to look | What to check |
| --- | --- | --- |
| 1. Prepare | [cases.py](benchmarks/cases.py), [verifier.py](verifier.py) | The empty patch fails and the reference passes in separate containers. |
| 2. Forecast | [forecast.py](forecast.py) | The time estimate is saved before the model sees the delivery deadlines. |
| 3. Build | [clients.py](models/clients.py), [desk.py](models/desk.py), [sandbox.py](sandbox.py) | A fresh session gets the ticket. The clock includes local tests and stops at CLI exit or 45 minutes. |
| 4. Grade | [grade.py](benchmarks/grade.py) | The verifier runs on the submitted patch in a clean checkout, outside the clock. |
| 5. Replay | [runner.py](runner.py), [history.py](models/history.py) | At one, two and five minutes, compare a clock-only forecast with one that also gets the recorded progress. Only active runs qualify. |
| 6. Score | [receipts.py](reporting/receipts.py), [export.py](reporting/export.py), [scoring.py](scoring.py) | Time error uses passes. Delivery scores include every scored attempt. |

An estimate of ten minutes for a passing five-minute run is off by a factor of two. For replays, compare the predicted **minutes left** with the time from that cutoff to submission. In the optional comparison tables, a negative `remaining_progress_minus_clock` means progress reduced the error. The older `progress_minus_clock` compares total times.

## Other entry points

- [Run a ticket](../docs/RUNNING.md) or [inspect a trace](../docs/QA.md). [`__main__.py`](__main__.py) defines the CLI.
- [catalog.py](benchmarks/catalog.py) verifies the pinned tasks. [cli_adapters.py](models/cli_adapters.py) handles provider-specific sessions.
- [timing.py](reporting/timing.py) checks concurrency and counts overlapping shell intervals once. [tables.py](reporting/tables.py) writes comparison tables.
- [experiments/](experiments/) contains calibration and sensitivity checks, explicit judgments of the original estimate and the controlled delay study. Its [queue gate](models/queue_gate.py) applies a single delay to the worker’s shell.
