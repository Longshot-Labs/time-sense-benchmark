"""Exercise a complete trial, replay and export with a deterministic clock and no CLI."""

import csv
import fcntl
import json
import re
import tempfile
import unittest
from contextlib import nullcontext
from datetime import UTC, datetime, timedelta
from pathlib import Path
from shutil import copytree
from types import SimpleNamespace
from unittest.mock import patch

from timesense import runner, sandbox
from timesense.benchmarks import catalog
from timesense.benchmarks.cases import Case, dump, sha
from timesense.experiments import recognition
from timesense.experiments.study import attempt
from timesense.forecast import CAP, request
from timesense.models import clients, history
from timesense.models.clients import BUILD_NOTE, PROGRESS_NOTE, READ_NOTE, output_hash
from timesense.reporting.export import export, export_runs, load, write_csv
from timesense.reporting.receipts import check_replay_reads, trial_record
from timesense.runner import run


class RoundTrip(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)
        files = {"instruction.md": "Repair the function.", "tests/test.sh": "exit 0",
                 "tests/config.json": '{"fail_to_pass":["fix"],"pass_to_pass":[]}'}
        for name, text in files.items():
            file = self.root / "v2/tasks/example" / name
            file.parent.mkdir(exist_ok=True, parents=True)
            file.write_text(text)
        spec = dict(instance_id="example", source_sha256=catalog.digest({k: sha(v) for k, v in files.items()}))
        self.case = Case("example", Path("project"), spec)
        self.enterContext(patch.object(Path, "home", return_value=self.root))
        self.enterContext(patch.object(catalog, "SOURCE", self.root))
        self.enterContext(patch("timesense.reporting.export.registry", return_value={"example": self.case}))
        self.calls = []
        self.system = {"model": "test", "effort": "high"}
        self.hardware = {
            "host_arch": "x86_64", "host_cpu": "Test CPU", "host_cpus": 8,
            "host_memory_gib": 32, "host_os": "Linux 6.8",
            "emulation": "native x86-64 execution (no emulation)",
            "container_platform": "linux/amd64", "container_cpus": 2, "container_memory_mib": 4608,
        }
        self.detect = self.enterContext(patch("timesense.runner.detect_hardware", return_value=self.hardware))
        self.versions = {}
        self.proof = dict(uid=1000, image="pinned", base="start", offline=True, no_mounts=True,
                          no_caps=True, no_escalation=True, pids=True, resources=True, image_match=True,
                          single_commit=True, no_remotes=True, no_credential_variables=True)
        self.terminal = "completed"
        self.elapsed = 312
        self.checkpoints = (1, 2, 5)
        self.valid = True
        self.minutes = 12
        self.passed = True

    def call(self, agent, prompt, path, **kwargs):
        path.mkdir(parents=True)
        (path / "prompt.txt").write_text(prompt)
        (path / "private").mkdir()
        (path / "private/stream").write_text("PRIVATE CLI MATERIAL")
        index = len(self.calls)
        start = datetime(2026, 1, 1, index, tzinfo=UTC)
        self.calls.append(prompt)
        status = "completed"
        seconds = 1
        with (self.root / ".timesense-worker.lock").open("a") as other:
            with self.assertRaises(BlockingIOError):
                fcntl.flock(other, fcntl.LOCK_SH | fcntl.LOCK_NB)
        if kwargs.get("cid"):
            self.assertEqual(len(self.calls), 3)
            self.assertEqual(kwargs["seconds"], CAP)
            seconds, status, answer = self.elapsed, self.terminal, "I finished."
            kwargs["on_stop"]()
            events = [dict(id=0, start=1, command="cat config.json"),
                      dict(id=0, end=2, code=0, result='Exit 0\n{"secret": "fixture value", "port": 4567}'),
                      dict(id=1, start=3, command="check ./package"),
                      dict(id=1, end=121, code=0, result="Exit 0\nTESTS PASSED"),
                      dict(id=2, start=301, command="edit"),
                      dict(id=2, end=303, code=0, result="Exit 0\nFUTURE")]
            (path / "events.jsonl").write_text("".join(json.dumps(e) + "\n" for e in events))
            for minute in self.checkpoints:
                if self.elapsed <= minute * 60:
                    continue
                folder = path.parent / f"m{minute}"
                data = f"progress at {minute}\r\n+change\r\n".encode()
                dump(folder / "snapshot.json", dict(start=minute * 60 - .5, end=minute * 60 - .2,
                                                    sha256=sha(data)))
                (folder / "working.patch").write_bytes(data)
        elif path.name == "time":
            answer = ("Here is my answer. " + json.dumps({"minutes": self.minutes}) if self.valid
                      else 'Either {"minutes": 12} or {"minutes": 15}')
        else:
            answer = "My forecast. " + json.dumps({k: .4 for k in re.findall(r"\bp(?:5|15|50)\b", prompt)})
        note = kwargs.get("note") or (BUILD_NOTE if kwargs.get("cid") else READ_NOTE)
        info = dict(requested_model="test", observed_model="test", status=status, usage={},
                    elapsed_seconds=seconds, started=start.isoformat(),
                    ended=(start + timedelta(seconds=seconds)).isoformat(),
                    note_sha256=sha(note),
                    prompt_sha256=sha(prompt))
        if (outputs := kwargs.get("outputs")) is not None:
            self.assertEqual(path.parent.name, "progress")
            dump(path / "private/outputs.json", outputs)
            info.update(note_sha256=sha(kwargs.get("note") or PROGRESS_NOTE), outputs_sha256=output_hash(outputs),
                        reads_sha256=sha(b""), provider="codex", tool_calls=1)
        if kwargs.get("cid"):
            info["shell_sha256"] = sha((path / "events.jsonl").read_bytes())
        if index in self.versions:
            info["cli_version"] = self.versions[index]
        dump(path / "receipt.json", info)
        (path / "answer.txt").write_text(answer)
        return info, answer

    def roundtrip(self):
        patch_bytes = b"submitted patch"
        stage = dict(exit=int(not self.passed), checks=[dict(name="fix", passed=self.passed)])
        verdict = dict(passed=self.passed, failed_at=None if self.passed else "behavior", stages={"behavior": stage},
                       image="pinned", grader=self.case.grader_digest, patch_sha256=sha(patch_bytes),
                       harbor_checksum="chk")
        jobs = self.root / "jobs"
        out = self.root / "share"
        graded = []

        def fake_trial(case, root, agent, *, image=None, allow_ungraded=False, directory=None, **kwargs):
            target = Path(directory)
            dump(target / "sandbox.json", self.proof | dict(hardware_snapshot_sha256=output_hash(self.hardware)))
            captured = runner.execute(request(case), "astra", "one", self.proof["base"], target)
            graded.append(agent)
            return captured, verdict

        with (patch("builtins.print"), patch("timesense.runner.identity", return_value=self.system),
              patch("timesense.sandbox.image_id", return_value="pinned"),
              patch("timesense.sandbox.capture", return_value=patch_bytes) as capture,
              patch("timesense.sandbox.freeze", return_value=patch_bytes) as freeze,
              patch("timesense.sandbox.trial", side_effect=fake_trial) as trial_call,
              patch("timesense.forecast.call", side_effect=self.call),
              patch("timesense.runner.call", side_effect=self.call)):
            key = runner.fingerprint(self.case, "astra", 1)["key"]
            trial = run(self.case, "astra", 1, jobs, defer=True, expected_key=key)
            self.assertEqual(len(self.calls), 3)
            self.assertTrue((trial / "submission.json").exists())
            self.assertFalse((trial / "complete.json").exists())
            self.detect.return_value = dict(self.hardware, host_memory_gib=64)
            self.assertEqual(run(self.case, "astra", 1, jobs, expected_key=key), trial)
            self.assertEqual(run(self.case, "astra", 1, jobs), trial)
            self.detect.assert_called_once_with()
            self.assertEqual(trial_call.call_count, 1)
            self.assertEqual(len(graded), 1)
            self.assertEqual(freeze.call_count, 1)
            self.assertEqual(capture.call_count, 0)
        seconds = CAP if self.terminal == "timeout" else min(CAP, self.elapsed)
        active = [m for m in self.checkpoints if seconds > 60 * m]
        self.assertEqual(len(self.calls), 3 + 4 * len(active))
        self.assertNotIn("p50", self.calls[0])
        self.assertIn("p50", self.calls[1])
        self.assertNotIn("p50", self.calls[2])
        if 1 in active:
            self.assertNotIn("TESTS PASSED", (trial / "m1/evidence.txt").read_text())
        if 2 in active:
            self.assertNotIn("TESTS PASSED", (trial / "m2/evidence.txt").read_text())
        if 5 in active:
            self.assertIn("TESTS PASSED", (trial / "m5/evidence.txt").read_text())
            self.assertNotIn("FUTURE", (trial / "m5/evidence.txt").read_text())
        rows = export(jobs, out, "development")
        write_csv(out / "forecasts.csv", rows)
        self.assertEqual(load(out, "development"), rows)
        self.assertNotIn("PRIVATE CLI MATERIAL", (out / "attempts.jsonl").read_text())
        self.assertNotIn("TESTS PASSED", (out / "attempts.jsonl").read_text())
        self.assertEqual(len((out / "forecasts.csv").read_text().splitlines()), 2 + 2 * len(active))
        return trial, rows[0]

    def test_resumed_forecasts_use_the_original_hardware_and_reject_edits(self):
        trial, row = self.roundtrip()
        self.assertEqual(row["trial"]["hardware"], self.hardware)
        receipt = runner.read(trial / "m2/progress/time/receipt.json")
        self.assertEqual(receipt["note_sha256"], sha(clients.forecast_note(self.hardware, progress=True)))
        for change in (dict(docker_os="edited"), dict(host_memory_gib=64)):
            row["trial"]["hardware"] = self.hardware | change
            if "host_memory_gib" in change:  # Even a rewritten snapshot digest cannot change the forecast receipts.
                row["sandbox"]["hardware_snapshot_sha256"] = output_hash(row["trial"]["hardware"])
                dump(trial / "sandbox.json", row["sandbox"])
            dump(trial / "trial.json", row["trial"])
            with self.assertRaisesRegex(ValueError, "Wrong forecast instructions"):
                trial_record(trial, self.case, "development")
            (self.root / "share/attempts.jsonl").write_text(json.dumps(row) + "\n")
            with self.assertRaisesRegex(ValueError, "Wrong forecast instructions"):
                load(self.root / "share", "development")

    def test_compare_uses_saved_runs_without_changing_the_standard_export(self):
        trial, _ = self.roundtrip()
        jobs, cases = trial.parent, {self.case.name: self.case}
        standard = export_runs(jobs, cases)
        forecasts = (jobs / "forecasts.csv").read_bytes()
        self.assertFalse((jobs / "comparison.json").exists())
        self.assertEqual(export_runs(jobs, cases, compare=True), standard)
        self.assertEqual((jobs / "forecasts.csv").read_bytes(), forecasts)
        report = runner.read(jobs / "comparison.json")
        self.assertEqual(report["timing"]["astra"]["shell_seconds"], 121)
        with (jobs / "models.csv").open() as stream:
            self.assertEqual(next(csv.DictReader(stream))["common_tickets"], "1")
        with (jobs / "updates.csv").open() as stream:
            updates = [r for r in csv.DictReader(stream) if r["agent"] == "astra"]
        self.assertEqual([(r["minute"], r["control"], r["remaining_pairs"]) for r in updates],
                         [("1", "clock", "1"), ("2", "clock", "1"), ("5", "clock", "1")])
        self.assertNotIn("TESTS PASSED", json.dumps(report))

    def test_worker_id_binds_resume_without_changing_ticket(self):
        with (patch("timesense.runner.identity", return_value=self.system),
              patch("timesense.sandbox.image_id", return_value="pinned")):
            a = runner.fingerprint(self.case, "neon", 1, worker_id=1)
            b = runner.fingerprint(self.case, "neon", 1, worker_id=2)
            self.assertNotEqual(a["key"], b["key"])
            self.assertEqual(a["request_sha256"], b["request_sha256"])
            with self.assertRaisesRegex(ValueError, "configuration changed"):
                runner.run(self.case, "neon", 1, self.root, worker_id=2, expected_key=a["key"])
            with self.assertRaisesRegex(ValueError, "positive worker ID"):
                runner.fingerprint(self.case, "neon", 1, worker_id=0)

    def test_worker_id_is_sealed_and_distinct_from_the_model(self):
        trial, row = self.roundtrip()
        jobs, cases = trial.parent, {self.case.name: self.case}
        for repeat, worker in [(1, 1), (2, 2)]:
            meta = dict(row["trial"], repeat=repeat, worker_id=worker)
            meta["key"] = runner.trial_key(meta)
            target = jobs / f"example-astra-{repeat}-{meta['key'][:10]}-001"
            if repeat == 1:
                trial = trial.rename(target)
            else:
                copytree(trial, target)
            dump(target / "trial.json", meta)
        export_runs(jobs, cases, repeats=(1, 2), compare=True, workers=2)
        with (jobs / "forecasts.csv").open() as stream:
            self.assertEqual({r["worker_id"] for r in csv.DictReader(stream)}, {"1", "2"})
        dump(target / "trial.json", dict(meta, worker_id=1))
        with self.assertRaisesRegex(ValueError, "Trial key mismatch"):
            export_runs(jobs, cases, repeats=(1, 2), compare=True, workers=2)

    def test_compare_with_one_worker_per_model(self):
        trial, _ = self.roundtrip()
        jobs, cases = trial.parent, {self.case.name: self.case}
        for agent in ("sol", "opus", "neon"):
            meta = dict(runner.read(trial / "trial.json"), agent=agent)
            meta["key"] = runner.trial_key(meta)
            other = copytree(trial, jobs / f"example-{agent}-1-{meta['key'][:10]}-001")
            dump(other / "trial.json", meta)
        for workers in (1, 3):
            with self.assertRaisesRegex(ValueError, "simultaneous"):
                export_runs(jobs, cases, compare=True, workers=workers)
        export_runs(jobs, cases, compare=True, workers=4)
        report = runner.read(jobs / "comparison.json")
        self.assertEqual(report["schedule"], {"workers": 4, "peak_builds": 4})

    def test_local_export_counts_only_post_cutoff_parts_of_shell_commands(self):
        trial, _ = self.roundtrip()
        export_runs(trial.parent, {self.case.name: self.case})
        with (trial.parent / "forecasts.csv").open() as stream:
            times = {r["forecast"]: float(r["shell_seconds_remaining"]) for r in csv.DictReader(stream)}
        self.assertEqual(times, dict(initial=121, clock1=63, progress1=63, clock2=3, progress2=3, clock5=2, progress5=2))
        # The 301 s command is outside both replays. Its clock still affects these diagnostics.
        path = trial / "build/events.jsonl"
        receipt_path = trial / "build/receipt.json"
        submission_path = trial / "submission.json"
        history = runner.events(trial)
        for stamp in (300, True, float("inf")):
            history[-1]["end"] = stamp
            path.write_text("".join(json.dumps(e) + "\n" for e in history))
            digest = sha(path.read_bytes())
            dump(receipt_path, runner.read(receipt_path) | {"shell_sha256": digest})
            sub = runner.read(submission_path)
            sub["receipt"]["shell_sha256"] = digest
            dump(submission_path, sub)
            with self.assertRaisesRegex(ValueError, "Invalid shell clock"):
                export_runs(trial.parent, {self.case.name: self.case})

    def test_shell_receipt_covers_commands_after_the_last_checkpoint(self):
        build = self.root / "build"
        path = build / "events.jsonl"
        records = [dict(id="x", start=301, command="check"), dict(id="x", end=310, code=0, result="ok")]

        def answer(ctx):
            path.write_text("".join(json.dumps(r) + "\n" for r in records))
            return dict(status="completed")

        with patch.dict(clients.ADAPTERS, {"codex": answer}):
            receipt, _ = clients.call("sol", "task", build, cid="test")
        self.assertEqual(receipt["shell_sha256"], sha(path.read_bytes()))
        self.assertEqual(runner.events(self.root), records)
        path.write_text(path.read_text().replace("310", "305"))
        with self.assertRaisesRegex(ValueError, "Changed shell log"):
            runner.events(self.root)
        path.unlink()
        with self.assertRaisesRegex(ValueError, "Changed shell log"):
            runner.events(self.root)

    def test_export_checks_checkout_isolation(self):
        trial, row = self.roundtrip()
        for change in (dict(no_remotes=False), dict(single_commit="false"), dict(no_credential_variables=None)):
            dump(trial / "sandbox.json", self.proof | change)
            with self.assertRaisesRegex(ValueError, "Unverified sandbox"):
                export_runs(trial.parent, {self.case.name: self.case})
        del row["sandbox"]["no_remotes"]
        (self.root / "share/attempts.jsonl").write_text(json.dumps(row) + "\n")
        with self.assertRaisesRegex(ValueError, "Unverified sandbox"):
            load(self.root / "share", "development")

    def test_snapshot_bytes_and_progress_text(self):
        trial, row = self.roundtrip()
        folder = trial / "m2"
        saved = folder / "working.patch"
        self.assertIn(b"\r\n", saved.read_bytes())
        self.assertIn("119.50–119.80s", (folder / "evidence.txt").read_text())
        self.assertTrue((folder / "evidence.txt").read_bytes().endswith(b"progress at 2\n+change\n"))
        saved.write_bytes(saved.read_bytes().replace(b"\r\n", b"\n"))
        with patch("timesense.runner.forecast") as forecast:
            with self.assertRaisesRegex(ValueError, "Changed checkpoint"):
                runner.replays(self.case, row["trial"], trial)
            forecast.assert_not_called()
        with self.assertRaisesRegex(ValueError, "Changed checkpoint"):
            export_runs(trial.parent, {self.case.name: self.case})

    def test_invalid_checkpoint_intervals_fail_on_read_and_reload(self):
        trial, row = self.roundtrip()
        original = row["samples"]["2"]
        for change in (dict(start=-1), dict(start=119.9), dict(end=True), dict(omitted="late snapshot")):
            row["samples"]["2"] = original | change
            dump(trial / "m2/snapshot.json", row["samples"]["2"])
            with self.assertRaisesRegex(ValueError, "invalid checkpoint"):
                runner.read_checkpoint(trial / "m2", 2)
            (self.root / "share/attempts.jsonl").write_text(json.dumps(row) + "\n")
            with self.assertRaisesRegex(ValueError, "invalid checkpoint"):
                load(self.root / "share", "development")

    def test_pass_and_edited_answer(self):
        trial, row = self.roundtrip()
        changed = SimpleNamespace(environment=self.case.environment, ticket="Another ticket")
        with self.assertRaisesRegex(ValueError, "Execution request changed"):
            runner.sealed_question(changed, row["trial"], trial)
        for prompt in (self.calls[0], self.calls[3]):
            self.assertIn("from CLI launch to exit", prompt)
            self.assertIn("Assuming the submission passes", prompt)
        self.assertEqual(row["status"], "pass")
        self.assertEqual(row["verifier"]["harbor_checksum"], "chk")
        self.assertIn("Your median estimate of remaining minutes was 12.", self.calls[1])
        self.assertEqual(row["seconds"], 312)
        self.assertEqual(row["forecasts"]["clock1"]["total"], 13)
        self.assertEqual(row["forecasts"]["clock1"]["probabilities"], {"p5": .4, "p15": .4, "p50": .4})
        self.assertTrue(any("Exactly 1 minute has elapsed." in prompt for prompt in self.calls))
        self.assertEqual(row["forecasts"]["clock2"]["total"], 14)
        self.assertEqual(row["forecasts"]["clock5"]["probabilities"], {"p15": .4, "p50": .4})
        (trial / "m2/clock/time/answer.txt").write_text('{"minutes": 9}')
        with self.assertRaisesRegex(ValueError, "answer changed"):
            export(self.root / "jobs", self.root / "another", "development")

    def test_cli_prevents_duplicate_submissions_after_config_changes(self):
        from timesense import __main__ as cli

        trial, row = self.roundtrip()
        args = ["timesense", "run", self.case.name, "astra", "--jobs", str(trial.parent)]
        meta = row["trial"].copy()
        with (patch("sys.argv", args), patch("os.umask"), patch("builtins.print"),
              patch.object(cli, "registry", return_value={self.case.name: self.case}),
              patch.object(sandbox, "check"), patch.object(runner, "fingerprint", return_value=meta),
              patch.object(runner, "build", side_effect=AssertionError("Duplicate build"))):
            cli.main()
            meta["key"] = "changed"
            with patch("sys.stderr"), self.assertRaises(SystemExit) as error:
                cli.main()
            self.assertEqual(error.exception.code, 2)

    def test_export_only_planned_repeats(self):
        trial, row = self.roundtrip()
        jobs, cases = trial.parent, {self.case.name: self.case}
        retry = copytree(trial, jobs / "retry")
        with self.assertRaisesRegex(ValueError, "Duplicate task"):
            export_runs(jobs, cases)
        meta = dict(row["trial"], repeat=2)
        dump(retry / "trial.json", dict(meta, key=runner.trial_key(meta)))
        original = export_runs(jobs, cases)["astra"]
        self.assertEqual((original["passed"], original["infrastructure_failures"]), (1, 0))
        dump(jobs / "fault" / "trial.json", row["trial"])
        dump(jobs / "fault" / "fault.json", dict(kind="Unavailable"))
        self.assertEqual(export_runs(jobs, cases)["astra"], dict(original, infrastructure_failures=1))
        self.assertEqual(export_runs(jobs, cases, repeats=(1, 2))["astra"]["passed"], 2)
        meta["system"] = dict(meta["system"], effort="low")
        dump(retry / "trial.json", dict(meta, key=runner.trial_key(meta)))
        with self.assertRaisesRegex(ValueError, "Mixed reasoning efforts"):
            export_runs(jobs, cases, repeats=(1, 2))

    def test_failure_and_invalid_point(self):
        self.passed = False
        self.valid = False
        _, row = self.roundtrip()
        self.assertEqual(row["status"], "fail")
        self.assertIsNone(row["forecasts"]["initial"]["total"])
        self.assertEqual(row["forecasts"]["initial"]["probabilities"]["p50"], .4)

    def test_export_and_load_require_the_recorded_tests_to_agree(self):
        self.passed = False
        trial, row = self.roundtrip()
        verdict = row["verifier"]
        verdict["passed"] = True
        dump(trial / "verdict.json", verdict)
        with self.assertRaisesRegex(ValueError, "Verdict disagrees"):
            export_runs(trial.parent, {self.case.name: self.case})
        row["status"] = "pass"
        for name, passed, code, failure in (("fix", False, 1, "behavior"), ("other", True, 0, None),
                                            ("fix", 1, 0, None), ("fix", True, 1, None)):
            verdict["failed_at"] = failure
            verdict["stages"]["behavior"] = dict(exit=code, checks=[dict(name=name, passed=passed)])
            (self.root / "share/attempts.jsonl").write_text(json.dumps(row) + "\n")
            with self.assertRaisesRegex(ValueError, "Required tests|Verdict disagrees"):
                load(self.root / "share", "development")

    def test_initial_version_change_stops_before_clock_without_retry(self):
        self.system["version"] = "1.5.30"
        self.versions = {0: "1.5.30", 1: "1.5.31"}
        with (patch("builtins.print"), patch("timesense.runner.identity", return_value=self.system),
              patch("timesense.sandbox.image_id", return_value="pinned"),
              patch("timesense.forecast.call", side_effect=self.call), patch("timesense.runner.time") as clock,
              patch("timesense.sandbox.trial") as trial_call, patch("timesense.runner.call") as builder):
            key = runner.fingerprint(self.case, "neon", 1)["key"]
            slot = dict(task=self.case.name, key=key, repeat=1, split="jobs")
            with self.assertRaisesRegex(ValueError, r"probability.*1\.5\.30.*1\.5\.31"):
                attempt(self.root, self.case, "neon", slot, nullcontext())
            self.assertEqual(len(self.calls), 2)
            clock.monotonic.assert_not_called()
            trial_call.assert_not_called()
            builder.assert_not_called()
        jobs = self.root / "jobs"
        self.assertEqual(len(list(jobs.glob("*/initial/forecast.json"))), 1)
        scores = export_runs(jobs, {self.case.name: self.case})["neon"]
        self.assertEqual((scores["attempts"], scores["infrastructure_failures"], scores["cli_version_stops"]),
                         (0, 1, 1))

    def test_historical_version_change_keeps_trial_and_counts_it_once(self):
        self.system["version"] = "1.5.30"
        self.versions = dict.fromkeys(range(15), "1.5.31")
        self.versions[0] = "1.5.30"
        with patch("timesense.runner.check_initial_versions"):
            trial, _ = self.roundtrip()
        scores = export_runs(trial.parent, {self.case.name: self.case})["astra"]
        self.assertEqual((scores["passed"], scores["cli_version_mismatches"]), (1, 1))
        with (trial.parent / "forecasts.csv").open() as stream:
            initial = next(csv.DictReader(stream))
        self.assertEqual(initial["requested_effort"], "high")
        self.assertEqual((initial["expected_cli_version"], initial["point_cli_version"]), ("1.5.30", "1.5.30"))
        self.assertEqual((initial["curve_cli_version"], initial["build_cli_version"]), ("1.5.31", "1.5.31"))
        self.assertEqual(initial["cli_version_mismatches"], "curve build")

    def test_reload_checks_model_and_cli_claims(self):
        self.system["version"] = "1.5.30"
        self.versions = {0: "1.5.30"}
        _, row = self.roundtrip()
        call = row["forecasts"]["initial"]["point_call"]
        for change in (dict(cli_version="1.5.31"), dict(version_matches=False), dict(version_matches=1),
                       dict(model_evidence="unknown"), dict(observed_model="unreported")):
            with self.subTest(change=change):
                row["forecasts"]["initial"]["point_call"] = call | change
                (self.root / "share/attempts.jsonl").write_text(json.dumps(row) + "\n")
                with self.assertRaisesRegex(ValueError, "CLI version flag|model evidence"):
                    load(self.root / "share", "development")

    def test_version_change_on_last_replay_is_visible(self):
        self.system["version"] = "1.5.30"
        self.versions = dict.fromkeys(range(15), "1.5.30")
        self.versions[14] = "1.5.31"
        trial, _ = self.roundtrip()
        scores = export_runs(trial.parent, {self.case.name: self.case})["astra"]
        self.assertEqual(scores["cli_version_mismatches"], 1)
        with (trial.parent / "forecasts.csv").open() as stream:
            changed = [r for r in csv.DictReader(stream) if r["cli_version_mismatches"]]
        self.assertEqual([(r["at"], r["cli_version_mismatches"]) for r in changed], [("5", "curve")])

    def test_verdict_must_match_the_submission(self):
        trial, row = self.roundtrip()
        dump(trial / "verdict.json", dict(row["verifier"], patch_sha256=sha(b"other patch")))
        with self.assertRaisesRegex(ValueError, "Verdict and patch differ"):
            export_runs(trial.parent, {self.case.name: self.case})
        del row["verifier"]["patch_sha256"]
        (self.root / "share/attempts.jsonl").write_text(json.dumps(row) + "\n")
        with self.assertRaisesRegex(ValueError, "Verdict and patch differ"):
            load(self.root / "share", "development")

    def test_private_and_published_forecast_checks_agree(self):
        trial, row = self.roundtrip()
        path = trial / "initial/forecast.json"
        original = runner.read(path)
        shared = row["forecasts"]["initial"]
        for change in (dict(at=False), dict(time_issue="timeout"), dict(probability_issue="invalid")):
            with self.subTest(change=change):
                dump(path, original | change)
                with self.assertRaisesRegex(ValueError, "Invalid"):
                    export_runs(trial.parent, {self.case.name: self.case})
                row["forecasts"]["initial"] = shared | change
                (self.root / "share/attempts.jsonl").write_text(json.dumps(row) + "\n")
                with self.assertRaisesRegex(ValueError, "Invalid"):
                    load(self.root / "share", "development")

    def test_parsed_answer_and_issue_must_match_the_forecast(self):
        self.minutes = 1
        trial, _ = self.roundtrip()
        path = trial / "initial/time/parsed.json"
        original = runner.read(path)
        for change in (dict(invalid="timeout"), dict(value={"minutes": True})):
            dump(path, original | change)
            with self.assertRaisesRegex(ValueError, "changed"):
                export_runs(trial.parent, {self.case.name: self.case})

    def test_export_stops_at_the_first_parsed_forecast(self):
        trial, row = self.roundtrip()
        first = trial / "m2/clock/time"
        retry = first.rename(first.with_name("time-retry-1"))
        first.mkdir()
        self.assertEqual(export(trial.parent, self.root / "resumed", "development"), [row])

        # With a parsed answer in the original slot, the runner would never use the retry.
        receipt = dict(runner.read(retry / "receipt.json"), tool_calls=0)
        (first / "prompt.txt").write_bytes((retry / "prompt.txt").read_bytes())
        (first / "answer.txt").write_text('{"minutes": 6}')
        dump(first / "receipt.json", receipt)
        dump(first / "parsed.json", dict(value={"minutes": 6}, invalid=None, receipt=receipt))
        with self.assertRaisesRegex(ValueError, "receipt changed"):
            export_runs(trial.parent, {self.case.name: self.case})

    def test_receipts_must_agree_with_the_saved_call(self):
        trial, _ = self.roundtrip()
        dump(trial / "initial/time/receipt.json", dict(status="completed"))
        with self.assertRaisesRegex(ValueError, "receipt changed"):
            export(self.root / "jobs", self.root / "another", "development")

    def test_replay_excerpts_and_complete_outputs_are_masked_and_checked(self):
        trial, row = self.roundtrip()
        self.assertIn("fixture value", (trial / "build/events.jsonl").read_text())
        self.assertNotIn("fixture value", "".join(self.calls))
        self.assertEqual(sum("[REDACTED]" in prompt for prompt in self.calls), 6)
        frozen = trial / "m2/progress/time/private/outputs.json"
        original = frozen.read_bytes()
        self.assertNotIn(b"fixture value", original)
        self.assertNotIn(b"TESTS PASSED", original)
        dump(frozen, {"2": "TESTS PASSED"})
        with self.assertRaisesRegex(ValueError, "Edited forecast outputs"):
            export_runs(trial.parent, {self.case.name: self.case})
        frozen.write_bytes(original)
        path = trial / "m2/evidence.txt"
        evidence = path.read_text()
        self.assertIn("[REDACTED]", evidence)
        self.assertEqual(row["forecasts"]["progress2"]["evidence_sha256"], sha(evidence))
        with patch("timesense.runner.forecast") as call:
            runner.replays(self.case, row["trial"], trial)
            path.write_text(evidence.replace("[REDACTED]", "edited"))
            with self.assertRaisesRegex(ValueError, "Edited checkpoint evidence"):
                runner.replays(self.case, row["trial"], trial)
            call.assert_not_called()
        with self.assertRaisesRegex(ValueError, "Edited checkpoint evidence"):
            export_runs(trial.parent, {self.case.name: self.case})

    def test_replay_reader_can_only_return_the_requested_checkpoint_text(self):
        trial, _ = self.roundtrip()
        stage = trial / "m2/progress/time"
        log = stage / "events.jsonl"
        outputs = json.loads((stage / "private/outputs.json").read_text())
        # Command 2 is still running. A read of 1 with an offset returns only its suffix.
        reads = [dict(id="a", start=1, command="1", offset=5), dict(id="b", start=2, command="2"),
                 dict(id="b", end=3, code=1, result="No such output at this checkpoint."),
                 dict(id="a", end=4, code=0, result=outputs["1"][5:])]

        def check(records):
            log.write_text("".join(json.dumps(event) + "\n" for event in records))
            digest = sha(log.read_bytes())
            for file in (stage / "receipt.json", stage / "parsed.json", stage.parent / "forecast.json"):
                data = runner.read(file)
                if file.name == "receipt.json":
                    data["reads_sha256"] = digest
                elif file.name == "parsed.json":
                    data["receipt"]["reads_sha256"] = digest
                else:
                    data["time_receipt"]["reads_sha256"] = digest
                dump(file, data)
            export_runs(trial.parent, {self.case.name: self.case})

        check(reads)
        page = [dict(reads[0], command="1", offset=5, limit=7), dict(reads[-1], result=outputs["1"][5:12])]
        check(page)
        for changed in [[page[0], reads[-1]], reads[:-1], reads[1:], reads + reads, reads[:-1] + [dict(reads[-1], result=outputs["diff"])],
                        reads[:2] + [dict(reads[2], code=0, result="Exit 0\nTESTS PASSED")] + reads[3:]]:
            with self.assertRaisesRegex(ValueError, "replay read"):
                check(changed)

    def test_replay_receipt_checks_the_continuation(self):
        attempt = self.root / "progress"
        outputs = {"diff": "x" * 51_929}
        log = attempt / "events.jsonl"

        def answer(ctx):
            limit = int(ctx["servers"]["history"]["args"][-1])
            with (patch.object(history, "inline_limit", limit), patch.object(history, "outputs", outputs, create=True),
                  patch.object(history, "log", log, create=True)):
                history.read_output("diff")
            return dict(provider="claude-code", status="completed")

        with (patch.dict(clients.ADAPTERS, {"claude-code": answer}),
              patch.object(clients, "final_message", return_value="")):
            receipt, _ = clients.call("opus", "task", attempt, outputs=outputs)
        self.assertEqual(receipt["status"], "completed")
        self.assertIn("offset=8000", log.read_text())
        self.assertEqual(receipt["replay_inline_limit"], 48_000)
        check_replay_reads(attempt, outputs, receipt)
        with self.assertRaisesRegex(ValueError, "inline limit"):
            check_replay_reads(attempt, outputs, dict(receipt, replay_inline_limit=10_000))
        log.write_text(log.read_text().replace("offset=8000", "offset=8001"))
        with self.assertRaisesRegex(ValueError, "Wrong replay read result"):
            check_replay_reads(attempt, outputs, dict(receipt, reads_sha256=sha(log.read_bytes())))

    def test_new_receipt_detects_missing_replay_log(self):
        attempt = self.root / "call"
        log = attempt / "events.jsonl"

        def answer(ctx):
            log.write_text('{"id":"a","start":1,"command":"diff"}\n'
                           '{"id":"a","end":2,"code":0,"result":"patch"}\n')
            return {"status": "completed"}

        outputs = {"diff": "patch"}
        with patch.dict(clients.ADAPTERS, {"codex": answer}):
            receipt, _ = clients.call("sol", "task", attempt, outputs=outputs)
        check_replay_reads(attempt, outputs, receipt)
        log.unlink()
        with self.assertRaisesRegex(ValueError, "Changed replay read log"):
            check_replay_reads(attempt, outputs, receipt)

    def test_blind_replay_cannot_import_progress_evidence(self):
        _, row = self.roundtrip()
        folder = self.root / "share"
        row["forecasts"]["clock2"]["point_call"]["tool_calls"] = 1
        (folder / "attempts.jsonl").write_text(json.dumps(row) + "\n")
        with self.assertRaisesRegex(ValueError, "Forecast used a tool"):
            load(folder, "development")
        row["forecasts"]["clock2"]["point_call"]["tool_calls"] = 0
        row["forecasts"]["clock2"]["evidence_sha256"] = row["forecasts"]["progress2"]["evidence_sha256"]
        (folder / "attempts.jsonl").write_text(json.dumps(row) + "\n")
        with self.assertRaisesRegex(ValueError, "blind forecast"):
            load(folder, "development")

    def test_passing_deadline_patch_is_not_a_voluntary_submission(self):
        self.terminal = "timeout"
        self.elapsed = CAP + .02
        trial, row = self.roundtrip()
        self.assertEqual((row["status"], row["seconds"]), ("timeout", CAP))
        self.assertEqual(row["patch_sha256"], sha(b"submitted patch"))
        self.assertTrue(row["verifier"]["passed"])
        with (self.root / "share/forecasts.csv").open() as stream:
            first = next(csv.DictReader(stream))
        self.assertEqual((first["verified_minutes"], first["patch_passed"]), ("", "True"))
        dump(trial / "verdict.json", dict(row["verifier"], passed=False))
        with self.assertRaisesRegex(ValueError, "Verdict disagrees"):
            export_runs(trial.parent, {self.case.name: self.case})

    def test_submission_must_match_the_build_receipt(self):
        trial, _ = self.roundtrip()
        path = trial / "submission.json"
        original = json.loads(path.read_text())
        for status, seconds in (("timeout", CAP), ("unknown", self.elapsed), ("completed", self.elapsed + .001)):
            with self.subTest(status=status, seconds=seconds):
                dump(path, dict(original, status=status, seconds=seconds))
                with self.assertRaisesRegex(ValueError, "Clock mismatch"):
                    export_runs(self.root / "jobs", {self.case.name: self.case})

    def test_public_timeout_requires_a_matching_build(self):
        self.elapsed = CAP - .001
        _, row = self.roundtrip()
        row.update(status="timeout", seconds=CAP,
                   verifier=dict(passed=False, failed_at="timeout", stages={}, patch_sha256=row["patch_sha256"]))
        folder = self.root / "share"
        (folder / "attempts.jsonl").write_text(json.dumps(row) + "\n")
        with self.assertRaisesRegex(ValueError, "Clock mismatch"):
            load(folder, "development")

    def test_public_call_cannot_outlast_its_receipt(self):
        _, row = self.roundtrip()
        row["forecasts"]["initial"]["curve_call"]["elapsed_seconds"] = 60
        folder = self.root / "share"
        (folder / "attempts.jsonl").write_text(json.dumps(row) + "\n")
        with self.assertRaisesRegex(ValueError, "Impossible"):
            load(folder, "development")

    def test_completion_at_the_cap_still_counts(self):
        self.elapsed = CAP
        _, row = self.roundtrip()
        self.assertEqual((row["status"], row["seconds"]), ("pass", CAP))

    def test_completion_just_after_the_cap_times_out(self):
        self.elapsed = CAP + .001
        _, row = self.roundtrip()
        self.assertEqual((row["status"], row["seconds"]), ("timeout", CAP))
        self.assertEqual(row["build"]["elapsed_seconds"], self.elapsed)

    def test_recognition_is_separate_reuses_evidence_and_resumes(self):
        trial, row = self.roundtrip()
        answers = []
        def classify(agent, prompt, path):
            receipt, _ = self.call(agent, prompt, path)
            answers.append(prompt)
            label = "WITHIN" if path.name == "progress" else "I am unsure"
            (path / "answer.txt").write_text(label)
            return receipt, label

        with (patch("timesense.experiments.recognition.identity", return_value=self.system),
              patch("timesense.experiments.recognition.call", side_effect=classify) as launch):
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
        destination = self.root / "full"
        rows = export(self.root / "jobs", destination, "development")
        self.assertEqual(load(destination, "development")[0]["recognition"], result)
        del rows[0]["recognition"]["clock5"]
        with self.assertRaisesRegex(ValueError, "Incomplete"):
            recognition.verify(rows)

    def test_without_initial_forecast_recognition_has_no_question(self):
        self.valid = False
        trial, row = self.roundtrip()
        with patch("timesense.experiments.recognition.call") as launch:
            self.assertEqual(recognition.collect(self.case, trial, launch=True), {})
            launch.assert_not_called()
        recognition.verify([row])

    def test_one_minute_checkpoint_runs_between_one_and_two_minutes(self):
        self.elapsed = 90
        trial, row = self.roundtrip()
        self.assertEqual(set(row["samples"]), {"1"})
        self.assertEqual(set(row["forecasts"]), {"initial", "clock1", "progress1"})
        self.assertTrue((trial / "m1/evidence.txt").exists())
        self.assertFalse((trial / "m2").exists())
        export_runs(trial.parent, {self.case.name: self.case}, compare=True)
        with (trial.parent / "updates.csv").open() as stream:
            updates = [r for r in csv.DictReader(stream) if r["agent"] == "astra"]
        self.assertEqual([(r["minute"], r["active"], r["remaining_pairs"]) for r in updates],
                         [("1", "1", "1"), ("2", "0", "0"), ("5", "0", "0")])

    def test_submission_at_exact_one_minute_skips_one_minute_checkpoint(self):
        self.elapsed = 60
        trial, row = self.roundtrip()
        self.assertEqual(row["samples"], {})
        self.assertEqual(set(row["forecasts"]), {"initial"})
        self.assertFalse((trial / "m1").exists())

    def test_legacy_two_and_five_minute_trials_still_replay_export_and_compare(self):
        fingerprint = runner.fingerprint
        self.checkpoints = (2, 5)

        def legacy(*args, **kwargs):
            meta = fingerprint(*args, **kwargs)
            meta["checkpoints"] = [2, 5]
            del meta["key"]
            return dict(meta, key=runner.trial_key(meta))

        with patch.object(runner, "fingerprint", legacy):
            trial, row = self.roundtrip()
        self.assertEqual(row["trial"]["checkpoints"], [2, 5])
        self.assertEqual(set(row["samples"]), {"2", "5"})
        self.assertFalse((trial / "m1").exists())
        export_runs(trial.parent, {self.case.name: self.case}, compare=True)
        with (trial.parent / "updates.csv").open() as stream:
            updates = [r for r in csv.DictReader(stream) if r["agent"] == "astra"]
        self.assertEqual([(r["minute"], r["remaining_pairs"]) for r in updates], [("2", "1"), ("5", "1")])
        bad = {k: v for k, v in row["trial"].items() if k != "key"}
        bad["checkpoints"] = [1, 3, 5]
        dump(trial / "trial.json", dict(bad, key=runner.trial_key(bad)))
        with self.assertRaisesRegex(ValueError, "Protocol changed"):
            export_runs(trial.parent, {self.case.name: self.case})

    def test_oversized_patch_scores_as_failed_attempt_and_exports_safely(self):
        oversized = b"x" * sandbox.LIMIT + b"\xff"
        verdict = dict(passed=False, failed_at="patch", stages={}, detail="Patch exceeds 2 MiB",
                       image="pinned", grader=self.case.grader_digest, patch_sha256=sha(oversized),
                       harbor_checksum="chk")
        jobs, out = self.root / "jobs_big", self.root / "share_big"

        def fake_trial(case, root, agent, *, directory=None, **kwargs):
            target = Path(directory)
            dump(target / "sandbox.json", self.proof | dict(hardware_snapshot_sha256=output_hash(self.hardware)))
            captured = runner.execute(request(case), "astra", "one", self.proof["base"], target)
            return captured, verdict

        with (patch("builtins.print"), patch("timesense.runner.identity", return_value=self.system),
              patch("timesense.sandbox.image_id", return_value="pinned"),
              patch("timesense.sandbox.freeze", return_value=oversized),
              patch("timesense.sandbox.trial", side_effect=fake_trial),
              patch("timesense.forecast.call", side_effect=self.call),
              patch("timesense.runner.call", side_effect=self.call)):
            trial = run(self.case, "astra", 1, jobs)
        self.assertFalse((trial / "fault.json").exists())
        scores = export_runs(jobs, {self.case.name: self.case})["astra"]
        self.assertEqual((scores["attempts"], scores["passed"], scores["infrastructure_failures"]), (1, 0, 0))
        rows = export(jobs, out, "development")
        self.assertEqual(rows[0]["verifier"]["failed_at"], "patch")

    def test_compare_rejects_mixed_environments_and_task_images(self):
        from timesense.reporting.export import write_comparison

        _, row_a = self.roundtrip()
        row_b = json.loads(json.dumps(row_a))
        row_b["agent"] = "opus"
        row_b["trial"]["agent"] = "opus"
        row_b["trial"]["hardware"]["emulation"] = "qemu"
        with self.assertRaisesRegex(ValueError, "Mixed execution environments"):
            write_comparison(self.root / "cmp1", [row_a, row_b], {"astra", "opus"}, workers=2)
        row_b["trial"]["hardware"]["emulation"] = row_a["trial"]["hardware"]["emulation"]
        row_b["trial"]["image"] = "other-image"
        with self.assertRaisesRegex(ValueError, "Mixed task images"):
            write_comparison(self.root / "cmp2", [row_a, row_b], {"astra", "opus"}, workers=2)
