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


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="action", required=True)
    commands.add_parser("list").add_argument("--hard", action="store_true", help="Show only HARD-51")
    commands.add_parser("fetch", help="Fetch and verify the pinned upstream tasks")
    export = commands.add_parser("export")
    export.add_argument("--compare", action="store_true", help="Compare models and paired replay forecasts")
    export.add_argument("--workers", type=int, default=1, help="Independent build workers for --compare (default: 1)")
    export.add_argument("--jobs", type=Path, default=sandbox.JOBS / "runs")
    export.add_argument("--repeats", type=int, nargs="+", default=[1], help="Planned repeat IDs (default: 1)")
    for name in ("show", "prepare", "check", "grade", "harbor", "run"):
        cmd = commands.add_parser(name)
        cmd.add_argument("task")
        if name == "prepare":
            cmd.add_argument("--prefetch-go", action="store_true", help="Cache reference Go dependency versions")
        if name == "grade":
            cmd.add_argument("--patch", type=Path, required=True)
        if name == "harbor":
            cmd.add_argument("output", type=Path, help="Directory to materialize a standalone Harbor task")
            cmd.add_argument("--with-solution", action="store_true", help="Include oracle solution/ directory")
        if name == "run":
            cmd.add_argument("agent", choices=MODELS)
            cmd.add_argument("--repeat", type=int, default=1)
            cmd.add_argument("--worker-id", type=int, help="Stable positive number for this machine during the study")
            cmd.add_argument("--jobs", type=Path, default=sandbox.JOBS / "runs")
    args = parser.parse_args()
    os.umask(0o077)

    cases = registry()
    if args.action == "list":
        for name, case in cases.items():
            if not args.hard or case.spec["hard"] == "1":
                print(name)
    elif args.action == "fetch":
        catalog.fetch()
        print(f"Verified {len(cases)} tasks at {catalog.REVISION}")
    elif args.action == "export":
        if args.workers < 1 or (args.workers != 1 and not args.compare):
            parser.error("--workers requires --compare and a positive worker count")
        scores = export_runs(args.jobs, cases, repeats=args.repeats, compare=args.compare, workers=args.workers)
        print(json.dumps(scores, indent=2))
    else:
        if args.task not in cases:
            parser.error("Unknown task. Run python -m timesense list for case IDs.")
        case = cases[args.task]
        if args.action == "show":
            print(request(case))
        elif args.action == "prepare":
            with sandbox.worker_slot():
                case.build(prefetch_go=args.prefetch_go)
        elif args.action == "check":
            print(json.dumps(sandbox.check(case, sandbox.image_id(case)), indent=2))
        elif args.action == "grade":
            print(json.dumps(sandbox.verify(case, args.patch.read_bytes()), indent=2))
        elif args.action == "harbor":
            print(sandbox.materialize(case, args.output, solution=case.reference() if args.with_solution else None))
        else:
            if args.worker_id is not None and args.worker_id < 1:
                parser.error("--worker-id must be a positive number")
            meta = runner.fingerprint(case, args.agent, args.repeat, worker_id=args.worker_id)
            slot = f"{case.name}-{args.agent}-{args.repeat}"
            for submission in args.jobs.glob(f"{slot}-*/submission.json"):
                if runner.read(submission.with_name("trial.json"))["key"] != meta["key"]:
                    parser.error(f"{slot} already has a submission under a different configuration. "
                                 "Resume with the original configuration or use a separate --jobs directory.")
            sandbox.check(case, meta["image"], reuse=True)
            print(runner.run(case, args.agent, args.repeat, args.jobs,
                             expected_key=meta["key"], worker_id=args.worker_id))


if __name__ == "__main__":
    main()
