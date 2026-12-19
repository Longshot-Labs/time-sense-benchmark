import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from timesense import catalog, sandbox, verifier, scoring
from timesense.cases import Case, go_modules, registry, sha
from timesense.forecast import request


class ProCases(unittest.TestCase):
    def test_public_split(self):
        cases = registry()
        self.assertEqual(len(cases), 642)
        self.assertEqual(len({c.spec["instance_id"] for c in cases.values()}), 642)
        self.assertEqual(len({c.project for c in cases.values()}), 11)
        self.assertEqual(sum(c.spec["hard"] == "1" for c in cases.values()), 51)

    def test_sealed_inputs_and_controls(self):
        files = {"instruction.md": "ticket", "tests/test.sh": "hidden", "solution/gold_patch.diff": "gold"}
        spec = dict(instance_id="fixture", source_sha256=catalog.digest({k: sha(v) for k, v in files.items()}))
        case = Case("fixture", Path("project"), spec)
        with tempfile.TemporaryDirectory() as tmp, patch.object(catalog, "SOURCE", Path(tmp)), \
                patch.object(verifier, "JOBS", Path(tmp)):
            task = Path(tmp) / "v2/tasks/fixture"
            for name, data in files.items():
                (task / name).parent.mkdir(parents=True, exist_ok=True)
                (task / name).write_text(data)
            self.assertTrue(request(case).endswith("ticket"))
            self.assertNotIn("gold", request(case))
            self.assertNotIn("hidden", request(case))
            self.assertEqual(case.verifier_files()["test.sh"], b"hidden")
            failed = dict(passed=False, failed_at="behavior")
            with patch("timesense.sandbox.verify", side_effect=[failed, dict(passed=True), failed, failed]) as verify:
                verifier.check(case, "image")
                self.assertEqual(verify.call_args.args[1], b"gold")
                verifier.check(case, "image", reuse=True)
                self.assertEqual(verify.call_count, 2)
                with self.assertRaisesRegex(ValueError, "Reference"):
                    verifier.check(case, "changed", reuse=True)
            (task / "tests/test.sh").write_text("changed")
            with self.assertRaisesRegex(ValueError, "Changed upstream"):
                Case("fixture", Path("project"), spec).verifier_files()

    def test_nodebb_drops_only_untracked_redis_state(self):
        case = registry()["nodebb-397835a0"]
        with patch.object(Case, "files", {"environment/Dockerfile": b"FROM local"}), \
                patch("timesense.cases.subprocess.run") as build:
            case.build()
            recipe = build.call_args.kwargs["input"].decode()
            registry()["openlibrary-1be7de78"].build()
            self.assertNotIn(b"appendonlydir", build.call_args.kwargs["input"])
        cleanup = recipe.strip().splitlines()[-1]
        self.assertTrue(cleanup.startswith("RUN git -C /work/repo clean "))
        command = cleanup.removeprefix("RUN git -C /work/repo ").split()
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            subprocess.run(["git", "init", "-q", root], check=True)
            data = root / "appendonlydir"
            data.mkdir()
            for name in ("appendonly.aof.1.base.rdb", "appendonly.aof.1.incr.aof",
                         "appendonly.aof.manifest", "unrelated"):
                (data / name).touch()
            subprocess.run(["git", "add", "appendonlydir/appendonly.aof.manifest"], cwd=root, check=True)
            subprocess.run(["git", *command], cwd=root, check=True, capture_output=True)
            self.assertEqual(sorted(f.name for f in data.iterdir()), ["appendonly.aof.manifest", "unrelated"])

    def test_image_defaults_are_scoped_to_the_affected_cases(self):
        cases = registry()
        with patch.object(Case, "files", {"environment/Dockerfile": b"FROM local"}), \
                patch("timesense.cases.subprocess.run") as build:
            for task in ("flipt-72d06db1", "flipt-518ec324", "qutebrowser-233cb1cc", "qutebrowser-322834d0"):
                with self.subTest(task=task):
                    cases[task].build()
                    recipe = build.call_args.kwargs["input"]
                    self.assertEqual(b"ENV TMPDIR=/tmp/\n" in recipe, task == "flipt-72d06db1")
                    needs_xcb = task == "qutebrowser-233cb1cc"
                    self.assertEqual(b"libxcb-icccm4_" in recipe, needs_xcb)
                    self.assertEqual(b'QT_QPA_PLATFORM="xcb;offscreen"' in recipe, needs_xcb)
                    self.assertIn("--network=none", build.call_args.args[0])

    def test_go_prefetch_uses_only_pinned_module_additions(self):
        patch = b"""diff --git a/go.mod b/go.mod
-    example.org/a v1.0.0
+    example.org/a v1.2.0 // indirect
diff --git a/go.work.sum b/go.work.sum
+example.org/a v1.2.0 h1:abc
+example.org/b v2.0.0/go.mod h1:def
diff --git a/src.go b/src.go
+example.org/ignore v1.0.0
"""
        self.assertEqual(go_modules(patch), ["example.org/a@v1.2.0", "example.org/b@v2.0.0"])

    def test_only_passes_enter_time_error(self):
        forecast = dict(total=2, probabilities=dict(p5=.6, p15=.7, p45=.8))
        rows = [dict(status=status, seconds=120, forecasts={"initial": forecast}) for status in ("pass", "fail")]
        scores = scoring.summary(rows)
        self.assertEqual(scores["pass_rate"], .5)
        self.assertEqual(scores["time"]["n"], 1)
        self.assertEqual(scores["time"]["factor"], 1)
        self.assertEqual(scores["delivery"]["by"]["5"]["observed"], .5)
        self.assertIsNone(scoring.summary(rows[1:])["time"]["error_bits"])


