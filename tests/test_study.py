import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import patch

from timesense.benchmarks.cases import dump, registry
from timesense.experiments.study import attempt
from timesense.forecast import Unavailable


class AttemptTests(unittest.TestCase):
    def setUp(self):
        self.case = registry()["openlibrary-00bec1e7"]

    def test_quota_pauses_without_rebuying_a_run(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            entry = dict(task=self.case.name, key="abc", split="evaluation", repeat=1)

            def unavailable(*args, **kwargs):
                folder = root / f"evaluation/{self.case.name}-neon-1-abc-001"
                dump(folder / "initial/time/receipt.json", dict(status="quota"))
                dump(folder / "fault.json", dict(kind="Unavailable"))
                raise Unavailable("No quota")

            with patch("timesense.experiments.study.run", side_effect=unavailable) as launch:
                with self.assertRaisesRegex(Unavailable, "quota reached"):
                    attempt(root, self.case, "neon", entry, threading.Semaphore())
                self.assertEqual(launch.call_count, 1)

    def test_sealed_submission_resumes_only_replay(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            entry = dict(task=self.case.name, key="abc", split="evaluation", repeat=1)
            folder = root / f"evaluation/{self.case.name}-neon-1-abc-001"
            dump(folder / "submission.json", {})
            with patch("timesense.experiments.study.run", return_value=folder) as launch:
                attempt(root, self.case, "neon", entry, threading.Semaphore())
                self.assertEqual(launch.call_count, 1)
                self.assertFalse(launch.call_args.kwargs.get("defer"))
                dump(folder / "complete.json", {})
                attempt(root, self.case, "neon", entry, threading.Semaphore())
                self.assertEqual(launch.call_count, 1)
