# Time Sense on SWE-bench Pro V2

[Browse 627 tickets](cases.csv) from [Scale AI’s 642-task release](https://github.com/scaleapi/SWE-bench_Pro-os/tree/66f92766bba642462d4bbe5479e83f91f9211862/v2). Each row links the original instruction to a short Time Sense ID, an upstream instance ID and a checksum of the task files.

The catalog covers 11 repositories and all 51 HARD-51 cases. The [exclusion list](../../timesense/benchmarks/catalog.py) identifies 15 tasks that cannot run offline as UID 1000. Fetch still verifies the checksums for all 642 tasks. The tickets are public, so models may have seen them before.

## Select a ticket

[Prepare and check a ticket](../../docs/RUNNING.md#prepare-and-check-a-ticket) before using a model. Use `uv run --locked python -m timesense list --hard` to show only rows marked `hard=1`. To regenerate the catalog from the verified checkout in `jobs/swe-pro-src`, run `uv run --locked python -m timesense.benchmarks.catalog`.

Prepare builds one task image from its upstream Dockerfile. Every image uses ripgrep 16.0.0 for `rg`. If the task has no `ruff` on its `PATH`, the shell falls back to Ruff 0.17.7. Rerun `prepare` to update an existing image.

The solver sees the original instruction and a writable checkout with a single commit. Hidden tests and the reference stay on the host. Check runs the unmodified V2 tests in fresh containers, first with an empty patch and then with the reference. To grade another patch, use `grade openlibrary-00bec1e7 --patch path/to/submission.patch`.

### Go tasks with missing modules

Some reference patches introduce dependencies missing from the upstream image. For example, Flipt needs new OpenTelemetry packages. To opt into downloading pinned public modules during setup, use the following commands.

```sh
uv run --locked python -m timesense prepare flipt-2ca5dfb3 --prefetch-go
uv run --locked python -m timesense check flipt-2ca5dfb3
```

This passes only module names and versions from the reference dependency changes to Go’s public proxy. The solver can see the installed packages, which may hint at the solution. Record this option with your run or omit it for strict comparisons. Both solver and verifier stay offline.

## Protocol differences

Each [sandbox](../../timesense/sandbox.py) has 2 CPUs, 4608 MiB of memory and a 2 MiB patch limit. Like Scale’s [locked protocol](https://github.com/scaleapi/SWE-bench_Pro-os/blob/66f92766bba642462d4bbe5479e83f91f9211862/v2/README.md#the-locked-protocol), we grade the patch present at 50 minutes. Time Sense also records whether the agent submitted on time. A timeout can have a passing patch and still miss the delivery deadline.

The solver and verifier run offline. A verifier that needs a download or exceeds the 1,100-second verification limit can still block a task. Record any blocked IDs alongside the [exported scores](../../docs/RUNNING.md#read-the-export). The reference check measures whether the original solution passes. Report model success rates separately.
