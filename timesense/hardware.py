"""Procedurally detect host hardware, container runtime and emulation at trial start."""

import json
import os
import platform
import re
import subprocess
import sys
from pathlib import Path

from timesense.benchmarks.cases import CPU, MEMORY

PROBE_TIMEOUT = 5
ROSETTA = "Apple Rosetta 2 (RosettaLinux) x86-64 binary translation"
QEMU = "QEMU user-mode (qemu-x86_64) software emulation"


def _run(args, timeout=PROBE_TIMEOUT):
    try:
        proc = subprocess.run(args, capture_output=True, text=True, timeout=timeout)
        return proc.stdout.strip() if proc.returncode == 0 else None
    except (OSError, subprocess.SubprocessError):
        return None


def _sysctl(key):
    return _run(["sysctl", "-n", key])


def _int_or_none(value):
    try:
        parsed = int(value)
        return parsed if parsed > 0 else None
    except (TypeError, ValueError):
        return None


def _linux_cpu_model():
    try:
        for line in Path("/proc/cpuinfo").read_text(errors="replace").splitlines():
            if line.lower().startswith("model name") and ":" in line:
                model = line.split(":", 1)[1].strip()
                if model:
                    return model
    except OSError:
        pass
    return None


def _linux_memory_gib():
    try:
        for line in Path("/proc/meminfo").read_text(errors="replace").splitlines():
            if line.startswith("MemTotal:"):
                parts = line.split()
                if len(parts) >= 2:
                    kb = int(parts[1])
                    return max(1, round(kb / (1024 * 1024)))
    except (OSError, ValueError):
        pass
    return None


def _linux_os_name():
    try:
        for line in Path("/etc/os-release").read_text(errors="replace").splitlines():
            if line.startswith("PRETTY_NAME="):
                return line.split("=", 1)[1].strip().strip('"')
    except OSError:
        pass
    return f"Linux {platform.release()}"


def _host_info():
    arch = platform.machine() or "unknown"
    cpus = os.cpu_count()
    info = {"host_arch": arch}
    if cpus:
        info["host_cpus"] = cpus

    if sys.platform == "darwin":
        mac_ver = platform.mac_ver()[0]
        info["host_os"] = f"macOS {mac_ver}" if mac_ver else "macOS"
        cpu = _sysctl("machdep.cpu.brand_string")
        if cpu:
            info["host_cpu"] = cpu
        perf = _int_or_none(_sysctl("hw.perflevel0.logicalcpu"))
        eff = _int_or_none(_sysctl("hw.perflevel1.logicalcpu"))
        if perf and eff:
            info["host_perf_cpus"] = perf
            info["host_eff_cpus"] = eff
        mem_bytes = _int_or_none(_sysctl("hw.memsize"))
        if mem_bytes:
            info["host_memory_gib"] = max(1, round(mem_bytes / (1024**3)))
    elif sys.platform.startswith("linux"):
        info["host_os"] = _linux_os_name()
        cpu = _linux_cpu_model() or platform.processor()
        if cpu:
            info["host_cpu"] = cpu
        mem_gib = _linux_memory_gib()
        if mem_gib:
            info["host_memory_gib"] = mem_gib
    else:
        info["host_os"] = f"{platform.system()} {platform.release()}".strip()
        cpu = platform.processor()
        if cpu:
            info["host_cpu"] = cpu
    return info


def _docker_info():
    raw = _run(["docker", "info", "--format", "{{json .}}"])
    if not raw:
        return None
    try:
        data = json.loads(raw)
    except ValueError:
        return None
    if not isinstance(data, dict) or data.get("ServerErrors") or not data.get("Architecture"):
        return None
    return data


def _docker_endpoint():
    return (os.environ.get("DOCKER_HOST", "").strip()
            or _run(["docker", "context", "inspect", "--format", "{{.Endpoints.docker.Host}}"])
            or "")


def _is_remote_endpoint(endpoint):
    return endpoint.lower().startswith(("ssh://", "tcp://", "http://", "https://"))


def _colima_profile(endpoint=None):
    host = _docker_endpoint() if endpoint is None else endpoint
    match = re.search(r"/\.colima/([^/]+)/docker\.sock", host)
    return match.group(1) if match else "default"


def _binfmt_emulation(names):
    if "rosetta" in names:
        return ROSETTA
    if "qemu-x86_64" in names:
        return QEMU


def _colima_emulation(endpoint=None):
    profile = _colima_profile(endpoint)
    handlers = _run(["colima", "ssh", "-p", profile, "--", "ls", "/proc/sys/fs/binfmt_misc"], timeout=3)
    if emulation := _binfmt_emulation((handlers or "").split()):
        return emulation
    config = Path.home() / ".colima" / profile / "colima.yaml"
    try:
        text = config.read_text(errors="replace")
        if re.search(r"(?m)^\s*rosetta\s*:\s*true\b", text):
            return ROSETTA
        if re.search(r"(?m)^\s*rosetta\s*:\s*false\b", text):
            return QEMU
    except OSError:
        pass
    return "x86-64 emulation on arm64"


