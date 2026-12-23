"""Fit small controls on development tickets only. All durations are minutes."""

import math
from statistics import mean, median

from timesense import scoring
from timesense.benchmarks.cases import sha
from timesense.forecast import CHECKPOINTS
from timesense.models.clients import MODELS
from timesense.scoring import active, classify, delivered, log_ratio, remaining, remaining_error

MARKS = (0, *CHECKPOINTS)
SYSTEMS = tuple(MODELS)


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
                       for h in scoring.future(minute)})


def fit(development):
    if not development or any(r["split"] != "development" for r in development):
        raise ValueError("Only the development split can fit a control")
    params = {}
    for agent in SYSTEMS:
        errors = [e for r in development if r["agent"] == agent
                  and (e := scoring.time_error(r, 0, "initial")) is not None]
        params[agent] = dict(multiplier=2 ** -median(errors) if errors else 1.0,
                             multiplier_rows=len(errors),
                             history={str(m): history(development, agent, m) for m in MARKS})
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
    if not name.startswith("corrected"):
        return scoring.point(row, minute, name)
    arm = "initial" if name == "corrected" else name.removeprefix("corrected_")
    at = 0 if arm == "initial" else minute
    prediction = scoring.point(row, minute, arm)
    return None if prediction is None else at + (prediction - at) * params[row["agent"]]["multiplier"]


def probability(row, minute, name, horizon, params):
    if name != "history":
        return scoring.probability(row, minute, name, horizon)
    if horizon <= minute:
        raise ValueError("Only future horizons can be forecast")
    return params[row["agent"]]["history"][str(minute)]["rates"][str(horizon)]


def select_controls(development):
    """Leave a whole development ticket out, including all repeats and systems."""
    trials = {m: {name: [] for name in controls(m)} for m in MARKS}
    for task in sorted({r["task"] for r in development}):
        params = fit([r for r in development if r["task"] != task])
        for row in development:
            if row["task"] != task or row["status"] != "pass":
                continue
            for minute in MARKS:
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


def fitted(row, minute, params):
    """Add fitted forecasts to a copy so raw and fitted arms use the same metrics."""
    forecasts = {f"{k}{minute}": dict(total=point(row, minute, k, params))
                 for k in methods(minute) if k not in scoring.forecast_arms(minute)}
    forecasts[f"history{minute}"]["probabilities"] = {
        f"p{h}": probability(row, minute, "history", h, params) for h in scoring.future(minute)}
    return dict(row, forecasts=row["forecasts"] | forecasts)


def checkpoint(rows, minute, frozen, clusters, *, raw=None):
    """Compare blind forecasts with the controls selected on development tickets."""
    mark = raw if raw is not None else scoring.checkpoint(rows, minute, clusters)
    params = frozen["systems"]
    sample = [fitted(r, minute, params) for r in rows if active(r, minute)]
    selected = frozen["controls"][str(minute)]["selected"]
    mark["selected"] = selected
    mark["time"].update({k: scoring.times(sample, minute, k) for k in methods(minute) if k not in mark["time"]})
    mark["delivery"]["history"] = scoring.delivery(sample, minute, "history")
    target = "progress" if minute else "initial"
    references = ("history", selected) if minute else ("history", "length", "corrected")
    gaps = mark.setdefault("time_gap", {})
    for name in references:
        if name not in gaps:
            gaps[name] = scoring.time_comparison(sample, minute, name, clusters, new=target)
    mark.setdefault("brier_gap", {})["history"] = scoring.delivery_comparison(
        sample, minute, "history", clusters, new=target)
    if minute:
        names = dict.fromkeys((*scoring.forecast_arms(minute), selected))
        mark["misses"] = scoring.large_misses(sample, minute, names)
        mark["corrected_gap"] = scoring.time_comparison(sample, minute, selected, clusters, new="corrected_progress")
    return mark


def summarize(rows, frozen, draws=scoring.DRAWS, *, agents=None):
    if missing := {r["agent"] for r in rows} - frozen["systems"].keys():
        raise ValueError(f"Missing calibration for {sorted(missing)}")
    if frozen["controls"].keys() != {str(m) for m in MARKS}:
        raise ValueError("Calibration checkpoints do not match rows")
    clusters = scoring.Clusters(rows, draws)
    report = scoring.report(rows, clusters, agents=agents)
    for name, group in report["groups"].items():
        own = [r for r in rows if name == "all" or r["agent"] == name]
        for minute in MARKS:
            checkpoint(own, minute, frozen, clusters, raw=group["marks"][str(minute)])
            if name == "all":
                continue
            common = report["common"]["marks"][str(minute)]
            tickets = {tuple(key) for key in common["tickets"]}
            shared = [fitted(r, minute, frozen["systems"]) for r in own if (r["task"], r["repeat"]) in tickets]
            times = common["agent"][name]["time"]
            times.update({k: scoring.times(shared, minute, k) for k in methods(minute) if k not in times})
    return report


def scores(summary, rows, frozen):
    """One record for each attempt at the start and at each active checkpoint."""
    params = frozen["systems"]
    names = methods(CHECKPOINTS[0])
    for minute in MARKS:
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
                "snapshot_state": state,
                "control": selected,
                **{f"{k}_minutes": v for k, v in estimates.items()},
                **{f"{k}_remaining_log2_error": remaining_error(r, minute, k) if minute else None
                   for k in ("clock", "progress")},
                **{f"{k}_log2_error": log_ratio(v, actual) if v and actual else None
                   for k, v in estimates.items()},
                "original_error_band": classify(old, actual) if old and actual else None,
                "clock_judgment": labels.get(f"clock{mark}", {}).get("label"),
                "progress_judgment": labels.get(f"progress{mark}", {}).get("label"),
                "id": r["id"],
            }
