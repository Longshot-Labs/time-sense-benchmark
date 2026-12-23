"""Run signed-in CLIs with only the declared MCP tools. Each launcher is followed
by its receipt parser. Antigravity also invokes this module as a tool hook.
"""

import json
import os
import re
import shlex
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
from collections import Counter
from contextlib import suppress
from dataclasses import dataclass
from pathlib import Path
from typing import Any

CODEX_DISABLE_FEATURES = (
    "shell_tool", "unified_exec", "view_image", "browser_use", "browser_use_external",
    "computer_use", "image_generation", "apps", "plugins", "remote_plugin",
    "multi_agent_v2", "multi_agent", "memories", "goals", "skill_search", "tool_suggest",
    "code_mode", "hooks",
)

SESSION_MINUTES = 50
MCP_TIMEOUT_SECONDS = SESSION_MINUTES * 60 + 30
# Each provider's executable, which also names its log files.
BINARIES = {"antigravity-cli": "agy", "claude-code": "claude", "codex": "codex", "opencode": "opencode"}
# Exported token counts and the names the CLIs report them under.
TOKEN_FIELDS = {
    "input_tokens": ("input_tokens", "inputTokens", "prompt_tokens"),
    "output_tokens": ("output_tokens", "outputTokens", "completion_tokens"),
    "cached_input_tokens": ("cached_input_tokens", "cachedTokens", "cache_read_tokens", "cache_read_input_tokens"),
}
# Structured CLI error patterns that mean the account hit quota or subscription limits.
QUOTA = re.compile(
    r"rate[_ -]?limit|usage limit|out of .{0,20}usage|RESOURCE_EXHAUSTED|quota"
    r"|hit your .{0,20}limit|429 too many|subscription has ended",
    re.I,
)
# What an unexpected event shape can raise while its stream is checked.
MALFORMED = (AttributeError, LookupError, OSError, TypeError, ValueError)
AGY_PLUGIN_NAME = "timesense"
AGY_BOOKKEEPING_TOOLS = frozenset({"update_focus", "update_steps"})


