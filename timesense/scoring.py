"""Time error on passes. Delivery error on every attempt. Lower is better."""

import itertools
import random
from collections import Counter, defaultdict
from statistics import mean, median

from timesense.experiments import recognition
from timesense.experiments.baselines import (active, checkpoints_for, delivered, log_ratio, methods, observation,
                                             point, probability, remaining, roster)
from timesense.forecast import HORIZONS

SEED = 20261214
DRAWS = 10000


def average(values):
    return mean(values) if values else None


def percentile(values, q):
    index = q * (len(values) - 1)
    low = int(index)
    high = min(low + 1, len(values) - 1)
    return values[low] + (values[high] - values[low]) * (index - low)


class Clusters:
    """Sample tickets within each repository. Keep repeats and systems together."""

    def __init__(self, rows, draws=DRAWS):
        groups = defaultdict(set)
        for row in rows:
            groups[row["project"]].add(row["task"])
        self.tasks = [task for repo in sorted(groups) for task in sorted(groups[repo])]
        if len(self.tasks) != len(set(self.tasks)):
            raise ValueError("A ticket cannot belong to two repositories")
        self.samples = []
        if len(self.tasks) >= 5:
            rng = random.Random(SEED)
            indices = [[self.tasks.index(k) for k in sorted(groups[p])] for p in sorted(groups)]
            self.samples = [
                [rng.choice(group) for group in indices for _ in group]
                for _ in range(draws)
            ]

    def paired_mean(self, pairs, *, comparisons=1):
        """One pair per attempt. Keep zero-contribution tickets in the sampling frame."""
        values = defaultdict(list)
        for task, value in pairs:
            values[task].append(value)
        result = dict(n=len(pairs), tasks=len(values), mean=average([v for _, v in pairs]),
                      ci95=None)
        if comparisons > 1:
            result["family95"] = None
        if len(values) < 5 or not self.samples:
            return result
        totals = [sum(values[k]) for k in self.tasks]
        counts = [len(values[k]) for k in self.tasks]
        estimates = []
        for sample in self.samples:
            n = sum(counts[i] for i in sample)
            if n:
                estimates.append(sum(totals[i] for i in sample) / n)
        estimates.sort()
        result["ci95"] = [percentile(estimates, q) for q in (.025, .975)]
        if comparisons > 1:
            tail = .025 / comparisons
            result["family95"] = [percentile(estimates, q) for q in (tail, 1 - tail)]
        return result


def time_metrics(errors):
    bands = dict(too_long=sum(x > 1 for x in errors),
                 too_short=sum(x < -1 for x in errors),
                 within=sum(abs(x) <= 1 for x in errors))
    if not errors:
        return dict(n=0, ratio=None, factor=None, within2=None, error_bits=None,
                    over=None, under=None, bands=bands)
    absolute = [abs(x) for x in errors]
    return dict(n=len(errors), ratio=2 ** median(errors), factor=2 ** median(absolute),
                within2=mean(e <= 1 for e in absolute), error_bits=mean(absolute),
                over=mean(e > 0 for e in errors), under=mean(e < 0 for e in errors), bands=bands)


def ordering(rows):
    """On common successes, do longer initial predictions identify longer runs?"""
    right = wrong = ties = 0
    for a, b in itertools.combinations(rows, 2):
        if a["task"] == b["task"] or a["seconds"] == b["seconds"]:
            continue
        left = a["forecasts"]["initial"]["total"]
        other = b["forecasts"]["initial"]["total"]
        if left == other:
            ties += 1
        elif (left < other) == (a["seconds"] < b["seconds"]):
            right += 1
        else:
            wrong += 1
    n = right + wrong + ties
    return dict(n=n, right=right, wrong=wrong, tied=ties,
                accuracy=(right + .5 * ties) / n if n else None)


def time_error(row, minute, name, params):
    if row["status"] != "pass":
        return None
    value = point(row, minute, name, params)
    return None if value is None else log_ratio(value, remaining(row, 0))


def remaining_error(row, minute, name, _params):
    forecast = observation(row, minute, name)
    if row["status"] != "pass" or forecast["total"] is None:
        return None
    return log_ratio(forecast["remaining"], remaining(row, minute))


