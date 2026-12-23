# Time Sense on SWE-bench Pro V2

[Browse 602 offline-compatible tickets](cases.csv) from [Scale AI’s 642-task release](https://github.com/scaleapi/SWE-bench_Pro-os/tree/66f92766bba642462d4bbe5479e83f91f9211862/v2). Each row links the original instruction to a short Time Sense ID, an upstream instance ID and a checksum of the task files.

The catalog covers 11 repositories. The [exclusion list](../../timesense/benchmarks/catalog.py) identifies 40 tasks that cannot run offline as UID 1000 (including 25 Go tasks whose reference patches require downloading modules absent from the upstream image cache). Fetch still verifies the checksums for all 642 tasks. The tickets are public, so models may have seen them before.

## Select a ticket

[Prepare and check a ticket](../../docs/RUNNING.md#prepare-and-check-a-ticket) before using a model. To regenerate the catalog from the verified checkout in `jobs/swe-pro-src`, run `uv run --locked python -m timesense.benchmarks.catalog`.

Prepare builds one task image from its upstream Dockerfile. Every image uses ripgrep 16.0.0 for `rg`. If the task has no `ruff` on its `PATH`, the shell falls back to Ruff 0.17.7. Rerun `prepare` to update an existing image.

The solver sees the original instruction and a writable checkout with a single commit. Hidden tests and the reference stay on the host. Check runs the unmodified V2 tests in fresh containers, first with an empty patch and then with the reference. To grade another patch, use `grade openlibrary-00bec1e7 --patch path/to/submission.patch`.

## Protocol differences

Each [sandbox](../../timesense/sandbox.py) has 2 CPUs, 4608 MiB of memory and a 2 MiB patch limit. Like Scale’s [locked protocol](https://github.com/scaleapi/SWE-bench_Pro-os/blob/66f92766bba642462d4bbe5479e83f91f9211862/v2/README.md#the-locked-protocol), we grade the patch present at 50 minutes. Time Sense also records whether the agent submitted on time. A timeout can have a passing patch and still miss the delivery deadline.

The solver and verifier run offline. A verifier that needs a download or exceeds the 1,100-second verification limit can still block a task. Record any blocked IDs alongside the [exported scores](../../docs/RUNNING.md#read-the-export). The reference check measures whether the original solution passes. Report model success rates separately.
