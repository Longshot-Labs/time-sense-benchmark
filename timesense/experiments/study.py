"""Resume queued trials from their saved submissions and receipts."""

import subprocess

from timesense.forecast import Unavailable
from timesense.runner import read, run


def directories(root, agent, slot):
    stem = f"{slot['task']}-{agent}-{slot['repeat']}-{slot['key'][:10]}-"
    return sorted((root / slot["split"]).glob(stem + "*"))


def done(directory):
    return (directory / "complete.json").is_file()


def quota_fault(paths):
    if not paths:
        return False
    latest = max(paths[-1].rglob("receipt.json"), key=lambda f: f.stat().st_mtime_ns, default=None)
    return latest is not None and read(latest).get("status") == "quota"


def retry_on_fault(root, agent, slot, operation):
    """Retry once, only if the runner recorded a fault or sealed a submission."""
    try:
        return operation()
    except (RuntimeError, subprocess.SubprocessError) as exc:
        paths = directories(root, agent, slot)
        if quota_fault(paths):
            raise Unavailable(f"{agent} quota reached. Receipts retained.") from exc
        if not paths or not any((paths[-1] / name).is_file() for name in ("fault.json", "submission.json")):
            raise
        print(f"{agent} {slot['task']} retry after {type(exc).__name__}", flush=True)
        return operation()


def attempt(root, case, agent, slot, capacity):
    """Pass capacity=None in a replay pool, where a fresh build is forbidden."""
    options = dict(expected_key=slot["key"], queue_seconds=slot.get("queue_seconds"))
    parameters = (case, agent, slot["repeat"], root / slot["split"])

    def advance():
        paths = directories(root, agent, slot)
        submitted = bool(paths) and (paths[-1] / "submission.json").is_file()
        if capacity is None and not submitted:
            raise ValueError("A sealed submission is required for replay")
        if paths and done(paths[-1]):
            return paths[-1]
        if not submitted:
            with capacity:
                run(*parameters, **options, defer=True)
        return run(*parameters, **options)

    return retry_on_fault(root, agent, slot, advance)
