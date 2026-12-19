import random
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import patch

from timesense import queue_batch, timing
from timesense.cases import dump, registry


def interval(start):
    return dict(started=str(start).zfill(3), ended=str(start+1).zfill(3))


def fixture(key, start, replay=50):
    arms = ["clock", "progress"]
    random.Random(key + "2").shuffle(arms)

    def forecast(t):
        return dict(point_call=interval(t), curve_call=interval(t+1))

    calls = {"initial": forecast(start), arms[0]+"2": forecast(replay), arms[1]+"2": forecast(replay+2)}
    return dict(agent="neon", split="queue", trial=dict(key=key), seconds=180,
                build=interval(start+2), forecasts=calls)


class QueueBatchTests(unittest.TestCase):
    def setUp(self):
        self.rows = [fixture("a", 1), fixture("b", 6)]
        self.config = dict(agent="neon", workers=2, keys=["a", "b"])

    def test_only_scheduled_independent_replays_can_overlap(self):
        with self.assertRaisesRegex(ValueError, "Overlapping"):
            timing.check_schedule(self.rows)
        self.assertEqual(queue_batch.check_schedule(self.rows, self.config), 2)
        self.rows[1]["split"] = "evaluation"
        with self.assertRaisesRegex(ValueError, "scope"):
            queue_batch.check_schedule(self.rows, self.config)

    def test_enforces_barrier_and_serial_timed_work(self):
        for changed in [fixture("b", 6, 8), fixture("b", 3), fixture("b", 2)]:
            with self.assertRaises(ValueError):
                queue_batch.check_schedule([self.rows[0], changed], self.config)
        self.rows[1]["agent"] = "opus"
        with self.assertRaises(ValueError):
            queue_batch.check_schedule(self.rows, self.config)

    def test_order_and_concurrency(self):
        self.config["keys"].append("c")
        self.rows.append(fixture("c", 10))
        with self.assertRaisesRegex(ValueError, "concurrency"):
            queue_batch.check_schedule(self.rows, self.config)
        self.rows[-1] = fixture("c", 10, 55)
        self.assertEqual(queue_batch.check_schedule(self.rows, self.config), 2)
        calls = self.rows[-1]["forecasts"]
        calls["clock2"], calls["progress2"] = calls["progress2"], calls["clock2"]
        with self.assertRaisesRegex(ValueError, "out of order"):
            queue_batch.check_schedule(self.rows, self.config)

    def test_schedule_covers_exactly_the_neon_queue(self):
        config = self.config
        slots = [dict(key=key, split="queue") for key in config["keys"]]
        plan = dict(schedule=dict(neon=slots))
        self.assertEqual(queue_batch.selected_slots(plan, config), slots)
        for changed in [dict(config, workers=5), dict(config, agent="opus"),
                        dict(config, keys=config["keys"][::-1]), dict(config, keys=config["keys"][:-1])]:
            with self.assertRaises(ValueError):
                queue_batch.selected_slots(plan, changed)

    def test_all_submissions_sealed_before_pool_and_never_rebuilt(self):
        slots = [dict(key=k, task="openlibrary-00bec1e7", split="queue", repeat=2, queue_seconds=wait)
                 for k, wait in zip(self.config["keys"], [0, 75], strict=True)]
        start = threading.Barrier(2, timeout=5)
        live = []
        replays = []

        def fake_trial(case, agent, repeat, root, *, expected_key, defer=False, **options):
            dest = root / f"{case.name}-{agent}-{repeat}-{expected_key}-001"
            if defer:
                if not (dest / "submission.json").exists():
                    live.append(expected_key)
                    dump(dest / "submission.json", {})
                    dump(dest / "verdict.json", {})
            else:
                self.assertEqual(live, self.config["keys"])
                start.wait()
                replays.append(expected_key)
                dump(dest / "complete.json", {})
            return dest

        with (tempfile.TemporaryDirectory() as folder,
              patch("timesense.queue_batch.run", side_effect=fake_trial),
              patch("timesense.study.run", side_effect=fake_trial)):
            plan = dict(schedule=dict(neon=slots))
            for _ in range(2):
                queue_batch.launch(plan, Path(folder), self.config)
            self.assertEqual(live, self.config["keys"])
            self.assertCountEqual(replays, self.config["keys"])

    def test_replay_pool_rejects_missing_submission(self):
        slot = dict(key="a", task="openlibrary-00bec1e7", split="queue", repeat=2)
        case = registry()[slot["task"]]
        with tempfile.TemporaryDirectory() as folder, patch("timesense.study.run") as run:
            root = Path(folder)
            for index, marker in enumerate((None, "fault.json", "complete.json"), 1):
                if marker:
                    dump(root / f"queue/openlibrary-00bec1e7-neon-2-a-{index:03d}" / marker, {})
                with self.assertRaisesRegex(ValueError, "sealed submission"):
                    queue_batch.attempt(root, case, "neon", slot, capacity=None)
            run.assert_not_called()

    def test_deferred_build_retries_only_a_recorded_fault_once(self):
        slot = dict(key="a", task="openlibrary-00bec1e7", split="queue", repeat=2, queue_seconds=75)
        case = registry()[slot["task"]]
        with tempfile.TemporaryDirectory() as folder, patch("timesense.queue_batch.run") as run:
            root = Path(folder)
            run.side_effect = RuntimeError("interrupted")
            for recorded in (False, True):
                if recorded:
                    dump(root / "queue/openlibrary-00bec1e7-neon-2-a-001/fault.json", {})
                with self.assertRaisesRegex(RuntimeError, "interrupted"):
                    queue_batch.build_one(root, case, "neon", slot)
                self.assertEqual(run.call_count, 2 if recorded else 1)
                run.reset_mock()
