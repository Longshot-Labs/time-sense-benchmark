import unittest
from copy import deepcopy

from experiments import sensitivity
from experiments.calibration import calibrate, fit, point, scores, summarize
from tests.test_scoring import row


class CalibrationTests(unittest.TestCase):
    def setUp(self):
        self.dev = [row(f"t{i}", a) for i in range(3) for a in ("astra", "opus", "neon")]
        self.frozen = calibrate(self.dev)
        self.params = self.frozen["systems"]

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
        stats = summarize([held], self.frozen, draws=0)
        mark = stats["groups"]["astra"]["marks"]["2"]
        self.assertEqual(mark["corrected_gap"]["n"], 1)
        self.assertEqual(mark["time"]["corrected"]["error_bits"], 0)
        self.assertEqual(mark["delivery"]["history"]["mean"], 0)
        self.assertEqual(frozen_copy, self.frozen)

    def test_conditional_history_excludes_early_submissions(self):
        rows = [row("a", seconds=80), row("b", seconds=540),
                row("c", seconds=700, status="fail")]
        hist = fit(rows)["astra"]["history"]["2"]
        self.assertEqual(hist["time_source"], "agent")
        self.assertEqual(hist["median"], 9)
        self.assertEqual(hist["rates"], {"5": 0, "15": 0.5, "50": 0.5})

    def test_flat_scores_keep_failures_and_mask_unavailable_forecasts(self):
        rows = [row(t, a, 360, predicted=3 if a == "neon" else 12)
                for t in "abc" for a in ("astra", "neon", "opus")]
        for r in rows:
            r["id"] = f"{r['task']}-{r['agent']}"
        rows[-1]["status"] = "fail"
        rows[0]["forecasts"]["clock5"]["total"] = None
        rows[0]["patch_sha256"] = "same"
        rows[0]["samples"] = {"2": dict(sha256="same"), "5": dict(sha256="new")}
        rows[0]["activity"] = [dict(start=120), dict(start=120.1)]
        stats = summarize(rows, self.frozen, draws=10)
        records = {(r["id"], r["at"]): r for r in scores(stats, rows, self.frozen)}
        self.assertEqual(len(records), 36)
        self.assertEqual(records["a-astra", 1]["matched_update"], 1)
        self.assertEqual(records["a-astra", 1]["progress_remaining_log2_error"], 0)
        self.assertEqual(records["a-neon", 0]["initial_log2_error"], -1)
        self.assertEqual(records["a-neon", 0]["original_error_band"], "within")
        self.assertIsNone(records["a-neon", 0]["progress_minutes"])
        self.assertEqual(records["a-neon", 5]["progress_remaining_log2_error"], 1)
        self.assertIsNone(records["a-astra", 5]["clock_remaining_log2_error"])
        self.assertEqual(records["a-astra", 2]["matched_update"], 1)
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

    def test_calibration_matches_the_recorded_checkpoints(self):
        legacy = dict(self.frozen, controls={k: v for k, v in self.frozen["controls"].items() if k != "1"})
        with self.assertRaisesRegex(ValueError, "Calibration checkpoints"):
            summarize(self.dev, legacy, draws=0)
        with self.assertRaisesRegex(ValueError, "Missing calibration"):
            summarize([row("t0", "unknown")], self.frozen, draws=0)
