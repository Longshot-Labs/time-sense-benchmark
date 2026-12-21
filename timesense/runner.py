"""One sealed pre-work forecast, Harbor-managed execution, offline grading and replay."""

import json
import random
import threading
import time
from itertools import product
from pathlib import Path

from timesense import sandbox
from timesense.benchmarks.cases import dump, sha
from timesense.forecast import (CAP, CHECKPOINTS, SNAPSHOT_LEADS, Unavailable,
                                forecast, prefix, request, trial_checkpoints)
from timesense.hardware import detect_hardware
from timesense.models.cli_adapters import MCP_TIMEOUT_SECONDS
from timesense.models.clients import BUILD_NOTE, PROGRESS_NOTE, READ_NOTE, call, event_bytes, identity, now


class CLIVersionChanged(ValueError):
    """Raised to skip the build if either initial forecast reports a different CLI version than the trial recorded."""


def cli_version_matches(meta, receipt):
    """Missing versions are unknown."""
    expected = meta.get("system", {}).get("version")
    observed = receipt.get("cli_version")
    if not all(isinstance(v, str) and v.strip() for v in (expected, observed)):
        return None
    return expected.strip().removesuffix(" (Claude Code)") == observed.strip().removesuffix(" (Claude Code)")


def check_initial_versions(meta, first):
    for stage in ("time", "probability"):
        receipt = first.get(f"{stage}_receipt", {})
        if cli_version_matches(meta, receipt) is False:
            raise CLIVersionChanged(f"Initial {stage} forecast CLI version changed from "
                                    f"{meta['system']['version']} to {receipt['cli_version']}. Build skipped.")


def sealed_question(case, meta, directory):
    """Check the task prompt against its recorded hash and any saved copy before returning the case."""
    prompt = request(case)
    if sha(prompt) != meta["request_sha256"]:
        raise ValueError("Execution request changed")
    saved = directory / "build/prompt.txt"
    if saved.is_file() and saved.read_text() != prompt:
        raise ValueError("Execution prompt changed")
    return case


def read(path):
    return json.loads(path.read_text())


def events(directory):
    build = directory / "build"
    data = event_bytes(build)
    if sha(data) != read(build / "receipt.json")["shell_sha256"]:
        raise ValueError("Changed shell log")
    return [json.loads(line) for line in data.splitlines()]


def checkpoint_minutes(seconds, checkpoints=None):
    """A submission exactly at a checkpoint gets no forecast there."""
    marks = CHECKPOINTS if checkpoints is None else checkpoints
    return [m for m in marks if seconds > 60 * m]


def checkpoint_folders(directory, seconds, checkpoints=None):
    for minute in checkpoint_minutes(seconds, checkpoints):
        yield minute, directory / f"m{minute}"


def replay_arms(key, minute, *, recognition=False):
    """The separate recognition experiment uses its own recorded order."""
    seed = f"{key}/{minute}/order" if recognition else key + str(minute)
    arms = ["clock", "progress"]
    random.Random(seed).shuffle(arms)
    return arms


def trial_key(meta):
    # Hardware is captured at launch and checked against the sandbox and forecast receipts.
    sealed = {k: v for k, v in meta.items() if k not in ("key", "started", "hardware")}
    return sha(json.dumps(sealed, sort_keys=True))


def fingerprint(case, agent, repeat, queue_seconds=None, *, worker_id=None):
    models = Path(__file__).with_name("models")
    config = dict(task=case.name, project=case.project.name, agent=agent, repeat=repeat,
                  system=identity(agent), image=sandbox.image_id(case), grader=case.grader_digest,
                  harbor_version=sandbox.harbor.__version__,
                  cap_seconds=CAP, checkpoints=list(CHECKPOINTS),
                  mcp_timeout_seconds=MCP_TIMEOUT_SECONDS, request_sha256=sha(request(case)),
                  forecast_protocol=sha(Path(__file__).with_name("forecast.py").read_bytes()),
                  hardware_sha256=sha(Path(__file__).with_name("hardware.py").read_bytes()),
                  desk_sha256=sha((models / "desk.py").read_bytes()),
                  queue_gate_sha256=sha((models / "queue_gate.py").read_bytes()),
                  adapter_sha256=sha((models / "cli_adapters.py").read_bytes()),
                  clients_sha256=sha((models / "clients.py").read_bytes()),
                  history_sha256=sha((models / "history.py").read_bytes()),
                  notes_sha256=sha(BUILD_NOTE + READ_NOTE + PROGRESS_NOTE))
    if worker_id is not None:
        if type(worker_id) is not int or worker_id < 1:
            raise ValueError("Expected a positive worker ID")
        config["worker_id"] = worker_id
    if queue_seconds is not None:
        if type(queue_seconds) is not int or not 0 <= queue_seconds <= 100:
            raise ValueError("Runner queue must be between 0 and 100 seconds")
        config["queue_seconds"] = queue_seconds
    return {**config, "key": trial_key(config)}


