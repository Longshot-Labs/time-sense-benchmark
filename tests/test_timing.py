import unittest

from timesense.experiments.baselines import SYSTEMS
from timesense.reporting.timing import check_schedule, describe, shell_seconds


def example(agent, start, end):
    call = dict(started="00", ended="01", elapsed_seconds=1)
    other = dict(started="01", ended="02", elapsed_seconds=1)
    return dict(agent=agent, task="one", repeat=1, build=dict(started=start, ended=end),
                seconds=100, activity=[dict(start=10, end=20)],
                forecasts=dict(initial=dict(point_call=call, curve_call=other)))


class TimingTests(unittest.TestCase):
    def test_intersecting_and_unfinished_commands(self):
        row = example("astra", "02", "03")
        row["activity"].extend([dict(start=90), dict(start=9, end=18),
                                dict(start=11, end=14), dict(start=88, end=92)])
        self.assertEqual(shell_seconds(row), 23)
        self.assertEqual(shell_seconds(row, since=15), 17)
        self.assertEqual(shell_seconds(row, since=89), 11)
        self.assertEqual(shell_seconds(row, since=100), 0)
        row["activity"] = []
        self.assertEqual(shell_seconds(row), 0)

    def test_one_build_per_worker_and_one_cli_at_a_time(self):
        a = example("astra", "02", "06")
        b = example("neon", "02", "03")
        c = example("opus", "03", "05")
        with self.assertRaisesRegex(ValueError, "simultaneous"):
            check_schedule([a, b, c])
        check_schedule([a, b, c], workers=2)
        b["build"]["ended"] = "04"
        with self.assertRaisesRegex(ValueError, "simultaneous"):
            check_schedule([a, b, c], workers=2)
        with self.assertRaisesRegex(ValueError, "Overlapping"):
            check_schedule([a, example("astra", "10", "11")], workers=4)
        with self.assertRaisesRegex(ValueError, "positive worker count"):
            check_schedule([a], workers=0)

    def test_concurrent_calls_require_distinct_worker_ids_on_every_trial(self):
        a = dict(example("neon", "02", "04"), trial={"worker_id": 1})
        b = dict(example("neon", "02", "04"), trial={"worker_id": 2})
        self.assertEqual(check_schedule([a, b], workers=2), 2)
        with self.assertRaisesRegex(ValueError, "More worker IDs"):
            check_schedule([a, b])
        for meta in ({}, {"worker_id": 0}, {"worker_id": True}, {"worker_id": "2"}):
            with self.subTest(meta=meta), self.assertRaisesRegex(ValueError, "worker ID"):
                check_schedule([a, dict(b, trial=meta)], workers=2)
        for name in ("sol", "neon"):
            with self.assertRaisesRegex(ValueError, "Overlapping"):
                check_schedule([a, dict(b, agent=name, trial=a["trial"])], workers=2)

    def test_harbor_trials_enforce_one_worker_by_default(self):
        rows = [dict(example(agent, "02", "04"), trial={"engine": "harbor"})
                for agent in ("astra", "opus")]
        with self.assertRaisesRegex(ValueError, "simultaneous"):
            check_schedule(rows)
        check_schedule(rows, workers=2)

    def test_forecasts_are_reported_outside_the_submission_clock(self):
        rows = [example(a, "02", "03") for a in SYSTEMS]
        one = dict(rows[0], task="two", seconds=600, forecasts=dict(rows[0]["forecasts"]))
        one["forecasts"]["progress2"] = dict(point_call=dict(elapsed_seconds=9),
                                             curve_call=dict(elapsed_seconds=7))
        stats = describe([*rows, one], {"marks": {"0": {"tickets": [["one", 1]]}}})["astra"]
        self.assertEqual((stats["common"], stats["attempts"]), (1, 2))
        self.assertEqual((stats["build_seconds"], stats["shell_share"]), (100, .1))
        self.assertEqual((stats["initial_seconds"], stats["replay_seconds"]), (4, 16))
        self.assertEqual((stats["initial_median_seconds"], stats["forecast_calls"]), (2, 6))
