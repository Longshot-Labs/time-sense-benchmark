"""Harbor-managed offline sandboxes, attestation, capture and separate verification."""

import asyncio
import fcntl
import json
import re
import shlex
import subprocess
from contextlib import contextmanager, suppress
from pathlib import Path
from secrets import token_hex

import harbor
import toml
from harbor.agents.base import BaseAgent
from harbor.models.trial.config import AgentConfig, TaskConfig, TrialConfig
from harbor.models.trial.error_policy import ErrorPolicyOverride
from harbor.trial.trial import Trial

from timesense.benchmarks import catalog
from timesense.benchmarks.cases import CPU, MEMORY, dump, sha
from timesense.benchmarks.grade import LIMIT
from timesense.forecast import CAP, Unavailable, request
from timesense.models.clients import output_hash

JOBS = catalog.WORKSPACE / "jobs/swe-bench-pro-v2"
PIDS = 512
LIFECYCLE_TIMEOUT = 120
# Docker copies the entire writable layer, including build caches, after the solver clock stops.
COMMIT_TIMEOUT = 10 * 60
REPO = "/work/repo"
USER = "1000:1000"

SKIP_GRADE = {name: ErrorPolicyOverride(should_grade=False)
              for name in ("Unavailable", "AgentFault", "AgentTimeoutError")}
VERIFIER_ERRORS = frozenset({
    "VerifierTimeoutError", "RewardFileNotFoundError", "RewardFileEmptyError",
    "VerifierOutputParseError", "AddTestsDirError", "DownloadVerifierDirError",
})


class AgentFault(RuntimeError):
    """Wrap unexpected Builder errors so Harbor skips verification and records a fault."""


@contextmanager
def worker_slot(*, shared=False):
    """Serialize runs, replays and image builds; allow parallel checks and grading."""
    with (Path.home() / ".timesense-worker.lock").open("a+") as lock:
        fcntl.flock(lock, fcntl.LOCK_SH if shared else fcntl.LOCK_EX)
        yield


def docker(*args, data=None, timeout=30):
    io = {"input": data} if data is not None else {"stdin": subprocess.DEVNULL}
    proc = subprocess.run(["docker", *args], **io, capture_output=True, timeout=timeout, check=False)
    if proc.returncode:
        raise RuntimeError(f"Docker {args[0]} exited {proc.returncode}: "
                           + proc.stderr.decode(errors="replace")[-500:])
    return proc.stdout


def inside(cid, *args, data=None, timeout=30):
    flags = ("-i",) if data is not None else ()
    return docker("exec", *flags, "-u", USER, "-w", REPO, cid,
                  "timeout", "-k", "2", f"{timeout:.3f}", *args,
                  data=data, timeout=timeout + 6)


def image_id(case):
    return docker("image", "inspect", "-f", "{{.Id}}", case.image).decode().strip()


def attest(cid, image):
    """Verify Docker isolation before running the checkout probe inside the container."""
    info = json.loads(docker("inspect", cid, timeout=LIFECYCLE_TIMEOUT))[0]
    host = info["HostConfig"]
    checks = {
        "offline": host["NetworkMode"] == "none",
        "no_mounts": not info["Mounts"],
        "no_caps": (not host["Privileged"] and "ALL" in (host["CapDrop"] or [])
                    and not (host.get("CapAdd") or [])),
        "no_escalation": any(opt in ("no-new-privileges", "no-new-privileges:true")
                             for opt in (host["SecurityOpt"] or [])),
        "pids": host.get("PidsLimit") == PIDS,
        "resources": host["NanoCpus"] == CPU * 10**9 and host["Memory"] == MEMORY * 2**20,
        "image_match": info["Image"] == image,
    }
    if not all(checks.values()):
        failed = ", ".join(name for name, ok in checks.items() if not ok)
        raise RuntimeError(f"Sandbox attestation failed: {failed}")
    probe = inside(cid, "sh", "-s", data=(catalog.SUITE / "attest.sh").read_bytes(),
                   timeout=LIFECYCLE_TIMEOUT).decode().strip()
    if not re.fullmatch(r"[0-9a-f]{40}", probe):
        raise RuntimeError("Invalid sandbox base commit")
    return dict(**checks, base=probe, image=image, cpus=CPU, memory_mib=MEMORY, uid=1000,
                single_commit=True, no_remotes=True, no_credential_variables=True)


