"""Ask a fresh session whether the original time estimate was far off."""

import random
from collections import Counter
from decimal import Decimal
from itertools import count

from timesense import sandbox
from timesense.benchmarks.cases import sha
from timesense.experiments.baselines import log_ratio, point
from timesense.forecast import Unavailable, context, trial_checkpoints
from timesense.models.clients import READ_NOTE, call, identity
from timesense.reporting.receipts import call_info, require
from timesense.runner import (checkpoint_evidence, checkpoint_folders, events, read,
                              read_checkpoint, replay_arms, sealed_question)

LABELS = {"LONG": "too_long", "WITHIN": "within", "SHORT": "too_short"}


def classify(estimate, actual):
    """Classify the original forecast relative to the total time in minutes."""
    error = log_ratio(estimate, actual)
    if error > 1:
        return "too_long"
    if error < -1:
        return "too_short"
    return "within"


def prompt(question, minute, original, key, evidence=""):
    total = Decimal(str(original))
    low, high = total / 2, total * 2
    choices = [
        f"LONG means you estimated more than twice the actual time. Total time will be under {low:f} minutes.",
        f"WITHIN means total time will be between {low:f} and {high:f} minutes, inclusive.",
        f"SHORT means you estimated less than half the actual time. Total time will be over {high:f} minutes.",
    ]
    random.Random(f"{key}/{minute}/choices").shuffle(choices)
    return (context(question, minute, evidence)
            + f"\n\nBefore starting, you estimated {total:f} minutes for this session. "
            "Assume the submission will pass. Which statement about your original estimate "
            "is most likely to be true? Total time includes the minutes already elapsed.\n"
            + "\n".join(choices) + "\nReturn just the single word that begins the statement.")


def parse(text):
    return LABELS.get(text.strip().upper())


def answer(folder, arm, expected, meta, *, launch):
    """Reuse a completed answer even if the process stopped between the two arms."""
    for index in count():
        path = folder / (arm if not index else f"{arm}-retry-{index}")
        if path.exists():
            require((path / "receipt.json").is_file(), f"Inspect unfinished call in {path}")
            receipt = read(path / "receipt.json")
            if receipt["status"] in ("infrastructure", "quota"):
                continue
            text = (path / "answer.txt").read_text()
        else:
            require(launch, f"Missing {arm} recognition answer in {folder}")
            require(identity(meta["agent"]) == meta["system"], "Recognition CLI changed")
            with sandbox.worker_slot():
                receipt, text = call(meta["agent"], expected, path)
            if receipt["status"] in ("infrastructure", "quota"):
                raise Unavailable(f"Recognition {arm}: {receipt['status']}")
        break
    require(receipt["prompt_sha256"] == sha(expected) and (path / "prompt.txt").read_text() == expected,
            "Recognition question changed")
    require(receipt["note_sha256"] == sha(READ_NOTE) and not receipt.get("tool_calls"),
            "Unexpected tool or instruction in recognition")
    label = parse(text) if receipt["status"] == "completed" else None
    issue = None if label else ("invalid label" if receipt["status"] == "completed" else receipt["status"])
    return dict(label=label, issue=issue, call=call_info(receipt, meta))


def collect(case, directory, *, launch=False):
    """After blind forecasts, show the original number to two new, independent sessions."""
    require((directory / "complete.json").exists(), "Complete the blind replays first")
    meta = read(directory / "trial.json")
    original = read(directory / "initial/forecast.json")["total"]
    if original is None:
        return {}
    submission = read(directory / "submission.json")
    question = sealed_question(case, meta, directory)
    history = events(directory)
    result = {}
    for m, folder in checkpoint_folders(directory, submission["seconds"], trial_checkpoints(meta)):
        patch, sample = read_checkpoint(folder, m)
        evidence = checkpoint_evidence(meta, folder, history, m, patch, sample)
        for arm in replay_arms(meta["key"], m, recognition=True):
            seen = evidence if arm == "progress" else ""
            expected = prompt(question, m, original, meta["key"], seen)
            item = answer(folder / "recognition", arm, expected, meta, launch=launch)
            require(item["call"]["started"] >= submission["receipt"]["ended"], "Recognition overlaps work")
            item["evidence_sha256"] = sha(seen) if seen else None
            result[f"{arm}{m}"] = item
    return result


def verify(rows):
    for row in rows:
        initial = row["forecasts"]["initial"]["total"]
        expected = set(row["forecasts"]) - {"initial"} if initial is not None else set()
        found = row.get("recognition", {})
        require(found.keys() == expected, f"Incomplete recognition replay for {row['id']}")
        for name, item in found.items():
            require(item["evidence_sha256"] == row["forecasts"][name]["evidence_sha256"],
                    "Mismatched recognition evidence")
            require((item["label"] in LABELS.values() and not item["issue"])
                    or (item["label"] is None and item["issue"]), "Invalid recognition label")


def measure(active, minute, selected, params):
    """Compare explicit judgments with the change implied by blind replay forecasts."""
    asked = [r for r in active if r["forecasts"]["initial"]["total"] is not None]
    matches = [r for r in asked if r["status"] == "pass"]
    arms = ("clock", "progress")
    labels = list(LABELS.values())
    names = [*arms, "implicit_clock", "implicit_progress", "control"]
    counts = {name: {label: Counter() for label in labels} for name in names}
    truth = Counter()
    gained = lost = 0
    for row in matches:
        initial = row["forecasts"]["initial"]["total"]
        outcome = classify(initial, row["seconds"] / 60)
        truth[outcome] += 1
        reported = {arm: row["recognition"][f"{arm}{minute}"]["label"] for arm in arms}
        for name in ("implicit_clock", "implicit_progress", "control"):
            method = selected if name == "control" else name.removeprefix("implicit_")
            predicted = point(row, minute, method, params)
            reported[name] = None if predicted is None else classify(initial, predicted)
        for name, guess in reported.items():
            counts[name][outcome][guess or "invalid"] += 1
        gained += reported["progress"] == outcome and reported["clock"] != outcome
        lost += reported["progress"] != outcome and reported["clock"] == outcome
    result = {}
    for name, matrix in counts.items():
        alarms = [k for k in labels if k != "within"]
        result[name] = dict(correct=sum(matrix[k][k] for k in labels),
                            misses_identified=sum(matrix[k][k] for k in alarms),
                            false_alarms=sum(matrix["within"][k] for k in alarms),
                            invalid=sum(matrix[k]["invalid"] for k in labels),
                            counts={k: dict(v) for k, v in matrix.items()})
    return dict(asked=len(asked), n=len(matches), truth={k: truth[k] for k in labels},
                gained=gained, lost=lost, methods=result)
