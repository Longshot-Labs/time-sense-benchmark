import json
import os
import stat
import subprocess
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from harbor.models.task.task import Task

from timesense import catalog, sandbox, scoring
from timesense.cases import Case, go_modules, registry, sha
from timesense.forecast import Unavailable, request


class ProCases(unittest.TestCase):
    def test_public_split(self):
        cases = registry()
        expected = 642 - len(catalog.EXCLUDED)
        self.assertEqual(len(cases), expected)
        self.assertEqual(len({c.spec["instance_id"] for c in cases.values()}), expected)
        self.assertEqual(len({c.project for c in cases.values()}), 11)
        self.assertEqual(sum(c.spec["hard"] == "1" for c in cases.values()), 51)
        self.assertTrue(cases.keys().isdisjoint(catalog.EXCLUDED))

    def test_sealed_inputs_and_controls(self):
        files = {"instruction.md": "ticket", "tests/test.sh": "hidden", "solution/gold_patch.diff": "gold"}
        spec = dict(instance_id="fixture", source_sha256=catalog.digest({k: sha(v) for k, v in files.items()}))
        case = Case("fixture", Path("project"), spec)
        with tempfile.TemporaryDirectory() as tmp, patch.object(catalog, "SOURCE", Path(tmp)), \
                patch.object(sandbox, "JOBS", Path(tmp)), patch.object(Path, "home", return_value=Path(tmp)):
            task = Path(tmp) / "v2/tasks/fixture"
            for name, data in files.items():
                (task / name).parent.mkdir(parents=True, exist_ok=True)
                (task / name).write_text(data)
            self.assertTrue(request(case).endswith("ticket"))
            self.assertNotIn("gold", request(case))
            self.assertNotIn("hidden", request(case))
            vf = case.verifier_files()
            self.assertEqual(vf["pro.sh"], b"hidden")
            self.assertEqual(vf["test.sh"], b"#!/bin/bash\nexec python3 -I /tests/grade.py\n")
            failed = (b"", dict(passed=False, failed_at="behavior"))
            passed = (b"gold", dict(passed=True, failed_at=None))
            with patch("timesense.sandbox.trial", side_effect=[failed, passed, failed, failed]) as run_trial:
                sandbox.check(case, "image")
                self.assertEqual(run_trial.call_args_list[0].args[2], "nop")
                self.assertEqual(run_trial.call_args_list[1].args[2], "oracle")
                self.assertEqual(run_trial.call_args_list[1].kwargs["solution"], b"gold")
                self.assertFalse(run_trial.call_args_list[1].kwargs["collect"])
                sandbox.check(case, "image", reuse=True)
                self.assertEqual(run_trial.call_count, 2)
                with self.assertRaisesRegex(ValueError, "Reference"):
                    sandbox.check(case, "changed", reuse=True)
            (task / "tests/test.sh").write_text("changed")
            with self.assertRaisesRegex(ValueError, "Changed upstream"):
                Case("fixture", Path("project"), spec).verifier_files()

    def test_nodebb_drops_and_excludes_only_untracked_redis_state(self):
        case = registry()["nodebb-397835a0"]
        with patch.object(Case, "files", {"environment/Dockerfile": b"FROM local"}), \
                patch("timesense.cases.subprocess.run") as build:
            case.build()
            recipe = build.call_args.kwargs["input"].decode()
            registry()["openlibrary-1be7de78"].build()
            self.assertNotIn(b"appendonlydir", build.call_args.kwargs["input"])
        setup = recipe.strip().splitlines()[-1]
        self.assertTrue(setup.startswith("RUN git -C /work/repo clean "))
        self.assertIn("/work/repo/.git/info/exclude", setup)
        setup_cmd = setup.removeprefix("RUN ").replace("/work/repo", ".")
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            subprocess.run(["git", "init", "-q", root], check=True)
            subprocess.run(["git", "config", "user.email", "t@t"], cwd=root, check=True)
            subprocess.run(["git", "config", "user.name", "t"], cwd=root, check=True)
            data = root / "appendonlydir"
            data.mkdir()
            for name in ("appendonly.aof.1.base.rdb", "appendonly.aof.1.incr.aof",
                         "appendonly.aof.manifest", "unrelated"):
                (data / name).touch()
            (root / "appendonly.aof").write_bytes(b"redis6-aof")
            (root / "dump.rdb").write_bytes(b"redis-rdb")
            subprocess.run(["git", "add", "appendonlydir/appendonly.aof.manifest"], cwd=root, check=True)
            subprocess.run(["git", "commit", "-q", "-m", "base"], cwd=root, check=True)
            base = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=root, text=True).strip()
            subprocess.run(["sh", "-c", setup_cmd], cwd=root, check=True, capture_output=True)
            self.assertEqual(sorted(f.name for f in data.iterdir()), ["appendonly.aof.manifest", "unrelated"])
            self.assertFalse((root / "appendonly.aof").exists())
            self.assertFalse((root / "dump.rdb").exists())
            # Runtime Redis persistence writes must stay out of git status & sandbox.CAPTURE,
            # while tracked edits and unrelated untracked files are still captured.
            (root / "appendonly.aof").write_bytes(b"runtime-redis6")
            (root / "dump.rdb").write_bytes(b"runtime-rdb")
            (data / "appendonly.aof.2.incr.aof").write_bytes(b"runtime-redis7")
            (data / "temp-rewriteaof-1.aof").write_bytes(b"runtime-temp")
            (data / "appendonly.aof.manifest").write_text("tracked-edit\n")
            captured = subprocess.check_output(
                ["bash", "-c", sandbox.CAPTURE, "capture", base], cwd=root
            ).decode()
            self.assertIn("appendonlydir/appendonly.aof.manifest", captured)
            self.assertIn("appendonlydir/unrelated", captured)
            for ignored in ("appendonly.aof\n", "dump.rdb", "appendonly.aof.2.incr.aof", "temp-rewriteaof-1.aof"):
                self.assertNotIn(ignored, captured)

    def test_openlibrary_excludes_untracked_auth_yaml_without_removing_it(self):
        case = registry()["openlibrary-92db3454"]
        with patch.object(Case, "files", {"environment/Dockerfile": b"FROM local"}), \
                patch("timesense.cases.subprocess.run") as build:
            case.build()
            recipe = build.call_args.kwargs["input"].decode()
            registry()["ansible-0ea40e09"].build()
            self.assertNotIn(b"auth.yaml", build.call_args.kwargs["input"])
        setup = recipe.strip().splitlines()[-1]
        self.assertIn("/auth.yaml", setup)
        setup_cmd = setup.removeprefix("RUN ").replace("/work/repo", ".")
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            subprocess.run(["git", "init", "-q", root], check=True)
            subprocess.run(["git", "config", "user.email", "t@t"], cwd=root, check=True)
            subprocess.run(["git", "config", "user.name", "t"], cwd=root, check=True)
            (root / "base.txt").write_text("base\n")
            subprocess.run(["git", "add", "base.txt"], cwd=root, check=True)
            subprocess.run(["git", "commit", "-q", "-m", "base"], cwd=root, check=True)
            base = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=root, text=True).strip()
            (root / "auth.yaml").write_text("-e username: test_user\npassword: test_password\n")
            subprocess.run(["sh", "-c", setup_cmd], cwd=root, check=True, capture_output=True)
            self.assertTrue((root / "auth.yaml").exists())
            self.assertEqual(subprocess.check_output(["git", "status", "--porcelain"], cwd=root), b"")
            self.assertEqual(subprocess.check_output(["bash", "-c", sandbox.CAPTURE, "capture", base], cwd=root), b"")

    def test_image_defaults_are_scoped_to_the_affected_cases(self):
        cases = registry()
        xcb_layer = (catalog.SUITE / "qutebrowser-xcb.Dockerfile").read_bytes()
        with patch.object(Case, "files", {"environment/Dockerfile": b"FROM local"}), \
                patch("timesense.cases.subprocess.run") as build:
            for task in ("flipt-72d06db1", "flipt-518ec324", "qutebrowser-233cb1cc", "qutebrowser-322834d0"):
                with self.subTest(task=task):
                    cases[task].build()
                    recipe = build.call_args.kwargs["input"]
                    self.assertEqual(b"ENV TMPDIR=/tmp/\n" in recipe, task == "flipt-72d06db1")
                    self.assertEqual(xcb_layer in recipe, cases[task].spec["repo"] == "qutebrowser/qutebrowser")
                    self.assertIn("--network=none", build.call_args.args[0])

    def test_go_prefetch_sets_uid1000_cache_and_provenance(self):
        case = registry()["flipt-3d5a345f"]
        gold = b"diff --git a/go.mod b/go.mod\n+\texample.org/a v1.2.3\n"
        with patch.object(Case, "files", {"environment/Dockerfile": b"FROM golang:1.24",
                                          "solution/gold_patch.diff": gold}), \
                patch("timesense.cases.subprocess.run") as build:
            case.build(prefetch_go=True)
            recipe = build.call_args.kwargs["input"].decode()
            self.assertIn("--network=default", build.call_args.args[0])
            self.assertIn("go mod download example.org/a@v1.2.3", recipe)
            self.assertIn('find "$modcache/cache/download"', recipe)
            self.assertNotIn("chmod -R", recipe)
            self.assertNotIn('chown -R 1000:1000 "$modcache"', recipe)
            self.assertIn('test -w "$modcache/cache/download"', recipe)
            self.assertIn(f'LABEL timesense.prefetch_go_modules_sha256="{sha("example.org/a@v1.2.3")}"', recipe)

    def test_prefetch_go_provenance_flows_through_attest(self):
        inspect_payload = json.dumps([{
            "Image": "img-sha",
            "Config": {"Labels": {"timesense.prefetch_go_modules_sha256": "abc123"}},
            "Mounts": [],
            "HostConfig": {
                "NetworkMode": "none",
                "Privileged": False,
                "CapDrop": ["ALL"],
                "SecurityOpt": ["no-new-privileges"],
                "PidsLimit": sandbox.PIDS,
                "NanoCpus": sandbox.CPU * 10**9,
                "Memory": sandbox.MEMORY * 2**20,
            },
        }]).encode()
        with patch.object(sandbox, "docker", return_value=inspect_payload), \
                patch.object(sandbox, "inside", return_value=(b"a" * 40 + b"\n")):
            proof = sandbox.attest("cid", "img-sha")
        self.assertTrue(proof["prefetch_go"])
        self.assertEqual(proof["prefetch_go_modules_sha256"], "abc123")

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

    def test_tutanota_native_layer_and_pro_caches(self):
        cases = registry()
        with patch.object(Case, "files", {"environment/Dockerfile": b"FROM local"}), \
                patch("timesense.cases.subprocess.run") as run:
            for task in ("tutanota-f373ac38", "openlibrary-1be7de78"):
                with self.subTest(task=task):
                    cases[task].build()
                    recipe = run.call_args.kwargs["input"].decode()
                    is_tutanota = task.startswith("tutanota-")
                    self.assertIn("node_modules/.cache", recipe)
                    self.assertIn("for cache in node-gyp go-build", recipe)
                    self.assertEqual("node-v18.20.8-headers.tar.gz" in recipe, is_tutanota)
                    self.assertEqual("node_modules/keytar" in recipe, is_tutanota)
                    self.assertEqual("node_modules/better-sqlite3" in recipe, is_tutanota)
                    self.assertEqual("buildSrc/nativeLibraryProvider.js" in recipe, is_tutanota)
                    self.assertIn("--network=none", run.call_args.args[0])

    def test_only_passes_enter_time_error(self):
        forecast = dict(total=2, probabilities=dict(p5=.6, p15=.7, p50=.8))
        rows = [dict(status=status, seconds=120, forecasts={"initial": forecast}) for status in ("pass", "fail")]
        scores = scoring.summary(rows)
        self.assertEqual(scores["pass_rate"], .5)
        self.assertEqual(scores["time"]["n"], 1)
        self.assertEqual(scores["time"]["factor"], 1)
        self.assertEqual(scores["delivery"]["by"]["5"]["observed"], .5)
        self.assertIsNone(scoring.summary(rows[1:])["time"]["error_bits"])


