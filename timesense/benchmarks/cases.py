"""SWE-bench Pro V2 tickets, isolated checkouts and held-out grading inputs."""

import hashlib
import json
import re
import shlex
import subprocess
from dataclasses import dataclass
from functools import cached_property
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
TOOLS = ROOT / "timesense/models"
CPU = 2
MEMORY = 4608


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
    environment = (f"Linux x86-64, {CPU} CPUs, {MEMORY} MiB memory, offline. Start at /work/repo, "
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
            quoted = " ".join(shlex.quote(m) for m in modules)
            # Download pinned module additions into GOMODCACHE (using a scratch go.mod so Go 1.16
            # works alongside Go 1.18-1.24) and ensure UID 1000 can read and lock the cache.
            prefetch_script = (
                "set -eu; umask 022; "
                "modcache=$(go env GOMODCACHE); "
                'if [ -z "$modcache" ] || [ "${modcache#/root/}" != "$modcache" ]; then '
                "modcache=/home/timesense/go/pkg/mod; fi; "
                'mkdir -p "$modcache/cache/download" /tmp/ts-go-prefetch; '
                "cd /tmp/ts-go-prefetch; "
                "printf 'module timesense.invalid/prefetch\\n\\ngo 1.16\\n' > go.mod; "
                'GOPROXY=https://proxy.golang.org GOSUMDB=sum.golang.org GOTOOLCHAIN=local '
                f'GOMODCACHE="$modcache" go mod download {quoted}; '
                "cd /; rm -rf /tmp/ts-go-prefetch; "
                'find "$modcache/cache/download" \\( -type d -o -name "*.lock" \\) -exec chown 1000:1000 {} +'
            )
            recipe += f"USER root\nRUN {prefetch_script}\n".encode()
        recipe += (catalog.SUITE / "Pro.Dockerfile").read_bytes()
        if prefetch_go:
            mods_sha = sha("\n".join(modules))
            # Verify UID 1000 can read and lock GOMODCACHE, and seal prefetch provenance on the image.
            recipe += (
                b'\nRUN set -eu; modcache=$(go env GOMODCACHE); '
                b'test -d "$modcache" && test -r "$modcache" && test -w "$modcache/cache/download"\n'
                + f'LABEL timesense.prefetch_go_modules_sha256="{mods_sha}"\n'.encode()
            )
        if self.spec.get("repo") == "NodeBB/NodeBB":
            # Drop pre-baked Redis 6/7 persistence files and exclude runtime ones from capture.
            recipe += (
                b"\nRUN git -C /work/repo clean -fd -- appendonly.aof dump.rdb "
                b"'appendonlydir/appendonly.aof.*' 'appendonlydir/temp-*.aof' && "
                b"mkdir -p /work/repo/.git/info && "
                b"printf '/appendonly.aof\\n/dump.rdb\\n/appendonlydir/appendonly.aof.*\\n"
                b"/appendonlydir/temp-*.aof\\n' >> /work/repo/.git/info/exclude\n"
            )
        if self.spec.get("repo") == "internetarchive/openlibrary":
            # Some upstream images leave an untracked auth.yaml; exclude it from capture without removing it.
            recipe += (
                b"\nRUN mkdir -p /work/repo/.git/info && "
                b"printf '/auth.yaml\\n' >> /work/repo/.git/info/exclude\n"
            )
        if self.name == "flipt-72d06db1":
            # The upstream test concatenates os.TempDir() and a filename without a separator.
            recipe += b"\nENV TMPDIR=/tmp/\n"
        if self.spec.get("repo") == "qutebrowser/qutebrowser":
            recipe += b"\n" + (catalog.SUITE / "qutebrowser-xcb.Dockerfile").read_bytes()
        if self.spec.get("repo") == "tutao/tutanota":
            recipe += b"\n" + (catalog.SUITE / "tutanota-native.Dockerfile").read_bytes()
        # Timestamped build attestations would change the trial key on a cache hit.
        subprocess.run(["docker", "build", "--platform=linux/amd64", "--provenance=false",
                        "--network=default" if prefetch_go else "--network=none",
                        "--tag", self.image, "-"], input=recipe, check=True)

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


def go_modules(patch):
    """Only module coordinates cross into the optional dependency installation step."""
    additions = r"^\+[ \t]*([A-Za-z0-9][\w./-]+) (v[0-9][\w.+-]*)(?:/go.mod)?(?:[ \t]|$)"
    return sorted({f"{name}@{version}" for diff in patch.decode(errors="replace").split("diff --git ")
                   if diff.startswith(("a/go.mod ", "a/go.sum ", "a/go.work.sum "))
                   for name, version in re.findall(additions, diff, re.M)})


def registry():
    from .catalog import catalog

    return {r["task"]: Case(r["task"], Path(r["repo"]), r) for r in catalog()}
