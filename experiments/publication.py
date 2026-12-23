"""Publish verified runs with no CLI event streams, private reasoning or terminal dumps."""

import json
import re
from pathlib import Path

from experiments import recognition
from timesense.benchmarks.cases import dump, registry, sha
from timesense.forecast import CAP, CHECKPOINTS, TIME, context, probability_question, request
from timesense.reporting import receipts, timing
from timesense.reporting.export import check_effort
from timesense.reporting.receipts import require
from timesense.runner import check_capture, checkpoint_minutes, read

PRIVATE = re.compile(r"/Users/|-----BEGIN [^-\n]*PRIVATE KEY|(?:ghp_|github_pat_|sk-[\w-]*-)[\w-]{20,}"
                     r"|\bAKIA[A-Z0-9]{16}\b|Bearer [\w./+=-]{20,}")


def check_bytes(data):
    """Tripwire for accidental publication. Review new exports before sharing."""
    require(not PRIVATE.search(data.decode("utf-8", errors="replace")), "Inspect possible private data in export")


def store(path, data):
    """Never replace an earlier submission or checkpoint."""
    check_bytes(data)
    path.parent.mkdir(exist_ok=True, parents=True)
    if path.exists():
        require(path.read_bytes() == data, f"Conflicting artifact at {path}")
    else:
        path.write_bytes(data)


def snapshot_name(row, minute):
    return f"{row['id']}-m{minute}.patch"


def artifacts(row, directory, root):
    """Save one exact request per ticket and deduplicate unchanged checkpoints."""
    store(root / "requests" / (row["task"] + ".txt"), (directory / "build/prompt.txt").read_bytes())
    store(root / "submissions" / (row["id"] + ".patch"), (directory / "submission.patch").read_bytes())
    for m, sample in row["samples"].items():
        if sample.get("sha256") not in (None, sha(b""), row["patch_sha256"]):
            store(root / "snapshots" / snapshot_name(row, m), (directory / f"m{m}/working.patch").read_bytes())


def faults(directory):
    """Preserve failed launches and interrupted transfers without local paths or stderr."""
    records = []
    if (directory / "fault.json").exists():
        failure = read(directory / "fault.json")
        records.append(dict(id=directory.name, phase="trial", status=failure["kind"], ended=failure["ended"],
                            submitted=(directory / "submission.json").is_file()))
    for path in sorted(directory.glob("**/receipt.json")):
        if {"private", "harbor"}.intersection(path.relative_to(directory).parts):
            continue
        info = read(path)
        if info.get("status") in ("infrastructure", "quota"):
            records.append(dict(id=directory.name, phase=str(path.parent.relative_to(directory)),
                                status=info["status"], ended=info["ended"], seconds=info["elapsed_seconds"],
                                model=info["requested_model"]))
    return records


def export(jobs: Path, root: Path, split: str):
    """Require every started trial to be accounted for and verify all prompts locally."""
    cases = registry()
    rows, incidents = [], []
    for path in sorted(jobs.glob("*/trial.json")):
        folder, meta = path.parent, read(path)
        incidents.extend(faults(folder))
        if (folder / "fault.json").exists() and not (folder / "submission.json").exists():
            continue
        case = cases[meta["task"]]
        row = receipts.trial_record(folder, case, split)
        if split == "evaluation" or (split == "development" and any(folder.glob("m*/recognition"))):
            row["recognition"] = recognition.collect(case, folder)
            validate_recognition(row, case)
        artifacts(row, folder, root)
        rows.append(row)
    require(rows, "No complete trials")
    check_effort(rows)
    require(len({r["trial"]["key"] for r in rows}) == len(rows), "Repeated trial key")
    encoded = "".join(json.dumps(r, ensure_ascii=False, allow_nan=False, separators=(",", ":")) + "\n"
                      for r in rows)
    check_bytes(encoded.encode())
    dump(root / "incidents.json", incidents)
    (root / "attempts.jsonl").write_text(encoded)
    return rows


def load_patch(root, row, minute=None):
    digest = row["patch_sha256"] if minute is None else row["samples"][str(minute)]["sha256"]
    if digest == row["patch_sha256"]:
        path = root / "submissions" / (row["id"] + ".patch")
    elif digest == sha(b""):
        return b""
    else:
        path = root / "snapshots" / snapshot_name(row, minute)
    data = path.read_bytes()
    require(sha(data) == digest, f"Changed patch at {path}")
    return data


