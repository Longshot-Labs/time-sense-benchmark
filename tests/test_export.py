"""Round trips deliberately use a toy ticket and no private trial files."""

import json
import tempfile
import unittest
from pathlib import Path

from timesense.benchmarks.cases import sha
from timesense.reporting.export import activity, lines, load_patch, store, validate_row


def attempt(seconds=50, *, checkpoints=None):
    question = "Return the original string."
    meta = dict(task="identity", project="demo", agent="astra", repeat=1, image="test",
                grader="test", cap_seconds=3000, request_sha256=sha(question))
    if checkpoints is not None:
        meta["checkpoints"] = list(checkpoints)
    key = sha(json.dumps(meta, sort_keys=True))
    start = dict(started="01", ended="02", elapsed_seconds=1, usage={})
    end = dict(started="03", ended="04", elapsed_seconds=1, usage={})
    forecast = dict(time_issue=None, probability_issue=None, at=0, remaining=6, total=6,
                    probabilities=dict(p5=0.2, p15=0.8, p50=0.9), point_call=start, curve_call=end)
    build = dict(prompt_sha256=sha(question), started="05", ended="06", status="completed",
                 elapsed_seconds=seconds, usage={})
    row = dict(id=f"identity-astra-1-{key[:10]}-001", trial=dict(meta, key=key), task="identity",
               project="demo", agent="astra", repeat=1, split="evaluation", status="pass",
               verifier=dict(passed=True, image="test", grader="test", patch_sha256=sha(b"")), request_chars=len(question),
               build=build, forecasts=dict(initial=forecast), seconds=seconds, samples={}, patch_sha256=sha(b""))
    return row, question


class ExportTests(unittest.TestCase):
    def test_failure_is_never_a_short_success(self):
        row, question = attempt()
        validate_row(row, "evaluation", question)
        result = next(lines([row]))
        self.assertEqual(result["delivered5"], 1)
        self.assertAlmostEqual(result["verified_minutes"], 50 / 60)
        row["status"] = "fail"
        row["verifier"]["passed"] = False
        validate_row(row, "evaluation", question)
        result = next(lines([row]))
        self.assertEqual(result["delivered50"], 0)
        self.assertIsNone(result["verified_minutes"])
        self.assertEqual(result["observed_seconds"], 50)

    def test_one_minute_cutoff_boundary_and_legacy_schedule(self):
        exact, question = attempt(seconds=60)
        validate_row(exact, "evaluation", question)
        legacy, question = attempt(seconds=100, checkpoints=(2, 5))
        validate_row(legacy, "evaluation", question)
        active, question = attempt(seconds=100, checkpoints=(1, 2, 5))
        with self.assertRaisesRegex(ValueError, "Missing or extra snapshot"):
            validate_row(active, "evaluation", question)
        replay = dict(active["forecasts"]["initial"], at=1, remaining=5, total=6,
                      point_call=dict(started="07", ended="08", elapsed_seconds=1, usage={}),
                      curve_call=dict(started="09", ended="10", elapsed_seconds=1, usage={}))
        active["samples"] = {"1": dict(sha256=sha(b""), start=56.5, end=57.0)}
        active["forecasts"].update(clock1=replay, progress1=replay)
        validate_row(active, "evaluation", question)

    def test_only_progress_rows_describe_patch_availability(self):
        row, _ = attempt()
        row["forecasts"].update(clock2=dict(row["forecasts"]["initial"], at=2),
                                progress2=dict(row["forecasts"]["initial"], at=2))
        for sample, state, age in [(dict(omitted="late snapshot", end=121), "late", None),
                                   ({}, "unavailable", None), (dict(sha256=sha(b""), end=117), "empty", 3),
                                   (dict(sha256=sha(b"edit"), end=102), "nonempty", 18)]:
            row["samples"]["2"] = sample
            self.assertEqual([(r["patch_state"], r["patch_age_seconds"]) for r in lines([row])],
                             [(None, None), (None, None), (state, age)])

    def test_patch_match_is_an_outcome_only_for_captured_submissions(self):
        row, _ = attempt()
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

    def test_consistency_checks_fail_closed(self):
        for change in [
            lambda r: r.update(seconds=49),
            lambda r: r.update(activity=[{"start": -1}]),
            lambda r: r.update(activity=[{"start": 5, "end": 4}]),
            lambda r: r["build"].update(status="timeout"),
            lambda r: r["build"].update(status="infrastructure"),
            lambda r: r["build"].update(elapsed_seconds=None),
            lambda r: r["forecasts"]["initial"].update(remaining=20),
            lambda r: r["forecasts"]["initial"].update(remaining=True, total=1),
            lambda r: r["forecasts"]["initial"].update(remaining=1, total=True),
            lambda r: r["forecasts"]["initial"]["probabilities"].update(p50=True),
            lambda r: r["forecasts"]["initial"]["probabilities"].update(p5=1),
            lambda r: r["trial"].update(grader="changed"),
            lambda r: r["forecasts"]["initial"]["curve_call"].update(ended="08"),
            lambda r: r["samples"].update({"2": {}}),
        ]:
            row, question = attempt()
            change(row)
            with self.assertRaises(ValueError):
                validate_row(row, "evaluation", question)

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

    def test_checkpoint_and_submission_are_content_checked(self):
        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp)
            path = folder / "submissions/run.patch"
            row = dict(id="run", patch_sha256=sha(b"after"), samples={"2": dict(sha256=sha(b""))})
            store(path, b"after")
            self.assertEqual(load_patch(folder, row, 2), b"")
            self.assertEqual(load_patch(folder, row), b"after")
            with self.assertRaises(ValueError):
                store(path, b"different")
            with self.assertRaises(ValueError):
                store(folder / "unsafe", b"/Users/example/private")
            path.write_bytes(b"different")
            with self.assertRaises(ValueError):
                load_patch(folder, row)
