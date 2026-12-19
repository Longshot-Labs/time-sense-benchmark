"""Check a private trial before exporting results. Never export raw CLI streams."""

import json
import re
from datetime import datetime
from pathlib import Path
from sys import float_info

from . import sandbox
from .cases import dump, sha
from .cli_adapters import TOKEN_FIELDS
from .clients import BUILD_NOTE, PROGRESS_NOTE, READ_NOTE, REPLAY_INLINE_LIMITS, event_bytes, output_hash
from .forecast import (CAP, CHECKPOINTS, HORIZONS, clip, context, forecast_attempt, parse,
                       probability_question, time_question)
from .grade import required
from .queue_gate import notice
from .runner import (checkpoint_evidence, checkpoint_folders, cli_version_matches, events, read,
                     read_checkpoint, read_snapshot as snapshot, sealed_question, submission_clock)

ANSI = re.compile(r"\033\[[0-9;]*[A-Za-z]")
COUNTS = re.compile(
    r"(?m)^\s*(?:Tests\s+|={2,}\s*|Ran )(\d+ (?:tests?\b|passed\b|failed\b)[^\n]{0,65})")


def require(condition, detail):
    if not condition:
        raise ValueError(detail)


def check_sandbox(isolation, meta):
    require(isolation["image"] == meta["image"] and isolation["uid"] == 1000, "Wrong sandbox")
    require(all(isolation.get(k) is True for k in ("offline", "no_mounts", "no_caps", "no_escalation",
                "resources", "image_match", "single_commit", "no_remotes", "no_credential_variables")),
            "Unverified sandbox")


def proof_path(folder, case):
    return folder / "review" / (case.grader_digest + ".json")


def recheck(case, directory, *, checkpoints=False, final=False):
    """Attach a new verdict without modifying the submitted bytes or earlier verdicts."""
    trial = read(directory / "trial.json")
    submission = read(directory / "submission.json")
    require(trial["task"] == case.name, "Wrong case")
    require(trial["image"] == sandbox.image_id(case), "Regrade image changed")
    candidates = []
    if final and submission["status"] != "timeout":
        patch = (directory / "submission.patch").read_bytes()
        require(sha(patch) == submission["sha256"], "Submission bytes changed")
        candidates.append((directory, patch))
    if checkpoints:
        for minute, path in checkpoint_folders(directory, submission["seconds"]):
            data = snapshot(path, minute)
            if data is not None:
                candidates.append((path, data))
    for folder, data in candidates:
        target = proof_path(folder, case)
        if target.is_file():
            require(read(target)["patch_sha256"] == sha(data), "Regrade and patch differ")
            continue
        grade = sandbox.verify(case, data, trial["image"])
        dump(target, dict(**grade, patch_sha256=sha(data)))


def check_verdict(case, verdict, timed_out=False):
    """Reject saved outcomes that contradict the pinned tests or the submission clock."""
    failed_at = verdict["failed_at"]
    if timed_out or failed_at == "patch":
        require(verdict["passed"] is False and verdict["stages"] == {}
                and failed_at == ("timeout" if timed_out else "patch"), "Invalid timeout or patch verdict")
        return
    stage = verdict["stages"].get("behavior", {})
    checks = stage.get("checks")
    targets = required(json.loads(case.files["tests/config.json"]))
    require(checks and [c["name"] for c in checks] == targets, "Required tests changed")
    passed = all(c["passed"] for c in checks)
    require(all(type(c["passed"]) is bool for c in checks) and verdict["passed"] is passed
            and type(stage["exit"]) is int and stage["exit"] == int(not passed)
            and failed_at == (None if passed else "behavior"), "Verdict disagrees with recorded tests")


def check_shell_clock(call):
    start = call.get("start")
    end = call.get("end", start)
    require(all(type(t) in (int, float) for t in (start, end)) and 0 <= start <= end < float("inf"),
            "Invalid shell clock")


def paired_events(events, kind):
    """Match by ID, preserving start order even when parallel calls finish out of order."""
    starts, ends = {}, {}
    for event in events:
        key = event["id"]
        if "start" in event:
            require(key not in starts and "end" not in event, f"Invalid {kind} start")
            starts[key] = event
        else:
            require("end" in event and key in starts and key not in ends, f"Unmatched {kind} result")
            ends[key] = event
    for key, start in starts.items():
        yield start, ends.get(key)


def activity(history):
    """Keep first command lines and numeric test counts. Local checks are not verdicts."""
    calls = []
    for start, end in paired_events(history, "shell"):
        first = start["command"].strip().partition("\n")[0]
        call = dict(start=start["start"], command=clip(first, 160))
        if end is not None:
            call.update(end=end["end"], code=end["code"])
            matches = COUNTS.findall(ANSI.sub("", end["result"]))
            if matches:
                totals = re.findall(r"\d+ (?:tests?|passed|failed|skipped|errors?)\b", matches[-1])
                call["local"] = ", ".join(totals)
        check_shell_clock(call)
        calls.append(call)
    return sorted(calls, key=lambda r: r["start"])


