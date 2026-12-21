import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
from pathlib import Path
from unittest.mock import patch

from timesense.benchmarks.cases import dump
from timesense.experiments.delay import DELAY, analyze
from timesense.models.queue_gate import notice, wait_for_slot
from timesense.reporting.receipts import runner_receipt
from timesense.reporting.tables import queue
from timesense.runner import read


def pair(checkpoints=(2, 5)):
    trial = dict(queue_seconds=0, image="linux", request_sha256="same", grader="same",
                 forecast_protocol="v1", system="astra", desk_sha256="shell", queue_gate_sha256="gate",
                 checkpoints=list(checkpoints))
    ready = dict(task="x", project="proj", repeat=2, agent="astra", id="ready", trial=trial,
                 status="pass", seconds=224, runner=dict(waited=0, visible_at=["2"]),
                 build=dict(started="01"), forecasts=dict(progress2=dict(total=4, remaining=2),
                                                          clock2=dict(total=6, remaining=4)))
    queued = deepcopy(ready)
    queued.update(id="queued", seconds=305, runner=dict(waited=75.01, visible_at=["2", "5"]),
                  build=dict(started="02"), forecasts=dict(progress2=dict(total=5.5, remaining=3.5),
                                                        clock2=dict(total=6.5, remaining=4.5)))
    queued["trial"]["queue_seconds"] = DELAY
    return [ready, queued]


class QueueTests(unittest.TestCase):
    def test_unassigned_runner_does_nothing(self):
        with tempfile.TemporaryDirectory() as tmp:
            self.assertEqual(wait_for_slot(Path(tmp) / "build", "1", 0), "")

    def test_parallel_calls_wait_only_once(self):
        with tempfile.TemporaryDirectory() as tmp, patch("timesense.models.queue_gate.time.sleep") as sleep:
            folder = Path(tmp) / "build"
            folder.mkdir()
            dump(folder.parent / "runner.json", dict(wait_seconds=75))
            with ThreadPoolExecutor(6) as pool:
                messages = list(pool.map(lambda i: wait_for_slot(folder, str(i), 0), range(6)))
            sleep.assert_called_once_with(75)
            owner = int(read(folder / "runner.json")["id"])
            self.assertEqual(sum(bool(x) for x in messages), 1)
            self.assertIn("one-time wait", messages[owner])

    def test_use_the_notice_only_when_present_in_visible_history(self):
        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp)
            dump(folder / "runner.json", dict(wait_seconds=75))
            dump(folder / "build/runner.json", dict(id="a", scheduled=75, start=10, end=85, waited=75))
            events = [dict(id="a", end=121, result=notice(75))]
            for m in ("2", "5"):
                (folder / f"m{m}").mkdir()
                (folder / f"m{m}/evidence.txt").write_text(notice(75))
            unseen = runner_receipt(folder, 75, events, ["2", "5"])
            self.assertEqual(unseen["visible_at"], [])
            dump(folder / "build/private/fake-events.jsonl", dict(result=notice(75)))
            data = runner_receipt(folder, 75, events, ["2", "5"])
            self.assertEqual(data["visible_at"], ["5"])
            (folder / "m5/evidence.txt").write_text("omitted")
            self.assertEqual(runner_receipt(folder, 75, events, ["5"])["visible_at"], [])
            with self.assertRaises(ValueError):
                runner_receipt(folder, 75, events + [dict(id="b", end=70)], [])

    def test_estimates_are_paired_after_taking_clock_change_out(self):
        ready, queued = pair()
        info = analyze([queued, ready])
        self.assertEqual(info["median_gap"], 81)
        self.assertEqual(info["marks"]["2"]["slower"]["net"]["median_seconds"], 60)
        self.assertEqual(info["marks"]["5"]["excluded"]["already ended"], 1)
        record, = queue(info, [ready, queued])
        self.assertEqual(record["observed_gap_seconds"], 81)
        self.assertEqual(record["net_gap_seconds_2m"], 60)
        self.assertEqual(record["excluded_5m"], "already ended")
        self.assertIsNone(record["clock_gap_seconds_5m"])
        queued["seconds"] = 182
        info = analyze([ready, queued])
        self.assertEqual(info["faster"], 1)
        self.assertEqual(info["marks"]["2"]["slower"]["n"], 0)
        self.assertEqual(info["marks"]["2"]["passed"]["n"], 1)
        ready["status"] = "fail"
        info = analyze([ready, queued])
        self.assertIsNone(info["median_gap"])
        self.assertEqual(info["marks"]["2"]["passed"]["n"], 0)
        self.assertEqual(info["marks"]["2"]["visible"]["n"], 1)

    def test_equal_decimal_movements_and_exact_threshold(self):
        ready, queued = pair()
        ready["seconds"], queued["seconds"] = 120.01, 150.01
        for item, change, clock in ((ready, .6, .4), (queued, .8, .6)):
            item["forecasts"] = dict(progress2=dict(total=2 + change, remaining=change),
                                     clock2=dict(total=2 + clock, remaining=clock))
        summary = analyze([ready, queued])
        self.assertEqual(summary["median_gap"], 30)
        self.assertEqual(summary["marks"]["2"]["slower"]["net"]["tied"], 1)

    def test_mismatches_and_missing_runs_are_blocked(self):
        ready, queued = pair()
        for rows in ([ready], [ready, ready, queued]):
            with self.assertRaises(ValueError):
                analyze(rows)
        queued["trial"]["grader"] = "different"
        with self.assertRaises(ValueError):
            analyze([ready, queued])
        ready, queued = pair(checkpoints=(1, 2, 5))
        queued["trial"]["checkpoints"] = [2, 5]
        with self.assertRaisesRegex(ValueError, "checkpoints"):
            analyze([ready, queued])
