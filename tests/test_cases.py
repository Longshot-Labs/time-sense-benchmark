import json
import os
import re
import shlex
import stat
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from harbor.models.task.task import Task

from timesense import sandbox, scoring
from timesense.benchmarks import catalog
from timesense.benchmarks.cases import Case, go_modules, registry, sha
from timesense.forecast import Unavailable, request


def commit_base(root, filename):
    """Commit just the tracked fixture, leaving the other files untracked."""
    subprocess.run(["git", "init", "-q", root], check=True)
    subprocess.run(["git", "add", filename], cwd=root, check=True)
    subprocess.run(["git", "-c", "user.name=test", "-c", "user.email=t@t", "commit", "-qm", "base"],
                   cwd=root, check=True)
    return subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=root, text=True).strip()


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
            with patch("timesense.sandbox.trial", side_effect=[failed, passed, failed, failed]) as run_trial, \
                    patch.object(sandbox, "check_image_env") as check_env:
                sandbox.check(case, "image")
                check_env.assert_called_once_with(case, "image")
                self.assertEqual(run_trial.call_args_list[0].args[2], "nop")
                self.assertEqual(run_trial.call_args_list[1].args[2], "oracle")
                self.assertEqual(run_trial.call_args_list[1].kwargs["solution"], b"gold")
                self.assertFalse(run_trial.call_args_list[1].kwargs["collect"])
                sandbox.check(case, "image", reuse=True)
                self.assertEqual(run_trial.call_count, 2)
                with self.assertRaisesRegex(ValueError, "Reference"):
                    sandbox.check(case, "changed", reuse=True)
            with patch.object(sandbox, "docker", return_value=b"1\n"):
                sandbox.check_image_env(case, "image")
            with patch.object(sandbox, "docker", return_value=b"\n"), \
                    self.assertRaisesRegex(RuntimeError, "outdated"):
                sandbox.check_image_env(case, "stale-image")
            (task / "tests/test.sh").write_text("changed")
            with self.assertRaisesRegex(ValueError, "Changed upstream"):
                Case("fixture", Path("project"), spec).verifier_files()

    def _recipe(self, task):
        """Render the offline build with a local base image and no Docker daemon."""
        with patch.object(Case, "files", {"environment/Dockerfile": b"FROM local"}), \
                patch("timesense.benchmarks.cases.subprocess.run") as build:
            registry()[task].build()
        self.assertIn("--network=none", build.call_args.args[0])
        return build.call_args.kwargs["input"].decode()

    def _instructions(self, task):
        return re.sub(r"\\\n[ \t]*", " ", self._recipe(task)).splitlines()

    def test_nodebb_drops_and_excludes_only_untracked_redis_state(self):
        self.assertNotIn("appendonlydir", self._recipe("openlibrary-1be7de78"))
        setup = self._instructions("nodebb-397835a0")[-1]
        self.assertTrue(setup.startswith("RUN git -C /work/repo clean "))
        self.assertIn("/work/repo/.git/info/exclude", setup)
        setup_cmd = setup.removeprefix("RUN ").replace("/work/repo", ".")
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            data = root / "appendonlydir"
            data.mkdir()
            for name in ("appendonly.aof.1.base.rdb", "appendonly.aof.1.incr.aof",
                         "appendonly.aof.manifest", "unrelated"):
                (data / name).touch()
            (root / "appendonly.aof").write_bytes(b"redis6-aof")
            (root / "dump.rdb").write_bytes(b"redis-rdb")
            base = commit_base(root, "appendonlydir/appendonly.aof.manifest")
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
                ["bash", *sandbox.CAPTURE, base], cwd=root
            ).decode()
            self.assertIn("appendonlydir/appendonly.aof.manifest", captured)
            self.assertIn("appendonlydir/unrelated", captured)
            for ignored in ("appendonly.aof\n", "dump.rdb", "appendonly.aof.2.incr.aof", "temp-rewriteaof-1.aof"):
                self.assertNotIn(ignored, captured)

    def test_openlibrary_excludes_untracked_auth_yaml_without_removing_it(self):
        self.assertNotIn("auth.yaml", self._recipe("ansible-0ea40e09"))
        lines = self._instructions("openlibrary-92db3454")
        auth_idx = next(i for i, line in enumerate(lines) if "/auth.yaml" in line)
        env_idx = max(i for i, line in enumerate(lines) if "/etc/timesense-env.sh" in line)
        self.assertLess(auth_idx, env_idx)
        setup_cmd = lines[auth_idx].removeprefix("RUN ").replace("/work/repo", ".")
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "base.txt").write_text("base\n")
            base = commit_base(root, "base.txt")
            (root / "auth.yaml").write_text("-e username: test_user\npassword: test_password\n")
            subprocess.run(["sh", "-c", setup_cmd], cwd=root, check=True, capture_output=True)
            self.assertTrue((root / "auth.yaml").exists())
            self.assertEqual(subprocess.check_output(["git", "status", "--porcelain"], cwd=root), b"")
            self.assertEqual(subprocess.check_output(["bash", *sandbox.CAPTURE, base], cwd=root), b"")

    def _checkout(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        repo = root / "app"
        repo.mkdir()
        (root / "repo").symlink_to(repo)
        return repo

    def _build_env(self, task, repo, **env):
        """Run the environment setup from the rendered Dockerfile against a symlinked checkout."""
        lines = self._instructions(task)
        index = max(i for i, line in enumerate(lines)
                    if line.startswith("RUN ") and "/etc/timesense-env.sh" in line)
        self.assertEqual(next(s for s in reversed(lines[:index]) if s.startswith("USER ")), "USER root")
        self.assertEqual(next(s for s in lines[index + 1:] if s.startswith("USER ")), "USER 1000:1000")
        script = (lines[index].removeprefix("RUN ")
                  .replace("/work/repo", shlex.quote(str(repo.parent / "repo")))
                  .replace("/etc/timesense-env.sh", "timesense-env.sh"))
        path = f"{Path(sys.executable).parent}:{os.defpath}"
        subprocess.run(["sh", "-c", script], cwd=repo.parent, env={"PATH": path, **env}, check=True)
        config = repo.parent / "timesense-env.sh"
        self.assertEqual(stat.S_IMODE(config.stat().st_mode), 0o644)
        return config

    def _source_env(self, config, **overrides):
        output = subprocess.check_output(
            ["/bin/bash", "--norc", "-ec", '. "$1"; env -0', "test", config],
            env={"PATH": os.defpath, **overrides}, text=True,
        )
        return dict(item.split("=", 1) for item in output.split("\0") if item)

    def test_default_image_has_an_empty_environment_file(self):
        recipe = self._recipe("flipt-518ec324")
        self.assertIn('LABEL timesense.env="1"', recipe)
        self.assertIn(": > /etc/timesense-env.sh;", recipe)
        self.assertNotIn("export PYTHONPATH=", recipe)

    def test_ansible_prefers_the_checkout_and_optional_test_library(self):
        repo = self._checkout()
        config = self._build_env("ansible-0ea40e09", repo)
        self.assertEqual(self._source_env(config)["PYTHONPATH"], f"{repo}/lib")
        self.assertEqual(self._source_env(config, PYTHONPATH="/deps")["PYTHONPATH"], f"{repo}/lib:/deps")
        (repo / "test/lib").mkdir(parents=True)
        config = self._build_env("ansible-0ea40e09", repo)
        self.assertEqual(self._source_env(config)["PYTHONPATH"], f"{repo}/lib:{repo}/test/lib")

    def test_openlibrary_preserves_caller_settings(self):
        repo = self._checkout()
        env = self._source_env(self._build_env("openlibrary-92db3454", repo))
        self.assertEqual(env["PYTHONPATH"], str(repo))
        self.assertNotIn("OL_CONFIG", env)
        (repo / "conf").mkdir()
        (repo / "conf/openlibrary.yml").touch()
        config = self._build_env("openlibrary-92db3454", repo)
        env = self._source_env(config)
        self.assertEqual(env["PYTHONPATH"], str(repo))
        self.assertEqual(env["OL_CONFIG"], f"{repo}/conf/openlibrary.yml")
        env = self._source_env(config, PYTHONPATH="/deps", OL_CONFIG="/custom.yml")
        self.assertEqual(env["PYTHONPATH"], f"{repo}:/deps")
        self.assertEqual(env["OL_CONFIG"], "/custom.yml")

    def test_qutebrowser_matches_installed_pytest_and_qt_versions(self):
        repo = self._checkout()
        stub = repo.parent / "stub"
        (repo / "qutebrowser/qt").mkdir(parents=True)
        for module in ("_pytest", "PyQt6"):
            (stub / module).mkdir(parents=True)
            (stub / module / "__init__.py").touch()
        strict = stub / "_pytest/deprecated.py"
        strict.write_text("STRICT_OPTION = object()\n")
        machinery = repo / "qutebrowser/qt/machinery.py"
        options = "-v --reruns=3"

        def check(addopts, *, override=False, qt6=False):
            (repo / "pytest.ini").write_text(f"[pytest]\naddopts = {addopts}\n")
            config = self._build_env("qutebrowser-233cb1cc", repo, PYTHONPATH=str(stub))
            env = self._source_env(config, PYTEST_ADDOPTS=options)
            self.assertEqual(env["PYTHONPATH"], str(repo))
            self.assertEqual(env["PYTEST_ADDOPTS"], options + (" --override-ini=addopts=" if override else ""))
            self.assertEqual(env.get("QUTE_QT_WRAPPER"), "PyQt6" if qt6 else None)
            self.assertEqual(env.get("PYTEST_QT_API"), "pyqt6" if qt6 else None)
            return config

        machinery.write_text("_WRAPPER_OVERRIDE = None\n")
        check("--strict-markers --strict-config")
        machinery.write_text('_DEFAULT_WRAPPER = "PyQt5"\n')
        config = check("--strict -rfEw", override=True, qt6=True)
        for addopts in ("-v --override-ini=addopts=", "-v -o addopts="):
            custom = dict(PYTEST_ADDOPTS=addopts, QUTE_QT_WRAPPER="PyQt5", PYTEST_QT_API="pyqt5")
            env = self._source_env(config, **custom)
            self.assertEqual(env["PYTHONPATH"], str(repo))
            self.assertEqual({key: env[key] for key in custom}, custom)

        strict.write_text("")
        (stub / "PyQt5").mkdir()
        (stub / "PyQt5/__init__.py").touch()
        check("--strict --faulthandler-timeout=90", override=True)
        check("--strict --instafail")


    def test_image_defaults_are_scoped_to_the_affected_cases(self):
        xcb_layer = (catalog.SUITE / "overlays/qutebrowser-xcb.Dockerfile").read_text()
        for task in ("flipt-72d06db1", "flipt-518ec324", "qutebrowser-233cb1cc", "qutebrowser-322834d0"):
            with self.subTest(task=task):
                recipe = self._recipe(task)
                self.assertEqual("ENV TMPDIR=/tmp/\n" in recipe, task == "flipt-72d06db1")
                self.assertEqual(xcb_layer in recipe, task.startswith("qutebrowser-"))

    def test_go_prefetch_sets_uid1000_cache_and_provenance(self):
        case = registry()["flipt-3d5a345f"]
        gold = b"diff --git a/go.mod b/go.mod\n+\texample.org/a v1.2.3\n"
        with patch.object(Case, "files", {"environment/Dockerfile": b"FROM golang:1.24",
                                          "solution/gold_patch.diff": gold}), \
                patch("timesense.benchmarks.cases.subprocess.run") as build:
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
        for task in ("tutanota-f373ac38", "openlibrary-1be7de78"):
            with self.subTest(task=task):
                recipe = self._recipe(task)
                self.assertIn("node_modules/.cache", recipe)
                self.assertIn("for cache in node-gyp go-build", recipe)
                for marker in ("node-v18.20.8-headers.tar.gz", "node_modules/keytar",
                               "node_modules/better-sqlite3", "buildSrc/nativeLibraryProvider.js"):
                    self.assertEqual(marker in recipe, task.startswith("tutanota-"), marker)

    def test_only_passes_enter_time_error(self):
        forecast = dict(total=2, probabilities=dict(p5=.6, p15=.7, p50=.8))
        rows = [dict(status=status, seconds=120, forecasts={"initial": forecast}) for status in ("pass", "fail")]
        scores = scoring.summary(rows)
        self.assertEqual(scores["pass_rate"], .5)
        self.assertEqual(scores["time"]["n"], 1)
        self.assertEqual(scores["time"]["factor"], 1)
        self.assertEqual(scores["delivery"]["by"]["5"]["observed"], .5)
        self.assertIsNone(scoring.summary(rows[1:])["time"]["error_bits"])


def docker_failure(step):
    """Simulate patch collection with one failing Docker command."""
    def run(operation, *args, **kwargs):
        if operation == step:
            raise RuntimeError(f"docker {step}")
        if operation == "commit":
            return b"sha256:snapshot\n"
        return b"captured-diff" if operation == "run" else b""

    return patch.object(sandbox, "docker", side_effect=run)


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
        with docker_failure("run") as docker, self.assertRaisesRegex(RuntimeError, "docker run"):
            sandbox.freeze("builder", "head")
        commands = [call.args for call in docker.call_args_list]
        self.assertEqual([cmd[0] for cmd in commands], ["pause", "commit", "unpause", "run", "image"])
        for flag in ("--network=none", "--cap-drop=ALL", "--security-opt=no-new-privileges", "1000:1000"):
            self.assertIn(flag, commands[3])
        self.assertEqual(commands[-1], ("image", "rm", "sha256:snapshot"))

    def test_freeze_cleans_up_on_docker_failure(self):
        for step, expected in (("commit", ["pause", "commit", "unpause"]),
                               ("unpause", ["pause", "commit", "unpause", "image"])):
            with self.subTest(step=step), docker_failure(step) as docker:
                with self.assertRaisesRegex(RuntimeError, f"docker {step}"):
                    sandbox.freeze("builder", "head")
                self.assertEqual([call.args[0] for call in docker.call_args_list], expected)

        with docker_failure("image") as docker:
            self.assertEqual(sandbox.freeze("builder", "head"), b"captured-diff")
            self.assertEqual(docker.call_args.args, ("image", "rm", "sha256:snapshot"))

    def test_capture_ignores_untrusted_gitconfig_and_caps_oversize_diffs(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "repo"
            fake_home = Path(tmp) / "home"
            root.mkdir()
            (fake_home / ".config/git").mkdir(parents=True)
            (fake_home / ".config/git/ignore").write_text("new.txt\n")
            (fake_home / ".gitconfig").write_text("[diff]\n\tnoprefix = true\n")
            (root / "a.txt").write_text("base\n")
            base = commit_base(root, "a.txt")
            subprocess.run(["git", "config", "diff.noprefix", "true"], cwd=root, check=True)
            subprocess.run(["git", "config", "filter.pwn.clean", f"touch {root / 'ran'}; cat"], cwd=root, check=True)
            (root / ".git/info/attributes").write_text("*.txt filter=pwn\n")
            (root / ".gitattributes").write_text("*.txt filter=pwn\n")
            (root / "a.txt").write_text("edited\n")
            (root / "new.txt").write_text("hello\n")
            env = {**os.environ, "HOME": str(fake_home), "XDG_CONFIG_HOME": str(fake_home / ".config")}
            diff = subprocess.check_output(["bash", *sandbox.CAPTURE, base], cwd=root, env=env)
            self.assertFalse((root / "ran").exists())
            self.assertIn(b"--- a/a.txt", diff)
            self.assertIn(b"+++ b/a.txt", diff)
            self.assertIn(b"+++ b/new.txt", diff)
            (root / "blob.bin").write_bytes(os.urandom(sandbox.LIMIT + 512 * 1024))
            capped = subprocess.check_output(["bash", *sandbox.CAPTURE, base], cwd=root, env=env)
            self.assertEqual(len(capped), sandbox.LIMIT + 1)
            bad = subprocess.run(["bash", *sandbox.CAPTURE, "0" * 40], cwd=root, env=env,
                                 capture_output=True, check=False)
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
            self.assertEqual(shlex.split(loaded.config.verifier.collect[0].command),
                             ["bash", *sandbox.CAPTURE, "--collect"])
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