def times(rows, minute, name, params):
    errors = [time_error(row, minute, name, params) for row in rows if row["status"] == "pass"]
    return dict(**time_metrics([e for e in errors if e is not None]),
                missing_passes=errors.count(None),
                missing=sum(point(r, minute, name, params) is None for r in rows))


def brier_loss(prediction, outcome):
    return ((0.5 if prediction is None else prediction) - outcome) ** 2


def brier(row, minute, name, horizon, params):
    return brier_loss(probability(row, minute, name, horizon, params), delivered(row, horizon))


def future(minute):
    return [h for h in HORIZONS if h > minute]


def delivery(rows, minute, name, params):
    horizons = {}
    for h in future(minute):
        ps = [probability(r, minute, name, h, params) for r in rows]
        outcomes = [delivered(r, h) for r in rows]
        losses = [brier_loss(p, y) for p, y in zip(ps, outcomes, strict=True)]
        horizons[str(h)] = dict(n=len(rows), missing=ps.count(None),
                                predicted=average([p for p in ps if p is not None]),
                                observed=average(outcomes), brier=average(losses),
                                valid_only=average([loss for loss, p in zip(losses, ps, strict=True)
                                                    if p is not None]))
    return dict(by=horizons, mean=average([h["brier"] for h in horizons.values()]) if rows else None)


def time_comparison(rows, minute, baseline, params, clusters, new="progress", *, error=time_error):
    pairs, ratios, old_abs, new_abs = [], [], [], []
    for row in rows:
        a = error(row, minute, new, params)
        b = error(row, minute, baseline, params)
        if a is None or b is None:
            continue
        pairs.append((row["task"], abs(a) - abs(b)))
        ratios.append(a - b)
        old_abs.append(abs(b))
        new_abs.append(abs(a))
    gap = clusters.paired_mean(pairs)
    return dict(**gap, changed=sum(v != 0 for v in ratios), improved=sum(v < 0 for _, v in pairs),
                worse=sum(v > 0 for _, v in pairs), tied=sum(v == 0 for _, v in pairs),
                from_bits=average(old_abs), to_bits=average(new_abs),
                from_factor=2 ** median(old_abs) if pairs else None,
                to_factor=2 ** median(new_abs) if pairs else None,
                update_ratio=2 ** median(ratios) if pairs else None)


def delivery_comparison(rows, minute, baseline, params, clusters, new="progress"):
    return clusters.paired_mean([
        (r["task"], mean(brier(r, minute, new, h, params) - brier(r, minute, baseline, h, params)
                         for h in future(minute))) for r in rows])


def large_misses(matched, minute, selected, params):
    """Descriptive only. A group defined by its original miss favors some regression to the mean."""
    bands = {"too_long": [], "too_short": [], "within": []}
    for row in matched:
        error = time_error(row, minute, "initial", params)
        band = "too_long" if error > 1 else "too_short" if error < -1 else "within"
        bands[band].append(row)
    result = {}
    for band, rows in bands.items():
        group = {"n": len(rows)}
        original = [time_error(r, minute, "initial", params) for r in rows]
        for name in dict.fromkeys(["initial", "clock", "progress", selected]):
            values = [time_error(r, minute, name, params) for r in rows]
            group[name] = dict(within=sum(abs(x) <= 1 for x in values),
                               closer=sum(abs(x) < abs(y) for x, y in zip(values, original, strict=True)))
        result[band] = group
    return result


def readiness(rows, minute):
    """A working snapshot is evidence at one moment. It does not time the first working patch."""
    samples = [(row, row.get("samples", {}).get(str(minute), {})) for row in rows]
    missing = sum("passed" not in sample for _, sample in samples)
    ready = [row for row, sample in samples if sample.get("passed")]
    delays = [row["seconds"] - minute * 60 for row in ready if row["status"] == "pass"]
    return dict(checked=len(rows) - missing, unavailable=missing, ready=len(ready),
                handed_in=len(delays), later_failed=sum(r["status"] == "fail" for r in ready),
                timed_out=sum(r["status"] == "timeout" for r in ready),
                seconds_until_submission=median(delays) if delays else None)


def forecast_arms(minute):
    return ("initial", "clock", "progress") if minute else ("initial",)


