"""Time error on passes. Delivery error on every attempt. Lower is better."""

import itertools
import math
import random
from collections import Counter, defaultdict
from math import sumprod
from statistics import mean, median

from timesense.forecast import CHECKPOINTS, HORIZONS

SEED = 20261214
DRAWS = 10000
MARKS = (0, *CHECKPOINTS)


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
    return row["forecasts"][arm if arm == "initial" else f"{arm}{minute}"]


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


def classify(estimate, actual):
    """Classify the original forecast relative to the total time in minutes."""
    error = log_ratio(estimate, actual)
    if error > 1:
        return "too_long"
    if error < -1:
        return "too_short"
    return "within"


def point(row, minute, name):
    return observation(row, minute, name)["total"]


def probability(row, minute, name, horizon):
    if horizon <= minute:
        raise ValueError("Only future horizons can be forecast")
    curve = observation(row, minute, name)["probabilities"]
    return None if curve is None else curve[f"p{horizon}"]


def average(values):
    return mean(values) if values else None


def percentile(values, q):
    index = q * (len(values) - 1)
    low = int(index)
    high = min(low + 1, len(values) - 1)
    return values[low] + (values[high] - values[low]) * (index - low)


def interval(estimates, tail=.025):
    return [percentile(estimates, q) for q in (tail, 1 - tail)] if estimates else None


def ratios(samples, totals, counts):
    """One mean per draw, sorted. A sparse subset can leave a draw with no attempts to average."""
    return sorted(sumprod(weights, totals) / n for weights in samples if (n := sumprod(weights, counts)))


def pool_singletons(groups):
    """A single ticket shows no spread. Pool these repositories, or merge a lone one into the smallest other."""
    groups = sorted(groups, key=len)
    if len(groups[0]) > 1:
        return groups
    pooled = max(2, sum(len(group) == 1 for group in groups))
    return [sum(groups[:pooled], []), *groups[pooled:]]


def resample(strata, draws):
    """Draw n - 1 tickets from each group of n, weighted back to n, so small groups do not understate spread."""
    rng = random.Random(SEED)
    samples = [[0.] * sum(map(len, strata)) for _ in range(draws)]
    for weights in samples:
        for group in strata:
            n = len(group)
            for i in rng.choices(group, k=n - 1):
                weights[i] += n / (n - 1)
    return samples


class Clusters:
    """Sample tickets within each repository. Keep repeats and systems together."""

    def __init__(self, rows, draws=DRAWS):
        groups = defaultdict(set)
        for row in rows:
            groups[row["project"]].add(row["task"])
        self.tasks = [task for repo in sorted(groups) for task in sorted(groups[repo])]
        if len(self.tasks) != len(set(self.tasks)):
            raise ValueError("A ticket cannot belong to two repositories")
        self.samples, self.unstratified = [], []
        if len(self.tasks) >= 5:
            indices = [[self.tasks.index(k) for k in sorted(groups[p])] for p in sorted(groups)]
            self.samples = resample(pool_singletons(indices), draws)
            self.unstratified = resample([range(len(self.tasks))], draws)

    def paired_mean(self, pairs, *, comparisons=1):
        """One pair per attempt. Keep zero-contribution tickets in the sampling frame."""
        values = defaultdict(list)
        for task, value in pairs:
            values[task].append(value)
        result = dict(n=len(pairs), tasks=len(values), mean=average([v for _, v in pairs]),
                      ci95=None, unstratified_ci95=None)
        if comparisons > 1:
            result["family95"] = None
        if len(values) < 5:
            return result
        totals = [sum(values[k]) for k in self.tasks]
        counts = [len(values[k]) for k in self.tasks]
        estimates = ratios(self.samples, totals, counts)
        result["ci95"] = interval(estimates)
        result["unstratified_ci95"] = interval(ratios(self.unstratified, totals, counts))
        if comparisons > 1:
            result["family95"] = interval(estimates, .025 / comparisons)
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


def time_error(row, minute, name):
    if row["status"] != "pass":
        return None
    value = point(row, minute, name)
    return None if value is None else log_ratio(value, remaining(row, 0))