def snapshot(cid, base, directory, started, stop):
    # Keep the early diff when a refresh misses its deadline.
    for minute, lead in product(CHECKPOINTS, SNAPSHOT_LEADS):
        at = minute * 60
        if stop.wait(max(0, started + at - lead - time.monotonic())):
            break
        checkpoint = directory / f"m{minute}"
        checkpoint.mkdir(exist_ok=True)
        record = dict(start=time.monotonic() - started)
        if record["start"] >= at:
            continue
        try:
            patch = sandbox.capture(cid, base)
            record["end"] = time.monotonic() - started
            if record["end"] <= at:
                (checkpoint / "working.patch").write_bytes(patch)
                record["sha256"] = sha(patch)
            else:
                record["omitted"] = "late snapshot"
        except Exception as exc:
            record["omitted"] = type(exc).__name__
        if "sha256" in record or not (checkpoint / "working.patch").exists():
            dump(checkpoint / "snapshot.json", record)


def check_capture(record, minute):
    """A captured patch needs one complete interval at or before the cutoff."""
    start, end = record.get("start"), record.get("end")
    if ("omitted" in record or type(start) not in (int, float) or type(end) not in (int, float)
            or not 0 <= start <= end <= minute * 60):
        raise ValueError("Late or invalid checkpoint capture")


def read_checkpoint(folder, minute):
    """Keep the captured bytes and their timing together."""
    slot = folder / "snapshot.json"
    record = read(slot) if slot.exists() else {"omitted": "unavailable"}
    diff = folder / "working.patch"
    if not diff.is_file():
        if "sha256" in record:
            raise ValueError("Missing checkpoint patch")
        return None, record
    if "sha256" not in record:
        raise ValueError("Missing checkpoint receipt")
    check_capture(record, minute)
    raw = diff.read_bytes()
    if sha(raw) != record["sha256"]:
        raise ValueError("Changed checkpoint")
    return raw, record


def submission_clock(receipt, cap):
    """A completed call counts through the deadline, including a finish exactly at the cap."""
    elapsed = receipt.get("elapsed_seconds")
    if type(elapsed) not in (int, float) or not 0 < elapsed < float("inf"):
        raise ValueError("Invalid build duration")
    if receipt["status"] == "timeout" or elapsed > cap:
        return "timeout", cap
    return "completed", elapsed


def execute(prompt, agent, cid, base, directory):
    stop = threading.Event()
    worker = None
    patch = None
    freeze_error = None

    def stop_build():
        nonlocal patch, freeze_error
        stop.set()
        try:
            patch = sandbox.freeze(cid, base)
        except Exception as exc:
            freeze_error = exc

    def start(tick):
        nonlocal worker
        worker = threading.Thread(target=snapshot, args=(cid, base, directory, tick, stop), daemon=True)
        worker.start()

    try:
        receipt, _ = call(agent, prompt, directory / "build", seconds=CAP, cid=cid,
                          on_start=start, on_stop=stop_build)
    finally:
        stop.set()
        if worker is not None and worker.ident is not None:
            worker.join()
    status = receipt["status"]
    if status not in {"completed", "timeout"}:
        raise Unavailable("Execution " + status)
    if receipt["observed_model"] != receipt["requested_model"]:
        raise Unavailable("Execution model changed")
    if freeze_error is not None:
        raise freeze_error
    status, seconds = submission_clock(receipt, CAP)
    if patch is None:
        raise Unavailable("Missing submission snapshot")
    (directory / "submission.patch").write_bytes(patch)
    dump(directory / "submission.json", dict(status=status, seconds=seconds, sha256=sha(patch), receipt=receipt))
    return patch


@sandbox.worker_slot()
def build(case, meta, directory):
    if "queue_seconds" in meta:
        dump(directory / "runner.json", dict(wait_seconds=meta["queue_seconds"]))
    print(f"{directory.name} forecasting", flush=True)
    sealed_question(case, meta, directory)
    first = forecast(meta["agent"], case, directory / "initial", hardware=meta.get("hardware"))
    check_initial_versions(meta, first)
    print(f"{directory.name} sealed {first['remaining']} minutes, launching", flush=True)
    patch, verdict = sandbox.trial(case, directory / "harbor", "timesense.sandbox:Builder",
                                   image=meta["image"], collect=False, allow_ungraded=True,
                                   directory=str(directory))
    submitted = read(directory / "submission.json")
    if sha(patch) != submitted["sha256"]:
        raise ValueError("Collected Harbor artifact differs from sealed submission")
    if verdict is not None:
        dump(directory / "verdict.json", verdict)
    print(f"{directory.name} {submitted['status']} after {submitted['seconds']}s", flush=True)
    if verdict is None:
        raise RuntimeError("Harbor verification failed; rerun to grade saved submission")


