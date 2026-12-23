"""SWE-bench Pro V2 tickets, isolated checkouts and held-out grading inputs."""

import hashlib
import json
import subprocess
from dataclasses import dataclass
from functools import cached_property
from pathlib import Path
from tempfile import TemporaryDirectory

ROOT = Path(__file__).resolve().parents[2]
CPU = 2
MEMORY = 4608
OVERLAYS = {
    "NodeBB/NodeBB": "nodebb.Dockerfile",
    "ansible/ansible": "ansible.Dockerfile",
    "internetarchive/openlibrary": "openlibrary.Dockerfile",
    "qutebrowser/qutebrowser": "qutebrowser-xcb.Dockerfile",
    "tutao/tutanota": "tutanota-native.Dockerfile",
    # This test concatenates os.TempDir() and a filename without a separator.
    "flipt-72d06db1": "flipt-72d06db1.Dockerfile",
}


def sha(data: str | bytes) -> str:
    return hashlib.sha256(data.encode() if isinstance(data, str) else data).hexdigest()


def dump(path: Path, data):
    path.parent.mkdir(exist_ok=True, parents=True)
    with TemporaryDirectory(dir=path.parent) as tmp:
        staged = Path(tmp) / path.name
        staged.write_text(json.dumps(data, indent=2, ensure_ascii=False, allow_nan=False) + "\n")
        staged.replace(path)


@dataclass(frozen=True)
class Case:
    name: str
    project: Path
    spec: dict
    environment = (f"Linux x86-64, {CPU} CPUs, {MEMORY} MiB memory, offline. Start at /work/repo, "
                   "which points to the prepared checkout at /app or /testbed. "
                   "Dependencies come from the supplied repository image.")

    @cached_property
    def files(self):
        from timesense.benchmarks import catalog

        path = catalog.SOURCE / "v2/tasks" / self.spec["instance_id"]
        if not path.is_dir():
            raise ValueError("Run python -m timesense fetch first")
        files = {}
        for p in sorted(path.rglob("*")):
            if p.is_file():
                files[str(p.relative_to(path))] = p.read_bytes()
        digest = catalog.digest({name: sha(data) for name, data in files.items()})
        if digest != self.spec["source_sha256"]:
            raise ValueError(f"SWE-bench Pro V2 changed upstream files for {self.name}")
        return files

    @property
    def ticket(self):
        return self.files["instruction.md"].decode().strip()

    @property
    def image(self):
        return f"timesense/pro-v2:{self.name}"

    def build(self):
        from timesense.benchmarks import catalog

        recipe = (self.files["environment/Dockerfile"] + b"\n"
                  + (catalog.SUITE / "Pro.Dockerfile").read_bytes())
        for scope in (self.spec["repo"], self.name):
            if overlay := OVERLAYS.get(scope):
                recipe += b"\n" + (catalog.SUITE / "overlays" / overlay).read_bytes()
        # Disable BuildKit provenance so cached rebuilds keep the same image ID (and trial key).
        subprocess.run(["docker", "build", "--platform=linux/amd64", "--provenance=false",
                        "--network=none", "--tag", self.image, "-"], input=recipe, check=True)

    def reference(self):
        return self.files["solution/gold_patch.diff"]

    def verifier_files(self):
        tests = {("pro.sh" if k == "tests/test.sh" else k.removeprefix("tests/")): v
                 for k, v in self.files.items() if k.startswith("tests/")}
        return {**tests, "grade.py": Path(__file__).with_name("grade.py").read_bytes(),
                "test.sh": b"#!/bin/bash\nexec python3 -I /tests/grade.py\n"}

    @property
    def grader_digest(self):
        return sha("".join(k + sha(v) for k, v in self.verifier_files().items()))


def registry():
    from timesense.benchmarks.catalog import catalog

    return {r["task"]: Case(r["task"], Path(r["repo"]), r) for r in catalog()}