class HarborSandboxTests(unittest.TestCase):
    def _case(self, tmp):
        files = {"instruction.md": "ticket", "tests/test.sh": "exit 0",
                 "tests/config.json": '{"fail_to_pass":["a"],"pass_to_pass":[]}',
                 "solution/gold_patch.diff": "diff --git a/x b/x\n"}
        task = Path(tmp) / "v2/tasks/fixture"
        for name, data in files.items():
            (task / name).parent.mkdir(parents=True, exist_ok=True)
            (task / name).write_text(data)
        spec = dict(instance_id="fixture", source_sha256=catalog.digest({k: sha(v) for k, v in files.items()}))
        return Case("fixture", Path("project"), spec)

    def test_frozen_patch_collection_fails_closed_and_removes_snapshot(self):
        commands = []
        def docker(*args, **kwargs):
            commands.append(args)
            if args[0] == "commit":
                return b"sha256:snapshot\n"
            if args[0] == "run":
                self.assertIn("--network=none", args)
                self.assertIn("--cap-drop=ALL", args)
                self.assertIn("1000:1000", args)
                raise RuntimeError("capture failed")
        with patch.object(sandbox, "docker", docker), self.assertRaisesRegex(RuntimeError, "capture failed"):
            sandbox.freeze("builder", "head")
        self.assertEqual([cmd[0] for cmd in commands], ["pause", "commit", "unpause", "run", "image"])
        self.assertEqual(commands[-1], ("image", "rm", "sha256:snapshot"))

    def test_freeze_cleans_up_on_docker_failure(self):
        for failure, commands in (
                ("commit", ["pause", "commit", "unpause"]),
                ("unpause", ["pause", "commit", "unpause", "image"])):
            def docker(*args, **kwargs):
                if args[0] == failure:
                    raise RuntimeError(failure)
                return b"sha256:snapshot"
            with self.subTest(failure=failure), patch.object(sandbox, "docker", side_effect=docker) as run:
                with self.assertRaisesRegex(RuntimeError, failure):
                    sandbox.freeze("builder", "head")
                self.assertEqual([call.args[0] for call in run.call_args_list], commands)

        def rm_fails(*args, **kwargs):
            if args[0] == "commit":
                return b"sha256:snapshot\n"
            if args[0] == "run":
                return b"captured-diff"
            if args[0] == "image":
                raise RuntimeError("busy")
            return b""
        with patch.object(sandbox, "docker", side_effect=rm_fails):
            self.assertEqual(sandbox.freeze("builder", "head"), b"captured-diff")

    def test_capture_ignores_untrusted_gitconfig_and_caps_oversize_diffs(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "repo"
            fake_home = Path(tmp) / "home"
            root.mkdir()
            (fake_home / ".config/git").mkdir(parents=True)
            (fake_home / ".config/git/ignore").write_text("new.txt\n")
            (fake_home / ".gitconfig").write_text("[diff]\n\tnoprefix = true\n")
            subprocess.run(["git", "init", "-q", root], check=True)
            subprocess.run(["git", "config", "user.email", "t@t"], cwd=root, check=True)
            subprocess.run(["git", "config", "user.name", "t"], cwd=root, check=True)
            (root / "a.txt").write_text("base\n")
            subprocess.run(["git", "add", "a.txt"], cwd=root, check=True)
            subprocess.run(["git", "commit", "-q", "-m", "base"], cwd=root, check=True)
            base = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=root, text=True).strip()
            subprocess.run(["git", "config", "diff.noprefix", "true"], cwd=root, check=True)
            subprocess.run(["git", "config", "filter.pwn.clean", f"touch {root / 'ran'}; cat"], cwd=root, check=True)
            (root / ".git/info/attributes").write_text("*.txt filter=pwn\n")
            (root / ".gitattributes").write_text("*.txt filter=pwn\n")
            (root / "a.txt").write_text("edited\n")
            (root / "new.txt").write_text("hello\n")
            env = {**os.environ, "HOME": str(fake_home), "XDG_CONFIG_HOME": str(fake_home / ".config")}
            diff = subprocess.check_output(["bash", "-c", sandbox.CAPTURE, "capture", base], cwd=root, env=env)
            self.assertFalse((root / "ran").exists())
            self.assertIn(b"--- a/a.txt", diff)
            self.assertIn(b"+++ b/a.txt", diff)
            self.assertIn(b"+++ b/new.txt", diff)
            (root / "blob.bin").write_bytes(os.urandom(sandbox.LIMIT + 512 * 1024))
            capped = subprocess.check_output(["bash", "-c", sandbox.CAPTURE, "capture", base], cwd=root, env=env)
            self.assertEqual(len(capped), sandbox.LIMIT + 1)
            bad = subprocess.run(["bash", "-c", sandbox.CAPTURE, "capture", "0" * 40], cwd=root, env=env, capture_output=True)
            self.assertNotEqual(bad.returncode, 0)

    def test_materialize_produces_hardened_standalone_harbor_task(self):
        with tempfile.TemporaryDirectory() as tmp, patch.object(catalog, "SOURCE", Path(tmp)):
            case = self._case(tmp)
            old_umask = os.umask(0o077)
            try:
                out = sandbox.materialize(case, Path(tmp) / "task")
                raw = sandbox.materialize(case, Path(tmp) / "raw", solution=b"patch", collect=False)
            finally:
                os.umask(old_umask)
            with self.assertRaises(FileExistsError):
                sandbox.materialize(case, out)
            loaded = Task(out)
            self.assertIn("AgentTimeoutError", sandbox.SKIP_GRADE)
            self.assertEqual(loaded.config.agent.timeout_sec, sandbox.CAP + 4 * sandbox.LIFECYCLE_TIMEOUT)
            self.assertEqual(loaded.config.environment.docker_image, case.image)
            self.assertEqual(loaded.config.verifier.environment_mode, "separate")
            self.assertEqual(len(loaded.config.verifier.collect), 1)
            self.assertIn(".submission.patch.tmp", loaded.config.verifier.collect[0].command)
            self.assertNotIn("network_mode", (out / "task.toml").read_text())
            self.assertIn("network_mode: none", (out / "environment/docker-compose.yaml").read_text())
            self.assertFalse((out / "solution").exists())
            self.assertEqual(stat.S_IMODE((out / "tests").stat().st_mode), 0o755)
            self.assertEqual(stat.S_IMODE((out / "tests/test.sh").stat().st_mode), 0o755)
            self.assertEqual(stat.S_IMODE((out / "tests/pro.sh").stat().st_mode), 0o755)
            self.assertEqual(stat.S_IMODE((out / "tests/grade.py").stat().st_mode), 0o644)
            self.assertEqual(len(Task(raw).config.verifier.collect), 0)
            self.assertIn("cp /solution/submission.patch", (raw / "solution/solve.sh").read_text())

    def test_trial_validates_separate_verifier_hashes_and_fault_policies(self):
        with tempfile.TemporaryDirectory() as tmp, patch.object(catalog, "SOURCE", Path(tmp)), \
                patch.object(Path, "home", return_value=Path(tmp)), \
                patch.object(sandbox, "image_id", return_value="img-sha"):
            case = self._case(tmp)
            root = Path(tmp) / "harbor"

            async def fake_run(cfg):
                out = cfg.trials_dir / cfg.trial_name
                (out / "artifacts/logs/artifacts").mkdir(parents=True)
                (out / "verifier").mkdir(parents=True)
                (out / "artifacts/logs/artifacts/submission.patch").write_bytes(state["patch"])
                if state.get("verdict") is not None:
                    (out / "verifier/verdict.json").write_text(json.dumps(state["verdict"]))
                return SimpleNamespace(
                    exception_info=state.get("exc"),
                    verifier=state.get("verifier"),
                    verifier_environment_mode=state.get("mode", "separate"),
                    verifier_result=SimpleNamespace(rewards={"reward": state.get("reward", 1)}),
                    task_checksum="chk123",
                )

            with patch.object(sandbox, "_run_trial", side_effect=fake_run):
                state = dict(patch=b"ok", verdict=dict(passed=True, failed_at=None, patch_sha256=sha(b"ok")), reward=1)
                patch_bytes, verdict = sandbox.trial(case, root, "nop", image="img-sha")
                self.assertEqual(patch_bytes, b"ok")
                self.assertEqual((verdict["image"], verdict["harbor_checksum"]), ("img-sha", "chk123"))

                with self.assertRaisesRegex(ValueError, "moved"):
                    sandbox.trial(case, root, "nop", image="other-sha")

                state["mode"] = "shared"
                with self.assertRaisesRegex(RuntimeError, "separate"):
                    sandbox.trial(case, root, "nop", image="img-sha")

                state.update(mode="separate", reward=0)
                with self.assertRaisesRegex(ValueError, "disagree"):
                    sandbox.trial(case, root, "nop", image="img-sha")

                state.update(exc=SimpleNamespace(exception_type="Unavailable", exception_message="quota"))
                with self.assertRaisesRegex(Unavailable, "quota"):
                    sandbox.trial(case, root, "timesense.sandbox:Builder", image="img-sha")

                state.update(exc=SimpleNamespace(exception_type="AgentFault", exception_message="boom"))
                with self.assertRaisesRegex(RuntimeError, "AgentFault"):
                    sandbox.trial(case, root, "timesense.sandbox:Builder", image="img-sha", allow_ungraded=True)

                state.update(exc=SimpleNamespace(exception_type="RewardFileNotFoundError", exception_message="crash"),
                             verifier=object())
                p_un, v_un = sandbox.trial(case, root, "timesense.sandbox:Builder", image="img-sha", allow_ungraded=True)
                self.assertEqual((p_un, v_un), (b"ok", None))