def write_json(path: Path, value: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(value, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def resolve_binary(name: str) -> str:
    """Resolve the same executable for version checks and runs in a different cwd."""
    variable = f"{name.upper()}_BIN"
    override = os.environ.get(variable, "").strip()
    if override:
        binary = shutil.which(os.path.expanduser(override))
    else:
        binary = shutil.which(name) or shutil.which(str(Path.home() / ".local/bin" / name))
    if not binary:
        raise FileNotFoundError(f"Could not locate {name} executable (set {variable})")
    return os.path.abspath(binary)


def _clean_host_env() -> dict[str, str]:
    keep = {
        "HOME", "USER", "LOGNAME", "PATH", "SHELL", "LANG", "LC_ALL", "LC_CTYPE", "TMPDIR",
        "DOCKER_CONTEXT", "DOCKER_HOST", "DOCKER_CONFIG", "SSL_CERT_FILE", "SSL_CERT_DIR",
        "XDG_RUNTIME_DIR", "__CF_USER_TEXT_ENCODING",
    }
    return {k: v for k, v in os.environ.items() if k in keep}


def _session_dirs(ctx):
    workspace = Path(ctx["cwd"]).resolve()
    logs = Path(ctx["raw_dir"]).resolve()
    workspace.mkdir(parents=True, exist_ok=True)
    logs.mkdir(parents=True, exist_ok=True)
    return workspace, logs


def _launch(ctx, command, env, events_path, stderr_path):
    """Start the timeout, desk clock and checkpoints together at CLI launch."""
    timed_out = False
    with tempfile.TemporaryFile() as prompt_in, events_path.open("wb") as out, stderr_path.open("wb") as err:
        prompt_in.write(ctx["prompt"].encode("utf-8"))
        prompt_in.flush()
        prompt_in.seek(0)
        started = time.monotonic()
        deadline = started + ctx["timeout"]
        if ctx.get("on_start"):
            ctx["on_start"](started)
        proc = subprocess.Popen(command, cwd=ctx["cwd"], env=env, start_new_session=True,
                                stdin=prompt_in, stdout=out, stderr=err)
        lock = threading.Lock()
        done = False
        timer = None

        def kill_group():
            # Ctrl-C does not reach the CLI's own session, and an MCP server can outlive a normal exit.
            # macOS reports a group with only exited processes as a permission error.
            with suppress(ProcessLookupError, PermissionError):
                os.killpg(proc.pid, signal.SIGKILL)

        def expire():
            nonlocal timed_out
            with lock:
                if done or proc.returncode is not None:
                    return
                timed_out = True
                kill_group()

        try:
            # Blocking waitpid avoids Popen.communicate(timeout=...)'s 50 ms sleep-polling loop.
            timer = threading.Timer(max(0, deadline - time.monotonic()), expire)
            timer.daemon = True
            timer.start()
            proc.wait()
            elapsed = time.monotonic() - started
        finally:
            with lock:
                done = True
            if timer is not None:
                timer.cancel()
            if not timed_out:
                kill_group()
            if proc.returncode is None:
                proc.wait()
        timed_out = timed_out and proc.returncode == -signal.SIGKILL
        if (timed_out or proc.returncode == 0) and ctx.get("on_stop"):
            ctx["on_stop"]()
        return proc.returncode, elapsed, timed_out


def _read_tail(path, limit=4096):
    """Read the end of a log that can grow for the whole session."""
    if not path.is_file():
        return ""
    with path.open("rb") as log:
        log.seek(max(0, path.stat().st_size - limit))
        return log.read(limit).decode("utf-8", "replace")


def _status(run, ok, violations, errors):
    """Judge every CLI in one order: violation, clean finish, quota, provider error, timeout."""
    if violations:
        return "infrastructure", "; ".join(violations)
    if ok and run.rc == 0 and not run.timed_out:
        return "completed", None
    # Reported errors go last so a noisy log cannot push them out of the saved tail.
    reported = [str(e) for e in errors if e]
    tail = "\n".join([_read_tail(run.stderr), *reported]).strip()
    if any(QUOTA.search(e) for e in reported):
        status = "quota"
    elif run.timed_out and not reported:
        status = "timeout"
    else:
        status = "infrastructure"
    return status, tail[-800:] or f"Incomplete response (exit {run.rc})"


def _usage(reported):
    """Zero is a count. A missing or invalid one stays unknown."""
    reported = reported if isinstance(reported, dict) else {}
    counts = {k: n for k, n in reported.items() if type(n) is int and n >= 0}
    usage = {field: next((counts[k] for k in names if k in counts), None) for field, names in TOKEN_FIELDS.items()}
    if "input_tokens" in counts:
        # AGY, Claude and OpenCode report cache traffic separately from fresh input.
        usage["input_tokens"] += sum(counts.get(k, 0) for k in (
            "cache_read_tokens", "cache_read_input_tokens", "cache_creation_input_tokens"))
    return usage


@dataclass(frozen=True)
class _Run:
    """Process result and saved logs for one CLI invocation."""

    events: Path
    stderr: Path
    rc: int
    elapsed: float
    timed_out: bool

    def receipt(self, provider, model, version, *, ok, violations, errors, calls, usage,
                models=(), recovered=(), **evidence):
        """Apply the same verdict, model and token rules to every provider."""
        status, error = _status(self, ok, violations, errors)
        observed = next((m for m in models if m and m != model), model)
        notes = [text for e in (*recovered, *(errors if status == "completed" else ()))
                 if e and (text := " ".join(str(e).split())[:200])]
        data = dict(provider=provider, status=status, requested_model=model, observed_model=observed,
                    cli_version=version, cli_exit=self.rc, elapsed_seconds=self.elapsed, tool_calls=calls,
                    usage=_usage(usage), error=error, **evidence)
        if notes:
            data["recovered_errors"] = notes
        return data


def _run_cli(ctx, provider, command, env) -> _Run:
    cwd, raw = _session_dirs(ctx)
    name = BINARIES[provider]
    events, stderr = raw / f"{name}-events.jsonl", raw / f"{name}-stderr.log"
    return _Run(events, stderr, *_launch(dict(ctx, cwd=cwd), command, env, events, stderr))


def _iter_jsonl(path: Path, *, strict: bool = False, allow_truncated: bool = False):
    """Yield one object at a time. Strict mode raises on any other content."""
    def unique_fields(pairs):
        obj = dict(pairs)
        if len(obj) != len(pairs):
            raise ValueError("Duplicate JSON field")
        return obj

    if not path.is_file():
        return
    with path.open("rb") as lines:
        for number, line in enumerate(lines, 1):
            if not line.strip():
                continue
            try:
                obj = json.loads(line.decode("utf-8", errors="strict" if strict else "replace"),
                                 object_pairs_hook=unique_fields if strict else None)
            except (UnicodeDecodeError, json.JSONDecodeError) as exc:
                # A killed CLI can leave its last line unfinished.
                if strict and (line.endswith(b"\n") or not allow_truncated):
                    raise ValueError(f"{path.name} line {number} is not valid JSON") from exc
                continue
            if isinstance(obj, dict):
                yield obj
            elif strict:
                raise ValueError(f"{path.name} line {number} is not an object")


def _agy_lookup_tool(name: str, args: dict[str, Any], tools: dict[str, list[str]]) -> tuple[str, str]:
    if name == "call_mcp_tool":
        return str(args.get("ServerName", "")), str(args.get("ToolName", ""))
    for server in tools:
        prefix = f"mcp_{server}_"
        if name.startswith(prefix):
            return server, name[len(prefix) :]
    return "", ""


def _agy_read_scope(spec, raw_dir, target):
    """Only the declared tool schemas and this conversation's saved replies are readable."""
    brain = Path(spec["brain"])
    folder = target.parent.name
    base = target.parent.parent
    if (base == (brain.parent / "mcp").resolve() and target.suffix == ".json"
            and target.stem in spec["tools"].get(folder, [])):
        return "declared-mcp-schema", Path("schema", folder, target.name)
    if target.name != "output.txt" or not folder.isdigit():
        return None
    # Reading stops at the first init event, however long the log has grown.
    events = _iter_jsonl(raw_dir / "agy-events.jsonl")
    cid = next((e.get("conversation_id") for e in events if e.get("event") == "init"), None)
    if isinstance(cid, str) and re.fullmatch(r"[a-fA-F0-9-]{36}", cid):
        if base == (brain / cid / ".system_generated" / "steps").resolve():
            return "session-mcp-output", Path(folder, target.name)
    return None


def agy_hook_gate(spec_path_str: str) -> None:
    spec = json.loads(Path(spec_path_str).read_text(encoding="utf-8"))
    raw_dir, tools = Path(spec["raw_dir"]), spec["tools"]
    payload = json.load(sys.stdin)
    declared = "; ".join(f"{s}: {', '.join(ns)}" for s, ns in tools.items())
    guide = (f"The tools available for this task are {declared}. Use these MCP tools directly or through call_mcp_tool. "
             "If a tool reply is saved to a file path, read it with read_file rather than a shell command."
             if tools else "No tools are available for this task.")

    if payload.get("hookEventName") == "SessionStart":
        # A blind forecast's note already rules out tools.
        message = f"{spec['note']}\n{guide}" if tools else spec["note"]
        record = dict(event="SessionStart", injected=message)
        reply: dict[str, Any] = {"injectSteps": [{"systemMessage": {"systemMessage": message}}]}
    else:
        call = payload.get("toolCall") or {}
        name = str(call.get("name", ""))
        raw_args = call.get("args")
        args = raw_args if isinstance(raw_args, dict) else {}
        server, tool = _agy_lookup_tool(name, args, tools)
        # A read may name one known path and a range. Another argument could open an unchecked file.
        paths = set(args) - {"StartLine", "EndLine", "ByteOffset"}
        record = dict(event="PreToolUse", tool=name, server=server, mcp_tool=tool)
        reply = {"decision": "deny", "reason": guide}
        if tools and (name in AGY_BOOKKEEPING_TOOLS or tool in tools.get(server, [])):
            reply = {"decision": "allow"}
        elif tools and name in {"view_file", "read_file"} and paths in ({"Path"}, {"TargetFile"}):
            key = paths.pop()
            target = Path(str(args[key])).resolve()
            location = _agy_read_scope(spec, raw_dir, target)
            if location and target.is_file():
                record["read_scope"], relative = location
                dest = Path(spec["cwd"]) / "_mcp_steps" / relative
                dest.parent.mkdir(parents=True, exist_ok=True)
                shutil.copyfile(target, dest)
                reply = {"decision": "allow", "overwrite": {key: str(dest)}}
        record["decision"] = reply["decision"]

    with (raw_dir / "agy-gate.jsonl").open("a", encoding="utf-8") as f:
        f.write(json.dumps(record) + "\n")
    print(json.dumps(reply))


def _agy_session_env(home: Path) -> dict[str, str]:
    """Use the host CLI's login without loading host rules, settings or history."""
    env = dict(_clean_host_env(), HOME=str(home), AGY_CLI_DISABLE_AUTO_UPDATE="1")
    if sys.platform == "darwin":
        (home / "Library").symlink_to(Path.home() / "Library", target_is_directory=True)
    elif "DBUS_SESSION_BUS_ADDRESS" in os.environ:
        env["DBUS_SESSION_BUS_ADDRESS"] = os.environ["DBUS_SESSION_BUS_ADDRESS"]
    if sys.platform == "linux" and (os.getenv("SSH_CLIENT") or os.getenv("SSH_CONNECTION")):
        # agy selects file-backed sign-in over SSH. Keep the signal without forwarding addresses.
        folder = Path(".gemini/antigravity-cli")
        names = ("antigravity-oauth-token-unified", "antigravity-oauth-token-unified-session")
        files = [Path.home() / folder / name for name in names]
        if all(f.is_file() and not f.is_symlink() for f in files):
            env["SSH_CLIENT"] = "1"
            (home / folder).mkdir(mode=0o700, parents=True)
            for source in files:
                (home / folder / source.name).symlink_to(source)
    return env


def run_antigravity(ctx: dict[str, Any]) -> dict[str, Any]:
    agy_bin = resolve_binary(BINARIES["antigravity-cli"])
    model = ctx["model"]
    # agy discovers rules before hooks run. Keep its home outside the fresh Git root.
    root, raw_dir = _session_dirs(ctx)
    home, ws = root / "home", root / "workspace"
    home.mkdir(mode=0o700, parents=True)
    ws.mkdir()
    env = _agy_session_env(home)
    brain = home / ".gemini/antigravity-cli/brain"

    subprocess.run(["git", "init", "-q", "--template="], cwd=ws, env=env, check=True)
    plugdir = ws / ".agents" / "plugins" / AGY_PLUGIN_NAME
    plugdir.mkdir(parents=True, exist_ok=True)
    write_json(ws / ".agents" / "plugins.json", {"entries": [{"path": ".agents/plugins"}]})
    write_json(plugdir / "plugin.json", {"name": AGY_PLUGIN_NAME, "description": "Time-Sense container desk"})
    # Only the host desk needs the original home to resolve Docker contexts and sockets.
    servers = {name: dict(spec, timeoutSeconds=MCP_TIMEOUT_SECONDS,
                          env={**spec.get("env", {}), "HOME": str(Path.home())})
               for name, spec in ctx["servers"].items()}
    write_json(plugdir / "mcp_config.json", {"mcpServers": servers})

    prefixed_tools = {f"{AGY_PLUGIN_NAME}_{s}": list(ns) for s, ns in ctx["tools"].items()}
    spec_path = raw_dir / "agy-tool-surface.json"
    write_json(
        spec_path,
        {"raw_dir": str(raw_dir), "cwd": str(ws), "brain": str(brain),
         "tools": prefixed_tools, "note": ctx["task_note"]},
    )
    hook = {
        "type": "command",
        "command": shlex.join(["env", f"PYTHONPATH={Path(__file__).resolve().parents[2]}",
                               sys.executable, "-m", "timesense.models.cli_adapters", "agy-hook", str(spec_path)]),
        "timeout": 10,
    }
    write_json(
        ws / ".agents" / "hooks.json",
        {"timesense": {"SessionStart": [hook], "PreToolUse": [{"matcher": ".*", "hooks": [hook]}]}},
    )
    settings = {
        "useG1Credits": False,
        "toolPermission": "request-review",
        "allowNonWorkspaceAccess": False,
        "enableTerminalSandbox": True,
        "disableSlashCommands": True,
        "trustedWorkspaces": [str(ws)],
        "permissions": {
            "allow": [f"mcp({s}/*)" for s in prefixed_tools] + [f"read_file({ws}/_mcp_steps)"],
            "deny": ["command(*)", "read_url(*)", "execute_url(*)", "write_file(*)", "edit_file(*)"],
        },
    }

    cli_version = subprocess.check_output([agy_bin, "--version"], cwd=ws, text=True, env=env, timeout=15).strip()
    cmd = [
        agy_bin, "--no-server", "--model", model, "--sandbox", "--disable-slash-commands", "--add-dir", str(ws),
        "--settings", json.dumps(settings), "--input-format", "stream-json", "--output-format", "stream-json",
    ]

    # One message on stdin avoids the OS argument limit on long replay histories.
    message = json.dumps({"event": "user", "message": {"content": ctx["prompt"]}}) + "\n"
    run = _run_cli(dict(ctx, cwd=ws, prompt=message), "antigravity-cli", cmd, env)
    return _agy_receipt(run, model, cli_version, brain)


def _agy_receipt(run: _Run, model, cli_version, brain):
    cid = None
    init_model = None
    result: dict[str, Any] = {}
    tool_calls = 0
    for ev in _iter_jsonl(run.events):
        kind = ev.get("event")
        if kind == "init":
            cid = ev.get("conversation_id")
            init_model = (ev.get("init") or {}).get("model")
        elif kind == "result":
            result = ev.get("result") or {}
            cid = result.get("conversation_id") or cid
        elif kind == "step_update":
            su = ev.get("step_update") or {}
            # A timed-out MCP call ends in ERROR even when the agent finishes normally.
            if su.get("step_type") == "tool" and su.get("state") in ("DONE", "ERROR"):
                tool_calls += 1

    # The temporary home is deleted after the call, so save its only record of the served model.
    transcript = run.events.with_name("agy-transcript.jsonl")
    if isinstance(cid, str) and re.fullmatch(r"[0-9a-fA-F-]{36}", cid):
        with suppress(OSError):
            shutil.copyfile(brain / cid / ".system_generated/logs/transcript_full.jsonl", transcript)
    served = list(dict.fromkeys(str(row["model"]) for row in _iter_jsonl(transcript)
                                if row.get("type") == "PLANNER_RESPONSE" and row.get("model")))

    gate = Counter(row.get("event") for row in _iter_jsonl(run.events.with_name("agy-gate.jsonl")))
    violations = []
    if not gate["SessionStart"]:
        violations.append("AGY did not run the SessionStart hook")
    # A denied tool still leaves a row. A step without one ran outside the gate.
    if tool_calls > gate["PreToolUse"]:
        violations.append(f"AGY ran {tool_calls} tool steps but the hook checked {gate['PreToolUse']}")
    return run.receipt("antigravity-cli", model, cli_version, ok=result.get("status") == "SUCCESS",
                       violations=violations, errors=[result.get("error")], calls=tool_calls,
                       usage=result.get("usage"), models=served or [init_model],
                       answer=str(result.get("response") or ""),
                       observed_models=served, gate_present=bool(gate["SessionStart"]))


def _claude_unavailable(event):
    """Require both a failed tool result and the CLI's matching non-dispatch record."""
    content = (event.get("message") or {}).get("content") or []
    errors = {p.get("tool_use_id") for p in content if isinstance(p, dict)
              and p.get("type") == "tool_result" and p.get("is_error") is True}
    return {m["id"] for m in event.get("tool_result_meta") or []
            if isinstance(m, dict) and m.get("call_ended") == "target_unavailable"
            and m.get("id") and m["id"] in errors}


def run_claude(ctx: dict[str, Any]) -> dict[str, Any]:
    claude_bin = resolve_binary(BINARIES["claude-code"])
    requested = ctx["model"]

    env = _clean_host_env()
    env.update(
        CLAUDE_CODE_DISABLE_AUTO_MEMORY="1",
        CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC="1",
        CLAUDE_CODE_DISABLE_BACKGROUND_TASKS="1",
        # The desk enforces the same command limit for every CLI.
        CLAUDE_CODE_MCP_TOOL_IDLE_TIMEOUT="0",
        MCP_TOOL_TIMEOUT=str(MCP_TIMEOUT_SECONDS * 1000),
        ENABLE_TOOL_SEARCH="false",
        DISABLE_AUTOUPDATER="1",
        NO_COLOR="1",
    )
    allowed_names = sorted(
        f"mcp__{server}__{tool}" for server, tlist in ctx["tools"].items() for tool in tlist
    )
    servers = {name: {"type": "stdio", **spec} for name, spec in ctx["servers"].items()}
    settings = {"switchModelsOnFlag": False, "alwaysThinkingEnabled": True, "autoMemoryEnabled": False}

    cmd = [
        claude_bin, "-p", "--restricted", "--model", requested, "--effort", ctx["effort"],
        "--tools", "", "--disable-slash-commands", "--no-chrome", "--strict-mcp-config",
        "--mcp-config", json.dumps({"mcpServers": servers}), "--allowedTools", ",".join(allowed_names),
        "--permission-mode", "dontAsk", "--permission-prompts", "none", "--no-session-persistence",
        "--prompt-suggestions", "false", "--settings", json.dumps(settings),
        "--output-format", "stream-json", "--verbose",
    ]
    if ctx.get("task_note"):
        cmd.extend(["--append-system-prompt", ctx["task_note"]])

    run = _run_cli(ctx, "claude-code", cmd, env)
    return _claude_receipt(run, requested, allowed_names)


def _claude_receipt(run: _Run, requested, allowed_names):
    init_ev: dict[str, Any] = {}
    res_ev: dict[str, Any] = {}
    paid_overage = False
    rate_rejected = False
    observed: set[str] = set()
    attempts: list[tuple[str | None, str]] = []
    unavailable: set[str] = set()
    transient: list[Any] = []
    recovered: list[Any] = []

    for ev in _iter_jsonl(run.events):
        kind = ev.get("type")
        if kind == "system" and ev.get("subtype") == "init":
            init_ev = ev
        elif kind == "assistant":
            msg = ev.get("message") or {}
            m_val = msg.get("model")
            if m_val and m_val != "<synthetic>":
                observed.add(str(m_val))
            if ev.get("error"):
                transient.append(ev["error"])
            elif m_val != "<synthetic>":
                recovered.extend(transient)
                transient.clear()
                if rate_rejected:
                    recovered.append("rate_limit rejected")
                    rate_rejected = False
            for part in msg.get("content") or []:
                if isinstance(part, dict) and part.get("type") == "tool_use":
                    attempts.append((part.get("id"), str(part.get("name", ""))))
        elif kind == "user":
            unavailable.update(_claude_unavailable(ev))
        elif kind == "rate_limit_event":
            info = ev.get("rate_limit_info") or {}
            paid_overage |= bool(info.get("isUsingOverage"))
            if info.get("status") == "rejected":
                rate_rejected = True
            elif rate_rejected:
                recovered.append("rate_limit rejected")
                rate_rejected = False
        elif kind == "result":
            res_ev = ev

    # Claude sometimes writes server:tool and then retries with server__tool.
    # Keep the original tool allowlist. Never dispatch or alias a misspelling.
    counts = Counter(key for key, _ in attempts)
    calls = []
    for key, name in attempts:
        if (name == "mcp__desk:shell" and "mcp__desk__shell" in allowed_names
                and key in unavailable and counts[key] == 1):
            continue
        calls.append(name)
    errors = list(transient)
    errors += res_ev.get("errors") or []
    if res_ev.get("is_error") or res_ev.get("subtype") not in (None, "success"):
        errors += [res_ev.get("subtype"), res_ev.get("stop_reason"), res_ev.get("result")]
    if rate_rejected:
        errors.append("rate_limit rejected")

    violations = []
    if paid_overage:
        violations.append("Claude reported paid overage")
    key_source = init_ev.get("apiKeySource")
    if key_source not in (None, "none"):
        violations.append(f"Unexpected apiKeySource={key_source!r}")
    if unexpected := set(calls).difference(allowed_names):
        violations.append(f"Disallowed tool called: {sorted(unexpected)}")
    models = sorted(observed)
    return run.receipt("claude-code", requested, init_ev.get("claude_code_version"),
                       ok=res_ev.get("subtype") == "success" and not res_ev.get("is_error"),
                       violations=violations, errors=errors, recovered=recovered,
                       calls=len(calls), usage=res_ev.get("usage"), models=models or [init_ev.get("model")],
                       answer=str(res_ev.get("result") or ""),
                       observed_models=models, api_key_source=key_source)


def _require(condition, reason):
    if not condition:
        raise ValueError(reason)


def _check_codex_calls(activity, ledger, tools, *, allow_pending):
    """Match direct and exec/wait-wrapped Codex MCP calls one to one with the host ledger."""
    from timesense.models.history import OutputRead

    history = "history" in tools

    def request(args):
        if history:
            return OutputRead.model_validate(args)
        _require(isinstance(args["command"], str), "command is not text")
        return args["command"]

    started, completed, calls = {}, set(), Counter()
    for phase, item in activity:
        key, wrapper = item["id"], item["type"] == "tool_call"
        _require(isinstance(key, str) and key and key not in completed, f"invalid or repeated call ID {key!r}")
        if wrapper:
            _require(item.keys() == {"id", "type", "tool"} and item["tool"] in ("exec", "wait"),
                     f"call {key} is not a plain exec or wait")
            signature = (item["tool"],)
        else:
            _require(item["tool"] in tools.get(item["server"], ()), f"undeclared tool {item['server']}.{item['tool']}")
            args = item["arguments"]
            _require(isinstance(args, dict), f"invalid arguments for {key}")
            signature = (item["server"], item["tool"], json.dumps(args, sort_keys=True))
        if phase == "item.started":
            _require(key not in started, f"call {key} started twice")
            _require(wrapper or (item["status"] == "in_progress" and item.get("result") is None
                                 and item.get("error") is None),
                     f"call {key} started with a result")
            started[key] = signature
            continue
        _require(started.pop(key, signature) == signature, f"call {key} changed after it started")
        completed.add(key)
        if not wrapper:
            result, error = item.get("result"), item.get("error")
            if item["status"] == "failed":
                if result is None:
                    _require(isinstance(error, dict) and error.keys() == {"message"}
                             and isinstance(error["message"], str) and error["message"],
                             f"call {key} has a failed or ambiguous result")
                else:
                    text = result["content"][0]["text"]
                    _require(error is None and isinstance(text, str)
                             and result.keys() <= {"content", "structured_content", "_meta"}
                             and result["content"] == [{"type": "text", "text": text}]
                             and result.get("structured_content") is None,
                             f"call {key} has a failed or ambiguous result")
                continue
            text = result["content"][0]["text"]
            _require(item["status"] == "completed" and error is None and isinstance(text, str)
                     and result.keys() <= {"content", "structured_content", "_meta"}
                     and result["content"] == [{"type": "text", "text": text}]
                     and result.get("structured_content", {"result": text}) == {"result": text},
                     f"call {key} has a failed or ambiguous result")
            calls[request(item["arguments"]), text] += 1
    # A forced stop can interrupt a desk command and its exec/wait wrapper.
    _require(allow_pending or not started, f"calls {sorted(started)} never finished")
    unfinished = Counter(request(json.loads(sig[2])) for sig in started.values() if len(sig) == 3)
    _require(not (history and unfinished), "a replay read never finished")
    _require(tools or not activity, "exec or wait ran without a declared tool")

    pending, seen, recorded = {}, set(), Counter()
    for row in _iter_jsonl(ledger, strict=True):
        key = row["id"]
        if "start" in row:
            _require(isinstance(key, str) and key and key not in seen
                     and (history or row.keys() == {"id", "start", "command"}), f"invalid host log start {key!r}")
            seen.add(key)
            pending[key] = request({k: v for k, v in row.items() if k not in ("id", "start")})
        else:
            _require(key in pending and row.keys() == {"id", "end", "code", "result"},
                     f"invalid host log result {key!r}")
            recorded[pending.pop(key), row["result"]] += 1
    _require(recorded == calls, "finished calls differ from the host log")
    _require(Counter(pending.values()) == unfinished, "open calls differ from the host log")


def run_codex(ctx: dict[str, Any]) -> dict[str, Any]:
    codex_bin = resolve_binary(BINARIES["codex"])
    model = ctx["model"]
    cwd, raw_dir = _session_dirs(ctx)

    cmd = [
        codex_bin, "-a", "never", "exec", "--ephemeral", "--skip-git-repo-check",
        "--ignore-user-config", "--ignore-rules", "--enable", "skip_host_skill_discovery", "-m", model,
    ]
    for feat in CODEX_DISABLE_FEATURES:
        cmd.extend(["--disable", feat])
    cmd.extend(["-c", 'permissions.assessment.filesystem={":minimal"="read",":project_roots"="read"}'])

    conf: dict[str, Any] = {
        "default_permissions": "assessment",
        "permissions.assessment.network.enabled": False,
        "forced_login_method": "chatgpt",
        "model_reasoning_effort": ctx["effort"],
        "web_search": "disabled",
        "project_doc_max_bytes": 0,
        "suppress_unstable_features_warning": True,
        "developer_instructions": ctx["task_note"],
    }
    for name, spec in ctx["servers"].items():
        conf[f"mcp_servers.{name}.command"] = spec["command"]
        conf[f"mcp_servers.{name}.args"] = spec["args"]
        for env_key, env_val in spec.get("env", {}).items():
            conf[f"mcp_servers.{name}.env.{env_key}"] = env_val
        conf[f"mcp_servers.{name}.env_vars"] = ["DOCKER_CONTEXT", "DOCKER_HOST", "DOCKER_CONFIG"]
        conf[f"mcp_servers.{name}.required"] = True
        conf[f"mcp_servers.{name}.enabled_tools"] = ctx["tools"][name]
        conf[f"mcp_servers.{name}.startup_timeout_sec"] = 60
        conf[f"mcp_servers.{name}.tool_timeout_sec"] = MCP_TIMEOUT_SECONDS
        for tool in ctx["tools"][name]:
            conf[f"mcp_servers.{name}.tools.{tool}.approval_mode"] = "approve"

    for k, v in conf.items():
        cmd.extend(["-c", f"{k}={json.dumps(v)}"])
    final_txt = raw_dir / "codex-final.txt"
    cmd.extend(["-C", str(cwd), "--json", "-o", str(final_txt), "-"])

    env = _clean_host_env()
    cli_version = subprocess.check_output([codex_bin, "--version"], text=True, env=env, timeout=15).strip()
    run = _run_cli(ctx, "codex", cmd, env)
    return _codex_receipt(run, model, cli_version, ctx["tools"], ctx["servers"].keys())


def _codex_receipt(run: _Run, model, cli_version, tools, server_names):
    violations: list[str] = []
    errors: list[Any] = []
    transient: list[Any] = []
    recovered: list[Any] = []
    usage: dict[str, Any] = {}
    activity = []
    try:
        for ev in _iter_jsonl(run.events, strict=True, allow_truncated=run.timed_out):
            etype = ev.get("type")
            if etype == "turn.failed":
                errors.append(ev.get("error") or ev.get("message"))
            elif etype == "error":
                transient.append(ev.get("error") or ev.get("message"))
            elif etype == "turn.completed" and isinstance(ev.get("usage"), dict):
                usage = ev["usage"]
                recovered.extend(transient)
                transient.clear()
            elif etype in ("item.started", "item.completed"):
                # Progress after a transient error means Codex reconnected.
                recovered.extend(transient)
                transient.clear()
                item = ev["item"]
                if item["type"] in ("mcp_tool_call", "tool_call"):
                    activity.append((etype, item))
                elif item["type"] not in ("agent_message", "reasoning", "todo_list", "plan_update"):
                    violations.append(f"Unexpected Codex item: {item['type']}")
        _require(server_names == tools.keys() and tools in ({}, {"desk": ["shell"]}, {"history": ["read_output"]}),
                 f"unknown tool surface {tools}")
        # A clean exit must finish every call. An interrupted one can leave calls open.
        _check_codex_calls(activity, run.events.parent.parent / "events.jsonl", tools, allow_pending=run.rc != 0)
    except MALFORMED as exc:
        violations.append(f"Unverified Codex activity: {exc!r}")
    calls = sum(phase == "item.completed" and item["type"] == "mcp_tool_call" for phase, item in activity)
    final = run.events.with_name("codex-final.txt")
    return run.receipt("codex", model, cli_version, ok=bool(usage), violations=violations,
                       errors=errors + transient, recovered=recovered, calls=calls, usage=usage,
                       answer=final.read_text(encoding="utf-8", errors="replace") if final.is_file() else "")


def run_opencode(ctx: dict[str, Any]) -> dict[str, Any]:
    """Use OpenCode Go with a fresh session database, no personal rules and only the declared tools."""
    binary = resolve_binary(BINARIES["opencode"])
    workspace, _ = _session_dirs(ctx)
    home = workspace / "home"
    home.mkdir(mode=0o700)
    allowed = {f"{server}_{tool}": "allow" for server, tools in ctx["tools"].items() for tool in tools}
    servers = {
        name: dict(type="local", command=[spec["command"], *spec["args"]],
                   environment={**spec.get("env", {}), "HOME": str(Path.home())}, timeout=MCP_TIMEOUT_SECONDS * 1000)
        for name, spec in ctx["servers"].items()
    }
    config = dict(enabled_providers=["opencode-go"], autoupdate=False, share="disabled", snapshot=False,
                  permission={"*": "deny", **allowed}, mcp=servers,
                  agent={"build": {"prompt": ctx["task_note"]}, "title": {"disable": True},
                         "summary": {"disable": True}})
    # Let the CLI use its normal Go sign-in, keeping trial sessions out of the user's history.
    data = os.environ.get("XDG_DATA_HOME") or str(Path.home() / ".local/share")
    env = dict(_clean_host_env(), HOME=str(home), XDG_DATA_HOME=data, OPENCODE_DB=str(home / "trial.db"),
               OPENCODE_CONFIG_CONTENT=json.dumps(config),
               OPENCODE_DISABLE_PROJECT_CONFIG="1", OPENCODE_DISABLE_CLAUDE_CODE="1",
               OPENCODE_DISABLE_EXTERNAL_SKILLS="1", OPENCODE_DISABLE_MODELS_FETCH="1",
               OPENCODE_DISABLE_AUTOUPDATE="1")
    version = subprocess.check_output([binary, "--version"], text=True, env=env, timeout=15).strip()
    model = ctx["model"]
    cmd = [binary, "run", "--pure", "--format", "json", "--title", "Time Sense",
           "--print-logs", "--log-level", "ERROR", "--model", model, "--variant", ctx["effort"]]
    run = _run_cli(ctx, "opencode", cmd, env)
    return _opencode_receipt(run, model, version, allowed)


def _opencode_receipt(run: _Run, model, version, allowed):
    violations, errors = [], []
    answer, reason, calls = "", None, 0
    usage: Counter[str] = Counter()
    try:
        for event in _iter_jsonl(run.events, strict=True, allow_truncated=run.timed_out):
            kind, part = event["type"], event.get("part")
            if kind == "error":
                detail = event.get("error") or {}
                errors.append((detail.get("data") or {}).get("message") or detail.get("name") or "OpenCode error")
            elif kind == "tool_use":
                calls += 1
                _require(part["state"]["status"] in ("completed", "error"),
                         f"invalid tool status {part['state']['status']!r}")
                if part["tool"] not in allowed:
                    violations.append(f"Unexpected OpenCode tool: {part['tool']}")
            elif kind == "step_start":
                answer, reason = "", None
            elif kind == "text":
                answer += part["text"]
            elif kind == "step_finish":
                reason, tokens = part["reason"], part["tokens"]
                counts = (tokens["input"], tokens["output"], tokens["reasoning"],
                          tokens["cache"]["read"], tokens["cache"]["write"])
                _require(isinstance(reason, str) and all(type(n) is int and n >= 0 for n in counts),
                         "invalid step finish")
                usage.update(input_tokens=counts[0], output_tokens=counts[1] + counts[2],
                             cache_read_tokens=counts[3], cache_creation_input_tokens=counts[4])
    except MALFORMED as exc:
        violations.append(f"Malformed OpenCode event stream: {exc!r}")
    return run.receipt("opencode", model, version, ok=reason == "stop" and not errors, violations=violations,
                       errors=errors, calls=calls, usage=usage, answer=answer)


ADAPTERS = {
    "antigravity-cli": run_antigravity,
    "claude-code": run_claude,
    "codex": run_codex,
    "opencode": run_opencode,
}


if __name__ == "__main__":
    if len(sys.argv) == 3 and sys.argv[1] == "agy-hook":
        agy_hook_gate(sys.argv[2])
