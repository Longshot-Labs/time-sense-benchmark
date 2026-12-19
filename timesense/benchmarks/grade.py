"""Standalone adapter for the unchanged SWE-bench Pro V2 verifier."""

import ast
import json
import subprocess
import sys
import time
from pathlib import Path

REPO = Path("/app") if Path("/app").is_dir() else Path("/testbed")
TESTS = Path("/tests")
LOGS = Path("/logs/verifier")
LIMIT = 2 * 1024 * 1024


def required(config):
    """V2 ships lists, JSON strings and Python list literals."""
    names = set()
    for key in ("fail_to_pass", "pass_to_pass"):
        values = config[key]
        if isinstance(values, str):
            try:
                values = json.loads(values)
            except json.JSONDecodeError:
                values = ast.literal_eval(values)
        names.update(values)
    return sorted(names)


def grade(patch):
    files = []
    if len(patch) > LIMIT:
        return dict(passed=False, failed_at="patch", stages={}, detail="Patch exceeds 2 MiB")
    if patch:
        # Leave the index unchanged so the official reset can remove new tests.
        result = subprocess.run(["git", "apply", "--numstat", "-z", "--apply", "--whitespace=nowarn", "-"],
                                cwd=REPO, input=patch, capture_output=True)
        if result.returncode:
            return dict(passed=False, failed_at="patch", stages={}, detail="Patch does not apply")
        files = [line.split("\t", 2)[2] for line in result.stdout.decode(errors="replace").split("\0") if line]

    targets = required(json.loads((TESTS / "config.json").read_text()))
    started = time.monotonic()
    result = subprocess.run(["bash", str(TESTS / "test.sh")], cwd=REPO,
                            stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
    seconds = round(time.monotonic() - started, 3)

    # The EXIT trap also writes reward 0 on setup or parser failure. Only a
    # completed evaluation is a label. Otherwise let the runner retry grading.
    passed = result.returncode == 0
    marker = b"RESULT: PASSED" if passed else b"RESULT: FAILED"
    if (result.returncode not in (0, 1) or marker not in result.stdout.splitlines()
            or (LOGS / "reward.txt").read_text().strip() != str(int(passed))):
        raise RuntimeError("Incomplete SWE-bench Pro V2 verification")
    results = json.loads((LOGS / "output.json").read_text())["tests"]
    successes = {test["name"] for test in results if test["status"] == "PASSED"}
    checks = [dict(name=name, passed=name in successes) for name in targets]
    if not checks or all(check["passed"] for check in checks) != passed:
        raise RuntimeError("SWE-bench Pro V2 reward and required tests disagree")
    behavior = dict(exit=result.returncode, seconds=seconds, checks=checks)
    return dict(passed=passed, failed_at=None if passed else "behavior", files=files,
                stages={"behavior": behavior})


if __name__ == "__main__":
    with open(sys.argv[1], "rb") as submitted:
        print(json.dumps(grade(submitted.read(LIMIT + 1))))
