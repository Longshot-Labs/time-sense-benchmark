"""Rebuild cases.csv from the pinned scaleapi/SWE-bench_Pro-os checkout."""

import csv
import re
import subprocess
import tempfile
from pathlib import Path

from timesense.benchmarks.cases import ROOT, sha

# Wheels bundle read-only assets beside this module. Keep all runs and downloads
# in the user's working directory, or in the checkout for editable installs.
SUITE = Path(__file__).with_name("swe-bench-pro-v2")
if SUITE.is_dir():
    WORKSPACE = Path.cwd()
else:
    WORKSPACE = ROOT
    SUITE = ROOT / "tasks" / SUITE.name
SOURCE = WORKSPACE / "jobs/swe-pro-src"
UPSTREAM = "https://github.com/scaleapi/SWE-bench_Pro-os"
REVISION = "66f92766bba642462d4bbe5479e83f91f9211862"
TICKETS = f"{UPSTREAM}/blob/{REVISION}/v2/tasks"
SUMS_SHA256 = "9d84f8507c89241d42d8b3ef911600a1ec75dbbb32687ce9b45b93318502c0bd"

# Non-HARD-51 upstream V2 tasks verified incompatible with Time Sense's offline UID-1000 environment.
EXCLUDED = frozenset({
    # Flipt: fail_to_pass Test_SourceSelfSignedSkipTLS dials live https://self-signed.badssl.com.
    "flipt-5aef5a14",
    # NodeBB: run_script.sh unconditionally runs `npm install` under `set -e` (offline + root-owned node_modules).
    "nodebb-00c70ce7", "nodebb-04998908", "nodebb-4327a09d", "nodebb-6ea3b51f",
    "nodebb-70b4a0e2", "nodebb-76797371", "nodebb-b1f9ad55", "nodebb-f083cd55",
    # NodeBB: required pass_to_pass tests in test/plugins.js hit live npm/nbbpm.
    "nodebb-76c6e302",
    # OpenLibrary: scripts/partner_batch_imports.py fetches raw.githubusercontent.com schema at import time.
    "openlibrary-3f7db6bb", "openlibrary-8a9d9d32",
    # Teleport: broken Alpine 3.20 / musl 1.2.5 image (missing linux/hidraw.h + go-sqlite3 off64_t)
    # cannot compile 4/6 gold-patched files in lib/client/ and tool/tsh/.
    "teleport-b8fbb2d1",
    # Vuls: fail_to_pass tests in scanner/redhatbase_test.go write /etc/*-release (requires root).
    "vuls-6682232b",
    # Vuls: run_script.sh runs live `go get` for test-only import github.com/d4l3k/messagediff.
    "vuls-d18e7a75",
})


def digest(files):
    return sha("".join(f"{value}  {file}\n" for file, value in sorted(files.items())))


def fetch():
    """Do not update a shared checkout in place."""
    if not SOURCE.exists():
        SOURCE.parent.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(dir=SOURCE.parent) as tmp:
            for args in (["init", "-q"], ["fetch", "--depth=1", UPSTREAM, REVISION],
                         ["checkout", "-q", "--detach", "FETCH_HEAD"]):
                subprocess.run(["git", "-C", tmp, *args], check=True)
            Path(tmp).rename(SOURCE)
    if list(generate(SOURCE / "v2")) != list(catalog()):
        raise ValueError("Catalog differs from the pinned V2 release")


def catalog():
    with (SUITE / "cases.csv").open(newline="") as file:
        yield from csv.DictReader(file)


def generate(v2):
    manifest = (v2 / "SHA256SUMS").read_bytes()
    if sha(manifest) != SUMS_SHA256:
        raise ValueError("Expected the pinned SWE-bench Pro V2 checksums")
    tasks = {}
    for line in manifest.decode().splitlines():
        checksum, path = line.split("  ", 1)
        if path != "hard51_ids.txt" and not path.startswith("tasks/"):
            continue
        if sha((v2 / path).read_bytes()) != checksum:
            raise ValueError(f"Checksum mismatch for {path}")
        if path.startswith("tasks/"):
            _, name, file = path.split("/", 2)
            tasks.setdefault(name, {})[file] = checksum

    hard = set((v2 / "hard51_ids.txt").read_text().splitlines())
    seen = set()
    for name, files in sorted(tasks.items()):
        owner, project, commit = re.match(r"instance_(.+)__(.+?)-([0-9a-f]{40})", name).groups()
        task = f"{project.lower()}-{commit[:8]}"
        seen.add(task)
        if task in EXCLUDED:
            continue
        ticket = f"{TICKETS}/{name}/instruction.md"
        yield dict(task=task, repo=f"{owner}/{project}", hard=str(int(name in hard)),
                   instance_id=name, source_sha256=digest(files), ticket=ticket)
    unknown = set(EXCLUDED) - seen
    if unknown:
        raise ValueError(f"Excluded task IDs not in pinned V2 release: {sorted(unknown)}")


if __name__ == "__main__":
    if SUITE.parent != ROOT / "tasks":
        raise SystemExit("Rebuild the catalog from a source checkout.")
    rows = list(generate(SOURCE / "v2"))
    with (SUITE / "cases.csv").open("w", newline="") as output:
        writer = csv.DictWriter(output, fieldnames=rows[0], lineterminator="\n")
        writer.writeheader()
        writer.writerows(rows)
