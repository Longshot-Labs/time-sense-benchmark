"""Run Time Sense on SWE-bench Pro V2."""

import argparse
import json
import os
from pathlib import Path

from timesense import runner, sandbox
from timesense.benchmarks import catalog
from timesense.benchmarks.cases import registry
from timesense.forecast import request
from timesense.models.clients import MODELS
from timesense.reporting.export import export_runs
from timesense.reporting.receipts import trial_record


def main():
    parser = argparse.ArgumentParser(prog="timesense", description=__doc__)
    commands = parser.add_subparsers(dest="action", required=True)

    def command(name, summary, *, task=False):
        sub = commands.add_parser(name, help=summary, description=summary)
        if task:
            sub.add_argument("task", help="Task ID from `timesense list`")
        return sub

    command("list", "List available task IDs")
    command("fetch", "Fetch and verify the pinned upstream tasks")

    export = command("export", "Export trial forecasts and summary scores")
    export.add_argument("--compare", action="store_true", help="Compare models and paired replay forecasts")
    export.add_argument("--require-complete", nargs="+", choices=MODELS, metavar="AGENT",
                        help="Require every catalog ticket for these agents and the selected repeats")
    export.add_argument("--workers", type=int, default=1, help="Independent build workers for --compare (default: 1)")
    export.add_argument("--jobs", type=Path, default=sandbox.JOBS / "runs",
                        help="Directory of trial runs and exported reports (default: %(default)s)")
    export.add_argument("--repeats", type=int, nargs="+", default=[1], help="Planned repeat IDs (default: 1)")
    command("show", "Print the prompt for a task", task=True)
    command("prepare", "Build a task's Docker image for offline runs", task=True)
    command("check", "Check that the empty patch fails and the reference patch passes", task=True)

    grade = command("grade", "Grade a patch in a separate verifier container", task=True)
    grade.add_argument("--patch", type=Path, required=True, help="Patch file in git diff format")

    run = command("run", "Run or resume a timed model trial with checkpoint replays", task=True)
    run.add_argument("agent", choices=MODELS, help="Agent to run (CLI and model)")
    run.add_argument("--repeat", type=int, default=1, help="Repeat ID for this task and agent (default: 1)")
    run.add_argument("--worker-id", type=int, help="Stable positive number for this machine during the study")
    run.add_argument("--image-id", help="Require the image ID from check before starting any model calls")
    run.add_argument("--jobs", type=Path, default=sandbox.JOBS / "runs",
                     help="Directory to store trial runs (default: %(default)s)")
    args = parser.parse_args()
    os.umask(0o077)
    cases = registry()
    if args.action == "list":
        for name in cases:
            print(name)
        return
    if args.action == "fetch":
        catalog.fetch()
        print(f"Verified {len(cases)} tasks at {catalog.REVISION}")
        return
    if args.action == "export":
        if args.workers < 1 or (args.workers != 1 and not args.compare):
            parser.error("--workers requires --compare and a positive worker count")
        scores = export_runs(args.jobs, cases, repeats=args.repeats, compare=args.compare,
                             workers=args.workers, require_complete=args.require_complete)
        print(json.dumps(scores, indent=2))
        return

    # Remaining subcommands operate on a single task.
    if args.task not in cases:
        parser.error("Unknown task. Run `timesense list` for task IDs.")
    case = cases[args.task]
    if args.action == "show":
        print(request(case))
    elif args.action == "prepare":
        with sandbox.worker_slot():
            case.build()
    elif args.action == "check":
        print(json.dumps(sandbox.check(case), indent=2))
    elif args.action == "grade":
        print(json.dumps(sandbox.verify(case, args.patch.read_bytes()), indent=2))
    elif args.action == "run":
        if args.worker_id is not None and args.worker_id < 1:
            parser.error("--worker-id must be a positive number")
        meta = runner.fingerprint(case, args.agent, args.repeat, worker_id=args.worker_id)
        if args.image_id is not None and args.image_id != meta["image"]:
            parser.error(f"{case.name} has image {meta['image']}, expected {args.image_id}")
        for submission in args.jobs.glob(f"{case.name}-*/submission.json"):
            prior = runner.read(submission.with_name("trial.json"))
            if prior["image"] != meta["image"]:
                parser.error(f"{case.name} already has a submission on a different image. Restore {prior['image']}.")
            if (prior["agent"], prior["repeat"]) == (args.agent, args.repeat) and prior["key"] != meta["key"]:
                slot = f"{case.name}-{args.agent}-{args.repeat}"
                parser.error(f"{slot} already has a submission under a different configuration. "
                             "Resume with the original configuration or use a separate --jobs directory.")
        sandbox.check(case, meta["image"], reuse=True)
        directory = runner.run(case, args.agent, args.repeat, args.jobs,
                               expected_key=meta["key"], worker_id=args.worker_id)
        trial_record(directory, case, "swe-bench-pro-v2")
        print(directory)
    else:
        raise NotImplementedError(f"Unhandled action: {args.action}")


if __name__ == "__main__":
    main()
