import unittest

from timesense.baselines import SYSTEMS
from timesense.timing import check_schedule, describe, shell_seconds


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
            check_schedule([a, example("astra", "10", "11")])

    def test_only_archived_harbor_schedules_default_to_two_workers(self):
        rows = [dict(example(agent, "02", "04"), trial={"engine": "harbor"})
                for agent in ("astra", "opus", "neon")]
        check_schedule(iter(rows[:2]))
        for invalid in (rows, [rows[0], example("sol", "02", "04")]):
            with self.assertRaisesRegex(ValueError, "simultaneous"):
                check_schedule(invalid)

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
