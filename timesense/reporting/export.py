"""Export verified CLI runs and compare systems on matching trials."""

from collections import Counter, defaultdict
from itertools import product

from timesense import scoring
from timesense.benchmarks.cases import dump, sha
from timesense.forecast import HORIZONS
from timesense.reporting import receipts, tables, timing
from timesense.reporting.receipts import require
from timesense.runner import CLIVersionChanged, read


def check_effort(rows):
    efforts = {r["trial"]["system"].get("effort") for r in rows}
    require(len(efforts) <= 1, "Mixed reasoning efforts. Separate experiments with --jobs.")


def write_comparison(jobs, rows, agents, *, workers=1, unscored=()):
    require(all("queue_seconds" not in r["trial"] for r in rows), "Compare delay runs separately")
    for field in ("forecast_protocol", "execution_protocol", "harbor_version", "mcp_timeout_seconds",
                  "hardware_sha256", "desk_sha256", "queue_gate_sha256", "adapter_sha256",
                  "clients_sha256", "history_sha256", "notes_sha256"):
        require(len({r["trial"].get(field) for r in rows}) <= 1, f"Mixed {field} in comparison")
    images = {}
    for r in rows:
        require(r["trial"]["hardware"] == rows[0]["trial"]["hardware"], "Mixed execution environments in comparison")
        image = r["trial"].get("image")
        require(images.setdefault(r["task"], image) == image, f"Mixed task images for {r['task']}")
    peak = timing.check_schedule([*rows, *unscored], workers=workers)
    stats = scoring.summarize(rows, agents=agents)
    stats["schedule"] = dict(workers=workers, peak_builds=peak)
    stats["timing"] = timing.describe(rows, stats["common"])
    tables.write(jobs / "models.csv", tables.models(stats))
    tables.write(jobs / "updates.csv", tables.updates(stats))
    dump(jobs / "comparison.json", stats)


def export_runs(jobs, catalog, *, repeats=(1,), compare=False, workers=1, require_complete=None):
    rows, unscored, by_agent = [], [], defaultdict(list)
    models = {}
    failures, version_stops = Counter(), Counter()
    for path in sorted(jobs.glob("*/trial.json")):
        directory, meta = path.parent, read(path)
        if meta["repeat"] not in repeats:
            continue
        if (directory / "fault.json").exists() and not (directory / "submission.json").exists():
            failures[meta["agent"]] += 1
            if compare and (build := directory / "build/receipt.json").is_file():
                unscored.append(dict(agent=meta["agent"], trial=meta, build=read(build), forecasts={}))
            if read(directory / "fault.json").get("kind") == CLIVersionChanged.__name__:
                version_stops[meta["agent"]] += 1
            continue
        agent, model = meta["agent"], meta["system"]["model"]
        require(models.setdefault(agent, model) == model,
                f"Mixed models for {agent}. Separate experiments with --jobs.")
        row = receipts.trial_record(directory, catalog[meta["task"]], "swe-bench-pro-v2")
        rows.append(row)
        by_agent[agent].append(row)
    require(rows or failures, "No trials for the selected repeats")
    check_effort(rows)
    slots = {(r["task"], r["agent"], r["repeat"]) for r in rows}
    require(len(slots) == len(rows), "Duplicate task, agent and repeat. Separate experiments with --jobs.")
    if require_complete is not None:
        require(len(set(repeats)) == len(repeats), "List each required repeat once")
        require(require_complete and len(set(require_complete)) == len(require_complete),
                "List each required agent once")
        extra = sorted(by_agent.keys() - set(require_complete))
        require(not extra, f"Unexpected agents: {', '.join(extra)}")
        missing = sorted(set(product(catalog, require_complete, repeats)) - slots)
        require(not missing, f"Missing {len(missing)} task, agent and repeat combinations: {missing[:5]}")
    agents = by_agent.keys() | failures.keys()
    write_csv(jobs / "forecasts.csv", rows)
    scores = {}
    for agent in sorted(agents):
        trials = by_agent.get(agent, ())
        changed = sum(any(call.get("version_matches") is False for call in timing.trial_calls(r))
                      for r in trials)
        scores[agent] = dict(scoring.summary(trials), model=models.get(agent), infrastructure_failures=failures[agent],
                             cli_version_stops=version_stops[agent], cli_version_mismatches=changed)
    dump(jobs / "summary.json", scores)
    if compare:
        missing = sorted(failures.keys() - by_agent.keys())
        require(not missing, f"Cannot compare agents with no completed trials: {', '.join(missing)}")
        write_comparison(jobs, rows, agents, workers=workers, unscored=unscored)
    return scores


def lines(rows):
    for r in rows:
        base = {k: r[k] for k in ("split", "project", "task", "agent", "repeat", "id", "status")}
        actual = r["seconds"] / 60 if r["status"] == "pass" else None
        base.update(worker_id=r["trial"].get("worker_id"), observed_seconds=r["seconds"],
                    verified_minutes=actual, patch_passed=r["verifier"]["passed"])
        system = r["trial"].get("system", {})
        base["model"] = system.get("model")
        original = r["forecasts"]["initial"]["total"]
        band = scoring.classify(original, actual) if original is not None and actual is not None else None
        for name, f in r["forecasts"].items():
            result = dict(base, forecast=name, at=f["at"], remaining=f["remaining"], total=f["total"],
                          invalid_time=f["time_issue"], invalid_curve=f["probability_issue"],
                          patch_state=None, patch_age_seconds=None, original_error_band=band)
            match = None
            if name.startswith("progress"):
                sample = r["samples"][str(f["at"])]
                if "sha256" in sample:
                    result["patch_state"] = "empty" if sample["sha256"] == sha(b"") else "nonempty"
                    result["patch_age_seconds"] = f["at"] * 60 - sample["end"]
                    match = int(sample["sha256"] == r["patch_sha256"])
                else:
                    result["patch_state"] = "late" if sample.get("omitted") == "late snapshot" else "unavailable"
            for h in HORIZONS:
                result[f"p{h}"] = (f["probabilities"] or {}).get(f"p{h}")
                result[f"delivered{h}"] = scoring.delivered(r, h)
            calls = dict(point=f["point_call"], curve=f["curve_call"], build=r["build"])
            for stage, call in calls.items():
                if stage != "build":
                    result[f"{stage}_seconds"] = call["elapsed_seconds"]
                for k in receipts.TOKEN_FIELDS:
                    result[f"{stage}_{k}"] = call["usage"].get(k)
            result["requested_effort"] = system.get("effort")
            result["expected_cli_version"] = system.get("version")
            result.update({f"{stage}_cli_version": c.get("cli_version") for stage, c in calls.items()})
            result["cli_version_mismatches"] = " ".join(stage for stage, c in calls.items()
                                                        if c.get("version_matches") is False)
            result["build_recovered_errors"] = len(r["build"].get("recovered_errors") or ())
            result["shell_seconds_remaining"] = (timing.shell_seconds(r, since=60 * f["at"])
                                                  if r.get("activity") else None)
            result["patch_matches_submission"] = match
            yield result


def write_csv(file, rows):
    tables.write(file, lines(rows))