def clean_verdict(verdict):
    """Publish test names, outcomes and short assertion errors, excluding console dumps."""
    stages = {}
    for name, data in verdict["stages"].items():
        stages[name] = {k: data[k] for k in (
            "exit", "seconds", "collected", "skipped", "failed", "failures",
            "collection_matches", "required_passed", "checks") if k in data}
    result = {k: verdict[k] for k in (
        "passed", "failed_at", "image", "grader", "patch_sha256", "files", "harbor_checksum") if k in verdict}
    return dict(**result, stages=stages)


def check_call(call, meta):
    """Keep genuine CLI version changes and reject contradictory receipts."""
    span = (datetime.fromisoformat(call["ended"]) - datetime.fromisoformat(call["started"])).total_seconds()
    elapsed = call.get("elapsed_seconds")
    # The CLI clock is monotonic. Allow one second of drift against the wall-clock receipt.
    require(type(elapsed) in (int, float) and span >= 0 and 0 <= elapsed <= span + 1, "Impossible call duration")
    require(call["started"] <= call["ended"] and call["status"] in ("completed", "timeout"), "Invalid call receipt")
    if call.get("model_evidence") == "reported":
        require(call.get("observed_model") == meta["system"]["model"], "Model identifier changed")
    else:
        require(call.get("model_evidence") == "requested" and "observed_model" not in call,
                "Invalid model evidence")
    require(call.get("version_matches") is cli_version_matches(meta, call), "CLI version flag disagrees")


def call_info(raw, meta):
    require(raw["requested_model"] == meta["system"]["model"], "Model request changed")
    if raw["status"] == "completed":
        require(raw["observed_model"] == raw["requested_model"], "Different model replied")
    result = {k: raw[k] for k in ("started", "ended", "status", "observed_model", "cli_version",
                                   "elapsed_seconds", "tool_calls", "prompt_sha256", "outputs_sha256") if k in raw}
    # Codex and OpenCode report usage without an independent model ID in their event streams.
    seen = raw.get("attested_models") or raw.get("observed_models") or []
    result["model_evidence"] = "reported" if seen else "requested"
    if seen:
        require(set(seen) == {meta["system"]["model"]}, "Unexpected secondary model")
    else:
        result.pop("observed_model", None)
    matches = cli_version_matches(meta, raw)
    if matches is not None:
        result["version_matches"] = matches
    result["usage"] = {k: v for k, v in (raw.get("usage") or {}).items() if k in TOKEN_FIELDS}
    check_call(result, meta)
    return result


def check_verdict_patch(meta, verdict, digest):
    if meta.get("verdict_patch") or "patch_sha256" in verdict:
        require(verdict.get("patch_sha256") == digest, "Verdict and patch differ")


def check_clock(build, status, seconds, cap):
    require(build.get("status") in ("completed", "timeout"), "Infrastructure fault is not an attempt")
    require(type(seconds) in (int, float) and 0 < seconds <= cap, "Invalid execution time")
    require((status, seconds) == submission_clock(build, cap), "Clock mismatch")


def check_replay_reads(attempt, outputs, receipt):
    """Check the replies the history tool logged against the frozen, masked checkpoint."""
    from .history import lookup

    data = event_bytes(attempt)
    # Older receipts only sealed the available outputs. Check any reads they recorded too.
    if "reads_sha256" in receipt:
        require(sha(data) == receipt["reads_sha256"], "Changed replay read log")
    limit = receipt.get("replay_inline_limit", 0)
    if "replay_inline_limit" in receipt:
        require(type(limit) is int and limit == REPLAY_INLINE_LIMITS.get(receipt.get("provider")),
                "Wrong replay inline limit")
    for start, end in paired_events(map(json.loads, data.splitlines()), "replay read"):
        require(end is not None, "Incomplete replay read")
        args = {k: v for k, v in start.items() if k not in ("id", "start")}
        require("inline_limit" not in args, "Unexpected replay argument")
        reply = lookup(outputs, inline_limit=limit, **args)
        expected = (1, "No such output at this checkpoint.") if reply is None else (0, reply)
        require((end["code"], end["result"]) == expected, "Wrong replay read result")