class SandboxLifecycle(unittest.TestCase):
    def test_start_timeout_removes_only_created_container(self):
        with patch.object(sandbox, "docker") as docker, patch.object(sandbox, "attest") as attest:
            docker.side_effect = [b"our-id\n", subprocess.TimeoutExpired("start", 120), b""]
            with self.assertRaises(subprocess.TimeoutExpired), sandbox.machine("image"):
                self.fail("Timed-out container became available")
        self.assertEqual([c.args[0] for c in docker.call_args_list], ["create", "start", "rm"])
        self.assertEqual(docker.call_args_list[1].args, ("start", "our-id"))
        self.assertEqual(docker.call_args.args, ("rm", "-f", "our-id"))
        attest.assert_not_called()

    def test_lost_create_response_never_starts_a_container(self):
        with patch.object(sandbox, "docker") as docker:
            docker.side_effect = [subprocess.TimeoutExpired("create", 120), b"stopped\n", b""]
            with self.assertRaises(subprocess.TimeoutExpired), sandbox.machine("image"):
                self.fail("Lost create response")
        create, lookup, remove = docker.call_args_list
        label = next(arg for arg in create.args if arg.startswith("timesense.session="))
        self.assertRegex(label, "^timesense[.]session=[0-9a-f]{32}$")
        self.assertEqual(lookup.args, ("ps", "-aq", "--no-trunc", "--filter", f"label={label}"))
        self.assertEqual(remove.args, ("rm", "-f", "stopped"))

    def test_start_and_attestation_precede_use_and_cleanup(self):
        with patch.object(sandbox, "docker", return_value=b"cid\n") as docker, \
                patch.object(sandbox, "attest", return_value={"offline": True}) as attest:
            with sandbox.machine("image") as (cid, proof):
                self.assertEqual(docker.call_args.args, ("start", "cid"))
                attest.assert_called_once_with("cid", "image")
                self.assertEqual((cid, proof), ("cid", {"offline": True}))
            self.assertEqual(docker.call_args.args, ("rm", "-f", "cid"))

    def test_slow_attestation_keeps_the_original_fault_even_if_cleanup_times_out(self):
        with patch.object(sandbox, "docker") as docker:
            docker.side_effect = [b"cid\n", b"", b'[{"HostConfig":{}}]',
                                  subprocess.TimeoutExpired("exec", 120), subprocess.TimeoutExpired("rm", 120)]
            with self.assertRaises(subprocess.TimeoutExpired) as caught, sandbox.machine("image"):
                self.fail("Unattested sandbox became available")
        self.assertEqual(caught.exception.cmd, "exec")
        self.assertIn("cleanup failed", caught.exception.__notes__[0])
        self.assertEqual([c.args[0] for c in docker.call_args_list], ["create", "start", "inspect", "exec", "rm"])
        self.assertTrue(all(c.kwargs["timeout"] == 120 for c in docker.call_args_list))

    def test_cleanup_error_after_normal_use_is_visible(self):
        with patch.object(sandbox, "docker") as docker, patch.object(sandbox, "attest"):
            docker.side_effect = [b"cid\n", b"", RuntimeError("cleanup failed")]
            with self.assertRaisesRegex(RuntimeError, "cleanup failed"), sandbox.machine("image"):
                pass