# The extra byte lets the verifier distinguish an oversized patch from one at the limit.
CAPTURE = ("-c", (catalog.SUITE / "capture.sh").read_text(), "capture", str(LIMIT + 1))


def capture(cid, base, *, timeout=30):
    return inside(cid, "bash", *CAPTURE, base, timeout=timeout)


def freeze(cid, base):
    """Freeze the workspace before detached commands can change the patch during collection."""
    image = None
    docker("pause", cid)
    try:
        try:
            image = docker("commit", cid, timeout=COMMIT_TIMEOUT).decode().strip()
        finally:
            docker("unpause", cid)
        return docker(
            "run", "--rm", "--network=none", "--user", USER, "--workdir", REPO,
            "--cap-drop=ALL", "--security-opt=no-new-privileges", "--pids-limit", str(PIDS),
            "--cpus", str(CPU), "--memory", f"{MEMORY}m", "--entrypoint", "/bin/bash",
            image, *CAPTURE, base, timeout=LIFECYCLE_TIMEOUT)
    finally:
        if image:
            with suppress(RuntimeError, OSError, subprocess.SubprocessError):
                docker("image", "rm", image, timeout=LIFECYCLE_TIMEOUT)


def _write(root: Path, relative: str, data: bytes, mode=0o644):
    path = root / relative
    path.parent.mkdir(parents=True, exist_ok=True)
    current = path.parent
    while current != root:
        current.chmod(0o755)
        current = current.parent
    path.write_bytes(data)
    path.chmod(mode)


def _task_config(image, collect):
    # Reserve time for attestation and the final freeze outside the solver clock.
    verifier = {"environment_mode": "separate", "user": "1000", "timeout_sec": 1100}
    if collect:
        verifier["collect"] = [{
            "user": "1000", "timeout_sec": LIFECYCLE_TIMEOUT,
            "command": shlex.join(["bash", *CAPTURE, "--collect"]),
        }]
    return toml.dumps({
        "schema_version": "1.4",
        "agent": {"user": "1000", "timeout_sec": CAP + COMMIT_TIMEOUT + 4 * LIFECYCLE_TIMEOUT},
        "environment": {"docker_image": image, "cpus": CPU, "memory_mb": MEMORY},
        "verifier": verifier,
    }).encode()


def materialize(case, path: Path, *, solution: bytes | None = None, collect=True) -> Path:
    """Materialize a Harbor 1.4 task directory with explicit UID-1000-readable modes."""
    if solution is not None and collect:
        raise ValueError("Solutions copy directly to verifier artifacts and do not use collect")
    path.mkdir(parents=True, exist_ok=False)
    path.chmod(0o755)
    _write(path, "instruction.md", request(case).encode())
    _write(path, "task.toml", _task_config(case.image, collect))
    _write(path, "environment/docker-compose.yaml", (catalog.SUITE / "docker-compose.yaml").read_bytes())
    for name, data in case.verifier_files().items():
        _write(path, f"tests/{name}", data, 0o755 if name.endswith(".sh") else 0o644)
    if solution is not None:
        _write(path, "solution/submission.patch", solution)
        _write(path, "solution/solve.sh",
               b"#!/bin/sh\nset -eu\numask 022\ncp /solution/submission.patch /logs/artifacts/submission.patch\n",
               0o755)
    return path


class Builder(BaseAgent):
    """Run Time Sense's host-side CLI adapter and snapshot thread inside a Harbor trial."""

    def __init__(self, directory: str, **kwargs):
        self.directory = Path(directory)
        super().__init__(**kwargs)

    @staticmethod
    def name() -> str:
        return "time-sense"

    def version(self) -> str | None:
        return harbor.__version__

    async def setup(self, environment) -> None:
        pass

    async def run(self, instruction: str, environment, context) -> None:
        from timesense import runner

        try:
            meta = runner.read(self.directory / "trial.json")
            if sha(instruction) != meta["request_sha256"]:
                raise ValueError("Harbor instruction changed")
            short = (await environment.exec("hostname")).stdout.strip()
            cid = docker("inspect", "-f", "{{.Id}}", short, timeout=LIFECYCLE_TIMEOUT).decode().strip()
            proof = attest(cid, meta["image"])
            proof["hardware_snapshot_sha256"] = output_hash(meta["hardware"])
            dump(self.directory / "sandbox.json", proof)
            patch = await asyncio.to_thread(
                runner.execute, instruction, meta["agent"], cid, proof["base"], self.directory
            )
            staged = self.logs_dir / "captured.patch"
            staged.write_bytes(patch)
            staged.chmod(0o644)
            await environment.upload_file(staged, "/logs/artifacts/submission.patch")
        except Unavailable:
            raise
        except Exception as exc:
            raise AgentFault(f"{type(exc).__name__}: {exc}") from exc


