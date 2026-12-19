"""Keep initial forecasts and builds serial. Batch only read-only replay sessions."""

import fcntl
from concurrent.futures import ThreadPoolExecutor, as_completed

from . import recognition, timing
from .cases import registry
from .receipts import require
from .study import attempt, directories, done, retry_on_fault
from .runner import checkpoint_minutes, replay_arms, run


def selected_slots(plan, config):
    """Resolve the recorded exception against the original plan."""
    require(config["agent"] == "neon", "Only the Neon queue block was rescheduled")
    slots = [s for s in plan["schedule"]["neon"] if s["split"] == "queue"]
    require(slots and config["keys"] == [s["key"] for s in slots], "Wrong queue block or order")
    require(type(config["workers"]) is int and 2 <= config["workers"] <= 4, "Use 2 to 4 replay workers")
    return slots


def build_one(root, case, agent, slot):
    """Reuse any submission. Only an infrastructure error can start a fresh execution."""
    require(slot["split"] == "queue", "Only supplementary runs can be deferred")

    def submit():
        return run(case, agent, slot["repeat"], root / "queue", defer=True,
                   expected_key=slot["key"], queue_seconds=slot["queue_seconds"])

    return retry_on_fault(root, agent, slot, submit)


def replay_order(row):
    forecasts = row["forecasts"]
    names = [f"{arm}{m}" for m in checkpoint_minutes(row["seconds"])
             for arm in replay_arms(row["trial"]["key"], m)]
    require(forecasts.keys() == {"initial", *names}, "Unexpected replay coverage")
    for name in names:
        yield forecasts[name]["point_call"]
        yield forecasts[name]["curve_call"]


def check_schedule(rows, config):
    """The exception covers only the listed replays after all timed work has ended."""
    keys = set(config["keys"])
    limit = config["workers"]
    require(keys and len(keys) == len(config["keys"]) and 2 <= limit <= 4, "Invalid replay schedule")
    target = [r for r in rows if r["trial"]["key"] in keys]
    require(len(target) == len(keys) and {r["trial"]["key"] for r in target} == keys, "Missing deferred run")
    ordinary = [r for r in rows if r["trial"]["key"] not in keys]
    for r in target:
        require(r["agent"] == config["agent"] and r["split"] == "queue" and not r.get("recognition"),
                "Invalid replay scope")
        require("initial" in r["forecasts"], "Missing initial forecast")
        ordinary.append(dict(r, forecasts={"initial": r["forecasts"]["initial"]}))
    timing.check_schedule(ordinary)
    barrier = max(call["ended"] for r in ordinary for call in timing.trial_calls(r))
    replays = []
    for r in target:
        until = barrier
        for call in replay_order(r):
            require(until <= call["started"] <= call["ended"], "Replay out of order or during timed work")
            until = call["ended"]
            replays.append(call)
    peak = timing.peak_concurrency(replays)
    require(peak <= limit, "Exceeded replay concurrency")
    return peak


def launch(plan, root, config):
    cases = registry()
    agent = config["agent"]
    selected = selected_slots(plan, config)
    ids = set(config["keys"])
    with (root / f"{agent}.lock").open("a") as lock:
        fcntl.flock(lock.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        for name, slots in plan["schedule"].items():
            for slot in slots:
                if slot["key"] not in ids:
                    paths = directories(root, name, slot)
                    require(paths and done(paths[-1]), f"Finish the original block for {name}")
                    if slot["split"] == "evaluation":
                        recognition.collect(cases[slot["task"]], paths[-1])
        for slot in selected:
            directory = build_one(root, cases[slot["task"]], agent, slot)
            require((directory / "verdict.json").is_file(), "Missing submission verdict")
            print(directory.name, "timed work finished", flush=True)

        def replay(slot):
            result = attempt(root, cases[slot["task"]], agent, slot, capacity=None)
            print(result.name, "complete", flush=True)

        with ThreadPoolExecutor(config["workers"]) as pool:
            pending = [pool.submit(replay, slot) for slot in selected]
            try:
                for task in as_completed(pending):
                    task.result()
            except Exception:
                for task in pending:
                    task.cancel()
                raise
