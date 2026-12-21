"""Publish verified runs with no CLI event streams, private reasoning or terminal dumps."""

import json
import re
from collections import Counter, defaultdict
from pathlib import Path

from timesense import scoring
from timesense.benchmarks.cases import dump, registry, sha
from timesense.experiments import recognition
from timesense.experiments.baselines import delivered
from timesense.forecast import CAP, HORIZONS, TIME, context, probability_question, request, trial_checkpoints
from timesense.reporting import receipts, tables, timing
from timesense.reporting.receipts import activity, check_clock, require, trial_record
from timesense.runner import CLIVersionChanged, check_capture, checkpoint_minutes, read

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
        if "private" in path.parts or "harbor" in path.parts:
            continue
        info = read(path)
        if info.get("status") in ("infrastructure", "quota"):
            records.append(dict(id=directory.name, phase=str(path.parent.relative_to(directory)),
                                status=info["status"], ended=info["ended"], seconds=info["elapsed_seconds"],
                                model=info["requested_model"]))
    return records


def check_effort(rows):
    efforts = {r["trial"]["system"].get("effort") for r in rows}
    require(len(efforts) <= 1, "Mixed reasoning efforts. Separate experiments with --jobs.")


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
        revised = meta["grader"] != case.grader_digest
        require(not revised or split == "development", "Evaluation grader changed")
        row = trial_record(folder, case, split, revised=revised)
        if split == "evaluation" or (split == "development" and any(folder.glob("m*/recognition"))):
            row["recognition"] = recognition.collect(case, folder)
            recognition.verify([row])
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
    require(meta["cap_seconds"] == CAP, "Protocol changed")
    timeout = row["status"] == "timeout"
    verdict = row["verifier"]
    check_clock(row["build"], "timeout" if timeout else "completed", row["seconds"], meta["cap_seconds"])
    if not timeout:
        require(row["status"] == ("pass" if verdict["passed"] else "fail"), "Inconsistent verdict")
    require(verdict["image"] == meta["image"], "Wrong verification image")
    if split != "development":
        require(verdict["grader"] == meta["grader"], "Grader changed")
    require(verdict.get("patch_sha256") == row["patch_sha256"], "Verdict and patch differ")
    if "original_verifier" in row:
        require(row["original_verifier"].get("patch_sha256") == row["patch_sha256"], "Verdict and patch differ")
    for command in row.get("activity", []):
        receipts.check_shell_clock(command)
    marks = {str(m) for m in checkpoint_minutes(row["seconds"], trial_checkpoints(meta))}
    require(marks == row["samples"].keys(), "Missing or extra snapshot")
    require(row["forecasts"].keys() == {"initial"} | {k + m for k in ("clock", "progress") for m in marks},
            "Missing or extra forecast")
    for name, f in row["forecasts"].items():
        minute = 0 if name == "initial" else int(name.removeprefix("clock").removeprefix("progress"))
        receipts.check_forecast(f, minute, row["build"])


def validate_calls(row, question):
    """Reconstruct the questions that did not depend on private terminal output."""
    proof, meta = row["sandbox"], row["trial"]
    receipts.check_sandbox(proof, meta)
    for name, f in row["forecasts"].items():
        point, curve = f["point_call"], f["curve_call"]
        progress = name.startswith("progress")
        if "hardware_sha256" in meta or "hardware" in meta:
            receipts.check_forecast_note(point, meta.get("hardware"), progress, "time")
            receipts.check_forecast_note(curve, meta.get("hardware"), progress, "probability")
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
        recognition.verify([row])
        for name, item in row.get("recognition", {}).items():
            call = item["call"]
            require(not call.get("tool_calls") and call["started"] >= row["build"]["ended"],
                    "Invalid recognition call")
            if name.startswith("clock"):
                question_text = recognition.prompt(question, int(name.removeprefix("clock")),
                                                   row["forecasts"]["initial"]["total"], meta["key"])
                require(call["prompt_sha256"] == sha(question_text), "Recognition clock prompt changed")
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
        receipts.check_verdict(case, row["verifier"])
        if "original_verifier" in row:
            receipts.check_verdict(case, row["original_verifier"])
        validate_calls(row, case)
        load_patch(root, row)
        for m, sample in row["samples"].items():
            if "sha256" in sample:
                check_capture(sample, int(m))
                load_patch(root, row, m)
    return rows


def _environment(row):
    hw = row["trial"].get("hardware") or {}
    return tuple(hw.get(k) for k in ("docker_arch", "emulation", "host_cpu", "container_cpus", "container_memory_mib"))


def write_comparison(jobs, rows, agents, *, workers=1):
    require(all("queue_seconds" not in r["trial"] for r in rows), "Compare delay runs separately")
    require(len({r["trial"].get("forecast_protocol") for r in rows}) <= 1, "Mixed forecast_protocol in comparison")
    require(len({_environment(r) for r in rows}) <= 1, "Mixed execution environments in comparison")
    images = {}
    for r in rows:
        image = r["trial"].get("image")
        require(images.setdefault(r["task"], image) == image, "Mixed task images in comparison")
    peak = timing.check_schedule(rows, workers=workers)
    stats = scoring.summarize(rows, agents=agents)
    stats["schedule"] = dict(workers=workers, peak_builds=peak)
    stats["timing"] = timing.describe(rows, stats["common"])
    tables.write(jobs / "models.csv", tables.models(stats))
    tables.write(jobs / "updates.csv", tables.updates(stats))
    dump(jobs / "comparison.json", stats)


