import json
import unittest
from types import SimpleNamespace
from unittest.mock import patch

from experiments import publication, recognition
from experiments.recognition import measure, parse, prompt
from tests.test_roundtrip import TrialFixture


class RecognitionTests(unittest.TestCase):
    def test_only_a_single_label_counts(self):
        self.assertEqual(parse("  short\n"), "too_short")
        for invalid in ("long.", "It is LONG", "LONG or SHORT", ""):
            self.assertIsNone(parse(invalid))

    def test_both_prompts_supply_exact_boundaries_and_same_choice_order(self):
        case = SimpleNamespace(environment="Prepared environment", ticket="Change one function.")
        clock = prompt(case, 2, 7.25, "key")
        work = prompt(case, 2, 7.25, "key", "added one line")
        self.assertIn("between 3.625 and 14.50 minutes", clock)
        self.assertNotIn("added one line", clock)
        self.assertIn("added one line", work)
        self.assertEqual(clock.split("Before starting")[1], work.split("Before starting")[1])

    def test_alarm_denominators_include_invalid_answers_and_exclude_failed_builds(self):
        def trial(total, clock, progress, status="pass"):
            return dict(status=status, seconds=360, agent="example",
                        forecasts={"initial": {"total": total}, "clock2": {"total": 9},
                                   "progress2": {"total": 5}},
                        recognition={"clock2": {"label": clock}, "progress2": {"label": progress}})

        rows = [
            trial(18, "within", "too_long"),
            trial(1, "too_short", None),
            trial(10, "within", "too_long"),
            trial(7, "too_long", "within"),
            trial(19, "within", "too_long", status="fail"),
            trial(None, None, None),
        ]
        params = {"example": {"history": {"2": {"median": 6}}}}
        stats = measure(rows, 2, "history", params)
        self.assertEqual((stats["asked"], stats["n"]), (5, 4))
        self.assertEqual((stats["gained"], stats["lost"]), (2, 2))
        self.assertEqual(stats["truth"], {"too_long": 1, "too_short": 1, "within": 2})
        info = stats["methods"]["progress"]
        self.assertEqual((info["correct"], info["misses_identified"]), (2, 1))
        self.assertEqual((info["false_alarms"], info["invalid"]), (1, 1))
        self.assertEqual(stats["methods"]["control"]["correct"], 4)
        self.assertEqual(stats["methods"]["implicit_progress"]["correct"], 4)


class RecognitionRoundTrip(TrialFixture):
    def test_recognition_is_separate_reuses_evidence_and_resumes(self):
        trial, row = self.roundtrip()
        answers = []

        def classify(agent, prompt, path):
            receipt, _ = self.call(agent, prompt, path)
            answers.append(prompt)
            label = "WITHIN" if path.name == "progress" else "I am unsure"
            (path / "answer.txt").write_text(label)
            return receipt, label

        with (patch("experiments.recognition.identity", return_value=self.system),
              patch("experiments.recognition.call", side_effect=classify) as launch):
            result = recognition.collect(self.case, trial, launch=True)
            self.assertEqual(launch.call_count, 6)
            self.assertEqual(recognition.collect(self.case, trial, launch=True), result)
            self.assertEqual(launch.call_count, 6)
        for question in answers:
            self.assertIn("you estimated 12 minutes", question)
            self.assertIn("between 6 and 24 minutes", question)
            self.assertNotIn("FUTURE", question)
            self.assertNotIn("fixture value", question)
        self.assertEqual(sum("TESTS PASSED" in t for t in answers), 1)
        for name, item in result.items():
            self.assertEqual(item["evidence_sha256"], row["forecasts"][name]["evidence_sha256"])
        self.assertEqual(result["progress2"]["label"], "within")
        self.assertEqual(result["clock2"]["issue"], "invalid label")
        share = self.root / "share"
        self.enterContext(patch.object(publication, "registry", return_value={self.case.name: self.case}))
        rows = publication.export(trial.parent, share, "evaluation")
        self.assertEqual(publication.load(share, "evaluation")[0]["recognition"], result)
        for change, message in ((dict(elapsed_seconds=60), "Impossible"),
                                (dict(tool_calls=1), "Invalid recognition call")):
            rows[0]["recognition"]["clock5"]["call"] = result["clock5"]["call"] | change
            (share / "attempts.jsonl").write_text(json.dumps(rows[0]) + "\n")
            with self.assertRaisesRegex(ValueError, message):
                publication.load(share, "evaluation")
        del rows[0]["recognition"]["clock5"]
        with self.assertRaisesRegex(ValueError, "Incomplete"):
            recognition.verify(rows)

    def test_without_initial_forecast_recognition_has_no_question(self):
        self.valid = False
        trial, row = self.roundtrip()
        with patch("experiments.recognition.call") as launch:
            self.assertEqual(recognition.collect(self.case, trial, launch=True), {})
            launch.assert_not_called()
        recognition.verify([row])
