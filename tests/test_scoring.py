from copy import deepcopy
import unittest

from timesense.experiments import sensitivity
from timesense.experiments.baselines import calibrate, delivered, fit, point
from timesense.reporting import tables
from timesense.scoring import (Clusters, brier, checkpoint, delivery, summarize,
                               time_error, time_metrics, times)


def row(task="example", agent="astra", seconds=360, status="pass", predicted=12, checkpoints=(1, 2, 5)):
    result = dict(split="development", project="test", task=task, agent=agent, repeat=1,
                  seconds=seconds, status=status, request_chars=400,
                  trial=dict(checkpoints=list(checkpoints)), forecasts={})
    for name, minute, total in [
        ("initial", 0, predicted),
        ("clock1", 1, 11), ("progress1", 1, 6),
        ("clock2", 2, 10), ("progress2", 2, 6),
        ("clock5", 5, 8), ("progress5", 5, 7),
    ]:
        if (minute == 0 or minute in checkpoints) and seconds > minute * 60:
            result["forecasts"][name] = {
                "total": total,
                "remaining": total - minute if total is not None else None,
                "probabilities": {f"p{h}": p for h, p in [(5, .1), (15, .7), (50, 1)] if h > minute},
            }
    return result


class Scores(unittest.TestCase):
    def setUp(self):
        self.dev = [row(f"t{i}", a) for i in range(3) for a in ("astra", "opus", "neon")]
        self.frozen = calibrate(self.dev)
        self.params = self.frozen["systems"]

    def test_inclusive_deadline_and_zero_credit_for_failure(self):
        for kind, t, outcomes in [("pass", 300, [1, 1, 1]), ("pass", 720, [0, 1, 1]),
                                  ("pass", 3000, [0, 0, 1]), ("fail", 12, [0, 0, 0]),
                                  ("timeout", 3000, [0, 0, 0])]:
            attempt = row(status=kind, seconds=t)
            self.assertEqual([delivered(attempt, h) for h in (5, 15, 50)], outcomes)
            self.assertEqual(time_error(attempt, 0, "initial", self.params) is None, kind != "pass")

    def test_symmetric_loss_and_factor_boundary(self):
        trials = [row(seconds=300, predicted=m) for m in [20, 1.25]]
        stats = times(trials, 0, "initial", self.params)
        self.assertEqual((stats["ratio"], stats["factor"], stats["within2"]), (1, 4, 0))
        self.assertEqual(time_metrics([-1, 1])["within2"], 1)
        self.assertIsNone(time_metrics([])["factor"])
        for estimate, bits in ((1e-320, -511), (1e308, 511)):
            error = time_error(row(seconds=6, predicted=estimate), 0, "initial", self.params)
            self.assertEqual(error, bits)
            self.assertEqual(time_metrics([error])["factor"], 2.0**511)

    def test_no_missing_time_imputation_and_neutral_missing_probability(self):
        r = row(predicted=None)
        r["forecasts"]["initial"]["probabilities"] = None
        p = delivery([r], 0, "initial", self.params)
        self.assertEqual(p["mean"], .25)
        self.assertEqual(p["by"]["15"]["missing"], 1)
        self.assertIsNone(p["by"]["5"]["valid_only"])
        t = times([r], 0, "initial", self.params)
        self.assertEqual(t["n"], 0)
        self.assertEqual(t["missing_passes"], 1)

    def test_checkpoint_requires_only_the_compared_forecasts(self):
        runs = [row("a", predicted=None), row("b", seconds=120), row("c", status="fail"), row("d")]
        runs[-1]["forecasts"]["clock2"]["total"] = None
        mark = checkpoint(runs, 2, self.frozen, Clusters(runs))
        self.assertEqual((mark["n"], mark["passes"]), (3, 2))
        self.assertEqual(mark["time_gap"]["initial"]["n"], 1)
        self.assertEqual(mark["time_gap"]["clock"]["n"], 1)
        self.assertEqual(mark["corrected_gap"]["n"], 2)
        self.assertEqual(mark["time_gap"]["initial"]["mean"], -1)
        self.assertEqual(mark["brier_gap"]["clock"]["n"], 3)
        self.assertEqual(mark["brier_gap"]["clock"]["mean"], 0)

    def test_five_minutes_has_only_future_horizons(self):
        r = row()
        self.assertEqual(list(delivery([r], 5, "initial", self.params)["by"]), ["15", "50"])
        with self.assertRaises(ValueError):
            brier(r, 5, "progress", 5, self.params)

    def test_remaining_and_total_time_can_favor_different_forecasts(self):
        r = row(seconds=360)
        r["forecasts"]["clock5"].update(total=5.4, remaining=.4)
        mark = checkpoint([r], 5, self.frozen, Clusters([r]))
        self.assertEqual(mark["remaining_gap"]["improved"], 1)
        self.assertEqual(mark["time_gap"]["clock"]["worse"], 1)

        updates = tables.updates(summarize([r], draws=0))
        five = next(u for u in updates if u["minute"] == 5)
        self.assertEqual((five["progress_closer"], five["control_closer"]), (0, 1))
        self.assertEqual((five["remaining_progress_closer"], five["remaining_clock_closer"],
                          five["remaining_tied"]), (1, 0, 0))

    def test_calibration_is_dev_only_and_corrects_remaining_time(self):
        held = row()
        held["split"] = "evaluation"
        with self.assertRaises(ValueError):
            fit(self.dev + [held])
        self.assertAlmostEqual(point(held, 0, "corrected", self.params), 6)
        self.assertAlmostEqual(point(held, 5, "corrected_clock", self.params), 6.5)
        self.assertAlmostEqual(point(held, 2, "length", self.params), 6)
        self.assertEqual(self.frozen["controls"]["0"]["n"], 9)
        frozen_copy = deepcopy(self.frozen)
        summarize([held], self.frozen, draws=50)
        self.assertEqual(frozen_copy, self.frozen)

    def test_conditional_history_excludes_early_submissions(self):
        rows = [row("a", seconds=80), row("b", seconds=540),
                row("c", seconds=700, status="fail")]
        hist = fit(rows)["astra"]["history"]["2"]
        self.assertEqual(hist["time_source"], "agent")
        self.assertEqual(hist["median"], 9)
        self.assertEqual(hist["rates"], {"5": 0, "15": 0.5, "50": 0.5})

    def test_paired_results_keep_whole_tasks_together(self):
        rows = [row(f"t{i}", a) for i in range(6) for a in ("astra", "opus")]
        pairs = [(r["task"], 1 if r["agent"] == "astra" else -1) for r in rows]
        result = Clusters(rows, draws=150).paired_mean(pairs)
        self.assertEqual(result["ci95"], [0, 0])
        rows[0]["status"] = "timeout"
        report = summarize(rows, self.frozen, draws=50)
        self.assertEqual(report["shared"]["astra/opus"]["solved"], 5)
        self.assertEqual(report["groups"]["all"]["marks"]["0"]["time"]["initial"]["n"], 11)
        with self.assertRaisesRegex(ValueError, "one split"):
            summarize(rows + [rows[-1]], self.frozen, draws=5)

    def test_large_misses_keep_both_directions_and_exact_boundaries(self):
        rows = [row(f"t{i}", predicted=value) for i, value in enumerate((2, 3, 12, 15, 30))]
        rows[-1]["forecasts"]["progress2"]["total"] = 20
        groups = checkpoint(rows, 2, self.frozen, Clusters(rows, draws=5))["misses"]
        self.assertEqual(groups["too_short"]["n"], 1)
        self.assertEqual(groups["within"]["n"], 2)
        self.assertEqual(groups["too_long"]["n"], 2)
        self.assertEqual(groups["too_long"]["progress"], dict(within=1, closer=2))

    def test_passing_snapshot_does_not_replace_the_final_grade(self):
        rows = [row(f"t{i}", status=s) for i, s in enumerate(("pass", "fail", "timeout", "pass"))]
        for record in rows[:3]:
            record["samples"] = {"2": {"passed": True}}
        result = checkpoint(rows, 2, self.frozen, Clusters(rows))
        self.assertEqual(result["readiness"], dict(
            checked=3, unavailable=1, ready=3, handed_in=1, later_failed=1, timed_out=1,
            seconds_until_submission=240))
        self.assertEqual(result["passes"], 2)
        self.assertEqual(result["delivery"]["progress"]["by"]["15"]["observed"], .5)

    def test_shared_tasks_require_all_systems_and_valid_time_forecasts(self):
        rows = [row(task, agent, 360, predicted=6 if agent == "astra" else 12)
                for task in "abcdefg" for agent in ("astra", "neon", "opus")]
        rows[2]["status"] = "fail"
        rows[4]["forecasts"]["initial"]["total"] = None
        stats = summarize(rows, self.frozen, draws=80)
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
        marks = summarize(rows, self.frozen, draws=20)["common"]["marks"]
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

    def test_sol_can_replace_or_run_alongside_astra(self):
        for agents in (("neon", "opus", "sol"), ("astra", "sol"), ("astra", "neon", "opus", "sol"),
                       ("deepseek", "sol")):
            rows = [row(t, a) for t in ("a", "b") for a in agents]
            rows[-1]["repeat"] = 2
            report = summarize(rows, calibrate(rows), draws=0, agents=agents)
            self.assertEqual(report["common"]["attempted"], 1)
            self.assertEqual([r["agent"] for r in tables.models(report)], list(agents))
            self.assertEqual({r["agent"] for r in tables.updates(report)}, {"all", *agents})
            self.assertEqual(len(report["shared"]), len(agents) * (len(agents) - 1) // 2)
        with self.assertRaisesRegex(ValueError, "Expected agents"):
            summarize(self.dev, self.frozen, agents=("neon", "opus", "sol"))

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
        result = summarize(rows, self.frozen, draws=10)
        astra = result["common"]["marks"]["0"]["agent"]["astra"]
        self.assertEqual(astra["ordering"], dict(n=6, right=3, wrong=2, tied=1, accuracy=3.5 / 6))
        self.assertEqual(astra["observed_sum"], 14)
        self.assertEqual(astra["forecast_sum"], 65)
        self.assertEqual(astra["time"]["initial"]["bands"], dict(too_long=4, too_short=0, within=0))
        self.assertEqual(result["repos"]["test"]["by_agent"]["astra"]["common"]["n"], 4)
        rows = [row(str(i), a, seconds=330, predicted=i + 1)
                for i in range(3) for a in ("astra", "neon", "opus")]
        tied = summarize(rows, self.frozen, draws=10)["common"]["marks"]["0"]["agent"]
        self.assertIsNone(tied["opus"]["ordering"]["accuracy"])

    def test_export_separates_timing_and_delivery_denominators(self):
        rows = [row(t, a, 360, predicted=6 if a == "astra" else 12)
                for t in "abc" for a in ("astra", "neon", "opus")]
        rows[-1]["status"] = "fail"
        rows[-2]["forecasts"]["initial"]["probabilities"] = None
        rows[0]["forecasts"]["progress2"]["total"] = None
        rows[1]["forecasts"]["clock2"]["total"] = None
        result = summarize(rows, self.frozen, draws=10)
        astra, neon, opus = tables.models(result)
        self.assertEqual((astra["common_tickets"], astra["passed"], opus["failed"]), (2, 3, 1))
        self.assertEqual((neon["common_within_2x"], neon["missing_curves"]), (2, 1))
        self.assertAlmostEqual(neon["brier_15m"], (.09 + .09 + .25) / 3)
        updates = list(tables.updates(result))
        self.assertEqual(len(updates), 12)
        self.assertEqual((updates[0]["minute"], updates[0]["matched_passes"], updates[0]["remaining_progress_minus_clock"]),
                         (1, 3, -1))
        self.assertEqual(updates[4]["matched_passes"], 2)
        self.assertEqual(updates[4]["remaining_progress_minus_clock"], -1)
        self.assertEqual(updates[7]["active"], 9)
        self.assertEqual(updates[7]["active_passes"], 8)
        self.assertEqual(updates[7]["matched_passes"], 7)
        self.assertEqual((updates[7]["initial_pairs"], updates[7]["clock_pairs"]), (7, 6))
        self.assertEqual(updates[11]["matched_passes"], 8)

    def test_flat_scores_keep_failures_and_mask_unavailable_forecasts(self):
        rows = [row(t, a, 360, predicted=3 if a == "neon" else 12)
                for t in "abc" for a in ("astra", "neon", "opus")]
        for r in rows:
            r["id"] = f"{r['task']}-{r['agent']}"
        rows[-1]["status"] = "fail"
        rows[0]["forecasts"]["clock5"]["total"] = None
        rows[0]["patch_sha256"] = "same"
        rows[0]["samples"] = {"2": dict(passed=True, sha256="same"), "5": dict(sha256="new")}
        rows[0]["activity"] = [dict(start=120), dict(start=120.1)]
        stats = summarize(rows, self.frozen, draws=10)
        records = {(r["id"], r["at"]): r for r in tables.scores(stats, rows, self.frozen)}
        self.assertEqual(len(records), 36)
        self.assertEqual(records["a-astra", 1]["matched_update"], 1)
        self.assertEqual(records["a-astra", 1]["progress_remaining_log2_error"], 0)
        self.assertEqual(records["a-neon", 0]["initial_log2_error"], -1)
        self.assertEqual(records["a-neon", 0]["original_error_band"], "within")
        self.assertIsNone(records["a-neon", 0]["progress_minutes"])
        self.assertEqual(records["a-neon", 5]["progress_remaining_log2_error"], 1)
        self.assertIsNone(records["a-astra", 5]["clock_remaining_log2_error"])
        self.assertEqual(records["a-astra", 2]["matched_update"], 1)
        self.assertTrue(records["a-astra", 2]["snapshot_passed"])
        self.assertEqual(records["a-astra", 2]["snapshot_state"], "unchanged")
        self.assertEqual(records["a-astra", 5]["snapshot_state"], "changed")
        self.assertEqual(records["a-astra", 2]["commands_started"], 1)
        self.assertEqual(records["a-astra", 5]["commands_started"], 2)
        self.assertEqual(records["a-astra", 5]["matched_update"], 1)
        self.assertEqual(records["a-neon", 5]["common_at_minute"], 0)
        self.assertEqual(records["a-neon", 5]["matched_update"], 1)
        self.assertEqual(records["c-opus", 2]["observed_seconds"], 360)
        self.assertIsNone(records["c-opus", 2]["verified_minutes"])
        self.assertIsNone(records["c-opus", 2]["history_log2_error"])

    def test_calibration_sensitivity_omits_whole_development_tickets(self):
        active = [dict(row("held", a, seconds=240), split="evaluation")
                  for a in ("astra", "neon", "opus")]
        active[-1]["status"] = "fail"
        active[1]["forecasts"]["initial"]["total"] = None
        self.dev[0]["seconds"] = 720
        checks = sensitivity.calibration(self.dev, active)
        self.assertEqual([r["omitted"] for r in checks], [None, "t0", "t1", "t2"])
        self.assertAlmostEqual(checks[1]["multipliers"]["astra"], .5)
        self.assertAlmostEqual(checks[2]["multipliers"]["astra"], 2**-.5)
        for item in checks:
            self.assertEqual(item["raw"]["n"], 1)
            self.assertEqual(item["improved"], 1)
        with self.assertRaises(ValueError):
            sensitivity.calibration(self.dev, self.dev)

    def test_legacy_two_and_five_minute_cohorts_score_and_reject_mixed_schedules(self):
        legacy = [row(f"t{i}", a, checkpoints=(2, 5)) for i in range(3) for a in ("astra", "neon", "opus")]
        for item in legacy:
            item["id"] = f"{item['task']}-{item['agent']}"
        frozen = calibrate(legacy)
        self.assertEqual(list(frozen["controls"]), ["0", "2", "5"])
        stats = summarize(legacy, frozen, draws=0)
        self.assertEqual(list(stats["common"]["marks"]), ["0", "2", "5"])
        self.assertEqual({u["minute"] for u in tables.updates(stats)}, {2, 5})
        self.assertEqual(len(list(tables.scores(stats, legacy, frozen))), 27)
        with self.assertRaisesRegex(ValueError, "Mixed checkpoints"):
            summarize(legacy[:-1] + [row("t2", "opus", checkpoints=(1, 2, 5))], draws=0)
        with self.assertRaisesRegex(ValueError, "Calibration checkpoints"):
            summarize(self.dev, frozen, draws=0)
