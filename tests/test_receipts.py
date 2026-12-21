import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from timesense.benchmarks.cases import dump, sha
from timesense.reporting.receipts import proof_path, recheck
from timesense.runner import grade, read, read_checkpoint


class ReceiptTests(unittest.TestCase):
    def setUp(self):
        self.case = SimpleNamespace(name="fixture", environment="Linux", ticket="Original ticket", grader_digest="test")
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.folder = Path(tmp.name)

    def test_late_or_edited_diffs_cannot_enter_replay(self):
        diff = self.folder / "working.patch"
        diff.write_bytes(b"live")
        record = {"start": 119.5, "end": 120.0, "sha256": sha(b"live")}
        dump(self.folder / "snapshot.json", record)
        self.assertEqual(read_checkpoint(self.folder, 2)[0], b"live")
        diff.unlink()
        with self.assertRaisesRegex(ValueError, "Missing checkpoint patch"):
            read_checkpoint(self.folder, 2)
        (self.folder / "snapshot.json").unlink()
        diff.write_bytes(b"future")
        with self.assertRaisesRegex(ValueError, "Missing checkpoint receipt"):
            read_checkpoint(self.folder, 2)
        dump(self.folder / "snapshot.json", record)
        with self.assertRaisesRegex(ValueError, "Changed"):
            read_checkpoint(self.folder, 2)
        dump(self.folder / "snapshot.json", dict(record, end=120.001))
        with self.assertRaisesRegex(ValueError, "Late"):
            read_checkpoint(self.folder, 2)

    def test_checkpoint_keeps_last_timely_capture(self):
        from timesense import runner

        for minute, start_lead, refresh_lead, cutoff in ((1, 42, 57, 60), (2, 102, 117, 120)):
            for end, expected in ((cutoff + 1, b"early"), (cutoff, b"refresh")):
                waits = []
                with (self.subTest(minute=minute, end=end), patch.object(runner, "CHECKPOINTS", (minute,)),
                      patch.object(runner.time, "monotonic",
                                   side_effect=[0, start_lead, start_lead + 1, start_lead + 1, refresh_lead, end]),
                      patch.object(runner.sandbox, "capture", side_effect=[b"early", b"refresh"])):
                    runner.snapshot("cid", "base", self.folder, 0, SimpleNamespace(wait=waits.append))
                    self.assertEqual(waits, [start_lead, refresh_lead - (start_lead + 1)])
                    self.assertEqual(read_checkpoint(self.folder / f"m{minute}", minute)[0], expected)

    def test_recover_exact_patch_with_no_new_execution(self):
        raw = b"submitted patch"
        (self.folder / "submission.patch").write_bytes(raw)
        dump(self.folder / "submission.json", dict(status="completed", sha256=sha(raw)))
        meta = dict(image="local", grader=self.case.grader_digest)
        with (patch("timesense.sandbox.image_id", return_value="local"),
              patch("timesense.sandbox.verify", return_value={"passed": True, "patch_sha256": sha(raw)}) as verify,
              patch("timesense.runner.call") as call, patch("builtins.print")):
            grade(self.case, meta, self.folder)
            verify.assert_called_once_with(self.case, raw, "local")
            call.assert_not_called()
            self.assertTrue(read(self.folder / "verdict.json")["passed"])
            verify.return_value = {"passed": True, "patch_sha256": sha(b"tampered")}
            with self.assertRaisesRegex(ValueError, "differ"):
                grade(self.case, meta, self.folder)
            (self.folder / "submission.patch").write_bytes(b"later edit")
            with self.assertRaisesRegex(ValueError, "changed"):
                grade(self.case, meta, self.folder)

    def test_model_evidence_and_cli_versions_are_separate(self):
        from timesense.reporting.receipts import call_info

        meta = {"system": {"model": "test-model", "version": "3.2 (Claude Code)"}}
        raw = dict(status="completed", requested_model="test-model", observed_model="test-model", cli_version="3.2",
                   started="2026-01-01T00:00:00", ended="2026-01-01T00:00:01", elapsed_seconds=1.06)
        with self.assertRaisesRegex(ValueError, "Impossible"):
            call_info(dict(raw, elapsed_seconds=646), meta)
        data = call_info(raw, meta)
        self.assertEqual(data["model_evidence"], "requested")
        self.assertNotIn("observed_model", data)
        self.assertTrue(data["version_matches"])
        data = call_info(dict(raw, observed_models=["test-model"], cli_version="3.3"), meta)
        self.assertEqual(data["model_evidence"], "reported")
        self.assertFalse(data["version_matches"])
        with self.assertRaisesRegex(ValueError, "secondary model"):
            call_info(dict(raw, attested_models=["test-model", "fallback"]), meta)
        self.assertTrue(call_info(dict(raw, cli_version="3.2 (Claude Code)"), meta)["version_matches"])
        self.assertNotIn("version_matches", call_info(raw, {"system": {"model": "test-model"}}))
        for version in (None, "", "   "):
            self.assertNotIn("version_matches", call_info(dict(raw, cli_version=version), meta))

    def test_wrong_plan_key_cannot_spend_a_call(self):
        from timesense.runner import run

        with patch("timesense.runner.fingerprint", return_value={"key": "y"}), patch("timesense.runner.build") as build:
            with self.assertRaisesRegex(ValueError, "configuration changed"):
                run(self.case, "astra", 1, self.folder, expected_key="x")
            build.assert_not_called()

    def test_recheck_saves_verified_grade_with_existing_patch_sha(self):
        raw = b"submitted patch"
        (self.folder / "submission.patch").write_bytes(raw)
        dump(self.folder / "submission.json", dict(status="completed", seconds=10, sha256=sha(raw)))
        dump(self.folder / "trial.json", dict(task=self.case.name, image="local", grader=self.case.grader_digest))
        verdict = dict(passed=True, failed_at=None, patch_sha256=sha(raw))
        with (patch("timesense.sandbox.image_id", return_value="local"),
              patch("timesense.sandbox.verify", return_value=verdict)):
            recheck(self.case, self.folder, final=True)
        self.assertEqual(read(proof_path(self.folder, self.case)), verdict)
