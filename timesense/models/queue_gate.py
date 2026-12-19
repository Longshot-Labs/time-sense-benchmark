"""A one-time, measured runner queue for the matched delay experiment."""

import fcntl
import json
import re
import time
from pathlib import Path


def mask_budget(text):
    """Hide the desk's remaining session budget when a command lists processes."""
    # A narrow terminal may truncate the listing right after the duration.
    return re.sub(r"(\btimeout[\s\x00]+-k[\s\x00]+2[\s\x00]+)\d+\.\d{3}\b", r"\1[hidden]", text)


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
