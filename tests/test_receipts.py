import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from timesense.benchmarks.cases import dump, sha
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
                trial = self.folder / f"m{minute}-{end}"
                trial.mkdir()
                waits = []
                with (self.subTest(minute=minute, end=end), patch.object(runner, "CHECKPOINTS", (minute,)),
                      patch.object(runner.time, "monotonic",
                                   side_effect=[0, start_lead, start_lead + 1, start_lead + 1, refresh_lead, end]),
                      patch.object(runner.sandbox, "capture", side_effect=[b"early", b"refresh"]) as capture):
                    runner.snapshot("cid", "base", trial, 0, SimpleNamespace(wait=waits.append))
                    self.assertEqual(waits, [start_lead, refresh_lead - (start_lead + 1)])
                    self.assertEqual([c.kwargs["timeout"] for c in capture.call_args_list],
                                     [cutoff - start_lead, cutoff - refresh_lead])
                    self.assertEqual(read_checkpoint(trial / f"m{minute}", minute)[0], expected)

    def test_last_fraction_of_a_millisecond_cannot_disable_the_capture_deadline(self):
        from timesense import runner

        with (patch.object(runner, "CHECKPOINTS", (1,)),
              patch.object(runner.time, "monotonic", side_effect=[0, 42, 43, 43, 59.9999, 61]),
              patch.object(runner.sandbox, "capture", return_value=b"early") as capture):
            runner.snapshot("cid", "base", self.folder, 0, SimpleNamespace(wait=lambda _: False))
        capture.assert_called_once_with("cid", "base", timeout=18)
        self.assertEqual(read_checkpoint(self.folder / "m1", 1)[0], b"early")

    def test_checkpoint_omits_oversized_snapshot(self):
        from timesense import runner

        huge = b"x" * (runner.sandbox.LIMIT + 1)
        (self.folder / "working.patch").write_bytes(huge)
        dump(self.folder / "snapshot.json", dict(start=57, end=58, sha256=sha(huge)))
        with self.assertRaisesRegex(ValueError, "Oversized checkpoint"):
            read_checkpoint(self.folder, 1)
        for name, captures, expected, omitted in (
                ("keep_earlier", [b"early", huge], b"early", None),
                ("omit_all", [huge, huge], None, "oversized snapshot")):
            trial = self.folder / name
            trial.mkdir()
            with (self.subTest(name=name), patch.object(runner, "CHECKPOINTS", (1,)),
                  patch.object(runner.time, "monotonic", side_effect=[0, 42, 43, 43, 57, 58]),
                  patch.object(runner.sandbox, "capture", side_effect=captures)):
                runner.snapshot("cid", "base", trial, 0, SimpleNamespace(wait=lambda _: False))
                patch_bytes, record = read_checkpoint(trial / "m1", 1)
                self.assertEqual((patch_bytes, record.get("omitted")), (expected, omitted))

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
        with self.assertRaisesRegex(ValueError, "Provider"):
            call_info(dict(raw, provider="other"), meta)
        data = call_info(raw, meta)
        self.assertEqual(data["model_evidence"], "requested")
        self.assertNotIn("observed_model", data)
        self.assertTrue(data["version_matches"])
        data = call_info(dict(raw, observed_models=["test-model"], cli_version="3.3"), meta)
        self.assertEqual(data["model_evidence"], "reported")
        self.assertFalse(data["version_matches"])
        with self.assertRaisesRegex(ValueError, "secondary model"):
            call_info(dict(raw, observed_models=["test-model", "fallback"]), meta)
        self.assertTrue(call_info(dict(raw, cli_version="3.2 (Claude Code)"), meta)["version_matches"])
        self.assertNotIn("version_matches", call_info(raw, {"system": {"model": "test-model"}}))
        for version in (None, "", "   "):
            self.assertNotIn("version_matches", call_info(dict(raw, cli_version=version), meta))
        self.assertEqual(call_info(dict(raw, recovered_errors=["capacity"]), meta)["recovered_errors"], ["capacity"])
        for bad in ([], [""], ["  "], [123], "capacity"):
            with self.assertRaisesRegex(ValueError, "Invalid recovered errors"):
                call_info(dict(raw, recovered_errors=bad), meta)

    def test_wrong_plan_key_cannot_spend_a_call(self):
        from timesense.runner import run

        with patch("timesense.runner.fingerprint", return_value={"key": "y"}), patch("timesense.runner.build") as build:
            with self.assertRaisesRegex(ValueError, "configuration changed"):
                run(self.case, "astra", 1, self.folder, expected_key="x")
            build.assert_not_called()

    def test_execute_rejects_capacity_stalled_builds(self):
        from timesense import runner

        def run_with(recovered):
            def fake_call(agent, prompt, directory, *, on_stop=None, **kwargs):
                if on_stop:
                    on_stop()
                return dict(status="completed", requested_model="m", observed_model="m",
                            elapsed_seconds=400.0, recovered_errors=recovered), ""

            target = self.folder / f"build-{len(list(self.folder.iterdir()))}"
            target.mkdir()
            with (patch("timesense.runner.call", fake_call),
                  patch("timesense.runner.sandbox.freeze", return_value=b"diff")):
                return target, runner.execute("ticket", "astra", "cid", "base", target)

        for err in ("Reconnecting... 1/5 (Selected model is at capacity.)", "rate_limit rejected", "overloaded"):
            with self.subTest(err=err), self.assertRaisesRegex(runner.Unavailable, "provider capacity"):
                run_with([err])
        self.assertFalse(any(self.folder.rglob("submission.json")))
        target, patch_bytes = run_with(["stream reset"])
        self.assertEqual(patch_bytes, b"diff")
        self.assertTrue((target / "submission.json").is_file())