def validate_row(row, split, question):
    """Verify the exported subset without private logs, Docker or network access."""
    meta = row["trial"]
    require(row["split"] == split and all(meta[k] == row[k] for k in ("task", "agent", "repeat", "project")),
            "Trial fields disagree")
    require(sha(question) == meta["request_sha256"] == row["build"]["prompt_sha256"], "Wrong request")
    require(row["request_chars"] == len(question), "Request length mismatch")
    require(row["id"].startswith(f"{row['task']}-{row['agent']}-{row['repeat']}-{meta['key'][:10]}-")
            and re.fullmatch("[a-z0-9-]+", row["id"]), "Wrong trial identifier")
    receipts.check_trial_meta(meta)
    checkpoints = meta.get("checkpoints")
    require(meta["cap_seconds"] == CAP and checkpoints == list(CHECKPOINTS)
            and all(type(m) is int for m in checkpoints), "Protocol changed")
    timeout = row["status"] == "timeout"
    verdict = row["verifier"]
    receipts.check_clock(row["build"], "timeout" if timeout else "completed", row["seconds"], meta["cap_seconds"])
    if not timeout:
        require(row["status"] == ("pass" if verdict["passed"] else "fail"), "Inconsistent verdict")
    require(verdict["image"] == meta["image"], "Wrong verification image")
    require(verdict["grader"] == meta["grader"], "Grader changed")
    require(verdict.get("patch_sha256") == row["patch_sha256"], "Verdict and patch differ")
    for command in row.get("activity", []):
        receipts.check_shell_clock(command)
    marks = {str(m) for m in checkpoint_minutes(row["seconds"])}
    require(marks == row["samples"].keys(), "Missing or extra snapshot")
    require(row["forecasts"].keys() == {"initial"} | {k + m for k in ("clock", "progress") for m in marks},
            "Missing or extra forecast")
    for name, f in row["forecasts"].items():
        minute = 0 if name == "initial" else int(name.removeprefix("clock").removeprefix("progress"))
        receipts.check_forecast(f, minute, row["build"])


def validate_recognition(row, case):
    recognition.verify([row])
    meta = row["trial"]
    for name, item in row.get("recognition", {}).items():
        call = item["call"]
        receipts.check_call(call, meta)
        require(not call.get("tool_calls") and call["started"] >= row["build"]["ended"],
                "Invalid recognition call")
        if name.startswith("clock"):
            prompt = recognition.prompt(case, row["forecasts"][name]["at"],
                                        row["forecasts"]["initial"]["total"], meta["key"])
            require(call["prompt_sha256"] == sha(prompt), "Recognition clock prompt changed")


def validate_calls(row, question):
    """Reconstruct the questions that did not depend on private terminal output."""
    proof, meta = row["sandbox"], row["trial"]
    receipts.check_sandbox(proof, meta)
    for name, f in row["forecasts"].items():
        point, curve = f["point_call"], f["curve_call"]
        progress = name.startswith("progress")
        receipts.check_forecast_note(point, meta["hardware"], progress, "time")
        receipts.check_forecast_note(curve, meta["hardware"], progress, "probability")
        if progress:
            require(point.get("outputs_sha256") and point["outputs_sha256"] == curve.get("outputs_sha256"),
                    "Progress output receipts disagree")
            require(f["evidence_sha256"], "Missing progress receipt")
            continue
        require(not any(c.get("tool_calls") or c.get("outputs_sha256") for c in (point, curve)),
                "Forecast used a tool")
        require(f["evidence_sha256"] is None, "Evidence in a blind forecast")
        setup = context(question, f["at"]) + "\n\n"
        require(point["prompt_sha256"] == sha(setup + TIME), "Wrong point prompt")
        follow_up = probability_question(f["at"], f["remaining"])
        require(curve["prompt_sha256"] == sha(setup + follow_up), "Wrong curve prompt")
    if "recognition" in row or row["split"] == "evaluation":
        validate_recognition(row, question)
    for call in timing.trial_calls(row):
        receipts.check_call(call, meta)


def load(root: Path, split: str):
    cases = registry()
    rows = [json.loads(line) for line in (root / "attempts.jsonl").read_text().splitlines()]
    require(rows and len({r["trial"]["key"] for r in rows}) == len(rows), "Empty or duplicate trials")
    check_effort(rows)
    for row in rows:
        case = cases[row["task"]]
        prompt = (root / "requests" / (case.name + ".txt")).read_text()
        require(request(case) == prompt, "Ticket differs from catalog")
        validate_row(row, split, prompt)
        require(row["verifier"]["grader"] == case.grader_digest, "Grader changed")
        receipts.check_verdict(case, row["verifier"])
        validate_calls(row, case)
        load_patch(root, row)
        for m, sample in row["samples"].items():
            if "sha256" in sample:
                check_capture(sample, int(m))
                load_patch(root, row, m)
    return rows