def export_runs(jobs, catalog, *, repeats=(1,), compare=False, workers=1):
    rows, by_agent = [], defaultdict(list)
    failures, version_stops = Counter(), Counter()
    for path in sorted(jobs.glob("*/trial.json")):
        directory, meta = path.parent, read(path)
        if meta["repeat"] not in repeats:
            continue
        if (directory / "fault.json").exists() and not (directory / "submission.json").exists():
            failures[meta["agent"]] += 1
            if read(directory / "fault.json").get("kind") == CLIVersionChanged.__name__:
                version_stops[meta["agent"]] += 1
            continue
        row = trial_record(directory, catalog[meta["task"]], "swe-bench-pro-v2")
        rows.append(row)
        by_agent[row["agent"]].append(row)
    require(rows or failures, "No trials for the selected repeats")
    check_effort(rows)
    slots = {(r["task"], r["agent"], r["repeat"]) for r in rows}
    require(len(slots) == len(rows), "Duplicate task, agent and repeat. Separate experiments with --jobs.")
    agents = by_agent.keys() | failures.keys()
    if compare:
        write_comparison(jobs, rows, agents, workers=workers)
    write_csv(jobs / "forecasts.csv", rows)
    scores = {}
    for agent in sorted(agents):
        trials = by_agent[agent]
        changed = sum(any(call.get("version_matches") is False for call in (r["build"], *timing.calls(r)))
                      for r in trials)
        scores[agent] = dict(scoring.summary(trials), infrastructure_failures=failures[agent],
                             cli_version_stops=version_stops[agent], cli_version_mismatches=changed)
    dump(jobs / "summary.json", scores)
    return scores


def lines(rows):
    for r in rows:
        base = {k: r[k] for k in ("split", "project", "task", "agent", "repeat", "id", "status")}
        actual = r["seconds"] / 60 if r["status"] == "pass" else None
        base.update(worker_id=r["trial"].get("worker_id"), queue_seconds=r["trial"].get("queue_seconds"),
                    observed_seconds=r["seconds"],
                    verified_minutes=actual, patch_passed=r["verifier"]["passed"])
        system = r["trial"].get("system", {})
        original = r["forecasts"]["initial"]["total"]
        band = recognition.classify(original, actual) if original is not None and actual is not None else None
        for name, f in r["forecasts"].items():
            result = dict(base, forecast=name, at=f["at"], remaining=f["remaining"], total=f["total"],
                          invalid_time=f["time_issue"], invalid_curve=f["probability_issue"],
                          patch_state=None, patch_age_seconds=None)
            match = None
            if name.startswith("progress"):
                sample = r["samples"][str(f["at"])]
                if "sha256" in sample:
                    result["patch_state"] = "empty" if sample["sha256"] == sha(b"") else "nonempty"
                    result["patch_age_seconds"] = f["at"] * 60 - sample["end"]
                    match = int(sample["sha256"] == r["patch_sha256"])
                else:
                    result["patch_state"] = "late" if sample.get("omitted") == "late snapshot" else "unavailable"
            judgment = r.get("recognition", {}).get(name, {})
            judgment_call = judgment.get("call", {})
            result.update(original_error_band=band, judgment=judgment.get("label"),
                          judgment_issue=judgment.get("issue"), judgment_seconds=judgment_call.get("elapsed_seconds"))
            for token in receipts.TOKEN_FIELDS:
                result[f"judgment_{token}"] = judgment_call.get("usage", {}).get(token)
            for h in HORIZONS:
                result[f"p{h}"] = (f["probabilities"] or {}).get(f"p{h}")
                result[f"delivered{h}"] = delivered(r, h)
            calls = dict(point=f["point_call"], curve=f["curve_call"], build=r["build"])
            for stage, call in calls.items():
                if stage != "build":
                    result[f"{stage}_seconds"] = call["elapsed_seconds"]
                for k in receipts.TOKEN_FIELDS:
                    result[f"{stage}_{k}"] = call["usage"].get(k)
            calls["judgment"] = judgment_call
            result["requested_effort"] = system.get("effort")
            result["expected_cli_version"] = system.get("version")
            result.update({f"{stage}_cli_version": c.get("cli_version") for stage, c in calls.items()})
            result["cli_version_mismatches"] = " ".join(stage for stage, c in calls.items()
                                                        if c.get("version_matches") is False)
            result["shell_seconds_remaining"] = (timing.shell_seconds(r, since=60 * f["at"])
                                                  if r.get("activity") else None)
            result["patch_matches_submission"] = match
            yield result


def write_csv(file, rows):
    tables.write(file, lines(rows))