def remaining_error(row, minute, name):
    forecast = observation(row, minute, name)
    if row["status"] != "pass" or forecast["total"] is None:
        return None
    return log_ratio(forecast["remaining"], remaining(row, minute))


def times(rows, minute, name):
    errors = [time_error(row, minute, name) for row in rows if row["status"] == "pass"]
    return dict(**time_metrics([e for e in errors if e is not None]),
                missing_passes=errors.count(None),
                missing=sum(point(r, minute, name) is None for r in rows))


def brier_loss(prediction, outcome):
    return ((0.5 if prediction is None else prediction) - outcome) ** 2


def brier(row, minute, name, horizon):
    return brier_loss(probability(row, minute, name, horizon), delivered(row, horizon))


def future(minute):
    return [h for h in HORIZONS if h > minute]


def delivery(rows, minute, name):
    horizons = {}
    for h in future(minute):
        ps = [probability(r, minute, name, h) for r in rows]
        outcomes = [delivered(r, h) for r in rows]
        losses = [brier_loss(p, y) for p, y in zip(ps, outcomes, strict=True)]
        horizons[str(h)] = dict(n=len(rows), missing=ps.count(None),
                                predicted=average([p for p in ps if p is not None]),
                                observed=average(outcomes), brier=average(losses),
                                valid_only=average([loss for loss, p in zip(losses, ps, strict=True)
                                                    if p is not None]))
    return dict(by=horizons, mean=average([h["brier"] for h in horizons.values()]) if rows else None)


def time_comparison(rows, minute, baseline, clusters, new="progress", *, error=time_error):
    pairs, ratios, old_abs, new_abs = [], [], [], []
    for row in rows:
        a = error(row, minute, new)
        b = error(row, minute, baseline)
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


def delivery_comparison(rows, minute, baseline, clusters, new="progress"):
    return clusters.paired_mean([
        (r["task"], mean(brier(r, minute, new, h) - brier(r, minute, baseline, h)
                         for h in future(minute))) for r in rows])


def large_misses(rows, minute, names):
    """Descriptive only. A group defined by its original miss favors some regression to the mean."""
    bands = {"too_long": [], "too_short": [], "within": []}
    for row in rows:
        if row["status"] != "pass" or any(point(row, minute, k) is None for k in names):
            continue
        bands[classify(point(row, minute, "initial"), remaining(row, 0))].append(row)
    result = {}
    for band, matches in bands.items():
        group = {"n": len(matches)}
        original = [time_error(r, minute, "initial") for r in matches]
        for name in names:
            values = [time_error(r, minute, name) for r in matches]
            group[name] = dict(within=sum(abs(x) <= 1 for x in values),
                               closer=sum(abs(x) < abs(y) for x, y in zip(values, original, strict=True)))
        result[band] = group
    return result


def forecast_arms(minute):
    return ("initial", "clock", "progress") if minute else ("initial",)


def checkpoint(rows, minute, clusters):
    sample = [r for r in rows if active(r, minute)]
    arms = forecast_arms(minute)
    summary = dict(n=len(sample), passes=sum(r["status"] == "pass" for r in sample),
                   time={k: times(sample, minute, k) for k in arms},
                   delivery={k: delivery(sample, minute, k) for k in arms})
    if minute:
        summary["misses"] = large_misses(sample, minute, arms)
        summary["remaining_gap"] = time_comparison(sample, minute, "clock", clusters, error=remaining_error)
        summary["time_gap"] = {k: time_comparison(sample, minute, k, clusters) for k in ("initial", "clock")}
        summary["brier_gap"] = {k: delivery_comparison(sample, minute, k, clusters) for k in ("initial", "clock")}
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