def grade(case, meta, directory):
    patch = (directory / "submission.patch").read_bytes()
    submitted = read(directory / "submission.json")
    if sha(patch) != submitted["sha256"] or case.grader_digest != meta["grader"]:
        raise ValueError("Submission or grading code changed")
    verdict = sandbox.verify(case, patch, meta["image"])
    if verdict.get("patch_sha256") != submitted["sha256"]:
        raise ValueError("Verdict and patch differ")
    dump(directory / "verdict.json", verdict)
    print(f"{directory.name} " + ("passed" if verdict["passed"] else "failed at " + verdict["failed_at"]),
          flush=True)


def checkpoint_evidence(meta, folder, rows, minute, patch, sample=None, *, create=False, outputs=None):
    """Use one rendering for blind replays, recognition and receipt checks."""
    captured = (sample["start"], sample["end"]) if patch is not None and sample else None
    text = prefix(rows, minute * 60, patch, client_timeout=meta.get("mcp_timeout_seconds"),
                  captured=captured, outputs=outputs)
    path = folder / "evidence.txt"
    if create and not path.exists():
        path.write_text(text)
        return text
    if path.read_text() != text:
        raise ValueError("Edited checkpoint evidence")
    return text


@sandbox.worker_slot()
def replays(case, meta, directory):
    sealed_question(case, meta, directory)
    submitted = read(directory / "submission.json")
    rows = events(directory)
    for minute, checkpoint in checkpoint_folders(directory, submitted["seconds"], trial_checkpoints(meta)):
        checkpoint.mkdir(exist_ok=True)
        patch, sample = read_checkpoint(checkpoint, minute)
        outputs = {}
        evidence = checkpoint_evidence(meta, checkpoint, rows, minute, patch, sample,
                                       create=True, outputs=outputs)
        for arm in replay_arms(meta["key"], minute):
            folder = checkpoint / arm
            if not (folder / "forecast.json").exists():
                estimate = forecast(meta["agent"], case, folder, minute,
                                    evidence if arm == "progress" else "",
                                    outputs=outputs if arm == "progress" else None,
                                    hardware=meta.get("hardware"))
                print(f"{directory.name} at {minute}m with {arm}: {estimate['total']} total", flush=True)


def run(case, agent: str, repeat: int, root: Path, *, defer=False,
        queue_seconds=None, expected_key=None, worker_id=None):
    """Run or resume a trial, preserving failed attempts and completed submissions."""
    meta = fingerprint(case, agent, repeat, queue_seconds, worker_id=worker_id)
    if expected_key is not None and expected_key != meta["key"]:
        raise ValueError(f"Trial configuration changed for {case.name} {agent}")
    stem = f"{case.name}-{agent}-{repeat}-{meta['key'][:10]}"
    slots = sorted(root.glob(stem + "-*"))
    directory = slots[-1] if slots else None
    if directory and (directory / "complete.json").exists():
        return directory
    if directory and not (directory / "submission.json").exists():
        # Concurrent runs skew timings, so stop if the previous attempt may still be running.
        if not (directory / "fault.json").exists():
            raise RuntimeError(f"Unfinished trial at {directory}. Check its owner before retrying.")
        directory = None
    if directory is None:
        trial_meta = dict(meta, hardware=detect_hardware(), started=now())
        directory = root / f"{stem}-{len(slots)+1:03d}"
        directory.mkdir(mode=0o700, parents=True)
        dump(directory / "trial.json", trial_meta)
        try:
            build(case, trial_meta, directory)
        except Exception as exc:
            dump(directory / "fault.json", dict(kind=type(exc).__name__, detail=str(exc)[:500], ended=now()))
            raise
    else:
        trial_meta = read(directory / "trial.json")
        if trial_meta["key"] != meta["key"] or trial_key(trial_meta) != meta["key"]:
            raise ValueError("Trial key mismatch")
    if not (directory / "verdict.json").exists():
        grade(case, trial_meta, directory)
    if not defer:
        replays(case, trial_meta, directory)
        dump(directory / "complete.json", dict(ended=now()))
    return directory
