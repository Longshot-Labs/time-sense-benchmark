"""One sealed pre-work forecast, Harbor-managed execution, offline grading and replay."""

import json
import random
import re
import threading
import time
from pathlib import Path
from tempfile import TemporaryDirectory

from timesense import sandbox
from timesense.benchmarks import catalog
from timesense.benchmarks.cases import dump, sha
from timesense.forecast import CAP, CHECKPOINTS, SNAPSHOT_LEADS, Unavailable, forecast, prefix, request
from timesense.hardware import detect_hardware
from timesense.models.cli_adapters import MCP_TIMEOUT_SECONDS, QUOTA
from timesense.models.clients import BUILD_NOTE, PROGRESS_NOTE, READ_NOTE, call, event_bytes, identity, now

CAPACITY_STALL = re.compile(r"at capacity|overloaded", re.I)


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


def checkpoint_minutes(seconds):
    """A submission exactly at a checkpoint gets no forecast there."""
    return [m for m in CHECKPOINTS if seconds > 60 * m]


def checkpoint_folders(directory, seconds):
    for minute in checkpoint_minutes(seconds):
        yield minute, directory / f"m{minute}"


def replay_arms(key, minute):
    arms = ["clock", "progress"]
    random.Random(key + str(minute)).shuffle(arms)
    return arms


def trial_key(meta):
    # Hardware is captured at launch and checked against the sandbox and forecast receipts.
    sealed = {k: v for k, v in meta.items() if k not in ("key", "started", "hardware")}
    return sha(json.dumps(sealed, sort_keys=True))


def execution_protocol():
    """A change to the clock, sandbox or capture scripts starts a new trial."""
    suite = catalog.SUITE
    files = (Path(__file__), Path(sandbox.__file__), suite / "attest.sh", suite / "capture.sh",
             suite / "docker-compose.yaml")
    return catalog.digest({p.name: sha(p.read_bytes()) for p in files})


def fingerprint(case, agent, repeat, *, worker_id=None):
    models = Path(__file__).with_name("models")
    config = dict(task=case.name, project=case.project.name, agent=agent, repeat=repeat,
                  system=identity(agent), image=sandbox.image_id(case), grader=case.grader_digest,
                  harbor_version=sandbox.harbor.__version__,
                  cap_seconds=CAP, checkpoints=list(CHECKPOINTS),
                  mcp_timeout_seconds=MCP_TIMEOUT_SECONDS, request_sha256=sha(request(case)),
                  execution_protocol=execution_protocol(),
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
    return {**config, "key": trial_key(config)}


def snapshot(cid, base, directory, started, stop):
    # Publish the last complete, timely pair once per checkpoint.
    with TemporaryDirectory(dir=directory, prefix=".snapshot-", ignore_cleanup_errors=True) as root:
        for minute in CHECKPOINTS:
            at = minute * 60
            winner = record = None
            try:
                for lead in SNAPSHOT_LEADS:
                    if stop.wait(max(0, started + at - lead - time.monotonic())):
                        return
                    start = time.monotonic() - started
                    remaining = at - start
                    # Docker gets millisecond precision. GNU timeout treats 0.000 as unlimited.
                    if remaining < .001:
                        break
                    record = dict(start=start)
                    try:
                        patch = sandbox.capture(cid, base, timeout=remaining)
                        record["end"] = time.monotonic() - started
                        if record["end"] > at:
                            record["omitted"] = "late snapshot"
                        elif len(patch) > sandbox.LIMIT:
                            record["omitted"] = "oversized snapshot"
                        else:
                            stage = Path(root) / f"{minute}-{lead}"
                            dump(stage / "snapshot.json", dict(record, sha256=sha(patch)))
                            (stage / "working.patch").write_bytes(patch)
                            winner = stage
                    except Exception as exc:
                        record["omitted"] = type(exc).__name__
            finally:
                try:
                    if winner:
                        winner.rename(directory / f"m{minute}")
                    elif record:
                        dump(directory / f"m{minute}/snapshot.json", record)
                except OSError as exc:
                    print(f"Checkpoint m{minute} unavailable: {exc}", flush=True)


def check_capture(record, minute):
    """A captured patch needs one complete interval at or before the cutoff."""
    start, end = record.get("start"), record.get("end")
    if ("omitted" in record or type(start) not in (int, float) or type(end) not in (int, float)
            or not 0 <= start <= end <= minute * 60):
        raise ValueError("Late or invalid checkpoint capture")


def read_checkpoint(folder, minute):
    """Keep the captured bytes and their timing together."""
    if not folder.is_dir():
        return None, {"omitted": "unavailable"}
    slot = folder / "snapshot.json"
    record = read(slot) if slot.exists() else {"omitted": "unavailable"}
    diff = folder / "working.patch"
    raw = diff.read_bytes() if diff.is_file() else None
    if (raw is not None) != ("sha256" in record):
        raise ValueError("Missing checkpoint " + ("patch" if raw is None else "receipt"))
    if raw is not None:
        check_capture(record, minute)
        if len(raw) > sandbox.LIMIT:
            raise ValueError("Oversized checkpoint")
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
    if any(QUOTA.search(e) or CAPACITY_STALL.search(e) for e in receipt.get("recovered_errors") or ()):
        raise Unavailable("Execution stalled by provider capacity")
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
    print(f"{directory.name} forecasting", flush=True)
    sealed_question(case, meta, directory)
    first = forecast(meta["agent"], case, directory / "initial", hardware=meta["hardware"])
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


def replay_inputs(meta, directory, seconds, history, *, create=False):
    """Reconstruct each checkpoint's verified inputs for clock and progress arms."""
    for minute, folder in checkpoint_folders(directory, seconds):
        patch, sample = read_checkpoint(folder, minute)
        captured = (sample["start"], sample["end"]) if patch is not None else None
        outputs = {}
        text = prefix(history, minute * 60, patch, client_timeout=meta["mcp_timeout_seconds"],
                      captured=captured, outputs=outputs)
        path = folder / "evidence.txt"
        if create and not path.exists():
            folder.mkdir(exist_ok=True)
            with TemporaryDirectory(dir=folder, prefix=".evidence-", ignore_cleanup_errors=True) as tmp:
                staged = Path(tmp) / "evidence.txt"
                staged.write_text(text)
                staged.replace(path)
        elif path.read_text() != text:
            raise ValueError("Edited checkpoint evidence")
        yield minute, folder, sample, {"clock": {}, "progress": dict(evidence=text, outputs=outputs)}


@sandbox.worker_slot()
def replays(case, meta, directory):
    sealed_question(case, meta, directory)
    seconds = read(directory / "submission.json")["seconds"]
    for minute, checkpoint, _, inputs in replay_inputs(meta, directory, seconds, events(directory), create=True):
        for arm in replay_arms(meta["key"], minute):
            folder = checkpoint / arm
            if not (folder / "forecast.json").exists():
                estimate = forecast(meta["agent"], case, folder, minute,
                                    hardware=meta["hardware"], **inputs[arm])
                print(f"{directory.name} at {minute}m with {arm}: {estimate['total']} total", flush=True)


def run(case, agent: str, repeat: int, root: Path, *, expected_key=None, worker_id=None):
    """Run or resume a trial, preserving failed attempts and completed submissions."""
    meta = fingerprint(case, agent, repeat, worker_id=worker_id)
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
    replays(case, trial_meta, directory)
    dump(directory / "complete.json", dict(ended=now()))
    return directory