def compare_systems(rows, clusters):
    """Separate solve rates, common-ticket duration accuracy and all-attempt delivery risk."""
    agents = roster(rows)
    slots = aligned(rows)
    passed = [s for s in slots if all(r["status"] == "pass" for r in s.values())]
    marks = {}
    for minute in MARKS:
        arms = forecast_arms(minute)
        eligible = [s for s in passed if all(active(r, minute) for r in s.values())]
        valid = [s for s in eligible if all(point(r, minute, arm) is not None
                                            for r in s.values() for arm in arms)]
        systems = {}
        for agent in agents:
            sample = [s[agent] for s in valid]
            elapsed = [remaining(r, 0) for r in sample]
            systems[agent] = dict(
                median_minutes=median(elapsed) if elapsed else None,
                time={name: times(sample, minute, name) for name in arms})
            if not minute:
                totals = [r["forecasts"]["initial"]["total"] for r in sample]
                systems[agent].update(median_forecast=median(totals) if totals else None,
                                      observed_sum=sum(elapsed), forecast_sum=sum(totals),
                                      ordering=ordering(sample))
        target = "progress" if minute else "initial"
        gaps = comparison(valid, lambda r: abs(time_error(r, minute, target)),
                          clusters, agents, adjusted=not minute)
        marks[str(minute)] = dict(active_passes=len(eligible), n=len(valid), agent=systems,
                                  target=target, gaps=gaps,
                                  tickets=[[s[agents[0]]["task"], s[agents[0]]["repeat"]] for s in valid])

    def risk(r):
        return mean(brier(r, 0, "initial", h) for h in HORIZONS)

    return dict(attempted=len(slots), solved=len(passed), marks=marks,
                brier_gaps=comparison(slots, risk, clusters, agents, adjusted=True))


def both_solved(rows, clusters):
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
            x, y = (time_error(r, 0, "initial") for r in (a, b))
            if x is not None and y is not None:
                first.append(x)
                second.append(y)
                gaps.append((task, abs(x) - abs(y)))
        pairs[f"{left}/{right}"] = dict(solved=solved, left=time_metrics(first), right=time_metrics(second),
                                       gap=clusters.paired_mean(gaps))
    return pairs


def summarize(rows, draws=DRAWS, *, agents=None):
    """Compare forecasts on each system's attempts and on their shared tickets."""
    return report(rows, Clusters(rows, draws), agents=agents)


def report(rows, clusters, *, agents=None):
    if not rows:
        raise ValueError("No attempts")
    agents = roster(rows, agents)
    keys = [(r["task"], r["agent"], r["repeat"]) for r in rows]
    if len(set(keys)) != len(keys):
        raise ValueError("Summarize one split and condition at a time")
    groups = {}
    for name in ("all", *agents):
        group = [r for r in rows if name == "all" or r["agent"] == name]
        durations = [remaining(r, 0) for r in group if r["status"] == "pass"]
        groups[name] = dict(n=len(group), tasks=len({r["task"] for r in group}),
                            outcomes=dict(Counter(r["status"] for r in group)),
                            median_minutes=median(durations) if durations else None,
                            marks={str(m): checkpoint(group, m, clusters) for m in MARKS})
    common = compare_systems(rows, clusters)
    matched = {tuple(key) for key in common["marks"]["0"]["tickets"]}
    repos = {}
    for project in sorted({r["project"] for r in rows}):
        group = [r for r in rows if r["project"] == project]
        by_agent = {}
        for agent in agents:
            own = [r for r in group if r["agent"] == agent]
            shared = [r for r in own if (r["task"], r["repeat"]) in matched]
            by_agent[agent] = dict(attempts=len(own), passes=sum(r["status"] == "pass" for r in own),
                                   common=times(shared, 0, "initial"))
        repos[project] = dict(n=len(group), tasks=len({r["task"] for r in group}),
                              passes=sum(r["status"] == "pass" for r in group),
                              by_agent=by_agent,
                              initial=times(group, 0, "initial"))
    return dict(groups=groups, repos=repos, shared=both_solved(rows, clusters),
                common=common)


def summary(rows):
    passed = [r for r in rows if r["status"] == "pass"]
    errors = [e for r in passed if (e := time_error(r, 0, "initial")) is not None]
    return dict(attempts=len(rows), passed=len(passed), failed=sum(r["status"] == "fail" for r in rows),
                timeout=sum(r["status"] == "timeout" for r in rows), pass_rate=len(passed) / len(rows) if rows else None,
                time=time_metrics(errors), delivery=delivery(rows, 0, "initial"))
