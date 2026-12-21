"""Describe recorded CLI intervals without inferring how a model spent its time."""

from collections import defaultdict
from itertools import accumulate
from statistics import median

from timesense.experiments.baselines import roster
from timesense.reporting.receipts import require


def calls(row):
    for forecast in row["forecasts"].values():
        yield forecast["point_call"]
        yield forecast["curve_call"]


def trial_calls(row):
    yield row["build"]
    yield from calls(row)
    for label in row.get("recognition", {}).values():
        yield label["call"]


def peak_concurrency(calls):
    """Count an end before a start at the same timestamp."""
    edges = []
    for call in calls:
        edges.extend([(call["started"], 1), (call["ended"], -1)])
    return max(accumulate(delta for _, delta in sorted(edges)), default=0)


def check_schedule(rows, *, workers=1):
    """Audit each identified machine. Without worker IDs, keep the one-call-per-model rule."""
    require(type(workers) is int and workers > 0, "Expected a positive worker count")
    rows = list(rows)
    tagged = any("worker_id" in r.get("trial", {}) for r in rows)
    intervals = defaultdict(list)
    for row in rows:
        lane = row["agent"]
        if tagged:
            lane = row.get("trial", {}).get("worker_id")
            require(type(lane) is int and lane > 0, "Every trial needs a positive worker ID")
        for call in trial_calls(row):
            intervals[lane].append((call["started"], call["ended"]))
    if tagged:
        require(len(intervals) <= workers, "More worker IDs than declared workers")
    for lane, series in intervals.items():
        until = ""
        for start, end in sorted(series):
            require(until <= start <= end, f"Overlapping calls for {lane}")
            until = end
    peak = peak_concurrency(r["build"] for r in rows)
    require(peak <= workers, "Exceeded simultaneous build limit")
    return peak


def shell_seconds(row, *, since=0):
    """Time from a cutoff to submission or timeout with at least one shell command open."""
    total, last = 0, since
    for call in sorted(row["activity"], key=lambda item: item["start"]):
        start = max(call["start"], last)
        end = min(row["seconds"], call.get("end", row["seconds"]))
        total += max(end - start, 0)
        last = max(end, last)
    return total


def overhead(row, *, initial):
    return sum(f[k]["elapsed_seconds"] for name, f in row["forecasts"].items()
               if (name == "initial") == initial for k in ("point_call", "curve_call"))


def describe(rows, common):
    """Build behavior on common passes. Forecast overhead on every attempt."""
    included = {tuple(ticket) for ticket in common["marks"]["0"]["tickets"]}
    systems = {}
    for agent in roster(rows):
        all_rows = [r for r in rows if r["agent"] == agent]
        solved = [r for r in all_rows if (r["task"], r["repeat"]) in included]
        initial = [overhead(r, initial=True) for r in all_rows]
        offline = [overhead(r, initial=False) for r in all_rows]
        labels = [item["call"]["elapsed_seconds"] for r in all_rows
                  for item in r.get("recognition", {}).values()]
        elapsed = sum(r["seconds"] for r in solved)
        busy = sum(shell_seconds(r) for r in solved)
        systems[agent] = dict(
            attempts=len(all_rows), common=len(solved), build_seconds=elapsed, shell_seconds=busy,
            shell_share=busy / elapsed if elapsed else None,
            median_calls=median(len(r["activity"]) for r in solved) if solved else None,
            initial_median_seconds=median(initial), initial_seconds=sum(initial),
            replay_seconds=sum(offline), forecast_calls=sum(1 for r in all_rows for _ in calls(r)),
            recognition_seconds=sum(labels), recognition_calls=len(labels),
        )
    return systems
