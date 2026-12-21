"""Small, flat tables for the model comparisons and the matched queue experiment."""

import csv

from timesense.benchmarks.cases import sha
from timesense.experiments.baselines import active, log_ratio, methods, point
from timesense.experiments.recognition import classify
from timesense.forecast import HORIZONS
from timesense.scoring import remaining_error


def models(summary):
    """Time error uses the intersection. Probability error uses every ticket."""
    common = summary["common"]["marks"]["0"]
    for name, shared in common["agent"].items():
        group = summary["groups"][name]
        initial = group["marks"]["0"]
        risk = initial["delivery"]["initial"]
        all_passes = initial["time"]["initial"]
        time = shared["time"]["initial"]
        counts = group["outcomes"]
        yield {
            "agent": name,
            "attempts": group["n"],
            "passed": counts.get("pass", 0),
            "failed": counts.get("fail", 0),
            "timeout": counts.get("timeout", 0),
            "missing_estimates": all_passes["missing"],
            "missing_curves": risk["by"]["5"]["missing"],
            "all_passes_with_estimate": all_passes["n"],
            "all_passes_mean_abs_log2_error": all_passes["error_bits"],
            "common_tickets": time["n"],
            "common_median_forecast_minutes": shared["median_forecast"],
            "common_median_actual_minutes": shared["median_minutes"],
            "common_forecast_sum_minutes": shared["forecast_sum"],
            "common_actual_sum_minutes": shared["observed_sum"],
            "common_mean_abs_log2_error": time["error_bits"],
            "common_median_factor_error": time["factor"],
            "common_median_ratio": time["ratio"],
            "common_within_2x": time["bands"]["within"],
            "common_above_2x": time["bands"]["too_long"],
            "common_below_half": time["bands"]["too_short"],
            "common_order_accuracy": shared["ordering"]["accuracy"],
            "all_brier": risk["mean"],
            **{f"brier_{h}m": risk["by"][str(h)]["brier"] for h in HORIZONS},
        }


def updates(summary):
    """Total time uses the selected control. Time left always compares progress with the clock."""
    for minute in [int(m) for m in summary["groups"]["all"]["marks"] if int(m)]:
        for name in (*summary["common"]["marks"]["0"]["agent"], "all"):
            mark = summary["groups"][name]["marks"][str(minute)]
            gaps = mark["time_gap"]
            remaining = mark["remaining_gap"]
            reference = gaps[mark["selected"]]
            low, high = reference["ci95"] or (None, None)
            yield {
                "agent": name, "minute": minute, "active": mark["n"],
                "active_passes": mark["passes"], "matched_passes": reference["n"],
                "initial_pairs": gaps["initial"]["n"], "clock_pairs": gaps["clock"]["n"],
                "tickets": reference["tasks"], "control": mark["selected"],
                "remaining_pairs": remaining["n"],
                "remaining_clock_mean_abs_log2_error": remaining["from_bits"],
                "remaining_progress_mean_abs_log2_error": remaining["to_bits"],
                "remaining_progress_minus_clock": remaining["mean"],
                "initial_mean_abs_log2_error": gaps["initial"]["from_bits"],
                "clock_mean_abs_log2_error": gaps["clock"]["from_bits"],
                "control_mean_abs_log2_error": reference["from_bits"],
                "progress_mean_abs_log2_error": reference["to_bits"],
                "progress_minus_control": reference["mean"],
                "gap_low95": low, "gap_high95": high,
                "progress_closer": reference["improved"], "control_closer": reference["worse"],
                "tied": reference["tied"],
                "progress_minus_clock": gaps["clock"]["mean"],
                "progress_minus_initial": gaps["initial"]["mean"],
                "active_progress_brier": mark["delivery"]["progress"]["mean"],
                "active_clock_brier": mark["delivery"]["clock"]["mean"],
                "remaining_progress_closer": remaining["improved"],
                "remaining_clock_closer": remaining["worse"],
                "remaining_tied": remaining["tied"],
            }


def queue(summary, rows):
    attempts = {r["id"]: r for r in rows}
    for pair in summary["pairs"]:
        line = dict(agent=pair["agent"], task=pair["task"], queued_first=pair["queued_first"],
                    ready=pair["ready"], queued=pair["queued"],
                    ready_status=attempts[pair["ready"]]["status"],
                    queued_status=attempts[pair["queued"]]["status"],
                    wait_seconds=pair["measured_queue"], observed_gap_seconds=pair["actual_gap"])
        for m in [int(mark) for mark in summary["marks"]]:
            item = pair["updates"][str(m)]
            line[f"excluded_{m}m"] = item.get("excluded")
            for arm in ("progress", "clock", "net"):
                line[f"{arm}_gap_seconds_{m}m"] = item.get(arm)
        yield line


def write(path, records):
    rows = list(records)
    with path.open("w", newline="") as stream:
        if not rows:
            return
        writer = csv.DictWriter(stream, fieldnames=rows[0].keys(), lineterminator="\n")
        writer.writeheader()
        writer.writerows(rows)


def scores(summary, rows, frozen):
    """One record for each attempt at the start and at each active checkpoint."""
    params = frozen["systems"]
    marks = [int(m) for m in summary["common"]["marks"]]
    names = methods(marks[1]) if len(marks) > 1 else methods(0)
    for minute in marks:
        mark = str(minute)
        common = {tuple(key) for key in summary["common"]["marks"][mark]["tickets"]}
        selected = frozen["controls"][mark]["selected"]
        available = methods(minute)
        for r in sorted(rows, key=lambda row: (row["task"], row["agent"])):
            if not active(r, minute):
                continue
            actual = r["seconds"] / 60 if r["status"] == "pass" else None
            estimates = {name: point(r, minute, name, params) if name in available else None
                         for name in names}
            old = estimates["initial"]
            eligible = actual is not None and None not in (estimates["progress"], estimates[selected])
            labels = r.get("recognition", {})
            sample = r.get("samples", {}).get(mark, {})
            digest = sample.get("sha256")
            state = None
            if digest == sha(b""):
                state = "empty"
            elif digest:
                state = "unchanged" if digest == r["patch_sha256"] else "changed"
            yield {
                "task": r["task"], "agent": r["agent"], "at": minute, "status": r["status"],
                "common_at_minute": int((r["task"], r["repeat"]) in common),
                "matched_update": int(eligible) if minute else None,
                "observed_seconds": r["seconds"], "verified_minutes": actual,
                "commands_started": sum(c["start"] <= minute * 60 for c in r.get("activity", [])) if minute else None,
                "snapshot_state": state, "snapshot_passed": sample.get("passed"),
                "control": selected,
                **{f"{k}_minutes": v for k, v in estimates.items()},
                **{f"{k}_remaining_log2_error": remaining_error(r, minute, k, params) if minute else None
                   for k in ("clock", "progress")},
                **{f"{k}_log2_error": log_ratio(v, actual) if v and actual else None
                   for k, v in estimates.items()},
                "original_error_band": classify(old, actual) if old and actual else None,
                "clock_judgment": labels.get(f"clock{mark}", {}).get("label"),
                "progress_judgment": labels.get(f"progress{mark}", {}).get("label"),
                "id": r["id"],
            }
