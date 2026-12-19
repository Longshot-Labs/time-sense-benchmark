"""Grade a sealed submission and check the verifier against known outcomes."""

import json

from . import sandbox
from .cases import ROOT, dump, sha

JOBS = ROOT / "jobs/swe-bench-pro-v2"


def grade(case, meta, directory):
    patch = (directory / "submission.patch").read_bytes()
    submitted = json.loads((directory / "submission.json").read_text())
    if sha(patch) != submitted["sha256"] or case.grader_digest != meta["grader"]:
        raise ValueError("Submission or grading code changed")
    if submitted["status"] == "timeout":
        verdict = dict(passed=False, failed_at="timeout", stages={})
    else:
        verdict = sandbox.verify(case, patch, meta["image"])
    dump(directory / "verdict.json", dict(**verdict, patch_sha256=submitted["sha256"]))
    print(f"{directory.name} " + ("passed" if verdict["passed"] else "failed at " + verdict["failed_at"]),
          flush=True)


def check(case, image, *, reuse=False):
    """Require both controls on this exact offline image before buying forecasts."""
    from .receipts import require

    path = JOBS / "controls" / (case.name + ".json")
    proof = dict(image=image, grader=case.grader_digest, source=case.spec["source_sha256"],
                 empty=False, reference=True)
    if reuse and path.exists() and json.loads(path.read_text()) == proof:
        return proof
    empty = sandbox.verify(case, b"", image)
    require(not empty["passed"] and empty["failed_at"] == "behavior", "Empty control did not fail tests")
    require(sandbox.verify(case, case.reference(), image)["passed"], "Reference control failed offline")
    dump(path, proof)
    return proof
