"""Replay synthetic Codex streams without a CLI, container or model."""

import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from timesense.models.cli_adapters import run_codex
from timesense.models.clients import MODELS


EXEC = dict(type="tool_call", id="exec-1", tool="exec")
WAIT = dict(type="tool_call", id="wait-1", tool="wait")


def shell(key, command="pwd", text="Exit 0\n/work/repo\n"):
    return dict(type="mcp_tool_call", id=key, server="desk", tool="shell", status="completed",
                arguments=dict(command=command), error=None,
                result=dict(content=[dict(type="text", text=text)], structured_content=dict(result=text)))


def pending(item):
    return "item.started", dict(item, status="in_progress", result=None)


def ledger(key, item):
    return [dict(id=key, start=1, command=item["arguments"]["command"]),
            dict(id=key, end=2, code=0, result=item["result"]["content"][0]["text"])]


def event_line(entry):
    if isinstance(entry, str):
        return entry
    phase, item = entry if isinstance(entry, tuple) else ("item.completed", entry)
    return json.dumps(dict(type=phase, item=item))


class CodexTests(unittest.TestCase):
    def replay(self, items, rows=None, *, forecast=False, agent="sol", timed_out=False, history=False, rc=None):
        def launch(ctx, cmd, env, events, stderr):
            self.assertIn("permissions.assessment.network.enabled=false", cmd)
            disabled = {cmd[i + 1] for i, arg in enumerate(cmd) if arg == "--disable"}
            self.assertTrue({"shell_tool", "unified_exec", "code_mode"} <= disabled)
            stream = [event_line(item) for item in items]
            if not timed_out and rc is None:
                stream.append(json.dumps(dict(type="turn.completed", usage=dict(input_tokens=10))))
            events.write_text("\n".join(stream))
            stderr.write_text("")
            return (-9, 3000.01, True) if timed_out else (0 if rc is None else rc, 1, False)

        with (tempfile.TemporaryDirectory() as tmp,
              patch("timesense.models.cli_adapters.resolve_binary", return_value="codex"),
              patch("timesense.models.cli_adapters.subprocess.check_output", return_value="codex-cli test"),
              patch("timesense.models.cli_adapters._launch", launch)):
            root = Path(tmp)
            if rows is not None:
                (root / "events.jsonl").write_text("\n".join(
                    row if isinstance(row, str) else json.dumps(row) for row in rows))
            tools = {"history": ["read_output"]} if history else {"desk": ["shell"]}
            servers = {name: dict(command=name, args=[]) for name in tools}
            return run_codex(dict(cwd=root / "blank", raw_dir=root / "private", model=MODELS[agent][1],
                                  task_note="", effort="high", tools={} if forecast else tools,
                                  servers={} if forecast else servers))

    def test_parallel_calls_match_by_command_and_result(self):
        self.assertEqual(MODELS["sol"], ("codex", "gpt-6.2-sol", "codex"))
        a, b = shell("a"), shell("b", "true", "Exit 0\n")
        first, second = ledger("1", a), ledger("2", b)
        items = [("item.started", EXEC), pending(a), EXEC, b, WAIT, a]
        result = self.replay(items, [first[0], second[0], first[1], second[1]])
        self.assertEqual((result["status"], result["tool_calls"]), ("completed", 2))
        self.assertEqual(result["usage"]["input_tokens"], 10)
        swapped = [first[0], second[0], dict(first[1], id="2"), dict(second[1], id="1")]
        self.assertEqual(self.replay(items, swapped)["status"], "infrastructure")

    def test_only_forced_timeout_allows_matching_pending_commands(self):
        a, b, c = shell("a"), shell("b", "check"), shell("c", "check")
        first, second, third = ledger("1", a), ledger("2", b), ledger("3", c)
        for items, rows, done in (([("item.started", EXEC), pending(a), EXEC], first[:1], 0),
                                  ([("item.started", EXEC), pending(a)], first[:1], 0),
                                  ([EXEC, pending(a), ("item.started", WAIT)], first[:1], 0),
                                  ([EXEC, pending(a), "{"], first[:1], 0),
                                  ([pending(a)], first[:1], 0),
                                  ([a, pending(b)], first + second[:1], 1),
                                  ([EXEC, a, pending(b), pending(c), WAIT], first + third[:1] + second[:1], 1)):
            with self.subTest(done=done, items=items):
                result = self.replay(items, rows, timed_out=True)
                self.assertEqual((result["status"], result["tool_calls"]), ("timeout", done))
                self.assertEqual(self.replay(items, rows)["status"], "infrastructure")

    def test_timeout_still_requires_verified_activity(self):
        a, b = shell("a"), shell("b")
        start = ledger("1", a)[:1]
        for items, rows in (([EXEC, pending(a)], []), ([EXEC, pending(a)], ledger("1", a)),
                            ([EXEC, pending(a)], [dict(start[0], command="different")]),
                            ([EXEC, pending(a), pending(b)], start), ([EXEC, pending(a)], start * 2),
                            ([EXEC, pending(a)], start + ledger("2", b)[:1]),
                            ([EXEC, pending(a), dict(b, server="other")], start),
                            ([EXEC, "{", pending(a)], start),
                            ([EXEC, pending(a), "{\n"], start),
                            ([EXEC, pending(a), '{"type":"item.completed","item":{"id":"w","type":"tool_call","tool":"bad","tool":"wait"}}'], start),
                            ([EXEC, pending(a)], start + ["{"]),
                            ([EXEC, pending(a), b], start + ledger("2", shell("b", text="changed")))):
            with self.subTest(items=items, rows=rows):
                self.assertEqual(self.replay(items, rows, timed_out=True)["status"], "infrastructure")

    def test_timeout_does_not_hide_quota_or_failed_tool_calls(self):
        a, b = shell("a"), shell("b")
        rows = ledger("1", a)[:1]
        quota = json.dumps(dict(type="turn.failed", error="usage limit"))
        too_many = json.dumps(dict(type="error", message="exceeded retry limit, last status: 429 Too Many Requests"))
        capacity = json.dumps(dict(type="error", message="Reconnecting... 1/5 (Selected model is at capacity.)"))
        self.assertEqual(self.replay([EXEC, pending(a), quota], rows, timed_out=True)["status"], "quota")
        self.assertEqual(self.replay([pending(a), quota], rows, rc=1)["status"], "quota")
        self.assertEqual(self.replay([too_many], [], rc=1)["status"], "quota")
        self.assertEqual(self.replay([pending(a), quota], [], rc=1)["status"], "infrastructure")
        unrecovered = self.replay([capacity], [], timed_out=True)
        self.assertEqual((unrecovered["status"], "recovered_errors" in unrecovered), ("infrastructure", False))
        timed = self.replay([capacity, EXEC, pending(a)], rows, timed_out=True)
        self.assertEqual((timed["status"], timed["recovered_errors"]),
                         ("timeout", ["Reconnecting... 1/5 (Selected model is at capacity.)"]))
        recovered = self.replay([capacity, EXEC, a], ledger("1", a))
        self.assertEqual((recovered["status"], recovered["recovered_errors"]),
                         ("completed", ["Reconnecting... 1/5 (Selected model is at capacity.)"]))
        self.assertNotIn("recovered_errors", self.replay([EXEC, a], ledger("1", a)))
        for failed in (dict(b, status="failed"), dict(b, error={"message": "error"})):
            result = self.replay([EXEC, pending(a), failed], rows + ledger("2", b), timed_out=True)
            self.assertEqual(result["status"], "infrastructure")

    def test_requires_a_complete_one_to_one_desk_log(self):
        a, b = shell("a"), shell("b")
        first, second = ledger("1", a), ledger("2", b)
        self.assertEqual(self.replay([EXEC, a, b], first + second)["status"], "completed")
        for rows in (None, [], first, first * 2, first + second + ["{"], first + second[:1],
                     first + second + ledger("3", a), first + ledger("2", shell("b", "ls")),
                     first + ledger("2", shell("b", text="changed"))):
            with self.subTest(rows=rows):
                self.assertEqual(self.replay([EXEC, a, b], rows)["status"], "infrastructure")

    def test_rejects_unverified_wrappers_and_unexpected_tools(self):
        call = shell("a")
        for extra in (dict(WAIT, tool="other"), dict(WAIT, command="pwd"), dict(WAIT, id=""),
                      EXEC, dict(type="command_execution"), dict(call, server="other"),
                      ("item.started", dict(WAIT, arguments={})), ("item.started", WAIT), "{",
                      '{"type":"item.completed","item":{"id":"w","type":"tool_call","tool":"bad","tool":"wait"}}'):
            with self.subTest(extra=extra):
                result = self.replay([EXEC, call, extra], ledger("1", call))
                self.assertEqual(result["status"], "infrastructure")

    def test_rejects_ambiguous_or_failed_shell_results(self):
        call, rows = shell("a"), ledger("1", shell("a"))
        result = call["result"]
        for extra in ({"}": ""}, {"timeout_ms": 5000, "yield_time_ms": 1000}, {"cwd": "/"}):
            with_extra = dict(call, arguments=dict(command="pwd", **extra))
            self.assertEqual(self.replay([EXEC, with_extra], rows)["status"], "completed")
            self.assertEqual(self.replay([with_extra], rows)["status"], "completed")
        self.assertEqual(self.replay([call], [dict(rows[0], extra=1), rows[1]])["status"], "infrastructure")
        for invalid in (dict(call, status="failed"), dict(call, error={"message": "error"}),
                        dict(call, arguments={}), dict(call, arguments=dict(command=123)),
                        dict(call, result=dict(result, isError=True)),
                        dict(call, result=dict(result, content=result["content"] * 2)),
                        dict(call, result=dict(result, structured_content=dict(result="changed")))):
            with self.subTest(invalid=invalid):
                self.assertEqual(self.replay([EXEC, invalid], rows)["status"], "infrastructure")
                self.assertEqual(self.replay([invalid], rows)["status"], "infrastructure")

    def test_declared_failures_stay_only_when_nothing_ran(self):
        ok = shell("ok", "false", "Exit 1\n")
        rows = ledger("1", ok)
        rows[1]["code"] = 1
        bad = dict(shell("bad"), status="failed", arguments={"cmd": "ls"},
                   result=dict(content=[dict(type="text", text="invalid")], structured_content=None))
        read = dict(bad, server="history", tool="read_output", arguments={"command": "1", "offset": -1})
        lost = dict(shell("lost", "false"), status="failed", result=None, error={"message": "timeout"})
        for item in (bad, read, lost):
            for items in ([item], [EXEC, pending(dict(item, error=None)), item, WAIT]):
                result = self.replay(items, history=item is read)
                self.assertEqual((result["status"], result["tool_calls"]), ("completed", 1))
        self.assertEqual(self.replay([bad, ok], rows)["status"], "completed")
        self.assertEqual(self.replay([lost], timed_out=True)["status"], "timeout")
        for items, log in (([bad, ok], []), ([lost], rows),
                           ([dict(bad, status="completed")], []), ([dict(bad, server="other")], [])):
            with self.subTest(items=items, log=log):
                self.assertEqual(self.replay(items, log)["status"], "infrastructure")

    def test_progress_only_accepts_recorded_reads(self):
        read = dict(shell("a", "2", "ok"), server="history", tool="read_output")
        rows = ledger("1", read)
        for item in [read, dict(read, arguments={"id": "2"})]:
            self.assertEqual(self.replay([EXEC, item], rows, history=True)["status"], "completed")
            self.assertEqual(self.replay([item], rows, history=True)["status"], "completed")
        for item in [shell("a", "2", "ok"), dict(read, arguments={"command": "3"}),
                     dict(read, arguments={"command": "2", "extra": True})]:
            self.assertEqual(self.replay([EXEC, item], rows, history=True)["status"], "infrastructure")
            self.assertEqual(self.replay([item], rows, history=True)["status"], "infrastructure")
        self.assertEqual(self.replay([pending(read)], rows[:1], history=True, timed_out=True)["status"], "infrastructure")

    def test_wrapped_replay_must_match_the_recorded_page(self):
        read = dict(shell("a", "5", "part"), server="history", tool="read_output")
        rows = ledger("1", read)
        rows[0].update(offset=4, limit=4)
        read["arguments"] = {"id": "5", "start": 4, "limit": 4}
        self.assertEqual(self.replay([EXEC, read], rows, history=True)["status"], "completed")
        rows[0]["offset"] = 8
        self.assertEqual(self.replay([EXEC, read], rows, history=True)["status"], "infrastructure")

    def test_blind_forecasts_stay_tool_free_and_direct_calls_still_work(self):
        call = shell("a")
        for items in ([EXEC], [WAIT], [call], [EXEC, call]):
            with self.subTest(items=items):
                result = self.replay(items, ledger("1", call), forecast=True)
                self.assertEqual(result["status"], "infrastructure")
        self.assertEqual(self.replay([], forecast=True)["status"], "completed")
        self.assertEqual(self.replay([], ledger("1", call), forecast=True)["status"], "infrastructure")
        self.assertEqual(self.replay([], agent="astra")["status"], "completed")
        self.assertEqual(self.replay([], history=True, agent="astra")["status"], "completed")
        self.assertEqual(self.replay([], ledger("1", call), agent="astra")["status"], "infrastructure")
        self.assertEqual(self.replay([call], agent="astra")["status"], "infrastructure")
        self.assertEqual(self.replay([call], ledger("1", call), agent="astra")["status"], "completed")
