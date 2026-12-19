"""A fresh machine for each build and another for its verifier. No host volumes."""

import fcntl
import io
import json
import subprocess
import tarfile
import uuid
from contextlib import contextmanager
from pathlib import Path

from .grade import LIMIT

CPU = 2
MEMORY = 4608
LIFECYCLE_TIMEOUT = 120
REPO = "/work/repo"
USER = "1000:1000"


@contextmanager
def worker_slot(*, shared=False):
    """Serialize builds and grading across checkouts. Only replays may overlap."""
    with (Path.home() / ".timesense-worker.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_SH if shared else fcntl.LOCK_EX)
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
        test ! -e /tmp/judge
        test ! -e /var/run/docker.sock
        test -z "$(tail -n +2 /proc/net/route)"
        test "$(git rev-list --count HEAD)" = 1
        test -z "$(git remote)"
        test -z "$(git status --porcelain)"
        test -z "$(env | cut -d= -f1 | grep -iE 'TOKEN|CREDENTIAL|SECRET|API_KEY')"
        git rev-parse HEAD
    """, timeout=LIFECYCLE_TIMEOUT).decode().strip()
    checks = {
        "offline": host["NetworkMode"] == "none",
        "no_mounts": not info["Mounts"],
        "no_caps": not host["Privileged"] and "ALL" in (host["CapDrop"] or []),
        "no_escalation": "no-new-privileges" in (host["SecurityOpt"] or []),
        "resources": host["NanoCpus"] == CPU * 10**9 and host["Memory"] == MEMORY * 2**20,
        "image_match": info["Image"] == image,
    }
    if not all(checks.values()) or len(probe) != 40:
        raise RuntimeError(f"Sandbox attestation failed: {checks}")
    return dict(**checks, base=probe, image=image, cpus=CPU, memory_mib=MEMORY, uid=1000,
                single_commit=True, no_remotes=True, no_credential_variables=True)


@contextmanager
def machine(image):
    # Docker may finish starting a container after the CLI times out. Own the
    # ID before starting it, including when multiple trials share an image.
    owner = f"timesense.session={uuid.uuid4().hex}"
    cid = None
    try:
        raw = docker("create", "--pull", "never", "--init", "--network", "none",
                     "--cap-drop", "ALL", "--security-opt", "no-new-privileges", "--pids-limit", "512",
                     "--memory", f"{MEMORY}m", "--cpus", str(CPU), "-u", USER, "-w", REPO,
                     "--label", "timesense.ephemeral=true", "--label", owner,
                     image, "sleep", "infinity", timeout=LIFECYCLE_TIMEOUT)
        cid = raw.decode().strip()
        docker("start", cid, timeout=LIFECYCLE_TIMEOUT)
        yield cid, attest(cid, image)
    except BaseException as error:
        # A lost create response can leave a stopped container with no returned ID.
        try:
            targets = [cid] if cid else docker("ps", "-aq", "--no-trunc", "--filter", f"label={owner}",
                                               timeout=LIFECYCLE_TIMEOUT).decode().split()
            for target in targets:
                docker("rm", "-f", target, timeout=LIFECYCLE_TIMEOUT)
        except (OSError, RuntimeError, subprocess.TimeoutExpired) as cleanup:
            error.add_note(f"Check Docker label {owner} after cleanup failed ({type(cleanup).__name__})")
        raise
    else:
        docker("rm", "-f", cid, timeout=LIFECYCLE_TIMEOUT)


# A private, temporary index captures staged, unstaged, committed and new files
# relative to the original tree. The contestant's own Git index is untouched.
CAPTURE = r"""
set -eu
index=$(mktemp -d)
trap 'rm -rf "$index"' EXIT
export GIT_INDEX_FILE="$index/index"
git -c core.fsmonitor=false read-tree "$1"
git -c core.fsmonitor=false -c core.hooksPath=/dev/null add -A
git -c core.fsmonitor=false diff --cached --binary --no-renames --no-ext-diff --no-textconv "$1" --
"""


def capture(cid, base):
    raw = inside(cid, "bash", "-c", CAPTURE, "capture", base)
    if len(raw) > LIMIT:
        raise ValueError("Patch exceeds 2 MiB")
    return raw


@worker_slot()
def verify(case, patch: bytes, image=None):
    """Stream trusted grading files to a different container after submission."""
    files = {**case.verifier_files(), "submitted.patch": patch}
    with machine(image or image_id(case)) as (cid, attestation):
        buf = io.BytesIO()
        with tarfile.open(fileobj=buf, mode="w") as tar:
            for name, data in files.items():
                member = tarfile.TarInfo(name)
                member.size = len(data)
                tar.addfile(member, io.BytesIO(data))
        inside(cid, "sh", "-ec", "mkdir /tmp/judge && tar xf - -C /tmp/judge", data=buf.getvalue())
        out = inside(cid, "python3", "-I", "/tmp/judge/grade.py", "/tmp/judge/submitted.patch",
                     timeout=1100)
        return dict(**json.loads(out), image=attestation["image"], grader=case.grader_digest)
