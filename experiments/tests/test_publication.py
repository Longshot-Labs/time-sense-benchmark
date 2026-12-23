import json
from unittest.mock import patch

from experiments.publication import export, load, load_patch, store
from tests.test_roundtrip import TrialFixture
from timesense.benchmarks.cases import sha
from timesense.forecast import CAP
from timesense.models.clients import output_hash
from timesense.runner import trial_key


class PublicationTests(TrialFixture):
    def setUp(self):
        super().setUp()
        self.out = self.root / "share"
        self.enterContext(patch("experiments.publication.registry", return_value={self.case.name: self.case}))

    def test_offline_receipts_reject_tampering(self):
        self.system["version"] = "1.5.30"
        self.versions = {0: "1.5.30"}
        trial, _ = self.roundtrip()
        row, = export(trial.parent, self.out, "development")
        self.assertEqual(load(self.out, "development"), [row])
        path = self.out / "attempts.jsonl"
        self.assertNotIn("PRIVATE CLI MATERIAL", path.read_text())
        self.assertNotIn("TESTS PASSED", path.read_text())
        initial = row["forecasts"]["initial"]
        point = initial["point_call"]
        clock = row["forecasts"]["clock2"]
        hardware = dict(self.hardware, host_memory_gib=64)
        forged = dict(row["sandbox"], hardware_snapshot_sha256=output_hash(hardware))
        for target, change, error in [
            (row, dict(trial=dict(row["trial"], hardware=hardware), sandbox=forged), "Wrong forecast instructions"),
            (row, dict(trial={k: v for k, v in row["trial"].items() if k != "hardware"}), "Invalid hardware snapshot"),
            (row["sandbox"], dict(no_remotes=False), "Unverified sandbox"),
            (row["samples"]["2"], dict(end=121), "invalid checkpoint"),
            (row["verifier"], dict(patch_sha256=None), "Verdict and patch differ"),
            (row["verifier"], dict(failed_at="behavior"), "Verdict disagrees"),
            (row, dict(status="timeout", seconds=CAP), "Clock mismatch"),
            (row["build"], dict(status="infrastructure"), "Infrastructure fault"),
            (row["build"], dict(elapsed_seconds=None), "Invalid build duration"),
            (row["activity"][0], dict(start=-1), "Invalid shell clock"),
            (row["activity"][0], dict(end=0), "Invalid shell clock"),
            (row["trial"], dict(grader="changed"), "Trial key mismatch"),
            (row, dict(samples={}), "Missing or extra snapshot"),
            (initial, dict(at=False), "Invalid checkpoint minute"),
            (initial, dict(remaining=20), "Invalid total"),
            (initial, dict(remaining=True, total=1), "Invalid remaining time"),
            (initial, dict(remaining=1, total=True), "Invalid total"),
            (initial["probabilities"], dict(p50=True), "Invalid curve"),
            (initial["probabilities"], dict(p5=1), "Invalid curve"),
            (initial["curve_call"], dict(ended=row["build"]["ended"]), "overlaps execution"),
            (initial["curve_call"], dict(elapsed_seconds=60), "Impossible"),
            (point, dict(cli_version="1.5.31"), "CLI version flag"),
            (point, dict(version_matches=1), "CLI version flag"),
            (point, dict(model_evidence="unknown"), "model evidence"),
            (point, dict(observed_model="unreported"), "model evidence"),
            (clock["point_call"], dict(tool_calls=1), "Forecast used a tool"),
            (clock, dict(evidence_sha256=row["forecasts"]["progress2"]["evidence_sha256"]), "blind forecast"),
        ]:
            with self.subTest(change=change), patch.dict(target, change):
                path.write_text(json.dumps(row) + "\n")
                with self.assertRaisesRegex(ValueError, error):
                    load(self.out, "development")
        for invalid in ([2, 5], [True, 2, 5], None):
            bad = dict(row["trial"], checkpoints=invalid)
            bad["key"] = trial_key(bad)
            tampered = dict(row, id=f"{row['task']}-{row['agent']}-{row['repeat']}-{bad['key'][:10]}-001", trial=bad)
            with self.subTest(invalid=invalid):
                path.write_text(json.dumps(tampered) + "\n")
                with self.assertRaisesRegex(ValueError, "Protocol changed"):
                    load(self.out, "development")

    def test_store_rejects_private_data_and_conflicting_patches(self):
        path = self.out / "submissions/run.patch"
        data = b"binary patch\xff"
        row = dict(id="run", patch_sha256=sha(data), samples={"2": dict(sha256=sha(b""))})
        store(path, data)
        self.assertEqual(load_patch(self.out, row, 2), b"")
        self.assertEqual(load_patch(self.out, row), data)
        with self.assertRaisesRegex(ValueError, "Conflicting artifact"):
            store(path, b"different")
        with self.assertRaisesRegex(ValueError, "private data"):
            store(self.out / "unsafe", b"/Users/example/private")
        path.write_bytes(b"different")
        with self.assertRaisesRegex(ValueError, "Changed patch"):
            load_patch(self.out, row)
