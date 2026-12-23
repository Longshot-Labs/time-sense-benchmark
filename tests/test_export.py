"""Round trips deliberately use a toy ticket and no private trial files."""

import unittest

from timesense.benchmarks.cases import sha
from timesense.reporting.export import lines
from timesense.reporting.receipts import activity


def attempt():
    call = dict(elapsed_seconds=1, usage={})
    forecast = dict(time_issue=None, probability_issue=None, at=0, remaining=6, total=6,
                    probabilities=dict(p5=0.2, p15=0.8, p50=0.9), point_call=call, curve_call=call)
    return dict(id="identity-astra-1", trial={}, task="identity", project="demo", agent="astra", repeat=1,
                split="swe-bench-pro-v2", status="pass", verifier=dict(passed=True), build=call,
                forecasts=dict(initial=forecast), seconds=50, samples={}, patch_sha256=sha(b""))


class ExportTests(unittest.TestCase):
    def test_failure_is_never_a_short_success(self):
        row = attempt()
        result = next(lines([row]))
        self.assertEqual(result["delivered5"], 1)
        self.assertEqual(result["original_error_band"], "too_long")
        self.assertAlmostEqual(result["verified_minutes"], 50 / 60)
        row["status"] = "fail"
        row["verifier"]["passed"] = False
        result = next(lines([row]))
        self.assertEqual(result["delivered50"], 0)
        self.assertIsNone(result["verified_minutes"])
        self.assertIsNone(result["original_error_band"])
        self.assertEqual(result["observed_seconds"], 50)
        self.assertEqual(result["build_recovered_errors"], 0)
        row["build"] = dict(row["build"], recovered_errors=["capacity", "reconnect"])
        self.assertEqual(next(lines([row]))["build_recovered_errors"], 2)

    def test_only_progress_rows_describe_patch_availability(self):
        row = attempt()
        row["forecasts"].update(clock2=dict(row["forecasts"]["initial"], at=2),
                                progress2=dict(row["forecasts"]["initial"], at=2))
        for sample, state, age in [(dict(omitted="late snapshot", end=121), "late", None),
                                   ({}, "unavailable", None), (dict(sha256=sha(b""), end=117), "empty", 3),
                                   (dict(sha256=sha(b"edit"), end=102), "nonempty", 18)]:
            row["samples"]["2"] = sample
            self.assertEqual([(r["patch_state"], r["patch_age_seconds"]) for r in lines([row])],
                             [(None, None), (None, None), (state, age)])

    def test_patch_match_is_an_outcome_only_for_captured_submissions(self):
        row = attempt()
        row["forecasts"]["progress2"] = dict(row["forecasts"]["initial"], at=2)
        row["seconds"] = 150
        for status, sample, expected in [
            ("pass", {"sha256": sha(b"edit"), "end": 117}, 0),
            ("fail", {"sha256": row["patch_sha256"], "end": 117}, 1),
            ("timeout", {"sha256": sha(b""), "end": 117}, 1),
            ("pass", {}, None),
        ]:
            row.update(status=status, samples={"2": sample})
            initial, replay = lines([row])
            self.assertIsNone(initial["patch_matches_submission"])
            self.assertIsNone(replay["shell_seconds_remaining"])
            self.assertEqual(replay["patch_matches_submission"], expected)

    def test_only_numeric_summaries_leave_the_terminal(self):
        history = [
            dict(id="x", start=0.1, command="python - <<'PY'\nprivate body"),
            dict(id="y", start=0.2, command="ls"),
            dict(id="x", end=1.2, code=0, result="\nTests  \033[36m12 passed\033[0m (12)\nprivate output"),
        ]
        timeline = activity(history)
        self.assertNotIn("private", str(timeline))
        self.assertEqual(timeline[0]["local"], "12 passed")
        self.assertNotIn("end", timeline[1])
