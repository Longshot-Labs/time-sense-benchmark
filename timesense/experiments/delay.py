"""Paired runner experiment. Keep injected waiting and realized delivery gaps distinct."""

from collections import Counter, defaultdict
from decimal import Decimal
from statistics import median

from timesense.experiments.baselines import active, checkpoints_for
from timesense.forecast import trial_checkpoints

DELAY = 75
SLOWER = 30


def contrast(ready, queued, minute):
    """Compare two forecasts at the same elapsed time on both runs."""
    pair = (ready, queued)
    if not all(active(r, minute) for r in pair):
        return {"excluded": "already ended"}
    if not all(str(minute) in r["runner"]["visible_at"] for r in pair):
        return {"excluded": "runner message unavailable"}
    changes = {}
    for condition in ("progress", "clock"):
        estimates = [r["forecasts"][f"{condition}{minute}"] for r in pair]
        if any(f["total"] is None for f in estimates):
            return {"excluded": "invalid estimate"}
        # Both calls have the same elapsed time. Subtract the reported minutes
        # directly so equal decimal changes do not acquire a direction.
        left, right = (Decimal(str(f["remaining"])) for f in estimates)
        changes[condition] = 60 * (right - left)
    changes["net"] = changes["progress"] - changes["clock"]
    return {name: float(value) for name, value in changes.items()}


def pair_record(ready, queued):
    for name in ("task", "project", "agent", "repeat"):
        if ready[name] != queued[name]:
            raise ValueError("Mismatched queue pair")
    for name in ("image", "grader", "request_sha256", "forecast_protocol", "desk_sha256",
                 "queue_gate_sha256", "system"):
        if ready["trial"][name] != queued["trial"][name]:
            raise ValueError(f"Different {name} in queue pair")
    marks = trial_checkpoints(ready["trial"])
    if marks != trial_checkpoints(queued["trial"]):
        raise ValueError("Different checkpoints in queue pair")
    gap = None
    if ready["status"] == queued["status"] == "pass":
        gap = float(Decimal(str(queued["seconds"])) - Decimal(str(ready["seconds"])))
    return dict(task=ready["task"], agent=ready["agent"], ready=ready["id"], queued=queued["id"],
                queued_first=queued["build"]["started"] < ready["build"]["started"],
                measured_queue=queued["runner"]["waited"], actual_gap=gap,
                updates={str(m): contrast(ready, queued, m) for m in marks})


def center(rows):
    return median(rows) if rows else None


def sensitivity(data, minute):
    """All paired passes remain visible, even if the queue made little difference."""
    updates = [(r, r["updates"][str(minute)]) for r in data]
    eligible = [(r, u) for r, u in updates if "excluded" not in u]
    matched = [(r, u) for r, u in eligible if r["actual_gap"] is not None]
    slower = [(r, u) for r, u in matched if r["actual_gap"] >= SLOWER]

    def group(rows):
        result = dict(n=len(rows), tasks=len({r["task"] for r, _ in rows}))
        for name in ("progress", "clock", "net"):
            deltas = [u[name] for _, u in rows]
            result[name] = dict(median_seconds=center(deltas), up=sum(d > 0 for d in deltas),
                                down=sum(d < 0 for d in deltas), tied=deltas.count(0))
        return result

    return dict(excluded=dict(Counter(u["excluded"] for _, u in updates if "excluded" in u)),
                visible=group(eligible), passed=group(matched), slower=group(slower))


def analyze(rows):
    pairs = defaultdict(dict)
    for r in rows:
        key = (r["task"], r["agent"], r["repeat"])
        wait = r["trial"]["queue_seconds"]
        if wait not in (0, DELAY) or wait in pairs[key]:
            raise ValueError("Unknown or duplicate queue assignment")
        pairs[key][wait] = r
    if any(set(pair) != {0, DELAY} for pair in pairs.values()):
        raise ValueError("Incomplete queue pair")
    data = [pair_record(pair[0], pair[DELAY]) for _, pair in sorted(pairs.items())]
    gaps = [p["actual_gap"] for p in data if p["actual_gap"] is not None]
    outcomes = {str(wait): dict(Counter(p[wait]["status"] for p in pairs.values()))
                for wait in (0, DELAY)}
    return dict(pairs=data, outcomes=outcomes, paired_passes=len(gaps), median_gap=center(gaps),
                slower=sum(g >= SLOWER for g in gaps), faster=sum(g < 0 for g in gaps),
                marks={str(m): sensitivity(data, m) for m in checkpoints_for(rows)})
