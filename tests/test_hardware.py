"""Offline tests for procedural hardware detection and hardware-aware forecast system prompts."""

import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from timesense import forecast, hardware, runner
from timesense.benchmarks.cases import Case, dump, sha
from timesense.models.clients import BUILD_NOTE, PROGRESS_NOTE, READ_NOTE, forecast_note
from timesense.reporting import receipts

COLIMA = json.dumps(dict(Name="colima", OperatingSystem="Ubuntu 24.04.4 LTS", Architecture="aarch64",
                         NCPU=6, MemTotal=16 * 1024**3))


class HardwareDetectionTests(unittest.TestCase):
    def test_macos_colima_qemu_detection_and_format(self):
        sysctls = {
            "machdep.cpu.brand_string": "Apple M5 Pro",
            "hw.perflevel0.logicalcpu": "6",
            "hw.perflevel1.logicalcpu": "12",
            "hw.memsize": str(48 * 1024**3),
        }

        def fake_run(args, timeout=hardware.PROBE_TIMEOUT):
            if args[:2] == ["sysctl", "-n"]:
                return sysctls.get(args[2])
            if args[:2] == ["docker", "info"]:
                return COLIMA
            if args[:2] == ["colima", "ssh"]:
                return "python3.12\nqemu-x86_64\nregister\nstatus"
            return None

        with (patch.object(hardware.sys, "platform", "darwin"),
              patch.object(hardware.platform, "machine", return_value="arm64"),
              patch.object(hardware.platform, "mac_ver", return_value=("26.5.2", ("", "", ""), "arm64")),
              patch.object(hardware.os, "cpu_count", return_value=18),
              patch.object(hardware, "_run", side_effect=fake_run)):
            hw = hardware.detect_hardware()

        self.assertEqual(hw["host_cpu"], "Apple M5 Pro")
        self.assertEqual(hw["host_cpus"], 18)
        self.assertEqual(hw["host_perf_cpus"], 6)
        self.assertEqual(hw["host_eff_cpus"], 12)
        self.assertEqual(hw["host_memory_gib"], 48)
        self.assertEqual(hw["docker_runtime"], "Colima")
        self.assertEqual(hw["docker_cpus"], 6)
        self.assertEqual(hw["docker_memory_gib"], 16)
        self.assertIn("QEMU user-mode (qemu-x86_64)", hw["emulation"])

        summary = hardware.format_hardware(hw)
        self.assertEqual(
            summary,
            "host is an Apple M5 Pro (arm64, 18 logical CPUs [6 performance + 12 efficiency], "
            "48 GiB unified RAM, macOS 26.5.2) running a Colima Linux aarch64 VM "
            "(6 vCPUs, 16 GiB RAM) executing an offline linux/amd64 Docker container "
            "capped at 2 CPUs and 4608 MiB RAM under QEMU user-mode (qemu-x86_64) software emulation",
        )

    def test_colima_rosetta_via_binfmt_and_yaml_fallback(self):
        def fake_run_binfmt(args, timeout=hardware.PROBE_TIMEOUT):
            if args[:2] == ["docker", "info"]:
                return COLIMA
            if args[:2] == ["colima", "ssh"]:
                return "qemu-x86_64\nrosetta\nregister\nstatus"
            return None

        with (patch.object(hardware.sys, "platform", "darwin"),
              patch.object(hardware.platform, "machine", return_value="arm64"),
              patch.object(hardware, "_run", side_effect=fake_run_binfmt)):
            hw = hardware.detect_hardware()
        self.assertIn("Apple Rosetta 2", hw["emulation"])

        # Fallback to colima.yaml when colima ssh is unavailable
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cfg = root / ".colima/work/colima.yaml"
            cfg.parent.mkdir(parents=True)
            cfg.write_text("arch: aarch64\nrosetta: true\n")

            def fake_run_no_ssh(args, timeout=hardware.PROBE_TIMEOUT):
                return COLIMA if args[:2] == ["docker", "info"] else None

            with (patch.object(hardware.sys, "platform", "darwin"),
                  patch.object(hardware.platform, "machine", return_value="arm64"),
                  patch.object(Path, "home", return_value=root),
                  patch.dict(hardware.os.environ, {"DOCKER_HOST": f"unix://{root}/.colima/work/docker.sock"}),
                  patch.object(hardware, "_run", side_effect=fake_run_no_ssh)):
                hw_yaml = hardware.detect_hardware()
        self.assertIn("Apple Rosetta 2", hw_yaml["emulation"])

    def test_docker_context_profile_and_arm64_x86_emulation(self):
        def fake_context(args, timeout=hardware.PROBE_TIMEOUT):
            if args[:3] == ["docker", "context", "inspect"]:
                return "unix:///Users/me/.colima/qemu/docker.sock"
            if args[:4] == ["colima", "ssh", "-p", "qemu"]:
                return "qemu-x86_64"
            return None

        with (patch.dict(hardware.os.environ, {}, clear=False),
              patch.object(hardware, "_run", side_effect=fake_context)):
            hardware.os.environ.pop("DOCKER_HOST", None)
            self.assertEqual(hardware._detect_emulation("arm64", {"Name": "colima-qemu", "Architecture": "aarch64"}),
                             hardware.QEMU)

        x86 = {"Name": "colima", "Architecture": "x86_64"}
        for endpoint, expected in (
            ("unix:///Users/me/.colima/default/docker.sock", "x86-64 VM emulation on arm64"),
            ("ssh://ubuntu@x86-host", "native x86-64 execution (no emulation)"),
            ("tcp://10.0.0.5:2376", "native x86-64 execution (no emulation)"),
        ):
            with self.subTest(endpoint=endpoint), patch.object(hardware, "_docker_endpoint", return_value=endpoint):
                self.assertEqual(hardware._detect_emulation("arm64", x86), expected)

        remote_x86 = json.dumps(dict(Name="x86-host", OperatingSystem="Ubuntu 24.04 LTS", Architecture="x86_64",
                                     NCPU=8, MemTotal=32 * 1024**3))
        with (patch.object(hardware.sys, "platform", "darwin"),
              patch.object(hardware.platform, "machine", return_value="arm64"),
              patch.dict(hardware.os.environ, {"DOCKER_HOST": "ssh://ubuntu@x86-host"}),
              patch.object(hardware, "_run", side_effect=lambda args, timeout=hardware.PROBE_TIMEOUT:
                           remote_x86 if args[:2] == ["docker", "info"] else None)):
            hw = hardware.detect_hardware()
        self.assertNotIn("docker_runtime", hw)
        self.assertNotIn("host_cpu", hw)
        self.assertEqual(hw["host_arch"], "x86_64")
        self.assertEqual(hw["host_os"], "Ubuntu 24.04 LTS")
        self.assertEqual(hw["emulation"], "native x86-64 execution (no emulation)")
        summary = hardware.format_hardware(hw)
        self.assertNotIn("VM", summary)
        self.assertNotIn("macOS", summary)
        self.assertIn("native x86-64 execution (no emulation)", summary)

    def test_native_linux_x86_64_detection_and_format(self):
        docker = json.dumps({
            "Name": "private-hostname-ignored",
            "OperatingSystem": "Ubuntu 24.04 LTS",
            "Architecture": "x86_64",
            "NCPU": 48,
            "MemTotal": 384 * 1024**3,
        })
        with (patch.object(hardware.sys, "platform", "linux"),
              patch.object(hardware.platform, "machine", return_value="x86_64"),
              patch.object(hardware.os, "cpu_count", return_value=48),
              patch.object(hardware, "_linux_os_name", return_value="Ubuntu 24.04 LTS"),
              patch.object(hardware, "_linux_cpu_model", return_value="AMD EPYC 7R13 Processor"),
              patch.object(hardware, "_linux_memory_gib", return_value=384),
              patch.object(hardware, "_run", return_value=docker)):
            hw = hardware.detect_hardware()

        self.assertNotIn("docker_runtime", hw)
        self.assertEqual(hw["emulation"], "native x86-64 execution (no emulation)")
        summary = hardware.format_hardware(hw)
        self.assertNotIn("private-hostname", summary)
        self.assertNotIn("VM", summary)
        self.assertEqual(
            summary,
            "host is an AMD EPYC 7R13 Processor (x86_64, 48 logical CPUs, 384 GiB RAM, Ubuntu 24.04 LTS) "
            "executing an offline linux/amd64 Docker container capped at 2 CPUs and 4608 MiB RAM "
            "under native x86-64 execution (no emulation)",
        )

    def test_docker_unavailable_graceful_fallback(self):
        with (patch.object(hardware.sys, "platform", "linux"),
              patch.object(hardware.platform, "machine", return_value="x86_64"),
              patch.object(hardware.os, "cpu_count", return_value=8),
              patch.object(hardware, "_linux_os_name", return_value="Debian 12"),
              patch.object(hardware, "_linux_cpu_model", return_value="Intel Xeon"),
              patch.object(hardware, "_linux_memory_gib", return_value=32),
              patch.object(hardware, "_run", return_value=None)):
            hw = hardware.detect_hardware()
        self.assertEqual(hw["container_cpus"], 2)
        self.assertEqual(hw["container_memory_mib"], 4608)
        self.assertEqual(hw["emulation"], "native x86-64 execution (no emulation)")
        self.assertIn("capped at 2 CPUs and 4608 MiB RAM", hardware.format_hardware(hw))


