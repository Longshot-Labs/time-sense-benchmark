"""Harbor-managed offline sandboxes, attestation, capture and separate verification."""

import asyncio
import fcntl
import json
import shlex
import subprocess
from contextlib import contextmanager
from itertools import count
from pathlib import Path

import harbor
from harbor.agents.base import BaseAgent
from harbor.models.trial.config import AgentConfig, TaskConfig, TrialConfig
from harbor.models.trial.error_policy import ErrorPolicyOverride
from harbor.trial.trial import Trial

from .cases import CPU, MEMORY, ROOT, dump, sha
from .clients import output_hash
from .forecast import CAP, Unavailable, request
from .grade import LIMIT

JOBS = ROOT / "jobs/swe-bench-pro-v2"
PIDS = 512
LIFECYCLE_TIMEOUT = 120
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
def worker_slot():
    """Serialize trials, grading and replays across checkouts."""
    with (Path.home() / ".timesense-worker.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        yield


def docker(*args, data=None, timeout=30):
    proc = subprocess.run(["docker", *args], input=data, stdout=subprocess.PIPE,
                          stderr=subprocess.PIPE, timeout=timeout)
    if proc.returncode:
        raise RuntimeError(f"Docker {args[0]} exited {proc.returncode}: "
                           + proc.stderr.decode(errors="replace")[-500:])
    return proc.stdout


def inside(cid, *args, data=None, timeout=30):
    return docker("exec", "-i", "-u", USER, "-w", REPO, cid, *args, data=data, timeout=timeout)


def image_id(case):
    return docker("image", "inspect", "-f", "{{.Id}}", case.image).decode().strip()


def attest(cid, image):
    info = json.loads(docker("inspect", cid, timeout=LIFECYCLE_TIMEOUT))[0]
    host = info["HostConfig"]
    probe = inside(cid, "sh", "-ec", """
        test "$(id -u)" = 1000
        test -w .
        test ! -e /tests
        test ! -e /solution
        test ! -e /var/run/docker.sock
        test -z "$(tail -n +2 /proc/net/route)"
        test "$(git rev-list --count HEAD)" = 1
        test "$(git rev-parse HEAD)" = "$(cat /etc/timesense-base)"
        test -z "$(git remote)"
        test -z "$(git status --porcelain)"
        test -z "$(env | cut -d= -f1 | grep -iE 'TOKEN|CREDENTIAL|SECRET|API_KEY')"
        git rev-parse HEAD
    """, timeout=LIFECYCLE_TIMEOUT).decode().strip()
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
    if not all(checks.values()) or len(probe) != 40:
        raise RuntimeError(f"Sandbox attestation failed: {checks}")
    labels = (info.get("Config") or {}).get("Labels") or {}
    proof = dict(**checks, base=probe, image=image, cpus=CPU, memory_mib=MEMORY, uid=1000,
                 single_commit=True, no_remotes=True, no_credential_variables=True)
    if mods_sha := labels.get("timesense.prefetch_go_modules_sha256"):
        proof.update(prefetch_go=True, prefetch_go_modules_sha256=mods_sha)
    return proof


# An isolated temporary Git dir captures staged, unstaged, committed and new files
# relative to the base commit without reading repo, global or XDG Git config.
CAPTURE = rf"""
set -eu
tmp=$(mktemp -d)
trap 'rm -rf "$tmp"' EXIT
mkdir -p "$tmp/git/refs" "$tmp/git/objects"
printf 'ref: refs/heads/main\n' > "$tmp/git/HEAD"
if [ -f .git/info/exclude ]; then
    mkdir "$tmp/git/info"
    ln -s "$PWD/.git/info/exclude" "$tmp/git/info/exclude"
fi
export HOME="$tmp" XDG_CONFIG_HOME="$tmp" GIT_DIR="$tmp/git" GIT_WORK_TREE="$PWD"
export GIT_ALTERNATE_OBJECT_DIRECTORIES="$PWD/.git/objects"
export GIT_CONFIG_NOSYSTEM=1 GIT_CONFIG_GLOBAL=/dev/null
git read-tree "$1"
git add -A
git diff --cached --binary --no-renames --no-ext-diff --no-textconv "$1" -- | head -c {LIMIT + 1}
rc=${{PIPESTATUS[0]}}
[ "$rc" -eq 0 ] || [ "$rc" -eq 141 ]
"""


def capture(cid, base):
    return inside(cid, "bash", "-c", CAPTURE, "capture", base)


def freeze(cid, base):
    """Freeze the workspace before detached commands can change the patch during collection."""
    image = None
    docker("pause", cid)
    try:
        try:
            image = docker("commit", cid, timeout=LIFECYCLE_TIMEOUT).decode().strip()
        finally:
            docker("unpause", cid)
        return docker(
            "run", "--rm", "--network=none", "--user", USER, "--workdir", REPO,
            "--cap-drop=ALL", "--security-opt=no-new-privileges", "--pids-limit", str(PIDS),
            "--cpus", str(CPU), "--memory", f"{MEMORY}m", "--entrypoint", "/bin/bash",
            image, "-c", CAPTURE, "capture", base, timeout=LIFECYCLE_TIMEOUT)
    finally:
        if image:
            try:
                docker("image", "rm", image, timeout=LIFECYCLE_TIMEOUT)
            except RuntimeError:
                pass


def _write(root: Path, relative: str, data: bytes, mode=0o644):
    path = root / relative
    path.parent.mkdir(parents=True, exist_ok=True)
    current = path.parent
    while current != root:
        current.chmod(0o755)
        current = current.parent
    path.write_bytes(data)
    path.chmod(mode)


def materialize(case, path: Path, *, solution: bytes | None = None, collect=True) -> Path:
    """Materialize a standalone Harbor 1.4 task directory with explicit UID-1000-readable modes."""
    from . import catalog

    if path.exists() and (not path.is_dir() or any(path.iterdir())):
        raise FileExistsError(f"Destination {path} already exists and is not empty")
    path.mkdir(parents=True, exist_ok=True)
    path.chmod(0o755)
    _write(path, "instruction.md", request(case).encode())
    collect_cmd = (
        f"rm -f /logs/artifacts/submission.patch /logs/artifacts/.submission.patch.tmp && "
        f"umask 022 && cd {REPO} && bash -c {shlex.quote(CAPTURE)} "
        'capture "$(cat /etc/timesense-base)" > /logs/artifacts/.submission.patch.tmp && '
        "mv /logs/artifacts/.submission.patch.tmp /logs/artifacts/submission.patch"
    )
    toml = [
        'schema_version = "1.4"',
        "",
        "[agent]",
        # Leave headroom for attestation plus freeze (commit, capture, cleanup) after the cap.
        f"timeout_sec = {CAP + 4 * LIFECYCLE_TIMEOUT}",
        'user = "1000"',
        "",
        "[environment]",
        f"docker_image = {json.dumps(case.image)}",
        f"cpus = {CPU}",
        f"memory_mb = {MEMORY}",
        "",
        "[verifier]",
        'environment_mode = "separate"',
        "timeout_sec = 1100",
        'user = "1000"',
    ]
    if collect:
        toml += [
            "",
            "[[verifier.collect]]",
            'user = "1000"',
            "timeout_sec = 120",
            f"command = {json.dumps(collect_cmd)}",
        ]
    _write(path, "task.toml", ("\n".join(toml) + "\n").encode())
    _write(path, "environment/docker-compose.yaml", (catalog.SUITE / "docker-compose.yaml").read_bytes())
    for name, data in case.verifier_files().items():
        _write(path, f"tests/{name}", data, 0o755 if name.endswith(".sh") else 0o644)
    if solution is not None:
        _write(path, "solution/submission.patch", solution)
        solve = ("#!/bin/sh\nset -eu\n"
                 + ('if [ -s /solution/submission.patch ]; then git apply --whitespace=nowarn /solution/submission.patch; fi\n'
                    if collect else "umask 022\ncp /solution/submission.patch /logs/artifacts/submission.patch\n"))
        _write(path, "solution/solve.sh", solve.encode(), 0o755)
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
        from . import runner

        try:
            meta = runner.read(self.directory / "trial.json")
            if sha(instruction) != meta["request_sha256"]:
                raise ValueError("Harbor instruction changed")
            short = (await environment.exec("hostname")).stdout.strip()
            cid = docker("inspect", "-f", "{{.Id}}", short, timeout=LIFECYCLE_TIMEOUT).decode().strip()
            proof = attest(cid, meta["image"])
            if "hardware" in meta:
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
    name = next(f"{case.name}-{label}-{n:03d}" for n in count(1)
                if not (root / f"{case.name}-{label}-{n:03d}").exists()
                and not (root / f"{case.name}-{label}-{n:03d}-task").exists())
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


@worker_slot()
def verify(case, patch: bytes, image=None):
    """Grade exact patch bytes inside a Harbor separate verifier container."""
    captured, verdict = trial(case, JOBS / "grade" / case.name, "oracle",
                              image=image, solution=patch, collect=False)
    if sha(captured) != sha(patch):
        raise ValueError("Harbor artifact transfer changed patch")
    return verdict


@worker_slot()
def check(case, image, *, reuse=False):
    """Require Harbor nop and oracle controls on this exact offline image before buying forecasts."""
    from .receipts import require

    path = JOBS / "controls" / (case.name + ".json")
    proof = dict(image=image, grader=case.grader_digest, source=case.spec["source_sha256"],
                 empty=False, reference=True)
    if reuse and path.exists() and json.loads(path.read_text()) == proof:
        return proof
    root = JOBS / "controls" / case.name
    _, empty = trial(case, root, "nop", image=image, collect=True)
    require(not empty["passed"] and empty["failed_at"] == "behavior", "Empty control did not fail tests")
    _, ref = trial(case, root, "oracle", image=image, solution=case.reference(), collect=False)
    require(ref["passed"], "Reference control failed offline")
    dump(path, proof)
    return proof