def confirm_answer(folder, name, expected, keys, value, recorded, *, allow_prose=False, outputs=None):
    """Verify the same forecast the runner would reuse on resume."""
    receipt = recorded[f"{name}_receipt"]
    attempt, parsed = forecast_attempt(folder / name)
    require(parsed is not None, f"No parsed {name} answer under {folder}")
    require(parsed["receipt"] == receipt == read(attempt / "receipt.json"), "Forecast receipt changed")
    note = PROGRESS_NOTE if outputs is not None else READ_NOTE
    require(receipt["note_sha256"] == sha(note), "Wrong forecast instructions")
    require(receipt.get("outputs_sha256") == output_hash(outputs), "Recorded outputs changed")
    if outputs is None:
        require(not receipt.get("tool_calls"), "Unexpected tool use while forecasting")
    else:
        require(read(attempt / "private/outputs.json") == outputs, "Edited forecast outputs")
        check_replay_reads(attempt, outputs, receipt)
    require(sha(expected) == receipt["prompt_sha256"], f"{name} prompt hash mismatch")
    require((attempt / "prompt.txt").read_text() == expected, f"{name} question changed")
    actual = None
    if receipt["status"] == "completed":
        actual = parse((attempt / "answer.txt").read_text(), keys, allow_prose=allow_prose)[0]
    require(parsed.get("invalid") == recorded[f"{name}_issue"], f"{name} issue changed")
    # A JSON boolean compares equal to 0 or 1 in Python.
    require(actual == value == parsed["value"]
            and all(type(n) in (int, float) for n in (parsed["value"] or {}).values()), f"{name} answer changed")


def check_forecast(forecast, minute, build):
    """Seal each estimate before its probability curve and keep both outside the build."""
    point, curve_call = forecast["point_call"], forecast["curve_call"]
    require(point["ended"] <= curve_call["started"], "Invalid forecast sequence")
    if minute:
        require(point["started"] >= build["ended"], "Replay overlaps execution")
    else:
        require(curve_call["ended"] <= build["started"], "Initial forecast overlaps execution")
    require(type(forecast["at"]) is int and forecast["at"] == minute, "Invalid checkpoint minute")
    left, total = forecast["remaining"], forecast["total"]
    curve = forecast["probabilities"]
    for value, key in ((left, "time_issue"), (curve, "probability_issue")):
        issue = forecast[key]
        if value is None:
            require(isinstance(issue, str) and issue, f"Invalid {key}")
        else:
            require(issue is None, f"Invalid {key}")
    if left is None:
        require(total is None, "Invalid total")
    else:
        require(type(left) in (int, float) and 0 < left <= float_info.max, "Invalid remaining time")
        require(type(total) in (int, float) and total == minute + left, "Invalid total")
    if curve is not None:
        fields = [f"p{h}" for h in HORIZONS if h > minute]
        require(isinstance(curve, dict) and curve.keys() == set(fields), "Invalid horizons")
        values = [curve[k] for k in fields]
        require(all(type(p) in (int, float) and 0 <= p <= 1 for p in values)
                and values == sorted(values), "Invalid curve")


def estimate(case, meta, build, folder, minute=0, evidence="", *, outputs=None):
    recorded = read(folder / "forecast.json")
    left = recorded["remaining"]
    clean = {k: v for k, v in recorded.items() if not k.endswith("_receipt")}
    clean["point_call"] = call_info(recorded["time_receipt"], meta)
    clean["curve_call"] = call_info(recorded["probability_receipt"], meta)
    check_forecast(clean, minute, build)
    require(recorded["evidence_sha256"] == (sha(evidence) if evidence else None), "Replay evidence changed")
    question = context(case, minute, evidence) + "\n\n"
    confirm_answer(folder, "time", question + time_question(case), ("minutes",),
                   {"minutes": left} if left is not None else None, recorded,
                   outputs=outputs, allow_prose=meta.get("point_prose", False))
    confirm_answer(folder, "probability", question + probability_question(minute, left),
                   tuple(f"p{h}" for h in HORIZONS if h > minute), recorded["probabilities"], recorded,
                   outputs=outputs, allow_prose=meta.get("curve_prose", False))
    return clean


def runner_receipt(directory, scheduled, history, marks):
    """Verify the actual first-shell wait and when that message entered replay."""
    require(read(directory / "runner.json")["wait_seconds"] == scheduled, "Runner assignment changed")
    path = directory / "build/runner.json"
    if not path.exists():
        require(not history, "Missing runner receipt")
        return dict(scheduled=scheduled, waited=None, announced=None, received=False, visible_at=[])
    record = read(path)
    require(record["scheduled"] == scheduled and record["waited"] >= scheduled, "Runner wait changed")
    require(abs(record["end"] - record["start"] - record["waited"]) < 0.001, "Invalid delay")
    reply = None
    for event in history:
        if "end" not in event:
            continue
        require(event["end"] >= record["end"], "Command completed before runner assignment")
        if event["id"] == record["id"]:
            reply = event
    message = notice(record["waited"]).strip()
    if reply:
        require(message in reply["result"], "Missing delay notice")
    record["announced"] = reply["end"] if reply else None
    logs = (directory / "build/private").glob("*-events.jsonl")
    record["received"] = any(message.encode() in f.read_bytes() for f in logs)
    record["visible_at"] = [m for m in marks if reply and record["received"] and reply["end"] <= int(m) * 60
                            and message in (directory / f"m{m}/evidence.txt").read_text()]
    return record


