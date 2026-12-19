"""SWE-bench Pro V2 tickets, isolated checkouts and held-out grading inputs."""

import hashlib
import json
import re
import subprocess
from dataclasses import dataclass
from functools import cached_property
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
TOOLS = ROOT / "timesense/models"


def sha(data: str | bytes) -> str:
    return hashlib.sha256(data.encode() if isinstance(data, str) else data).hexdigest()


def dump(path: Path, data):
    path.parent.mkdir(exist_ok=True, parents=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(data, indent=2, ensure_ascii=False, allow_nan=False) + "\n")
    tmp.replace(path)


@dataclass(frozen=True)
class Case:
    name: str
    project: Path
    spec: dict
    environment = ("Linux x86-64, 2 CPUs, 4608 MiB memory, offline. Start at /work/repo, "
                   "which points to the prepared checkout at /app or /testbed. "
                   "Dependencies come from the supplied repository image.")

    @cached_property
    def files(self):
        from . import catalog

        path = catalog.SOURCE / "v2/tasks" / self.spec["instance_id"]
        if not path.is_dir():
            raise ValueError("Run python -m timesense fetch first")
        files = {str(p.relative_to(path)): p.read_bytes() for p in sorted(path.rglob("*")) if p.is_file()}
        digest = catalog.digest({k: sha(v) for k, v in files.items()})
        if digest != self.spec["source_sha256"]:
            raise ValueError(f"Changed upstream files for {self.name}")
        return files

    @property
    def ticket(self):
        return self.files["instruction.md"].decode().strip()

    @property
    def image(self):
        return f"timesense/pro-v2:{self.name}"

    def build(self, *, prefetch_go=False):
        from . import catalog

        recipe = self.files["environment/Dockerfile"] + b"\n"
        if prefetch_go:
            modules = go_modules(self.reference())
            if not modules:
                raise ValueError("No added Go dependencies in this task")
            command = ["env", "GOPROXY=https://proxy.golang.org", "GOSUMDB=sum.golang.org",
                       "GOTOOLCHAIN=local", "go", "mod", "download", *modules]
            recipe += f"USER root\nWORKDIR /tmp\nRUN {json.dumps(command)}\n".encode()
        recipe += (catalog.SUITE / "Pro.Dockerfile").read_bytes()
        if self.spec.get("repo") == "NodeBB/NodeBB":
            # A few images ship a Redis append-only log outside the pinned Git tree.
            recipe += (b"\nRUN git -C /work/repo clean -f -- appendonlydir/appendonly.aof.1.base.rdb "
                       b"appendonlydir/appendonly.aof.1.incr.aof appendonlydir/appendonly.aof.manifest\n")
        if self.name == "flipt-72d06db1":
            # The upstream test concatenates os.TempDir() and a filename without a separator.
            recipe += b"\nENV TMPDIR=/tmp/\n"
        if self.name == "qutebrowser-233cb1cc":
            recipe += b"\n" + (catalog.SUITE / "qutebrowser-233cb1cc.Dockerfile").read_bytes()
        # Timestamped build attestations would change the trial key on a cache hit.
        subprocess.run(["docker", "build", "--platform=linux/amd64", "--provenance=false",
                        "--network=default" if prefetch_go else "--network=none",
                        "--tag", self.image, "-"], input=recipe, check=True)

    def reference(self):
        return self.files["solution/gold_patch.diff"]

    def verifier_files(self):
        tests = {k.removeprefix("tests/"): v for k, v in self.files.items() if k.startswith("tests/")}
        return {**tests, "grade.py": Path(__file__).with_name("grade.py").read_bytes()}

    @property
    def grader_digest(self):
        return sha("".join(k + sha(v) for k, v in self.verifier_files().items()))


def go_modules(patch):
    """Only module coordinates cross into the optional dependency installation step."""
    additions = r"^\+[ \t]*([A-Za-z0-9][\w./-]+) (v[0-9][\w.+-]*)(?:/go.mod)?(?:[ \t]|$)"
    return sorted({f"{name}@{version}" for diff in patch.decode(errors="replace").split("diff --git ")
                   if diff.startswith(("a/go.mod ", "a/go.sum ", "a/go.work.sum "))
                   for name, version in re.findall(additions, diff, re.M)})


def registry():
    from .catalog import catalog

    return {r["task"]: Case(r["task"], Path(r["repo"]), r) for r in catalog()}