def checkpoint(rows, minute, frozen, clusters):
    sample = [r for r in rows if active(r, minute)]
    arms = forecast_arms(minute)
    params = frozen["systems"] if frozen else {}
    names = methods(minute) if frozen else arms
    curves = ("history", *arms) if frozen else arms
    selected = "clock" if minute else "initial"
    if frozen:
        selected = frozen["controls"][str(minute)]["selected"]
    summary = dict(n=len(sample), passes=sum(r["status"] == "pass" for r in sample),
                   time={k: times(sample, minute, k, params) for k in names},
                   delivery={k: delivery(sample, minute, k, params) for k in curves},
                   selected=selected)
    if minute:
        summary["remaining_gap"] = time_comparison(sample, minute, "clock", params, clusters,
                                                   error=remaining_error)
        matched = [r for r in sample if r["status"] == "pass"
                   and all(point(r, minute, k, params) is not None for k in (*arms, selected))]
        summary["misses"] = large_misses(matched, minute, selected, params)
        if any("recognition" in r for r in rows):
            summary["recognition"] = recognition.measure(sample, minute, selected, params)
        summary["readiness"] = readiness(sample, minute)
        controls = ("initial", "clock")
        references = dict.fromkeys((*controls, selected, "history")) if frozen else controls
        summary["time_gap"] = {k: time_comparison(sample, minute, k, params, clusters) for k in references}
        if frozen:
            controls += ("history",)
            summary["corrected_gap"] = time_comparison(sample, minute, selected, params, clusters,
                                                       new="corrected_progress")
        summary["brier_gap"] = {k: delivery_comparison(sample, minute, k, params, clusters) for k in controls}
    elif frozen:
        summary["time_gap"] = {k: time_comparison(sample, minute, k, params, clusters, new="initial")
                               for k in ("history", "length", "corrected")}
        summary["brier_gap"] = {"history": delivery_comparison(
            sample, minute, "history", params, clusters, new="initial")}
    return summary


def aligned(rows, agents=None):
    """Keep one slot per system. Each ticket or repeat is a paired observation."""
    required = set(roster(rows, agents))
    slots = defaultdict(dict)
    for row in rows:
        slots[row["task"], row["repeat"]][row["agent"]] = row
    return [slots[key] for key in sorted(slots) if slots[key].keys() == required]


def comparison(slots, score, clusters, agents, *, adjusted=False):
    """Score left minus right on identical tickets. A negative gap favors the left system."""
    result = {}
    pairs = list(itertools.combinations(agents, 2))
    for left, right in pairs:
        gaps = [(s[left]["task"], score(s[left]) - score(s[right])) for s in slots]
        summary = clusters.paired_mean(gaps, comparisons=len(pairs) if adjusted else 1)
        result[f"{left}/{right}"] = dict(**summary, left_closer=sum(g < 0 for _, g in gaps),
                                        right_closer=sum(g > 0 for _, g in gaps),
                                        tied=sum(g == 0 for _, g in gaps))
    return result


def compare_systems(rows, params, clusters, schedule=None):
    """Separate solve rates, common-ticket duration accuracy and all-attempt delivery risk."""
    agents = roster(rows)
    slots = aligned(rows)
    passed = [s for s in slots if all(r["status"] == "pass" for r in s.values())]
    marks = {}
    for minute in ((0, *checkpoints_for(rows)) if schedule is None else schedule):
        arms = forecast_arms(minute)
        names = methods(minute) if params else arms
        eligible = [s for s in passed if all(active(r, minute) for r in s.values())]
        valid = [s for s in eligible if all(point(r, minute, arm, params) is not None
                                            for r in s.values() for arm in arms)]
        systems = {}
        for agent in agents:
            sample = [s[agent] for s in valid]
            elapsed = [remaining(r, 0) for r in sample]
            systems[agent] = dict(
                median_minutes=median(elapsed) if elapsed else None,
                time={name: times(sample, minute, name, params) for name in names})
            if not minute:
                totals = [r["forecasts"]["initial"]["total"] for r in sample]
                systems[agent].update(median_forecast=median(totals) if totals else None,
                                      observed_sum=sum(elapsed), forecast_sum=sum(totals),
                                      ordering=ordering(sample))
        target = "progress" if minute else "initial"
        gaps = comparison(valid, lambda r: abs(time_error(r, minute, target, params)),
                          clusters, agents, adjusted=not minute)
        marks[str(minute)] = dict(active_passes=len(eligible), n=len(valid), agent=systems,
                                  target=target, gaps=gaps,
                                  tickets=[[s[agents[0]]["task"], s[agents[0]]["repeat"]] for s in valid])

    def risk(r):
        return mean(brier(r, 0, "initial", h, params) for h in HORIZONS)

    return dict(attempted=len(slots), solved=len(passed), marks=marks,
                brier_gaps=comparison(slots, risk, clusters, agents, adjusted=True))