def _detect_emulation(host_arch, docker, endpoint=None):
    arch = (docker or {}).get("Architecture") or host_arch
    if arch in ("x86_64", "amd64"):
        if host_arch in ("aarch64", "arm64"):
            endpoint = _docker_endpoint() if endpoint is None else endpoint
            if not _is_remote_endpoint(endpoint):
                return "x86-64 VM emulation on arm64"
        return "native x86-64 execution (no emulation)"
    if arch in ("aarch64", "arm64"):
        endpoint = _docker_endpoint() if endpoint is None else endpoint
        if not _is_remote_endpoint(endpoint):
            name = ((docker or {}).get("Name") or "").lower()
            if "colima" in name or "colima" in endpoint.lower():
                return _colima_emulation(endpoint)
            binfmt = Path("/proc/sys/fs/binfmt_misc")
            if sys.platform.startswith("linux") and binfmt.is_dir():
                try:
                    if emulation := _binfmt_emulation({p.name for p in binfmt.iterdir()}):
                        return emulation
                except OSError:
                    pass
        return "x86-64 emulation on arm64"
    return f"linux/amd64 container on {arch}"


def _docker_runtime_label(docker, endpoint=""):
    if not docker or _is_remote_endpoint(endpoint):
        return None
    name = (docker.get("Name") or "").strip()
    os_name = (docker.get("OperatingSystem") or "").strip()
    lower = f"{name} {os_name}".lower()
    if "colima" in lower:
        return "Colima"
    if "orbstack" in lower:
        return "OrbStack"
    if "docker desktop" in lower:
        return "Docker Desktop"
    if sys.platform == "darwin":
        return "Docker"
    return None


def detect_hardware():
    """Capture a JSON-serializable hardware and container-runtime snapshot at trial start."""
    docker = _docker_info()
    endpoint = _docker_endpoint() if docker else ""
    remote = bool(docker) and _is_remote_endpoint(endpoint)
    hw = {"host_arch": docker["Architecture"]} if remote else _host_info()
    if docker:
        runtime = _docker_runtime_label(docker, endpoint)
        if runtime:
            hw["docker_runtime"] = runtime
        if docker.get("Architecture"):
            hw["docker_arch"] = docker["Architecture"]
        if docker.get("OperatingSystem"):
            hw["docker_os"] = docker["OperatingSystem"]
        ncpu = _int_or_none(docker.get("NCPU"))
        if ncpu:
            hw["docker_cpus"] = ncpu
        mem = _int_or_none(docker.get("MemTotal"))
        if mem:
            hw["docker_memory_gib"] = max(1, round(mem / (1024**3)))
        if remote:
            for src, dst in (("docker_os", "host_os"), ("docker_cpus", "host_cpus"),
                             ("docker_memory_gib", "host_memory_gib")):
                if src in hw:
                    hw[dst] = hw[src]
    hw["emulation"] = _detect_emulation(hw["host_arch"], docker, endpoint=endpoint)
    hw["container_platform"] = "linux/amd64"
    hw["container_cpus"] = CPU
    hw["container_memory_mib"] = MEMORY
    return hw


def _article(noun):
    return "an" if noun[:1].lower() in "aeiou" else "a"


def format_hardware(hw):
    """Deterministically describe a sealed hardware snapshot for forecast system prompts."""
    cpu = hw.get("host_cpu") or f"{hw.get('host_arch', 'unknown')} host"
    host_details = []
    if hw.get("host_arch"):
        host_details.append(hw["host_arch"])
    if hw.get("host_cpus"):
        cpu_str = f"{hw['host_cpus']} logical CPUs"
        if hw.get("host_perf_cpus") and hw.get("host_eff_cpus"):
            cpu_str += f" [{hw['host_perf_cpus']} performance + {hw['host_eff_cpus']} efficiency]"
        host_details.append(cpu_str)
    if hw.get("host_memory_gib"):
        mem_kind = "unified RAM" if str(cpu).startswith("Apple ") else "RAM"
        host_details.append(f"{hw['host_memory_gib']} GiB {mem_kind}")
    if hw.get("host_os"):
        host_details.append(hw["host_os"])

    parts = [f"host is {_article(cpu)} {cpu}" + (f" ({', '.join(host_details)})" if host_details else "")]

    if hw.get("docker_runtime"):
        vm_arch = f" {hw['docker_arch']}" if hw.get("docker_arch") else ""
        vm_specs = []
        if hw.get("docker_cpus"):
            vm_specs.append(f"{hw['docker_cpus']} vCPUs")
        if hw.get("docker_memory_gib"):
            vm_specs.append(f"{hw['docker_memory_gib']} GiB RAM")
        vm_desc = f"running a {hw['docker_runtime']} Linux{vm_arch} VM"
        if vm_specs:
            vm_desc += f" ({', '.join(vm_specs)})"
        parts.append(vm_desc)

    platform_name = hw.get("container_platform", "linux/amd64")
    c_cpus = hw.get("container_cpus", CPU)
    c_mem = hw.get("container_memory_mib", MEMORY)
    container = f"executing an offline {platform_name} Docker container capped at {c_cpus} CPUs and {c_mem} MiB RAM"
    if hw.get("emulation"):
        container += f" under {hw['emulation']}"
    parts.append(container)
    return " ".join(parts)
