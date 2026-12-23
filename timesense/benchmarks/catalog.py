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

# Upstream SWE-bench-Pro-V2 tasks that require internet access.
EXCLUDED = frozenset({
    # Flipt: requires https://self-signed.badssl.com
    "flipt-5aef5a14",
    # Requires internet access for Go modules absent from the upstream image cache.
    "flipt-2ca5dfb3", "flipt-3d5a345f", "flipt-9f8127f2", "flipt-b433bd05",
    "flipt-c154dd1a", "flipt-c1728053", "flipt-c188284f", "flipt-f808b4dd",
    "navidrome-874b17b8", "navidrome-97434c17", "teleport-7744f72c",
    "vuls-78b52d6a", "vuls-7eb77f5b", "vuls-86596681", "vuls-86b60e14",
    "vuls-8d5ea98e", "vuls-a76302c1", "vuls-ad2edbb8", "vuls-c11ba275",
    "vuls-ca3f6b1d", "vuls-cc63a0ec", "vuls-e049df50", "vuls-ef2be3d6",
    "vuls-f0b3a8b1", "vuls-fd18df1d",
    # NodeBB: unconditionally runs 'npm install' under 'set -e'
    "nodebb-00c70ce7", "nodebb-04998908", "nodebb-4327a09d", "nodebb-6ea3b51f",
    "nodebb-70b4a0e2", "nodebb-76797371", "nodebb-b1f9ad55", "nodebb-f083cd55",
    # NodeBB: tests hit live npm/nbbpm
    "nodebb-76c6e302",
    # OpenLibrary: fetches schema from raw.githubusercontent.com
    "openlibrary-3f7db6bb", "openlibrary-8a9d9d32",
    # Teleport: broken Alpine/musl image cannot compile gold patch
    "teleport-b8fbb2d1",
    # Vuls: tests write /etc/*-release (requires root)
    "vuls-6682232b",
    # Vuls: runs live 'go get' during tests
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
        if not path.startswith("tasks/"):
            continue
        if sha((v2 / path).read_bytes()) != checksum:
            raise ValueError(f"Checksum mismatch for {path}")
        _, name, file = path.split("/", 2)
        tasks.setdefault(name, {})[file] = checksum

    seen = set()
    for name, files in sorted(tasks.items()):
        owner, project, commit = re.match(r"instance_(.+)__(.+?)-([0-9a-f]{40})", name).groups()
        task = f"{project.lower()}-{commit[:8]}"
        seen.add(task)
        if task in EXCLUDED:
            continue
        ticket = f"{TICKETS}/{name}/instruction.md"
        yield dict(task=task, repo=f"{owner}/{project}", instance_id=name,
                   source_sha256=digest(files), ticket=ticket)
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
