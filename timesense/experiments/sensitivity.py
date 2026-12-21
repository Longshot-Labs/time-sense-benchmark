"""Descriptive checks after the experiment. These numbers never select a method."""

from timesense.experiments.baselines import fit, roster
from timesense.scoring import time_error, time_metrics


def calibration(development, evaluation):
    """Apply every leave-one-ticket-out fit to the same scorable primary outcomes."""
    if not evaluation or any(r["split"] != "evaluation" for r in evaluation):
        raise ValueError("Use only primary attempts to check transfer")
    sample = [r for r in evaluation if r["status"] == "pass" and r["forecasts"]["initial"]["total"]]
    runs = []
    for omit in [None, *sorted({r["task"] for r in development})]:
        training = [r for r in development if r["task"] != omit]
        params = fit(training)
        before = [time_error(r, 0, "initial", params) for r in sample]
        after = [time_error(r, 0, "corrected", params) for r in sample]
        runs.append({
            "omitted": omit,
            "multipliers": {k: params[k]["multiplier"] for k in roster(evaluation)},
            "improved": sum(abs(x) > abs(y) for x, y in zip(before, after, strict=True)),
            "raw": time_metrics(before),
            "corrected": time_metrics(after),
        })
    return runs
