import unittest
from types import SimpleNamespace

from timesense.experiments.recognition import classify, measure, parse, prompt


class RecognitionTests(unittest.TestCase):
    def test_classification_uses_the_original_number_and_total_minutes(self):
        self.assertEqual(classify(8, 4), "within")
        self.assertEqual(classify(8, 16), "within")
        self.assertEqual(classify(1.14, 136.8 / 60), "within")
        self.assertEqual(classify(1.14, 136.81 / 60), "too_short")
        self.assertEqual(classify(8, 16.01), "too_short")
        self.assertEqual(classify(8, 3.99), "too_long")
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
