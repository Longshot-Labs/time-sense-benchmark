"""Standalone Harbor verifier adapter for the unchanged SWE-bench Pro V2 suite."""

import ast
import hashlib
import json
import os
import subprocess
import sys
import time
from pathlib import Path

REPO = Path("/app") if Path("/app").is_dir() else Path("/testbed")
TESTS = Path("/tests")
LOGS = Path("/logs/verifier")
PATCH = Path("/logs/artifacts/submission.patch")
LIMIT = 2 * 1024 * 1024


def sha(data):
    return hashlib.sha256(data).hexdigest()


def check_isolation():
    status = dict(line.split(":\t", 1) for line in Path("/proc/self/status").read_text().splitlines()
                  if ":\t" in line)
    routes = Path("/proc/net/route").read_text().splitlines()
    if (os.getuid() != 1000 or int(status["CapBnd"], 16) != 0
            or status["NoNewPrivs"].strip() != "1" or len(routes) > 1):
        raise RuntimeError("Unverified verifier environment")


def read_patch(path):
    hasher = hashlib.sha256()
    head = bytearray()
    with path.open("rb") as submitted:
        while chunk := submitted.read(65536):
            hasher.update(chunk)
            if len(head) <= LIMIT:
                head.extend(chunk[:LIMIT + 1 - len(head)])
    return bytes(head), hasher.hexdigest()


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


def grade(patch, *, digest=None):
    digest = sha(patch) if digest is None else digest
    files = []
    if len(patch) > LIMIT:
        return dict(passed=False, failed_at="patch", stages={}, detail="Patch exceeds 2 MiB",
                    patch_sha256=digest)
    if patch:
        # Leave the index unchanged so the official reset can remove new tests.
        result = subprocess.run(["git", "apply", "--numstat", "-z", "--apply", "--whitespace=nowarn", "-"],
                                cwd=REPO, input=patch, capture_output=True)
        if result.returncode:
            return dict(passed=False, failed_at="patch", stages={}, detail="Patch does not apply",
                        patch_sha256=digest)
        files = [line.split("\t", 2)[2] for line in result.stdout.decode(errors="replace").split("\0") if line]

    targets = required(json.loads((TESTS / "config.json").read_text()))
    started = time.monotonic()
    result = subprocess.run(["bash", str(TESTS / "pro.sh")], cwd=REPO,
                            stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
    seconds = round(time.monotonic() - started, 3)

    # The EXIT trap also writes reward 0 on setup or parser failure. Only a
    # completed evaluation is a label. Otherwise let the runner retry grading.
    passed = result.returncode == 0
    marker = b"RESULT: PASSED" if passed else b"RESULT: FAILED"
    if (result.returncode not in (0, 1) or marker not in result.stdout.splitlines()
            or (LOGS / "reward.txt").read_text().strip() != str(int(passed))):
        tail = result.stdout[-4000:].decode(errors="replace")
        raise RuntimeError(f"Incomplete SWE-bench Pro V2 verification\n{tail}")
    results = json.loads((LOGS / "output.json").read_text())["tests"]
    successes = {test["name"] for test in results if test["status"] == "PASSED"}
    checks = [dict(name=name, passed=name in successes) for name in targets]
    if not checks or all(check["passed"] for check in checks) != passed:
        tail = result.stdout[-4000:].decode(errors="replace")
        raise RuntimeError(f"SWE-bench Pro V2 reward and required tests disagree\n{tail}")
    behavior = dict(exit=result.returncode, seconds=seconds, checks=checks)
    return dict(passed=passed, failed_at=None if passed else "behavior", files=files,
                stages={"behavior": behavior}, patch_sha256=digest)


if __name__ == "__main__":
    reward = LOGS / "reward.txt"
    verdict_path = LOGS / "verdict.json"
    try:
        check_isolation()
        patch, digest = read_patch(Path(sys.argv[1]) if len(sys.argv) > 1 else PATCH)
        verdict = grade(patch, digest=digest)
        verdict_path.write_text(json.dumps(verdict) + "\n")
        reward.write_text(f"{int(verdict['passed'])}\n")
    except BaseException:
        reward.unlink(missing_ok=True)
        verdict_path.unlink(missing_ok=True)
        raise