async def _run_trial(cfg: TrialConfig):
    return await (await Trial.create(cfg)).run()


def trial(case, root: Path, agent: str, *, image=None, solution: bytes | None = None,
          collect=True, allow_ungraded=False, **kwargs) -> tuple[bytes, dict | None]:
    """Run one Harbor trial with separate verification and cross-check every artifact hash."""
    resolved = image_id(case)
    if image and resolved != image:
        raise ValueError(f"Image tag {case.image} moved")
    root.mkdir(parents=True, exist_ok=True)
    label = agent.rsplit(":", 1)[-1].lower()
    # Harbor names Docker Compose projects after trial_name across all roots/checkouts.
    name = f"{case.name}-{label}-{token_hex(8)}"
    task = materialize(case, root / f"{name}-task", solution=solution, collect=collect)
    agent_cfg = (AgentConfig(import_path=agent, kwargs=kwargs) if ":" in agent
                 else AgentConfig(name=agent, kwargs=kwargs))
    cfg = TrialConfig(task=TaskConfig(path=task), trials_dir=root, trial_name=name,
                      agent=agent_cfg, override_error_policy=SKIP_GRADE)
    result = asyncio.run(_run_trial(cfg))
    out = root / name
    artifact = out / "artifacts/logs/artifacts/submission.patch"
    exc = result.exception_info
    if exc is not None:
        if exc.exception_type == "Unavailable":
            raise Unavailable(exc.exception_message)
        if allow_ungraded and exc.exception_type in VERIFIER_ERRORS and artifact.is_file():
            return artifact.read_bytes(), None
        raise RuntimeError(f"Harbor {exc.exception_type}: {exc.exception_message}")
    if result.verifier_environment_mode != "separate":
        raise RuntimeError(f"Expected separate verifier, got {result.verifier_environment_mode!r}")
    patch = artifact.read_bytes()
    verdict = json.loads((out / "verifier/verdict.json").read_text())
    rewards = (result.verifier_result.rewards if result.verifier_result else None) or {}
    if verdict.get("patch_sha256") != sha(patch) or rewards.get("reward") != int(verdict["passed"]):
        raise ValueError("Harbor artifact, verifier and reward disagree")
    verdict = dict(**verdict, image=resolved, grader=case.grader_digest)
    if result.task_checksum:
        verdict["harbor_checksum"] = result.task_checksum
    return patch, verdict


@worker_slot(shared=True)
def verify(case, patch: bytes, image=None):
    """Grade exact patch bytes inside a Harbor separate verifier container."""
    captured, verdict = trial(case, JOBS / "grade" / case.name, "oracle",
                              image=image, solution=patch, collect=False)
    if sha(captured) != sha(patch):
        raise ValueError("Harbor artifact transfer changed patch")
    return verdict


@worker_slot(shared=True)
def check(case, image=None, *, reuse=False):
    """Require Harbor nop and oracle controls on this exact offline image before buying forecasts."""
    if image is None:
        image = image_id(case)
    path = JOBS / "controls" / (case.name + ".json")
    proof = dict(image=image, grader=case.grader_digest, source=case.spec["source_sha256"],
                 empty=False, reference=True)
    if reuse and path.exists() and json.loads(path.read_text()) == proof:
        return proof
    root = JOBS / "controls" / case.name
    _, empty = trial(case, root, "nop", image=image, collect=True)
    if empty["passed"] or empty["failed_at"] != "behavior":
        raise ValueError("Empty control did not fail tests")
    _, ref = trial(case, root, "oracle", image=image, solution=case.reference(), collect=False)
    if not ref["passed"]:
        raise ValueError("Reference control failed offline")
    dump(path, proof)
    return proof
