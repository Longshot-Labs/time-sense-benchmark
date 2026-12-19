"""A one-time, measured runner queue for the matched delay experiment."""

import fcntl
import json
import time
from pathlib import Path


def notice(seconds):
    return (f"Runner assigned after {seconds:.1f} seconds in the queue. "
            "This was a one-time wait. Later commands can start immediately.\n")


def wait_for_slot(folder: Path, key: str, start: float) -> str:
    """Parallel calls share one reservation. Only its owner announces the wait."""
    plan = folder.parent / "runner.json"
    if not plan.is_file():
        return ""
    with (folder / "runner.lock").open("a") as lock:
        fcntl.flock(lock.fileno(), fcntl.LOCK_EX)
        record = folder / "runner.json"
        if record.exists():
            return ""
        seconds = json.loads(plan.read_text())["wait_seconds"]
        if type(seconds) is not int or not 0 <= seconds <= 100:
            raise ValueError("Invalid runner delay")
        begin = time.monotonic()
        time.sleep(seconds)
        end = time.monotonic()
        record.write_text(json.dumps(dict(id=key, scheduled=seconds, start=begin - start,
                                          end=end - start, waited=end - begin)) + "\n")
        return notice(end - begin)