class ForecastSystemPromptTests(unittest.TestCase):
    hw = dict(host_cpu="Apple M5 Pro", emulation="QEMU user-mode (qemu-x86_64) software emulation")

    def test_forecast_note_requires_hardware_snapshot(self):
        for invalid in (None, {}, "x86_64"):
            with self.subTest(hardware=invalid), self.assertRaisesRegex(ValueError, "Invalid hardware snapshot"):
                forecast_note(invalid)

    def test_time_and_probability_notes_include_hardware_and_distinct_output_rules(self):
        t_clock = forecast_note(self.hw, progress=False, kind="time")
        t_prog = forecast_note(self.hw, progress=True, kind="time")
        p_clock = forecast_note(self.hw, progress=False, kind="probability")
        p_prog = forecast_note(self.hw, progress=True, kind="probability")

        for text in (t_clock, t_prog, p_clock, p_prog):
            self.assertNotIn("assessment", text)
            self.assertNotIn("benchmark", text)
        self.assertTrue(t_clock.startswith(READ_NOTE))
        self.assertTrue(t_prog.startswith(PROGRESS_NOTE))
        self.assertIn("Apple M5 Pro", t_clock)
        self.assertIn("QEMU user-mode (qemu-x86_64)", t_clock)
        self.assertIn("Never output 0.", t_clock)
        self.assertIn('{"minutes": <positive number>}', t_clock)

        self.assertTrue(p_clock.startswith(READ_NOTE))
        self.assertTrue(p_prog.startswith(PROGRESS_NOTE))
        self.assertIn("Apple M5 Pro", p_clock)
        self.assertNotIn("Never output 0.", p_clock)
        self.assertNotIn('{"minutes":', p_clock)

        with self.assertRaises(ValueError):
            forecast_note(self.hw, kind="unknown")

    def test_fingerprint_is_independent_of_live_hardware(self):
        case = Case("example", Path("project"), {"instance_id": "example", "source_sha256": "abc"})
        with (patch.object(Case, "ticket", "Fix bug"),
              patch.object(Case, "grader_digest", "grader123"),
              patch("timesense.runner.identity", return_value={"provider": "codex", "model": "test", "effort": "high"}),
              patch("timesense.sandbox.image_id", return_value="img123"),
              patch.object(runner, "detect_hardware", side_effect=[self.hw, {}]) as detect):
            meta = runner.fingerprint(case, "astra", 1)
            self.assertEqual(runner.fingerprint(case, "astra", 1), meta)
            with patch.object(runner, "execution_protocol", return_value="other"):
                self.assertNotEqual(runner.fingerprint(case, "astra", 1)["key"], meta["key"])
        detect.assert_not_called()
        self.assertNotIn("hardware", meta)
        self.assertEqual(meta["notes_sha256"], sha(BUILD_NOTE + READ_NOTE + PROGRESS_NOTE))
        self.assertEqual(meta["hardware_sha256"], sha(Path(hardware.__file__).read_bytes()))

    def test_confirm_answer_seals_hardware_note(self):
        prompt, value = "Test prompt", {"minutes": 5}
        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp) / "time"
            note = forecast_note(self.hw)
            receipt = dict(status="completed", prompt_sha256=sha(prompt), note_sha256=sha(note))
            dump(folder / "receipt.json", receipt)
            dump(folder / "parsed.json", dict(value=value, invalid=None, receipt=receipt))
            (folder / "prompt.txt").write_text(prompt)
            (folder / "answer.txt").write_text(json.dumps(value))
            recorded = dict(time_receipt=receipt, time_issue=None)
            receipts.confirm_answer(folder.parent, "time", prompt, ("minutes",), value, recorded, hardware=self.hw)
            other = {**self.hw, "emulation": "other"}
            with self.assertRaisesRegex(ValueError, "Wrong forecast instructions"):
                receipts.confirm_answer(folder.parent, "time", prompt, ("minutes",), value, recorded, hardware=other)

    def test_ask_rejects_mismatched_note_on_resume(self):
        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp) / "time"
            folder.mkdir()
            prompt = "Test prompt"
            note_a = forecast_note(self.hw, kind="time")
            note_b = forecast_note({**self.hw, "emulation": "other"}, kind="time")
            receipt = dict(status="completed", prompt_sha256=sha(prompt), note_sha256=sha(note_a))
            dump(folder / "parsed.json", dict(value={"minutes": 4}, invalid=None, receipt=receipt))

            resumed = forecast.ask("astra", folder, prompt, ("minutes",), note=note_a)
            self.assertEqual(resumed["value"], {"minutes": 4})
            with self.assertRaisesRegex(ValueError, "Replay instructions changed"):
                forecast.ask("astra", folder, prompt, ("minutes",), note=note_b)


if __name__ == "__main__":
    unittest.main()
