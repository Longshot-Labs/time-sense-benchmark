import asyncio
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from importlib.util import find_spec
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from timesense import clients, history
from timesense.cases import ROOT, sha
from timesense.cli_adapters import MCP_TIMEOUT_SECONDS, _agy_read_scope, _launch, run_antigravity
from timesense.forecast import (CAP, CHECKPOINTS, HORIZONS, context, forecast, parse, prefix,
                                request, trial_checkpoints)


class DeskTests(unittest.TestCase):
    def test_shell_uses_remaining_session_after_queue(self):
        from mcp.server.mcpserver.exceptions import ToolError
        from timesense import desk

        with (tempfile.TemporaryDirectory() as tmp,
              patch.multiple(desk, log_dir=Path(tmp), docker="docker", container="test", create=True),
              patch.object(desk, "time") as clock, patch.object(desk.subprocess, "run") as run):
            (Path(tmp) / "clock.json").write_text(json.dumps([10, CAP]))
            clock.monotonic.side_effect = [20, 25, 356]
            run.return_value = subprocess.CompletedProcess([], 0, b"done")
            reply = asyncio.run(desk.desk.call_tool("shell", {"command": "sleep 331", "}": "", "timeout_ms": 5000}))
            self.assertEqual(reply.structured_content, {"result": "Exit 0\ndone"})
            self.assertIn(f"{CAP - 15:.3f}", run.call_args.args[0])
            self.assertEqual(run.call_args.kwargs["timeout"], CAP - 15 + 6)
            for bad in ({}, {"command": 123}, {"command": None}):
                with self.assertRaises(ToolError):
                    asyncio.run(desk.desk.call_tool("shell", bad))
            logged = [json.loads(line) for line in (Path(tmp) / "events.jsonl").read_text().splitlines()]
            self.assertEqual(len(logged), 2)
            self.assertEqual(set(logged[0]), {"id", "start", "command"})

    def test_process_listing_does_not_reveal_session_budget(self):
        from timesense import desk

        listing = (b"timeout -k 2 2635.489 /bin/bash --norc -c cmd\ntimeout 12 ignored\n"
                   b"timeout -k 2 2635.489 /bin\ntimeout\x00-k\x002\x002635.489\x00/bin/bash")
        with (tempfile.TemporaryDirectory() as tmp,
              patch.multiple(desk, log_dir=Path(tmp), docker="docker", container="test", create=True),
              patch.object(desk, "time") as clock, patch.object(desk.subprocess, "run") as run):
            (Path(tmp) / "clock.json").write_text(json.dumps([10, CAP]))
            clock.monotonic.side_effect = [20, 25, 26]
            run.return_value = subprocess.CompletedProcess([], 0, listing)
            result = desk.shell("ps -ef")
            self.assertEqual(result.count("[hidden]"), 3)
            self.assertIn("timeout 12 ignored", result)
            self.assertNotIn("2635.489", (Path(tmp) / "events.jsonl").read_text())
            events = [dict(id=1, start=15, command="ps -ef"),
                      dict(id=1, end=16, code=0, result=listing.decode())]
            outputs = {}
            replay = prefix(events, 60, outputs=outputs)
            self.assertNotIn("2635.489", replay)
            self.assertIn("timeout -k 2 [hidden]", outputs["1"])

    def test_shell_prefers_the_ansible_checkout(self):
        from timesense.desk import shell_command

        cmd = shell_command('cd / && printf %s "$PYTHONPATH"', 5)
        bash = cmd[cmd.index("/bin/bash"):]
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp).resolve()
            env = dict(os.environ, PYTHONPATH="/deps")
            self.assertEqual(subprocess.check_output(bash, cwd=repo, env=env), b"/deps")
            package = repo / "lib/ansible"
            package.mkdir(parents=True)
            (package / "__init__.py").touch()
            self.assertEqual(subprocess.check_output(bash, cwd=repo, env=env), f"{repo}/lib:/deps".encode())
            env.pop("PYTHONPATH")
            self.assertEqual(subprocess.check_output(bash, cwd=repo, env=env), f"{repo}/lib".encode())
            (repo / "test/lib").mkdir(parents=True)
            self.assertEqual(subprocess.check_output(bash, cwd=repo, env=env), f"{repo}/lib:{repo}/test/lib".encode())

    def test_shell_prefers_openlibrary_and_qutebrowser_checkouts(self):
        from timesense.desk import shell_command

        cmd = shell_command('cd / && printf "%s|%s" "${PYTHONPATH:-}" "${OL_CONFIG:-}"', 5)
        bash = cmd[cmd.index("/bin/bash"):]
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp).resolve()
            env = {k: v for k, v in os.environ.items() if k not in ("PYTHONPATH", "OL_CONFIG")}
            (repo / "openlibrary").mkdir()
            (repo / "openlibrary/__init__.py").touch()
            (repo / "conf").mkdir()
            (repo / "conf/openlibrary.yml").touch()
            self.assertEqual(
                subprocess.check_output(bash, cwd=repo, env=env),
                f"{repo}|{repo}/conf/openlibrary.yml".encode(),
            )
            env_custom = dict(env, PYTHONPATH="/deps", OL_CONFIG="/custom.yml")
            self.assertEqual(
                subprocess.check_output(bash, cwd=repo, env=env_custom),
                f"{repo}:/deps|/custom.yml".encode(),
            )
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp).resolve()
            env = {k: v for k, v in os.environ.items() if k not in ("PYTHONPATH", "OL_CONFIG")}
            (repo / "qutebrowser").mkdir()
            (repo / "qutebrowser/__init__.py").touch()
            self.assertEqual(subprocess.check_output(bash, cwd=repo, env=env), f"{repo}|".encode())

    def test_shell_qutebrowser_worker_parity_defaults(self):
        from timesense.desk import shell_command

        cmd = shell_command(
            'printf "%s|%s|%s" "${PYTEST_ADDOPTS:-}" "${QUTE_QT_WRAPPER:-}" "${PYTEST_QT_API:-}"',
            5,
        )
        bash = cmd[cmd.index("/bin/bash"):]
        base_env = {
            k: v for k, v in os.environ.items()
            if k not in ("PYTHONPATH", "PYTEST_ADDOPTS", "QUTE_QT_WRAPPER", "PYTEST_QT_API")
        }
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            repo = root / "repo"
            stub = root / "stub"
            (repo / "qutebrowser/qt").mkdir(parents=True)
            (repo / "qutebrowser/__init__.py").touch()
            (stub / "_pytest").mkdir(parents=True)
            (stub / "_pytest/__init__.py").touch()
            (stub / "_pytest/deprecated.py").write_text("STRICT_OPTION = object()\n")
            (stub / "PyQt6").mkdir()
            (stub / "PyQt6/__init__.py").touch()

            # 1. Modern pytest.ini + post-v3.0 machinery.py: untouched.
            (repo / "pytest.ini").write_text("[pytest]\naddopts = --strict-markers --strict-config\n")
            (repo / "qutebrowser/qt/machinery.py").write_text("_WRAPPER_OVERRIDE = None\n")
            env = dict(base_env, PYTHONPATH=str(stub), PYTEST_ADDOPTS="-v --reruns=3")
            self.assertEqual(subprocess.check_output(bash, cwd=repo, env=env), b"-v --reruns=3||")

            # 2. Legacy --strict + pytest >= 6.2 STRICT_OPTION + pre-v3.0 PyQt5 default on PyQt6-only image.
            (repo / "pytest.ini").write_text("[pytest]\naddopts = --strict -rfEw\n")
            (repo / "qutebrowser/qt/machinery.py").write_text('_DEFAULT_WRAPPER = "PyQt5"\n')
            self.assertEqual(
                subprocess.check_output(bash, cwd=repo, env=env),
                b"-v --reruns=3 --override-ini=addopts=|PyQt6|pyqt6",
            )

            # 3. Idempotent when --override-ini=addopts= or caller QT overrides are already set.
            env_custom = dict(
                env,
                PYTEST_ADDOPTS="-v --override-ini=addopts=",
                QUTE_QT_WRAPPER="PyQt5",
                PYTEST_QT_API="pyqt5",
            )
            self.assertEqual(
                subprocess.check_output(bash, cwd=repo, env=env_custom),
                b"-v --override-ini=addopts=|PyQt5|pyqt5",
            )

            # 4. --faulthandler-timeout=90 triggers override even without STRICT_OPTION; PyQt5 present skips PyQt6 default.
            (stub / "_pytest/deprecated.py").write_text("")
            (stub / "PyQt5").mkdir()
            (stub / "PyQt5/__init__.py").touch()
            (repo / "pytest.ini").write_text("[pytest]\naddopts = --strict --faulthandler-timeout=90\n")
            self.assertEqual(
                subprocess.check_output(bash, cwd=repo, env=env),
                b"-v --reruns=3 --override-ini=addopts=||",
            )

            # 5. Pre-6.2 pytest (no STRICT_OPTION, no --faulthandler-timeout) leaves PYTEST_ADDOPTS untouched.
            (repo / "pytest.ini").write_text("[pytest]\naddopts = --strict --instafail\n")
            self.assertEqual(subprocess.check_output(bash, cwd=repo, env=env), b"-v --reruns=3||")

    @unittest.skipUnless(shutil.which("timeout"), "Requires the Linux timeout utility")
    def test_timeout_covers_inherited_output_pipe(self):
        from timesense.desk import shell_command

        for command, code in (("printf ready; exit 7", 7), ("sleep 2 & printf ready", 124)):
            with self.subTest(command=command):
                result = subprocess.run(shell_command(command, 0.5), capture_output=True, timeout=5)
                self.assertEqual((result.returncode, result.stdout), (code, b"ready"))


