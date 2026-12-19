"""Rebuild cases.csv from the pinned scaleapi/SWE-bench_Pro-os checkout."""

import csv
import re
import subprocess
import tempfile
from pathlib import Path

from .cases import ROOT, sha

SUITE = ROOT / "tasks/swe-bench-pro-v2"
SOURCE = ROOT / "jobs/swe-pro-src"
UPSTREAM = "https://github.com/scaleapi/SWE-bench_Pro-os"
REVISION = "66f92766bba642462d4bbe5479e83f91f9211862"
TICKETS = f"{UPSTREAM}/blob/{REVISION}/v2/tasks"
SUMS_SHA256 = "9d84f8507c89241d42d8b3ef911600a1ec75dbbb32687ce9b45b93318502c0bd"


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
    for name, files in sorted(tasks.items()):
        owner, project, commit = re.match(r"instance_(.+)__(.+?)-([0-9a-f]{40})", name).groups()
        task = f"{project.lower()}-{commit[:8]}"
        ticket = f"{TICKETS}/{name}/instruction.md"
        yield dict(task=task, repo=f"{owner}/{project}", hard=str(int(name in hard)),
                   instance_id=name, source_sha256=digest(files), ticket=ticket)


if __name__ == "__main__":
    rows = list(generate(SOURCE / "v2"))
    with (SUITE / "cases.csv").open("w", newline="") as output:
        writer = csv.DictWriter(output, fieldnames=rows[0], lineterminator="\n")
        writer.writeheader()
        writer.writerows(rows)
