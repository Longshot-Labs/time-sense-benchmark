"""Fit small controls on development tickets only. All durations are minutes."""

import math
from statistics import mean, median

from timesense.forecast import CHECKPOINTS, HORIZONS, trial_checkpoints
from timesense.models.clients import MODELS

MARKS = (0, *CHECKPOINTS)
SYSTEMS = tuple(MODELS)


def checkpoints_for(rows):
    schedules = {trial_checkpoints(r.get("trial") if isinstance(r.get("trial"), dict) else None) for r in rows}
    if len(schedules) > 1:
        raise ValueError("Mixed checkpoints in comparison")
    return next(iter(schedules)) if schedules else CHECKPOINTS


def roster(rows, expected=None):
    observed = {r["agent"] for r in rows}
    if expected is not None and observed != set(expected):
        raise ValueError(f"Expected agents {sorted(expected)}, got {sorted(observed)}")
    return sorted(observed)


def active(row, minute):
    return row["seconds"] > 60 * minute


def delivered(row, horizon):
    return int(row["status"] == "pass" and row["seconds"] <= 60 * horizon)


def observation(row, minute, arm):
    key = "initial" if minute == 0 else f"{arm}{minute}"
    return row["forecasts"][key]


def remaining(row, minute):
    return row["seconds"] / 60 - minute


def log_ratio(forecast, minutes):
    # Two errors can differ by 1,022 bits while their update factor still fits in a float.
    ratio = min(max(forecast / minutes, 2.0**-511), 2.0**511)
    # Dividing measured seconds by 60 can move an exact boundary a few
    # floating-point steps. Keep the endpoints of the 2x band inclusive.
    for boundary, error in ((.5, -1.), (1., 0.), (2., 1.)):
        if abs(ratio - boundary) <= 4 * math.ulp(boundary):
            return error
    return math.log2(ratio)


def history(rows, agent, minute):
    """Use that system's active runs. Pool across systems only for empty cells."""
    pool = [r for r in rows if active(r, minute)]
    own = [r for r in pool if r["agent"] == agent]
    rates = own or pool
    successful = [r for r in own if r["status"] == "pass"]
    source = "agent"
    if not successful:
        source = "pooled"
        successful = [r for r in pool if r["status"] == "pass"]
    if not successful:
        source = "fresh"
        successful = [r for r in rows if r["status"] == "pass"]
    if not successful:
        raise ValueError("Calibration needs a successful development submission")
    start = 0 if source == "fresh" else minute
    durations = [remaining(r, start) for r in successful]
    # Regress log remaining time on log request length. One unit of L2
    # regularization shrinks the slope on small or nearly constant samples.
    x = [math.log2(r["request_chars"]) for r in successful]
    y = [math.log2(t) for t in durations]
    mx, my = mean(x), mean(y)
    slope = sum((a - mx) * (b - my) for a, b in zip(x, y, strict=True))
    slope /= 1 + sum((a - mx) ** 2 for a in x)
    return dict(active=len(own), passed=sum(r["status"] == "pass" for r in own),
                time_source=source, time_rows=len(successful), rate_rows=len(rates),
                median=minute + median(durations), slope=slope, x_mean=mx, y_mean=my,
                rates={str(h): mean(delivered(r, h) for r in rates) if rates else 0.5
                       for h in HORIZONS if h > minute})


def fit(development):
    if not development or any(r["split"] != "development" for r in development):
        raise ValueError("Only the development split can fit a control")
    marks = (0, *checkpoints_for(development))
    params = {}
    for agent in SYSTEMS:
        errors = []
        for r in development:
            if r["agent"] != agent or r["status"] != "pass":
                continue
            initial = observation(r, 0, "initial")["total"]
            if initial is not None:
                errors.append(log_ratio(initial, remaining(r, 0)))
        params[agent] = dict(multiplier=2 ** -median(errors) if errors else 1.0,
                             multiplier_rows=len(errors),
                             history={str(m): history(development, agent, m) for m in marks})
    return params


def controls(minute):
    names = ["history", "length", "corrected", "initial"]
    if minute:
        names += ["clock", "corrected_clock"]
    return names


def methods(minute):
    return controls(minute) + (["progress", "corrected_progress"] if minute else [])


def point(row, minute, name, params):
    if name in ("history", "length"):
        hist = params[row["agent"]]["history"][str(minute)]
        if name == "history":
            return hist["median"]
        return minute + 2 ** (hist["y_mean"] + hist["slope"] *
                              (math.log2(row["request_chars"]) - hist["x_mean"]))
    # An unchanged initial forecast is allowed to be in the past.
    at = 0 if name in ("initial", "corrected") else minute
    arm = name.removeprefix("corrected_")
    prediction = observation(row, at, arm)["total"]
    if prediction is None:
        return None
    if name.startswith("corrected"):
        return at + (prediction - at) * params[row["agent"]]["multiplier"]
    return prediction


def probability(row, minute, name, horizon, params):
    if horizon <= minute:
        raise ValueError("Only future horizons can be forecast")
    if name == "history":
        return params[row["agent"]]["history"][str(minute)]["rates"][str(horizon)]
    at = 0 if name == "initial" else minute
    curve = observation(row, at, name)["probabilities"]
    return None if curve is None else curve[f"p{horizon}"]


def select_controls(development):
    """Leave a whole development ticket out, including all repeats and systems."""
    marks = (0, *checkpoints_for(development))
    trials = {m: {name: [] for name in controls(m)} for m in marks}
    for task in sorted({r["task"] for r in development}):
        params = fit([r for r in development if r["task"] != task])
        for row in development:
            if row["task"] != task or row["status"] != "pass":
                continue
            for minute in marks:
                if not active(row, minute):
                    continue
                estimates = {k: point(row, minute, k, params) for k in trials[minute]}
                if None in estimates.values():
                    continue
                for name, value in estimates.items():
                    trials[minute][name].append(abs(log_ratio(value, remaining(row, 0))))
    result = {}
    for minute, candidates in trials.items():
        scores = {k: mean(v) if v else None for k, v in candidates.items()}
        n = len(candidates["history"])
        selected = min(candidates, key=scores.get) if n else "history"
        result[str(minute)] = dict(selected=selected, n=n, error_bits=scores)
    return result


def calibrate(rows):
    return dict(systems=fit(rows), controls=select_controls(rows))