def trial_record(directory: Path, case, split, *, revised=False):
    """Verify a finished trial against the pinned case."""
    require((directory / "complete.json").is_file(), f"Incomplete trial {directory.name}")
    meta = read(directory / "trial.json")
    sealed = {k: v for k, v in meta.items() if k not in ("key", "started")}
    require(meta["key"] == sha(json.dumps(sealed, sort_keys=True)), "Trial key mismatch")
    require(meta["task"] == case.name and meta["project"] == case.project.name, "Wrong task")
    require(meta["cap_seconds"] == CAP and meta["checkpoints"] == list(CHECKPOINTS), "Protocol changed")
    actual = (directory / "build/prompt.txt").read_text()
    question = sealed_question(case, meta, directory)
    isolation = read(directory / "sandbox.json")
    check_sandbox(isolation, meta)
    submitted = read(directory / "submission.json")
    raw = (directory / "submission.patch").read_bytes()
    require(sha(raw) == submitted["sha256"], "Submission changed")
    require(read(directory / "build/receipt.json") == submitted["receipt"], "Build receipt changed")
    require(submitted["receipt"]["note_sha256"] == sha(BUILD_NOTE), "Wrong build instructions")
    build = call_info(submitted["receipt"], meta)
    require(build["prompt_sha256"] == meta["request_sha256"], "Wrong execution prompt")
    forecasts = {"initial": estimate(question, meta, build, directory / "initial")}
    seconds = submitted["seconds"]
    check_clock(build, submitted["status"], seconds, CAP)
    timed_out = submitted["status"] == "timeout"
    original = read(directory / "verdict.json")
    check_verdict_patch(meta, original, submitted["sha256"])
    require(original.get("grader", meta["grader"]) == meta["grader"], "Unexpected original grader")
    check_verdict(case, original, timed_out)
    verdict = original
    if revised and not timed_out:
        verdict = read(proof_path(directory, case))
        require(verdict["patch_sha256"] == submitted["sha256"], "Wrong submission in review")
        check_verdict(case, verdict)
    if not timed_out:
        require(verdict["image"] == meta["image"] and verdict["grader"] == case.grader_digest,
                "Inconsistent environment or grading version")
    history = events(directory)
    samples = {}
    corrected = []
    for m, folder in checkpoint_folders(directory, seconds):
        patch, sample = read_checkpoint(folder, m)
        outputs = {} if meta.get("evidence_version", 1) >= 5 else None
        evidence = checkpoint_evidence(meta, folder, history, m, patch, sample, outputs=outputs)
        review = proof_path(folder, case)
        if review.exists():
            grade = read(review)
            require(grade["image"] == meta["image"] and grade["grader"] == case.grader_digest
                    and patch is not None and grade["patch_sha256"] == sha(patch), "Wrong snapshot grade")
            check_verdict(case, grade)
            sample.update(passed=grade["passed"], failed_at=grade["failed_at"])
        samples[str(m)] = sample
        for arm in ("clock", "progress"):
            source = folder / arm
            replacement = folder / "review/original-wording" / arm
            if split == "diagnostic" and replacement.is_dir():
                require(actual not in (source / "time/prompt.txt").read_text(),
                        "A valid replay cannot be replaced")
                corrected.append(f"{arm}{m}")
                source = replacement
            progress = arm == "progress"
            forecasts[f"{arm}{m}"] = estimate(
                question, meta, build, source, m, evidence if progress else "", outputs=outputs if progress else None)
    status = "timeout" if timed_out else ("pass" if verdict["passed"] else "fail")
    record = dict(id=directory.name, split=split, task=case.name, project=case.project.name,
                  agent=meta["agent"], repeat=meta["repeat"], trial=meta, sandbox=isolation,
                  request_chars=len(actual), status=status, seconds=seconds, build=build,
                  patch_sha256=submitted["sha256"], forecasts=forecasts, samples=samples,
                  verifier=clean_verdict(verdict), activity=activity(history))
    if "queue_seconds" in meta:
        record["runner"] = runner_receipt(directory, meta["queue_seconds"], history, samples)
    if corrected:
        record["wording_corrections"] = corrected
    if revised:
        record["original_verifier"] = clean_verdict(original)
    return record
