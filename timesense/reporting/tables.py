"""Flat tables for model comparisons and forecast updates."""

import csv

from timesense.forecast import CHECKPOINTS, HORIZONS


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
            "common_tickets": len({task for task, _ in common["tickets"]}),
            "common_attempts": time["n"],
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
    """Compare progress with the clock separately for total and remaining time."""
    for minute in CHECKPOINTS:
        for name in (*summary["common"]["marks"]["0"]["agent"], "all"):
            mark = summary["groups"][name]["marks"][str(minute)]
            gaps = mark["time_gap"]
            initial, clock = gaps["initial"], gaps["clock"]
            remaining = mark["remaining_gap"]
            low, high = clock["ci95"] or (None, None)
            remaining_low, remaining_high = remaining["ci95"] or (None, None)
            yield {
                "agent": name, "minute": minute, "active": mark["n"],
                "active_passes": mark["passes"],
                "initial_pairs": initial["n"], "clock_pairs": clock["n"],
                "tickets": clock["tasks"],
                "remaining_pairs": remaining["n"],
                "remaining_clock_mean_abs_log2_error": remaining["from_bits"],
                "remaining_progress_mean_abs_log2_error": remaining["to_bits"],
                "remaining_progress_minus_clock": remaining["mean"],
                "remaining_gap_low95": remaining_low, "remaining_gap_high95": remaining_high,
                "initial_mean_abs_log2_error": initial["from_bits"],
                "progress_on_initial_pairs_mean_abs_log2_error": initial["to_bits"],
                "clock_mean_abs_log2_error": clock["from_bits"],
                "progress_mean_abs_log2_error": clock["to_bits"],
                "gap_low95": low, "gap_high95": high,
                "progress_closer": clock["improved"], "clock_closer": clock["worse"],
                "tied": clock["tied"],
                "progress_minus_clock": clock["mean"],
                "progress_minus_initial": initial["mean"],
                "active_progress_brier": mark["delivery"]["progress"]["mean"],
                "active_clock_brier": mark["delivery"]["clock"]["mean"],
                "remaining_progress_closer": remaining["improved"],
                "remaining_clock_closer": remaining["worse"],
                "remaining_tied": remaining["tied"],
            }


def write(path, records):
    rows = list(records)
    with path.open("w", newline="") as stream:
        if not rows:
            return
        writer = csv.DictWriter(stream, fieldnames=rows[0].keys(), lineterminator="\n")
        writer.writeheader()
        writer.writerows(rows)