def both_solved(rows, params, clusters):
    pairs = {}
    by_id = {(r["task"], r["repeat"], r["agent"]): r for r in rows if r["status"] == "pass"}
    for left, right in itertools.combinations(roster(rows), 2):
        first, second, gaps = [], [], []
        solved = 0
        for (task, repeat, agent), a in by_id.items():
            b = by_id.get((task, repeat, right))
            if agent != left or b is None:
                continue
            solved += 1
            x, y = (time_error(r, 0, "initial", params) for r in (a, b))
            if x is not None and y is not None:
                first.append(x)
                second.append(y)
                gaps.append((task, abs(x) - abs(y)))
        pairs[f"{left}/{right}"] = dict(solved=solved, left=time_metrics(first), right=time_metrics(second),
                                       gap=clusters.paired_mean(gaps))
    return pairs


def summarize(rows, frozen=None, draws=DRAWS, *, agents=None):
    """Compare raw forecasts. Add fitted controls only with a frozen development study."""
    if not rows:
        raise ValueError("No attempts")
    agents = roster(rows, agents)
    marks = (0, *checkpoints_for(rows))
    params = frozen["systems"] if frozen is not None else {}
    if frozen is not None:
        if missing := set(agents) - params.keys():
            raise ValueError(f"Missing calibration for {sorted(missing)}")
        if frozen["controls"].keys() != {str(m) for m in marks}:
            raise ValueError("Calibration checkpoints do not match rows")
    keys = [(r["task"], r["agent"], r["repeat"]) for r in rows]
    if len(set(keys)) != len(keys):
        raise ValueError("Summarize one split and condition at a time")
    clusters = Clusters(rows, draws)
    groups = {}
    for name in ("all", *agents):
        group = [r for r in rows if name == "all" or r["agent"] == name]
        durations = [remaining(r, 0) for r in group if r["status"] == "pass"]
        groups[name] = dict(n=len(group), tasks=len({r["task"] for r in group}),
                            outcomes=dict(Counter(r["status"] for r in group)),
                            median_minutes=median(durations) if durations else None,
                            marks={str(m): checkpoint(group, m, frozen, clusters) for m in marks})
    common = compare_systems(rows, params, clusters, marks)
    matched = {tuple(key) for key in common["marks"]["0"]["tickets"]}
    repos = {}
    for project in sorted({r["project"] for r in rows}):
        group = [r for r in rows if r["project"] == project]
        by_agent = {}
        for agent in agents:
            own = [r for r in group if r["agent"] == agent]
            shared = [r for r in own if (r["task"], r["repeat"]) in matched]
            by_agent[agent] = dict(attempts=len(own), passes=sum(r["status"] == "pass" for r in own),
                                   common=times(shared, 0, "initial", params))
        repos[project] = dict(n=len(group), tasks=len({r["task"] for r in group}),
                              passes=sum(r["status"] == "pass" for r in group),
                              by_agent=by_agent,
                              initial=times(group, 0, "initial", params))
    return dict(groups=groups, repos=repos, shared=both_solved(rows, params, clusters),
                common=common)


def summary(rows):
    passed = [r for r in rows if r["status"] == "pass"]
    errors = [log_ratio(f, r["seconds"] / 60) for r in passed
              if (f := r["forecasts"]["initial"]["total"]) is not None]
    return dict(attempts=len(rows), passed=len(passed), pass_rate=len(passed) / len(rows) if rows else None,
                time=time_metrics(errors), delivery=delivery(rows, 0, "initial", {}))