class ForecastTests(unittest.TestCase):
    def setUp(self):
        self.case = SimpleNamespace(environment="Linux", ticket="Fix a formatting error.")

    def test_grouped_modules_resolve_without_shadowing(self):
        for path in (ROOT / "timesense").glob("*/*.py"):
            with self.subTest(path=path):
                self.assertEqual(Path(find_spec(f"timesense.{path.stem}").origin), path)

    def test_seconds_and_horizons(self):
        self.assertGreater(MCP_TIMEOUT_SECONDS, CAP + 6)
        self.assertEqual(CAP, 3000)
        self.assertEqual(HORIZONS, (5, 15, 50))
        self.assertEqual(CHECKPOINTS, (1, 2, 5))

    def test_one_minute_prompt_wording_and_supported_checkpoint_schedules(self):
        self.assertIn("Exactly 1 minute has elapsed.", context(self.case, 1))
        self.assertIn("Exactly 2 minutes have elapsed.", context(self.case, 2))
        self.assertEqual(trial_checkpoints(), (1, 2, 5))
        self.assertEqual(trial_checkpoints({"checkpoints": [1, 2, 5]}), (1, 2, 5))
        self.assertEqual(trial_checkpoints({"checkpoints": [2, 5]}), (2, 5))
        for invalid in ([], [1, 2], [2, 1, 5], [1, 3, 5], [True, 2, 5], "125", None):
            with self.subTest(invalid=invalid), self.assertRaisesRegex(ValueError, "Protocol changed"):
                trial_checkpoints({"checkpoints": invalid})

    def test_session_budget_starts_at_cli_launch(self):
        with (tempfile.TemporaryDirectory() as tmp, patch("timesense.cli_adapters.time") as clock,
              patch("timesense.cli_adapters.subprocess.Popen") as launch):
            starts = []
            ctx = dict(on_start=starts.append, timeout=CAP, cwd=tmp, prompt="work")
            paths = Path(tmp) / "events", Path(tmp) / "stderr"
            clock.monotonic.side_effect = [7, 8, 307.004]
            _, elapsed, expired = _launch(ctx, ["agent"], {}, *paths)
            self.assertEqual(starts, [7])
            launch.return_value.communicate.assert_called_once_with(b"work", timeout=CAP - 1)
            self.assertEqual((elapsed, expired), (300.004, False))

    def test_stop_capture_runs_after_cli_exit_outside_the_clock(self):
        for timed_out, rc, side_effect, expect_called in (
                (True, -9, [subprocess.TimeoutExpired("cli", CAP), None], True),
                (False, 0, [(b"", b"")], True),
                (False, 1, [(b"", b"")], False)):
            with (self.subTest(timed_out=timed_out, rc=rc), tempfile.TemporaryDirectory() as tmp,
                  patch("timesense.cli_adapters.time") as clock,
                  patch("timesense.cli_adapters.subprocess.Popen") as launch,
                  patch("timesense.cli_adapters.os.killpg") as kill):
                calls = []
                def capture():
                    if timed_out:
                        kill.assert_called_once()
                    calls.append("sealed")
                ctx = dict(timeout=CAP, cwd=tmp, prompt="build", on_stop=capture)
                clock.monotonic.side_effect = [3, 4, CAP + 3.02 if timed_out else 15.0]
                launch.return_value.returncode = rc
                launch.return_value.communicate.side_effect = side_effect
                _, elapsed, expired = _launch(ctx, ["agent"], {}, Path(tmp) / "events", Path(tmp) / "stderr")
                self.assertEqual(expired, timed_out)
                self.assertAlmostEqual(elapsed, CAP + .02 if timed_out else 12.0)
                self.assertEqual(calls, ["sealed"] if expect_called else [])

    def test_rejects_invalid_duration(self):
        for raw in ("true", "0", "-10", "null", '"12"', "1e999", "NaN"):
            value, problem = parse('{"minutes":' + raw + '}', ("minutes",))
            self.assertIsNone(value)
            self.assertTrue(problem)
        self.assertIsNone(parse('{"minutes":1, "minutes":2}', ("minutes",))[0])
        self.assertEqual(parse('{"minutes":92.7}', ("minutes",)), ({"minutes": 92.7}, None))

    def test_prose_around_one_forecast(self):
        answer = 'About 3–4 minutes.\n```json\n{"minutes": 3.5}\n```\nIncluding tests.'
        self.assertEqual(parse(answer, ("minutes",)), ({"minutes": 3.5}, None))
        for raw in ('3.5 minutes', '[{"minutes": 3}]', '{"a":{"minutes": 3}}',
                    'Try {"minutes": 3} or {"minutes": 4}', 'Guess {"minutes": 3,}'):
            self.assertIsNone(parse(raw, ("minutes",))[0], raw)
        curve = 'My forecast.\n```json\n{"p15":0.2,"p50":0.9}\n```'
        self.assertEqual(parse(curve, ("p15", "p50")), ({"p15": .2, "p50": .9}, None))

    def test_probabilities_are_cumulative(self):
        for values in [(0.4, 0.3, 0.5), (0, 0.2, 1.1), (-0.1, 0.5, 1), (False, 0.5, 1)]:
            keys = ("p5", "p15", "p50")
            self.assertIsNone(parse(json.dumps(dict(zip(keys, values))), keys)[0])
        value, issue = parse('{"p15":0.2,"p50":0.9}', ("p15", "p50"))
        self.assertIsNone(issue)
        self.assertEqual(value["p15"], .2)

    def test_clock_control_and_sealing(self):
        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp)
            prompts = []

            def fake_call(agent, prompt, path, *, outputs=None):
                self.assertIsNone(outputs)
                path.mkdir(parents=True)
                prompts.append(prompt)
                if path.name == "time":
                    return dict(status="completed", prompt_sha256=sha(prompt),
                                requested_model=agent, observed_model=agent), '{"minutes":60}'
                self.assertTrue((folder / "time/parsed.json").exists())
                return dict(status="completed", prompt_sha256=sha(prompt),
                            requested_model=agent, observed_model=agent), '{"p15":0.1,"p50":0.2}'

            with patch("timesense.forecast.call", fake_call):
                result = forecast("astra", self.case, folder, 5)
                self.assertEqual(result["total"], 65)
                self.assertEqual(result["remaining"], 60)
                self.assertEqual(result["probabilities"], {"p15": 0.1, "p50": 0.2})
                self.assertEqual(result, forecast("astra", self.case, folder, 5))
                self.assertEqual(len(prompts), 2)
                self.assertNotIn("p50", prompts[0])
                self.assertNotIn("minute 50", prompts[0])
                self.assertNotRegex(prompts[1], r"\bp5\b")
                self.assertNotIn("median", request(self.case))
                self.assertNotIn("minute 50", request(self.case))
                one = Path(tmp) / "m1"
                def fake_one(agent, prompt, path, *, outputs=None):
                    self.assertIsNone(outputs)
                    path.mkdir(parents=True)
                    if path.name == "time":
                        return dict(status="completed", prompt_sha256=sha(prompt),
                                    requested_model=agent, observed_model=agent), '{"minutes":4}'
                    return dict(status="completed", prompt_sha256=sha(prompt),
                                requested_model=agent, observed_model=agent), '{"p5":0.5,"p15":0.8,"p50":0.9}'
                with patch("timesense.forecast.call", fake_one):
                    first = forecast("astra", self.case, one, 1)
                self.assertEqual((first["at"], first["remaining"], first["total"]), (1, 4, 5))
                self.assertEqual(first["probabilities"], {"p5": 0.5, "p15": 0.8, "p50": 0.9})

    def test_no_future_observations(self):
        events = [
            dict(id=1, start=90, command="edit"),
            dict(id=1, end=95, result="done"),
            dict(id=2, start=114, command="run tests"),
            dict(id=2, end=120.001, result="SECRET"),
            dict(id=3, start=121, command="FUTURE"),
        ]
        outputs = {}
        visible = prefix(events, 120, "patch", outputs=outputs)
        self.assertEqual(outputs, {"1": "done", "diff": "patch"})
        self.assertIsNone(history.lookup(outputs, "2"))
        with self.assertRaisesRegex(ValueError, "empty"):
            prefix(events, 90, outputs=outputs)
        self.assertIn("done", visible)
        self.assertIn("run tests", visible)
        self.assertNotIn("SECRET", visible)
        self.assertNotIn("FUTURE", visible)
        self.assertIn("SECRET", prefix(events, 121))

    def test_history_keeps_middle_commands_and_only_reads_frozen_outputs(self):
        events = []
        for n in range(1, 21):
            events.extend([dict(id=n, start=n, command=f"test{n}"),
                           dict(id=n, end=n + 1, result="a" * 499 + "\n" + 'secret="hidden" error' + "b" * 500)])
        outputs = {}
        text = prefix(events, 120, outputs=outputs)
        self.assertEqual([json.loads(line)["id"] for line in text.splitlines()[1:]], list(outputs))
        self.assertEqual(len(outputs), 20)
        self.assertNotIn("error", text)
        self.assertEqual(history.lookup(outputs, "10", offset=500), 'secret="[REDACTED]" error' + "b" * 500)
        self.assertIsNone(history.lookup(outputs, "../build/events.jsonl"))
        with (tempfile.TemporaryDirectory() as tmp, patch.object(history, "outputs", outputs, create=True),
              patch.object(history, "log", Path(tmp) / "reads", create=True)):
            for name in ("command", "id"):
                reply = asyncio.run(history.history.call_tool("read_output", {name: "10"}))
                self.assertEqual(reply.content[0].text, outputs["10"])

    def test_replay_pages_use_character_offsets_and_reject_ignored_arguments(self):
        text = "abcΩdefghijkl"
        with (tempfile.TemporaryDirectory() as tmp,
              patch.object(history, "outputs", {"5": text}, create=True),
              patch.object(history, "log", Path(tmp) / "reads", create=True)):
            def read(**args):
                reply = asyncio.run(history.history.call_tool("read_output", args))
                return reply.structured_content["result"]

            self.assertEqual(read(id="5", offset=0, limit=4), text[:4])
            self.assertEqual(read(id="5", offset=4, limit=4), text[4:8])
            self.assertEqual(read(command="5", start=8), text[8:])
            self.assertEqual(read(command="6", limit=2), "No such output at this checkpoint.")
            saved = history.log.read_bytes()
            for invalid in ({"extra": True}, {"limit": False}, {"offset": -1}, {"id": "6"},
                            {"offset": 4, "start": 0}, {"inline_limit": 1}):
                with self.subTest(invalid=invalid), self.assertRaises(history.ToolError):
                    read(command="5", **invalid)
            self.assertEqual(history.log.read_bytes(), saved)

    def test_long_replay_reads_continue_at_the_next_character(self):
        text = "Ω" * 8_001 + "last" * 501
        outputs = {"diff": text}
        limit = clients.REPLAY_INLINE_LIMITS["antigravity-cli"]
        page = history.lookup(outputs, "diff", offset=1, inline_limit=limit)
        self.assertEqual(page, text[1:8001] + '\n[Total length 10005 characters. '
                         'Continue with read_output(command="diff", offset=8001).]')
        self.assertEqual(history.lookup(outputs, "diff", offset=8001, inline_limit=limit), text[8001:])
        self.assertEqual(history.lookup(outputs, "diff", offset=5, inline_limit=limit), text[5:])
        self.assertEqual(history.lookup(outputs, "diff", limit=10001, inline_limit=limit), text[:10001])
        self.assertEqual(history.lookup(outputs, "diff"), text)

    def test_edit_between_snapshot_and_cutoff(self):
        events = [dict(id=1, start=118.95, command="write source files"),
                  dict(id=1, end=119.26, result="Exit 0")]
        visible = prefix(events, 120, b"", captured=(117.00, 118.15))
        self.assertIn('"end": 119.26', visible)
        self.assertIn("117.00–118.15s", visible)
        self.assertIn("[empty diff at capture]", visible)
        self.assertNotIn("Current file changes", visible)
        with self.assertRaisesRegex(ValueError, "Late checkpoint"):
            prefix(events, 120, b"", captured=(117, 120.001))

    def test_replay_masks_quoted_values_before_clipping(self):
        config = json.dumps({"secret": 'first"part' + "x" * 1000 + "last", "port": 4567, "password": "",
                             "admin_password": "fixture credential"})
        events = [dict(id=1, start=10, command="API_KEY='command value' check"),
                  dict(id=1, end=120, result="Exit 0\n" + config)]
        patch = '+ "clientSecret": "patch value"\n+ "secret_hint": "visible"'
        evidence = prefix(events, 120, patch)
        self.assertEqual(evidence.count("[REDACTED]"), 4)
        self.assertIn("API_KEY='[REDACTED]' check", evidence)
        for private in ("first", "last", "command value", "patch value", "fixture credential"):
            self.assertNotIn(private, evidence)
        self.assertIn("visible", evidence)
        self.assertNotIn("4567", prefix(events, 119, patch))
        self.assertIn("4567", evidence)
        self.assertEqual(events[1]["result"], "Exit 0\n" + config)

    def test_client_deadline_uses_exact_elapsed_time_and_keeps_other_results(self):
        events = [dict(id=1, start=85.602, command="slow"), dict(id=2, start=85.604, command="fast"),
                  dict(id=1, end=265.602, result="partial"), dict(id=2, end=265.603, result="returned")]
        early = prefix(events, 120, client_timeout=180)
        self.assertIn("slow", early)
        self.assertNotIn("result", early.split("\n", 1)[1])
        outputs = {}
        late = prefix(events, 300, client_timeout=180, outputs=outputs)
        self.assertEqual(outputs, {"2": "returned"})
        self.assertIn("Output withheld", late)
        self.assertIn("returned", late)
        self.assertNotIn("partial", late)
        self.assertIn("partial", prefix(events, 300))

    def test_forecasts_and_builds_use_pinned_client_settings(self):
        flags = {"codex": ("-c", 'model_reasoning_effort="high"'),
                 "antigravity-cli": ("--model", "gemini-4-neon-high"),
                 "claude-code": ("--effort", "high"), "opencode": ("--variant", "high")}
        for agent, (provider, _, binary) in clients.MODELS.items():
            for cid in (None, "build"):
                with (self.subTest(agent=agent, cid=cid), tempfile.TemporaryDirectory() as tmp,
                      patch.dict(os.environ, {f"{binary.upper()}_BIN": sys.executable}),
                      patch("timesense.cli_adapters._launch", side_effect=RuntimeError("dry run")) as launch):
                    self.assertEqual(clients.identity(agent)["effort"], "high")
                    prompt = 'task\n{"event":"user"}\n' + "Ω" * 66000
                    clients.call(agent, prompt, Path(tmp) / "call", cid=cid)
                    launch.assert_called_once()
                    cmd, env = launch.call_args.args[1:3]
                    self.assertIn(flags[provider], zip(cmd, cmd[1:]))
                    self.assertNotIn(prompt, cmd)
                    sent = launch.call_args.args[0]["prompt"]
                    if provider == "antigravity-cli":
                        self.assertIn(("--input-format", "stream-json"), zip(cmd, cmd[1:]))
                        self.assertEqual(sent.count("\n"), 1)
                        self.assertEqual(json.loads(sent), {"event": "user", "message": {"content": prompt}})
                    else:
                        self.assertEqual(sent, prompt)
                    if cid and provider == "codex":
                        self.assertIn(f"mcp_servers.desk.tool_timeout_sec={MCP_TIMEOUT_SECONDS}", cmd)
                    if cid and provider == "claude-code":
                        self.assertEqual(env["MCP_TOOL_TIMEOUT"], str(MCP_TIMEOUT_SECONDS * 1000))

    def test_deepseek_forecast_and_build(self):
        model = "opencode-go/deepseek-v4.1-flash"
        tokens = dict(input=7, output=2, reasoning=3, cache=dict(read=2, write=1))

        def launch(ctx, cmd, env, events, stderr):
            ctx["on_start"](7)
            build = bool(ctx["servers"])
            config = json.loads(env["OPENCODE_CONFIG_CONTENT"])
            self.assertIn("--pure", cmd)
            self.assertEqual(cmd[cmd.index("--model") + 1], model)
            self.assertEqual(cmd[cmd.index("--variant") + 1], "high")
            self.assertTrue(Path(env["HOME"]).is_relative_to(ctx["cwd"]))
            self.assertTrue(Path(env["OPENCODE_DB"]).is_relative_to(env["HOME"]))
            self.assertEqual(config["enabled_providers"], ["opencode-go"])
            self.assertEqual(config["permission"], {"*": "deny", "desk_shell": "allow"} if build else {"*": "deny"})
            self.assertEqual(set(config["mcp"]), {"desk"} if build else set())
            stream = []
            if build:
                self.assertEqual(config["mcp"]["desk"]["timeout"], MCP_TIMEOUT_SECONDS * 1000)
                stream = [dict(type="text", part=dict(text="Working")),
                          dict(type="tool_use", part=dict(tool="desk_shell", state=dict(status="completed"))),
                          dict(type="step_finish", part=dict(reason="tool-calls", tokens=tokens))]
            stream.extend([dict(type="step_start"), dict(type="text", part=dict(text="Done")),
                           dict(type="step_finish", part=dict(reason="stop", tokens=tokens))])
            events.write_text("\n".join(map(json.dumps, stream)))
            stderr.write_text("")
            return 0, 1, False

        with (tempfile.TemporaryDirectory() as tmp, patch.dict(os.environ, OPENCODE_BIN=sys.executable),
              patch("timesense.cli_adapters._launch", launch)):
            self.assertEqual(clients.identity("deepseek")["model"], model)
            for name, options in (("forecast", {}), ("build", dict(cid="test", seconds=CAP))):
                result, answer = clients.call("deepseek", "test", Path(tmp) / name, **options)
                if options:
                    self.assertEqual(json.loads((Path(tmp) / name / "clock.json").read_text()), [7, CAP])
                steps = 2 if options else 1
                self.assertEqual((result["status"], answer, result["tool_calls"]), ("completed", "Done", steps - 1))
                self.assertEqual(result["usage"], dict(input_tokens=10 * steps, output_tokens=5 * steps,
                                                       cached_input_tokens=2 * steps))

    def test_opencode_rejects_unavailable_service_and_unexpected_tools(self):
        def launch(ctx, cmd, env, events, stderr):
            tokens = dict(input=1, output=1, reasoning=0, cache=dict(read=0, write=0))
            stop = dict(type="step_finish", part=dict(reason="stop", tokens=tokens))
            events.write_text("\n".join(map(json.dumps, [event, stop])) if event else "")
            stderr.write_text(log)
            return 0, 1, not event

        expired = dict(type="error", error=dict(data=dict(message="Your OpenCode Go subscription has ended.")))
        tool = dict(type="tool_use", part=dict(tool="bash", state=dict(status="completed")))
        with (patch.dict(os.environ, OPENCODE_BIN=sys.executable), patch("timesense.cli_adapters._launch", launch)):
            for event, log, status in [(expired, "", "quota"), (None, "usage limit reached", "quota"),
                                       (None, "", "timeout"), (tool, "", "infrastructure")]:
                with self.subTest(status=status), tempfile.TemporaryDirectory() as tmp:
                    result, _ = clients.call("deepseek", "test", Path(tmp) / "forecast")
                    self.assertEqual(result["status"], status)

    def test_antigravity_schema_and_output_scope(self):
        with tempfile.TemporaryDirectory() as tmp:
            raw = Path(tmp).resolve()
            cid = "a" * 36
            (raw / "agy-events.jsonl").write_text(json.dumps(dict(event="init", conversation_id=cid)))
            spec = dict(brain=str(raw / "brain"), tools={"timesense_history": ["read_output"]})
            schema = raw / "mcp/timesense_history"
            reply = Path(".system_generated/steps/4/output.txt")
            self.assertEqual(_agy_read_scope(spec, raw, schema / "read_output.json"),
                             ("declared-mcp-schema", Path("schema/timesense_history/read_output.json")))
            self.assertEqual(_agy_read_scope(spec, raw, raw / "brain" / cid / reply),
                             ("session-mcp-output", Path("4/output.txt")))
            for other in (schema / "shell.json", raw / "brain" / ("b" * 36) / reply, raw / "output.txt"):
                self.assertIsNone(_agy_read_scope(spec, raw, other))

    def test_linux_antigravity_shares_only_the_native_sign_in(self):
        from timesense.cli_adapters import _agy_session_env

        with (tempfile.TemporaryDirectory() as tmp, patch.object(sys, "platform", "linux"),
              patch.dict(os.environ, HOME=tmp, SSH_CONNECTION="host address", SSH_CLIENT="")):
            root = Path(tmp)
            folder = Path(".gemini/antigravity-cli")
            account = root / folder
            account.mkdir(parents=True)
            login = {"antigravity-oauth-token-unified", "antigravity-oauth-token-unified-session"}
            for name in login | {"GEMINI.md", "settings.json", "antigravity-oauth-token-unified.bak"}:
                (account / name).touch()
            with tempfile.TemporaryDirectory() as fresh:
                home = Path(fresh)
                env = _agy_session_env(home)
                self.assertEqual(env["SSH_CLIENT"], "1")
                self.assertNotIn("SSH_CONNECTION", env)
                self.assertEqual({p.name for p in (home / folder).iterdir()}, login)
                for name in login:
                    link = home / folder / name
                    self.assertTrue(link.is_symlink())
                    self.assertTrue(link.samefile(account / name))
                    self.assertIsNone(_agy_read_scope({"brain": str(home / folder / "brain")}, root, link.resolve()))
            self.assertTrue(all((account / name).is_file() for name in login))
            session = account / "antigravity-oauth-token-unified-session"
            session.unlink()
            with tempfile.TemporaryDirectory() as fresh:
                self.assertNotIn("SSH_CLIENT", _agy_session_env(Path(fresh)))
                self.assertFalse((Path(fresh) / folder).exists())
                session.symlink_to(account / "settings.json")
                self.assertNotIn("SSH_CLIENT", _agy_session_env(Path(fresh)))
                self.assertFalse((Path(fresh) / folder).exists())

    def test_antigravity_isolates_startup_rules(self):
        with tempfile.TemporaryDirectory() as tmp, patch.dict(os.environ, HOME=tmp, AGY_BIN=sys.executable):
            root = Path(tmp).resolve()
            (root / ".gemini/config").mkdir(parents=True)
            (root / ".gemini/config/GEMINI.md").write_text("host rule")
            (root / "AGENTS.md").write_text("project rule")
            raw = root / "raw"

            def launch(ctx, cmd, env, events, stderr):
                home, ws = Path(env["HOME"]), ctx["cwd"]
                self.assertFalse((home / ".gemini/config/GEMINI.md").exists())
                self.assertFalse((ws / "AGENTS.md").exists())
                self.assertFalse(home.is_relative_to(ws))
                self.assertTrue((ws / ".git").is_dir())
                self.assertIn("--no-server", cmd)
                self.assertEqual(cmd[cmd.index("--add-dir") + 1], str(ws))
                plugin = json.loads((ws / ".agents/plugins/timesense/mcp_config.json").read_text())
                self.assertEqual(plugin["mcpServers"]["desk"]["env"]["HOME"], tmp)
                self.assertEqual(plugin["mcpServers"]["desk"]["timeoutSeconds"], MCP_TIMEOUT_SECONDS)
                cid = "a" * 36
                logs = home / ".gemini/antigravity-cli/brain" / cid / ".system_generated/logs"
                logs.mkdir(parents=True)
                (logs / "transcript_full.jsonl").write_text('{"type":"PLANNER_RESPONSE","model":"observed"}')
                steps = [
                    dict(event="step_update", step_update=dict(step_type="tool", step_index=i, state=state))
                    for i, state in [(1, "ACTIVE"), (1, "DONE"), (2, "ACTIVE"), (2, "ERROR")]
                ]
                usage = dict(input_tokens=40, cache_read_tokens=300, output_tokens=19, thinking_tokens=7)
                steps.append(dict(event="result", result=dict(status="SUCCESS", conversation_id=cid, usage=usage)))
                events.write_text("\n".join(map(json.dumps, steps)))
                (raw / "agy-gate.jsonl").write_text('{"event":"SessionStart"}')
                return 0, 1, False

            with patch("timesense.cli_adapters._launch", launch):
                result = run_antigravity(dict(cwd=root, raw_dir=raw, model="requested", prompt="",
                                              servers={"desk": {}}, tools={"desk": ["shell"]}, task_note=""))
            self.assertEqual(result["usage"], dict(input_tokens=340, cached_input_tokens=300, output_tokens=19))
            self.assertEqual(result["attested_models"], ["observed"])
            self.assertEqual(result["tool_calls"], 2)

    def test_antigravity_timeout_gate_and_quota(self):
        import io
        from timesense import cli_adapters, forecast

        with tempfile.TemporaryDirectory() as tmp, patch.dict(os.environ, AGY_BIN=sys.executable):
            root = Path(tmp)
            cases = [
                ("bare_429", "WARN http 429 retried\n", True, "timeout"),
                ("quota_after_tool", "RESOURCE_EXHAUSTED\n", True, "quota"),
                ("missing_gate", "", False, "infrastructure"),
            ]
            for label, err_text, gate, expected in cases:
                raw = root / f"raw_{label}"
                def launch(ctx, cmd, env, events, stderr, err_text=err_text, gate=gate, raw=raw):
                    self.assertIn("--no-server", cmd)
                    events.write_text('{"event":"step_update","step_update":{"step_type":"tool","state":"DONE"}}\n')
                    stderr.write_text(err_text)
                    if gate:
                        (raw / "agy-gate.jsonl").write_text('{"event":"SessionStart"}\n')
                    return -9, 3000.0, True
                with self.subTest(label=label), patch("timesense.cli_adapters._launch", launch):
                    res = cli_adapters.run_antigravity(dict(cwd=root / f"w_{label}", raw_dir=raw, model="m",
                                                            effort="high", prompt="", servers={}, tools={}, task_note=""))
                self.assertEqual(res["status"], expected)

            spec = root / "gate_spec.json"
            gate_raw = root / "gate_raw"
            gate_raw.mkdir()
            spec.write_text(json.dumps({"raw_dir": str(gate_raw), "cwd": str(root), "brain": str(root / "brain"),
                                        "tools": {}, "note": "blind"}))
            for tool_name in ("update_focus", "read_file"):
                payload = json.dumps({"hookEventName": "PreToolUse", "toolCall": {"name": tool_name, "args": {}}})
                out = io.StringIO()
                with patch.object(sys, "stdin", io.StringIO(payload)), patch.object(sys, "stdout", out):
                    cli_adapters.agy_hook_gate(str(spec))
                self.assertEqual(json.loads(out.getvalue())["decision"], "deny")

            blind_rcpt = dict(status="completed", requested_model="m", observed_model="m", tool_calls=1,
                              prompt_sha256="x", note_sha256="y")
            with patch.object(forecast, "call", return_value=(blind_rcpt, '{"minutes": 5}')):
                with self.assertRaisesRegex(forecast.Unavailable, "tool"):
                    forecast.ask("neon", root / "blind_time", "p", ("minutes",))

    def test_claude_surfaces_secondary_model_symmetrically(self):
        from timesense import cli_adapters

        with tempfile.TemporaryDirectory() as tmp, patch.dict(os.environ, CLAUDE_BIN=sys.executable):
            root = Path(tmp)
            seen_cmds = []
            def launch(ctx, cmd, env, events, stderr):
                seen_cmds.append(cmd)
                evs = [
                    {"type": "system", "subtype": "init", "model": "claude-opus-5-5", "claude_code_version": "2.1",
                     "apiKeySource": "none"},
                    {"type": "assistant", "message": {"model": "claude-opus-5-5", "content": []}},
                    {"type": "assistant", "message": {"model": "claude-haiku-4-5", "content": []}},
                    {"type": "result", "subtype": "success", "is_error": False, "result": "ok",
                     "usage": {"input_tokens": 10, "output_tokens": 5}},
                ]
                events.write_text("\n".join(map(json.dumps, evs)) + "\n")
                stderr.write_text("")
                return 0, 1.0, False
            with patch("timesense.cli_adapters._launch", launch):
                blind = cli_adapters.run_claude(dict(cwd=root / "c1", raw_dir=root / "c1r", model="claude-opus-5-5",
                                                     effort="high", prompt="", servers={}, tools={}, task_note=""))
                with_mcp = cli_adapters.run_claude(dict(cwd=root / "c2", raw_dir=root / "c2r", model="claude-opus-5-5",
                                                        effort="high", prompt="",
                                                        servers={"desk": {"command": "x", "args": []}},
                                                        tools={"desk": ["shell"]}, task_note=""))
            self.assertNotIn("--safe-mode", seen_cmds[0])
            self.assertNotIn("--safe-mode", seen_cmds[1])
            self.assertEqual(blind["observed_model"], "claude-haiku-4-5")
            self.assertEqual(with_mcp["observed_model"], "claude-haiku-4-5")

    def test_opencode_timeout_truncation_and_quota(self):
        from timesense import cli_adapters

        with tempfile.TemporaryDirectory() as tmp, patch.dict(os.environ, OPENCODE_BIN=sys.executable):
            root = Path(tmp)
            for label, err_text, expected in (
                    ("bare_429", "elapsed 429 ms\n", "timeout"),
                    ("quota_after_tool", "usage limit reached\n", "quota")):
                cwd = root / label
                cwd.mkdir()
                def launch(ctx, cmd, env, events, stderr, err_text=err_text):
                    events.write_text('{"type":"tool_use","part":{"tool":"desk_shell","state":{"status":"completed"}}}\n'
                                      '{"type":"text","part":{"text":"cut-mid-line')
                    stderr.write_text(err_text)
                    return -9, 3000.0, True
                with self.subTest(label=label), patch("timesense.cli_adapters._launch", launch):
                    res = cli_adapters.run_opencode(dict(cwd=cwd, raw_dir=root / f"r_{label}",
                                                         model="opencode-go/deepseek-v4.1-flash", effort="high",
                                                         prompt="", servers={"desk": {"command": "x", "args": []}},
                                                         tools={"desk": ["shell"]}, task_note=""))
                self.assertEqual(res["status"], expected)

    def test_desk_logs_final_100ms_and_never_forces_orbstack(self):
        import runpy
        from mcp.server.mcpserver import MCPServer
        from timesense import desk

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "clock.json").write_text(json.dumps([0.0, 3000.0]))
            with patch.multiple(desk, log_dir=root, docker="docker", container="cid", create=True), \
                    patch.object(desk.time, "monotonic", return_value=2999.95):
                reply = desk.shell("echo hi")
            self.assertIn("Session has ended.", reply)
            logged = [json.loads(line) for line in (root / "events.jsonl").read_text().splitlines()]
            self.assertEqual(len(logged), 2)
            self.assertEqual(logged[1]["code"], 124)

            orb = root / ".orbstack/run/docker.sock"
            orb.parent.mkdir(parents=True)
            orb.touch()
            seen = {}
            env = {k: v for k, v in os.environ.items() if k not in ("DOCKER_HOST", "DOCKER_CONTEXT")}
            env["HOME"] = str(root)
            with (patch.dict(os.environ, env, clear=True),
                  patch.object(sys, "path", [str(Path(desk.__file__).parent), *sys.path]),
                  patch.object(sys, "argv", [desk.__file__, "cid", str(root), "docker"]),
                  patch.object(MCPServer, "run", lambda self: seen.setdefault("host", os.environ.get("DOCKER_HOST")))):
                runpy.run_path(desk.__file__, run_name="__main__")
            self.assertIsNone(seen["host"])
