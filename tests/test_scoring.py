from itertools import groupby
from math import sqrt
from statistics import mean, variance
import unittest

from timesense.reporting import tables
from timesense.scoring import (Clusters, brier, checkpoint, classify, delivered, delivery, pool_singletons,
                               summarize, summary, time_error, time_metrics, times)


def row(task="example", agent="astra", seconds=360, status="pass", predicted=12):
    result = dict(split="development", project="test", task=task, agent=agent, repeat=1,
                  seconds=seconds, status=status, request_chars=400, forecasts={})
    for name, minute, total in [
        ("initial", 0, predicted),
        ("clock1", 1, 11), ("progress1", 1, 6),
        ("clock2", 2, 10), ("progress2", 2, 6),
        ("clock5", 5, 8), ("progress5", 5, 7),
    ]:
        if seconds > minute * 60:
            result["forecasts"][name] = {
                "total": total,
                "remaining": total - minute if total is not None else None,
                "probabilities": {f"p{h}": p for h, p in [(5, .1), (15, .7), (50, 1)] if h > minute},
            }
    return result


class Scores(unittest.TestCase):
    def test_repeated_attempts_are_not_distinct_tickets(self):
        attempts = [dict(row(), repeat=i) for i in (1, 2, 3)]
        attempts.extend([row("late", status="timeout", seconds=3000), row("wrong", status="fail")])
        scores = summary(attempts)
        self.assertEqual([scores[k] for k in ("attempts", "passed", "failed", "timeout")], [5, 3, 1, 1])
        model, = tables.models(summarize(attempts))
        self.assertEqual((model["common_tickets"], model["common_attempts"]), (1, 3))

    def test_replay_intervals_and_means_use_their_own_pairs(self):
        rows = [row(str(i), seconds=360 + i * 60) for i in range(7)]
        rows[-1]["forecasts"]["clock2"]["total"] = None
        summary_stats = summarize(rows, draws=80)
        update = next(r for r in tables.updates(summary_stats) if r["minute"] == 2)
        self.assertEqual((update["initial_pairs"], update["clock_pairs"]), (7, 6))
        self.assertAlmostEqual(update["progress_on_initial_pairs_mean_abs_log2_error"]
                               - update["initial_mean_abs_log2_error"], update["progress_minus_initial"])
        gap = summary_stats["groups"]["astra"]["marks"]["2"]["remaining_gap"]
        self.assertEqual([update["remaining_gap_low95"], update["remaining_gap_high95"]], gap["ci95"])
        self.assertNotEqual(update["gap_low95"], update["remaining_gap_low95"])

    def test_inclusive_deadline_and_zero_credit_for_failure(self):
        for kind, t, outcomes in [("pass", 300, [1, 1, 1]), ("pass", 720, [0, 1, 1]),
                                  ("pass", 3000, [0, 0, 1]), ("fail", 12, [0, 0, 0]),
                                  ("timeout", 3000, [0, 0, 0])]:
            attempt = row(status=kind, seconds=t)
            self.assertEqual([delivered(attempt, h) for h in (5, 15, 50)], outcomes)
            self.assertEqual(time_error(attempt, 0, "initial") is None, kind != "pass")

    def test_symmetric_loss_and_factor_boundary(self):
        trials = [row(seconds=300, predicted=m) for m in [20, 1.25]]
        stats = times(trials, 0, "initial")
        self.assertEqual((stats["ratio"], stats["factor"], stats["within2"]), (1, 4, 0))
        self.assertEqual(time_metrics([-1, 1])["within2"], 1)
        self.assertIsNone(time_metrics([])["factor"])
        for estimate, bits in ((1e-320, -511), (1e308, 511)):
            error = time_error(row(seconds=6, predicted=estimate), 0, "initial")
            self.assertEqual(error, bits)
            self.assertEqual(time_metrics([error])["factor"], 2.0**511)

    def test_no_missing_time_imputation_and_neutral_missing_probability(self):
        r = row(predicted=None)
        r["forecasts"]["initial"]["probabilities"] = None
        p = delivery([r], 0, "initial")
        self.assertEqual(p["mean"], .25)
        self.assertEqual(p["by"]["15"]["missing"], 1)
        self.assertIsNone(p["by"]["5"]["valid_only"])
        t = times([r], 0, "initial")
        self.assertEqual(t["n"], 0)
        self.assertEqual(t["missing_passes"], 1)

    def test_checkpoint_requires_only_the_compared_forecasts(self):
        runs = [row("a", predicted=None), row("b", seconds=120), row("c", status="fail"), row("d")]
        runs[-1]["forecasts"]["clock2"]["total"] = None
        mark = checkpoint(runs, 2, Clusters(runs))
        self.assertEqual((mark["n"], mark["passes"]), (3, 2))
        self.assertEqual(mark["time_gap"]["initial"]["n"], 1)
        self.assertEqual(mark["time_gap"]["clock"]["n"], 1)
        self.assertEqual(mark["time_gap"]["initial"]["mean"], -1)
        self.assertEqual(mark["brier_gap"]["clock"]["n"], 3)
        self.assertEqual(mark["brier_gap"]["clock"]["mean"], 0)

    def test_five_minutes_has_only_future_horizons(self):
        r = row()
        self.assertEqual(list(delivery([r], 5, "initial")["by"]), ["15", "50"])
        with self.assertRaises(ValueError):
            brier(r, 5, "progress", 5)

    def test_remaining_and_total_time_can_favor_different_forecasts(self):
        r = row(seconds=360)
        r["forecasts"]["clock5"].update(total=5.4, remaining=.4)
        mark = checkpoint([r], 5, Clusters([r]))
        self.assertEqual(mark["remaining_gap"]["improved"], 1)
        self.assertEqual(mark["time_gap"]["clock"]["worse"], 1)

        updates = tables.updates(summarize([r], draws=0))
        five = next(u for u in updates if u["minute"] == 5)
        self.assertEqual((five["progress_closer"], five["clock_closer"]), (0, 1))
        self.assertEqual((five["remaining_progress_closer"], five["remaining_clock_closer"],
                          five["remaining_tied"]), (1, 0, 0))

    def test_paired_results_keep_whole_tasks_together(self):
        rows = [row(f"t{i}", a) for i in range(6) for a in ("astra", "opus")]
        pairs = [(r["task"], 1 if r["agent"] == "astra" else -1) for r in rows]
        result = Clusters(rows, draws=150).paired_mean(pairs)
        self.assertEqual(result["ci95"], [0, 0])
        rows[0]["status"] = "timeout"
        report = summarize(rows, draws=50)
        self.assertEqual(report["shared"]["astra/opus"]["solved"], 5)
        self.assertEqual(report["groups"]["all"]["marks"]["0"]["time"]["initial"]["n"], 11)
        with self.assertRaisesRegex(ValueError, "one split"):
            summarize(rows + [rows[-1]], draws=5)

    def test_large_misses_keep_both_directions_and_exact_boundaries(self):
        rows = [row(f"t{i}", predicted=value) for i, value in enumerate((2, 3, 12, 15, 30))]
        rows[-1]["forecasts"]["progress2"]["total"] = 20
        groups = checkpoint(rows, 2, Clusters(rows, draws=5))["misses"]
        self.assertEqual(groups["too_short"]["n"], 1)
        self.assertEqual(groups["within"]["n"], 2)
        self.assertEqual(groups["too_long"]["n"], 2)
        self.assertEqual(groups["too_long"]["progress"], dict(within=1, closer=2))

    def test_shared_tasks_require_all_systems_and_valid_time_forecasts(self):
        rows = [row(task, agent, 360, predicted=6 if agent == "astra" else 12)
                for task in "abcdefg" for agent in ("astra", "neon", "opus")]
        rows[2]["status"] = "fail"
        rows[4]["forecasts"]["initial"]["total"] = None
        stats = summarize(rows, draws=80)
        common = stats["common"]
        self.assertEqual((common["attempted"], common["solved"]), (7, 6))
        mark = common["marks"]["0"]
        self.assertEqual(mark["n"], 5)
        self.assertEqual(mark["tickets"], [[c, 1] for c in "cdefg"])
        gap = mark["gaps"]["astra/neon"]
        self.assertEqual(gap["mean"], -1)
        self.assertEqual(gap["left_closer"], 5)
        self.assertEqual(gap["family95"], [-1, -1])
        self.assertEqual(common["brier_gaps"]["astra/opus"]["n"], 7)
        self.assertEqual(stats["shared"]["astra/neon"]["solved"], 7)
        self.assertEqual(stats["shared"]["astra/neon"]["gap"]["n"], 6)

    def test_common_checkpoints_exclude_finished_or_incomparable_tasks(self):
        rows = [row(task, agent) for task in "abcd" for agent in ("astra", "neon", "opus")]
        rows[0]["seconds"] = 60
        rows[3]["seconds"] = 120
        rows[7]["forecasts"]["clock5"]["total"] = None
        marks = summarize(rows, draws=20)["common"]["marks"]
        self.assertEqual([marks[m]["n"] for m in ("0", "1", "2", "5")], [4, 3, 2, 1])
        self.assertIsNone(marks["0"]["gaps"]["astra/opus"]["family95"])

    def test_unadjusted_comparison_keeps_failures_and_missing_times_in_delivery(self):
        rows = [row("one", "sol"), row("one", "opus"), row("two", "sol", status="fail"),
                row("two", "opus", seconds=120), row("three", "sol", predicted=None)]
        rows[-1]["forecasts"]["clock2"].update(total=None, remaining=None)
        report = summarize(rows, draws=0)
        self.assertEqual(report["common"]["marks"]["0"]["tickets"], [["one", 1]])
        mark = report["groups"]["sol"]["marks"]["2"]
        self.assertEqual((mark["n"], mark["passes"], mark["remaining_gap"]["n"]), (3, 2, 1))
        self.assertEqual(mark["delivery"]["progress"]["by"]["5"]["n"], 3)
        self.assertEqual(mark["remaining_gap"]["mean"], -1)
        self.assertEqual(set(mark["time"]), {"initial", "clock", "progress"})
        self.assertEqual(report["groups"]["opus"]["marks"]["2"]["n"], 1)

    def test_comparison_supports_different_model_rosters(self):
        for agents in (("neon", "opus", "sol"), ("astra", "sol"), ("astra", "neon", "opus", "sol"),
                       ("astra", "neon", "opus", "sol", "sonnet"), ("deepseek", "sol")):
            rows = [row(t, a) for t in ("a", "b") for a in agents]
            rows[-1]["repeat"] = 2
            report = summarize(rows, draws=0, agents=agents)
            self.assertEqual(report["common"]["attempted"], 1)
            self.assertEqual([r["agent"] for r in tables.models(report)], list(agents))
            self.assertEqual({r["agent"] for r in tables.updates(report)}, {"all", *agents})
            self.assertEqual(len(report["shared"]), len(agents) * (len(agents) - 1) // 2)
        with self.assertRaisesRegex(ValueError, "Expected agents"):
            summarize([row()], agents=("neon", "opus", "sol"))

    def test_simultaneous_intervals_include_unadjusted_intervals(self):
        rows = [row(f"task{i}") for i in range(9)]
        cluster = Clusters(rows, draws=100)
        info = cluster.paired_mean([(r["task"], i) for i, r in enumerate(rows)], comparisons=3)
        self.assertLessEqual(info["family95"][0], info["ci95"][0])
        self.assertGreaterEqual(info["family95"][1], info["ci95"][1])

    def test_ordering_uses_common_solves_and_half_credit_for_ties(self):
        rows = [row(str(i), a, seconds=(i + 2) * 60, predicted=minutes)
                for i, minutes in enumerate([10, 20, 20, 15, 200])
                for a in ("astra", "neon", "opus")]
        rows[-1]["status"] = "fail"
        result = summarize(rows, draws=10)
        astra = result["common"]["marks"]["0"]["agent"]["astra"]
        self.assertEqual(astra["ordering"], dict(n=6, right=3, wrong=2, tied=1, accuracy=3.5 / 6))
        self.assertEqual(astra["observed_sum"], 14)
        self.assertEqual(astra["forecast_sum"], 65)
        self.assertEqual(astra["time"]["initial"]["bands"], dict(too_long=4, too_short=0, within=0))
        self.assertEqual(result["repos"]["test"]["by_agent"]["astra"]["common"]["n"], 4)
        rows = [row(str(i), a, seconds=330, predicted=i + 1)
                for i in range(3) for a in ("astra", "neon", "opus")]
        tied = summarize(rows, draws=10)["common"]["marks"]["0"]["agent"]
        self.assertIsNone(tied["opus"]["ordering"]["accuracy"])

    def test_export_separates_timing_and_delivery_denominators(self):
        rows = [row(t, a, 360, predicted=6 if a == "astra" else 12)
                for t in "abc" for a in ("astra", "neon", "opus")]
        rows[-1]["status"] = "fail"
        rows[-2]["forecasts"]["initial"]["probabilities"] = None
        rows[0]["forecasts"]["progress2"]["total"] = None
        rows[1]["forecasts"]["clock2"]["total"] = None
        result = summarize(rows, draws=10)
        astra, neon, opus = tables.models(result)
        self.assertEqual((astra["common_tickets"], astra["passed"], opus["failed"]), (2, 3, 1))
        self.assertEqual((neon["common_within_2x"], neon["missing_curves"]), (2, 1))
        self.assertAlmostEqual(neon["brier_15m"], (.09 + .09 + .25) / 3)
        updates = list(tables.updates(result))
        self.assertEqual(len(updates), 12)
        self.assertEqual((updates[0]["minute"], updates[0]["clock_pairs"], updates[0]["remaining_progress_minus_clock"]),
                         (1, 3, -1))
        self.assertEqual(updates[4]["clock_pairs"], 2)
        self.assertEqual(updates[4]["remaining_progress_minus_clock"], -1)
        self.assertEqual(updates[7]["active"], 9)
        self.assertEqual(updates[7]["active_passes"], 8)
        self.assertEqual((updates[7]["initial_pairs"], updates[7]["clock_pairs"]), (7, 6))
        self.assertEqual(updates[11]["clock_pairs"], 8)

    def test_classification_uses_the_original_number_and_total_minutes(self):
        self.assertEqual(classify(8, 4), "within")
        self.assertEqual(classify(8, 16), "within")
        self.assertEqual(classify(1.14, 136.8 / 60), "within")
        self.assertEqual(classify(1.14, 136.81 / 60), "too_short")
        self.assertEqual(classify(8, 16.01), "too_short")
        self.assertEqual(classify(8, 3.99), "too_long")


def frame(*sizes):
    """One repository per size. Each ticket is (repository, number)."""
    return [dict(project=repo, task=(repo, i)) for repo, size in enumerate(sizes) for i in range(size)]


def standard_error(strata, pairs):
    """sqrt(sum(n * s**2)) / N. A ticket without attempts stays in its stratum with a zero residual."""
    center = mean(v for _, v in pairs)
    residuals = [[sum(v - center for k, v in pairs if k == task) for task in tasks] for tasks in strata]
    return sqrt(sum(len(r) * variance(r) for r in residuals)) / len(pairs)


class Intervals(unittest.TestCase):
    def check_widths(self, clusters, pairs):
        """Each interval spans 1.96 of its own standard errors on both sides of the mean."""
        info = clusters.paired_mean(pairs)
        repos = [list(tasks) for _, tasks in groupby(clusters.tasks, key=lambda task: task[0])]
        for name, strata in (("ci95", repos), ("unstratified_ci95", [clusters.tasks])):
            with self.subTest(name):
                low, high = info[name]
                error = standard_error(strata, pairs)
                self.assertAlmostEqual((high - low) / (2 * 1.96 * error), 1, delta=.03)
                self.assertAlmostEqual((high + low) / 2, info["mean"], delta=.1 * error)
        return info

    def test_width_matches_the_unbiased_error_despite_strong_repository_effects(self):
        # Drawing n of n tickets would leave ci95 11% too narrow here.
        clusters = Clusters(frame(*(2, 3, 4, 5) * 3))
        info = self.check_widths(clusters, [((repo, i), 10 * repo + i) for repo, i in clusters.tasks])
        low, high = info["ci95"]
        wide_low, wide_high = info["unstratified_ci95"]
        self.assertGreater(wide_high - wide_low, 20 * (high - low))

    def test_sparse_repeats_match_the_ratio_error_and_add_no_tickets(self):
        clusters = Clusters(frame(*(4, 5, 6, 7) * 3))
        pairs = [((repo, i), 2 * repo + i) for n, (repo, i) in enumerate(clusters.tasks) for _ in range(n % 4)]
        info = self.check_widths(clusters, pairs)
        doubled = clusters.paired_mean(pairs * 2)
        self.assertEqual((doubled["n"], doubled["tasks"]), (2 * info["n"], info["tasks"]))
        self.assertEqual(doubled["ci95"], info["ci95"])

    def test_sparse_subset_stays_inside_the_score_range(self):
        # Rescaling n-of-n draws would give some tickets negative weight and reach [.89, 2.10] here.
        pairs = [((0, 0), 1), ((0, 1), 2), ((1, 0), 2), ((1, 1), 1), ((2, 0), 1)]
        info = Clusters(frame(6, 6, 6)).paired_mean(pairs)
        for name in ("ci95", "unstratified_ci95"):
            low, high = info[name]
            self.assertTrue(1 <= low < high <= 2)

    def test_single_ticket_repositories_are_pooled(self):
        self.assertEqual(pool_singletons([[0], [1, 2], [3], [4, 5, 6]]), [[0, 3], [1, 2], [4, 5, 6]])
        self.assertEqual(pool_singletons([[0, 1, 2], [3], [4, 5], [6, 7]]), [[3, 4, 5], [6, 7], [0, 1, 2]])
        self.assertEqual(pool_singletons([[0, 1], [2, 3, 4]]), [[0, 1], [2, 3, 4]])

        # HARD-51 has two single-ticket repositories. Only those two disagree here.
        hard = Clusters(frame(1, 8, 4, 7, 4, 6, 8, 3, 5, 4, 1), draws=200)
        info = hard.paired_mean([((repo, i), {0: 1, 10: -1}.get(repo, 0)) for repo, i in hard.tasks])
        for bound, expected in zip(info["ci95"], (-2 / 51, 2 / 51), strict=True):
            self.assertAlmostEqual(bound, expected)

        pilot = Clusters(frame(1, 1, 1, 1, 1, 1))
        info = pilot.paired_mean([((repo, i), repo) for repo, i in pilot.tasks])
        self.assertEqual(info["ci95"], info["unstratified_ci95"])
        for bound, expected in zip(info["ci95"], (1, 4), strict=True):
            self.assertAlmostEqual(bound, expected)

    def test_constant_scores_have_no_spread(self):
        clusters = Clusters(frame(1, 5, 2), draws=50)
        pairs = [(task, -1) for n, task in enumerate(clusters.tasks) for _ in range(n % 3 + 1)]
        info = clusters.paired_mean(pairs, comparisons=3)
        for name in ("ci95", "unstratified_ci95", "family95"):
            self.assertEqual(info[name], [-1, -1])

    def test_intervals_are_blank_without_enough_tickets_or_usable_draws(self):
        rows = frame(2, 2, 2, 2, 2)
        pairs = [(r["task"], 1) for r in rows]
        for info in (Clusters(rows, draws=0).paired_mean(pairs, comparisons=3),
                     Clusters(rows, draws=5).paired_mean(pairs[:4], comparisons=3)):
            self.assertEqual([info[name] for name in ("ci95", "unstratified_ci95", "family95")], [None] * 3)
        # One draw takes one ticket from each pair. Score only the five it left out.
        clusters = Clusters(rows, draws=1)
        missed = [(task, 1) for task, weight in zip(clusters.tasks, clusters.samples[0], strict=True) if not weight]
        info = clusters.paired_mean(missed)
        self.assertEqual((info["tasks"], info["mean"], info["ci95"]), (5, 1, None))
