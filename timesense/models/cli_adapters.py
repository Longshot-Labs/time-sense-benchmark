"""Run signed-in CLIs in an empty workspace with only the declared MCP tools.

The Antigravity hooks also run this module via python -m from the temporary workspace.
"""

import json
import os
import re
import shlex
import shutil
import signal
import subprocess
import sys
import time
from collections import Counter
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
TOKEN_FIELDS = ("input_tokens", "output_tokens", "cached_input_tokens")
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


def _launch(ctx, command, env, events_path, stderr_path):
    """Start the timeout, desk clock and checkpoints together at CLI launch."""
    timed_out = False
    with events_path.open("wb") as out, stderr_path.open("wb") as err:
        started = time.monotonic()
        deadline = started + ctx["timeout"]
        if ctx.get("on_start"):
            ctx["on_start"](started)
        proc = subprocess.Popen(command, cwd=ctx["cwd"], env=env, start_new_session=True,
                                stdin=subprocess.PIPE,
                                stdout=out, stderr=err)
        try:
            proc.communicate(ctx["prompt"].encode("utf-8"),
                             timeout=max(0, deadline - time.monotonic()))
        except subprocess.TimeoutExpired:
            timed_out = True
            try:
                os.killpg(proc.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            proc.communicate()
        elapsed = time.monotonic() - started
        if (timed_out or proc.returncode == 0) and ctx.get("on_stop"):
            ctx["on_stop"]()
        return proc.returncode, elapsed, timed_out


def _receipt(provider, model, version, *, status, rc, elapsed, calls, usage, error, observed=None, **evidence):
    """Keep the same clock, model and token fields for all four CLIs."""
    return dict(provider=provider, status=status, requested_model=model,
                observed_model=model if observed is None else observed,
                cli_version=version, cli_exit=rc, elapsed_seconds=elapsed, tool_calls=calls,
                usage={k: usage.get(k) for k in TOKEN_FIELDS}, error=error, **evidence)


def _split_input_usage(usage, read_field):
    """AGY and Claude report cache reads separately from fresh input."""
    fresh = usage.get("input_tokens")
    reads = usage.get(read_field) or 0
    writes = usage.get("cache_creation_input_tokens") or 0
    valid = all(type(n) is int and n >= 0 for n in (fresh, reads, writes))
    return dict(input_tokens=fresh + reads + writes if valid else None,
                cached_input_tokens=reads if valid else None, output_tokens=usage.get("output_tokens"))


def _iter_jsonl(path: Path, *, strict: bool = False, allow_truncated: bool = False) -> list[dict[str, Any]]:
    def unique_fields(pairs):
        obj = dict(pairs)
        if len(obj) != len(pairs):
            raise ValueError("Duplicate JSON field")
        return obj

    rows: list[dict[str, Any]] = []
    if not path.is_file():
        return rows
    raw_lines = path.read_bytes().split(b"\n")
    for index, raw_line in enumerate(raw_lines):
        trailing = allow_truncated and index == len(raw_lines) - 1
        try:
            line = raw_line.decode("utf-8", errors="strict" if strict else "replace").strip()
            if not line:
                continue
            obj = json.loads(line, object_pairs_hook=unique_fields if strict else None)
        except (UnicodeDecodeError, json.JSONDecodeError):
            if strict and not trailing:
                raise
            continue
        if isinstance(obj, dict):
            rows.append(obj)
        elif strict:
            raise ValueError("Expected a JSON object")
    return rows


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
    events = _iter_jsonl(raw_dir / "agy-events.jsonl")
    cid = next((e.get("conversation_id") for e in events if e.get("event") == "init"), None)
    if isinstance(cid, str) and re.fullmatch(r"[a-fA-F0-9-]{36}", cid):
        if base == (brain / cid / ".system_generated" / "steps").resolve():
            return "session-mcp-output", Path(folder, target.name)
    return None


def agy_hook_gate(spec_path_str: str) -> None:
    spec = json.loads(Path(spec_path_str).read_text(encoding="utf-8"))
    raw_dir = Path(spec["raw_dir"])
    cwd = Path(spec["cwd"])
    payload = json.load(sys.stdin)
    event = payload.get("hookEventName")
    if event == "SessionStart":
        with (raw_dir / "agy-gate.jsonl").open("a", encoding="utf-8") as f:
            f.write(json.dumps({"event": "SessionStart"}) + "\n")
        tool_desc = "; ".join(f"{s}: {', '.join(ns)}" for s, ns in spec["tools"].items())
        msg = (
            f"{spec['note']}\n"
            f"The tools available for this task are {tool_desc}. "
            "Use these MCP tools directly or through call_mcp_tool."
        )
        print(json.dumps({"injectSteps": [{"systemMessage": {"systemMessage": msg}}]}))
        return

    call = payload.get("toolCall") or {}
    name = str(call.get("name", ""))
    args = call.get("args") or {}
    server, tool = _agy_lookup_tool(name, args, spec["tools"])
    decision: dict[str, Any] = {"decision": "deny", "reason": "Use the task desk shell MCP tool."}
    read_scope = None

    if spec["tools"]:
        if name in AGY_BOOKKEEPING_TOOLS or tool in spec["tools"].get(server, []):
            decision = {"decision": "allow"}
        elif name in {"view_file", "read_file"}:
            key = "Path" if "Path" in args else "TargetFile"
            target = Path(str(args.get(key, ""))).resolve()
            location = _agy_read_scope(spec, raw_dir, target)
            if location and target.is_file():
                read_scope, relative = location
                dest = cwd / "_mcp_steps" / relative
                dest.parent.mkdir(parents=True, exist_ok=True)
                shutil.copyfile(target, dest)
                decision = {"decision": "allow", "overwrite": {key: str(dest)}}

    rec = dict(event="PreToolUse", tool=name, server=server, mcp_tool=tool, decision=decision["decision"])
    if read_scope:
        rec["read_scope"] = read_scope
    with (raw_dir / "agy-gate.jsonl").open("a", encoding="utf-8") as f:
        f.write(json.dumps(rec) + "\n")
    print(json.dumps(decision))


def _session_dirs(ctx):
    workspace = Path(ctx["cwd"]).resolve()
    logs = Path(ctx["raw_dir"]).resolve()
    workspace.mkdir(parents=True, exist_ok=True)
    logs.mkdir(parents=True, exist_ok=True)
    return workspace, logs


def _agy_session_env(home: Path) -> dict[str, str]:
    """Use the host CLI's login without loading host rules, settings or history."""
    env = dict(_clean_host_env(), HOME=str(home))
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
    agy_bin = resolve_binary("agy")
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

    events_path = raw_dir / "agy-events.jsonl"
    stderr_path = raw_dir / "agy-stderr.log"
    # One message on stdin avoids the OS argument limit on long replay histories.
    message = json.dumps({"event": "user", "message": {"content": ctx["prompt"]}}) + "\n"
    rc, elapsed, timed_out = _launch(dict(ctx, cwd=ws, prompt=message), cmd, env, events_path, stderr_path)

    cid = None
    init_model = None
    result_obj: dict[str, Any] = {}
    tool_calls = 0
    for ev in _iter_jsonl(events_path):
        kind = ev.get("event")
        if kind == "init":
            cid = ev.get("conversation_id")
            init_model = (ev.get("init") or {}).get("model")
        elif kind == "result":
            result_obj = ev.get("result") or {}
            cid = result_obj.get("conversation_id") or cid
        elif kind == "step_update":
            su = ev.get("step_update") or {}
            # A timed-out MCP call ends in ERROR even when the agent finishes normally.
            if su.get("step_type") == "tool" and su.get("state") in ("DONE", "ERROR"):
                tool_calls += 1

    seen_models: list[str] = []
    if isinstance(cid, str) and re.fullmatch(r"[0-9a-fA-F-]{36}", cid):
        t_full = brain / cid / ".system_generated" / "logs" / "transcript_full.jsonl"
        if t_full.is_file():
            for row in _iter_jsonl(t_full):
                if row.get("type") == "PLANNER_RESPONSE" and row.get("model"):
                    m_val = str(row["model"])
                    if m_val not in seen_models:
                        seen_models.append(m_val)

    gate_rows = _iter_jsonl(raw_dir / "agy-gate.jsonl")
    gate_started = any(r.get("event") == "SessionStart" for r in gate_rows)
    err_blob = json.dumps(result_obj.get("error") or "", ensure_ascii=False)
    if result_obj.get("status") != "SUCCESS":
        err_blob += " " + stderr_path.read_text(encoding="utf-8", errors="replace")[-2000:]

    if re.search(r"RESOURCE_EXHAUSTED|quota.{0,45}(?:exceed|exhaust|limit)|rate limit|429 too many", err_blob, re.I | re.S):
        status = "quota"
    elif timed_out and gate_started:
        status = "timeout"
    elif rc == 0 and result_obj.get("status") == "SUCCESS" and gate_started:
        status = "completed"
    else:
        status = "infrastructure"

    u = result_obj.get("usage") if isinstance(result_obj.get("usage"), dict) else {}
    if "input_tokens" in u and "cache_read_tokens" in u:
        usage = _split_input_usage(u, "cache_read_tokens")
    else:
        # Keep the reported prompt count for other schemas.
        usage = {
            "input_tokens": u.get("inputTokens") or u.get("prompt_tokens") or u.get("input_tokens"),
            "output_tokens": u.get("outputTokens") or u.get("completion_tokens") or u.get("output_tokens"),
            "cached_input_tokens": u.get("cachedTokens") or u.get("cached_input_tokens") or u.get("cache_read_tokens"),
        }
    observed = next((m for m in seen_models if m != model), seen_models[0] if seen_models else (init_model or model))
    return _receipt("antigravity-cli", model, cli_version, status=status, rc=rc, elapsed=elapsed,
                    calls=tool_calls, usage=usage, error=err_blob.strip()[-1200:] if status != "completed" else None,
                    observed=observed, attested_models=seen_models, gate_present=gate_started)


def _claude_unavailable(event):
    """Require both a failed tool result and the CLI's matching non-dispatch record."""
    content = (event.get("message") or {}).get("content") or []
    errors = {p.get("tool_use_id") for p in content if isinstance(p, dict)
              and p.get("type") == "tool_result" and p.get("is_error") is True}
    return {m["id"] for m in event.get("tool_result_meta") or []
            if isinstance(m, dict) and m.get("call_ended") == "target_unavailable"
            and m.get("id") and m["id"] in errors}


def run_claude(ctx: dict[str, Any]) -> dict[str, Any]:
    claude_bin = resolve_binary("claude")
    requested = ctx["model"]
    cwd, raw_dir = _session_dirs(ctx)

    env = _clean_host_env()
    env.update(
        CLAUDE_CODE_DISABLE_AUTO_MEMORY="1",
        CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC="1",
        CLAUDE_CODE_DISABLE_BACKGROUND_TASKS="1",
        # A silent command can use the remaining session, just as on other CLIs.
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

    events_path = raw_dir / "claude-events.jsonl"
    stderr_path = raw_dir / "claude-stderr.log"
    rc, elapsed, timed_out = _launch(ctx, cmd, env, events_path, stderr_path)

    init_ev: dict[str, Any] = {}
    res_ev: dict[str, Any] = {}
    rate_info: dict[str, Any] = {}
    observed: set[str] = set()
    attempts: list[tuple[str | None, str]] = []
    unavailable: set[str] = set()
    assistant_errors: list[str] = []

    for ev in _iter_jsonl(events_path):
        kind = ev.get("type")
        if kind == "system" and ev.get("subtype") == "init":
            init_ev = ev
        elif kind == "assistant":
            msg = ev.get("message") or {}
            m_val = msg.get("model")
            if m_val and m_val != "<synthetic>":
                observed.add(str(m_val))
            if ev.get("error"):
                assistant_errors.append(str(ev["error"]))
            for part in msg.get("content") or []:
                if isinstance(part, dict) and part.get("type") == "tool_use":
                    attempts.append((part.get("id"), str(part.get("name", ""))))
        elif kind == "user":
            unavailable.update(_claude_unavailable(ev))
        elif kind == "rate_limit_event":
            rate_info = ev.get("rate_limit_info") or rate_info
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
    reports = " ".join(
        [
            str(res_ev.get("subtype", "")),
            str(res_ev.get("stop_reason", "")),
            *assistant_errors,
            *[str(x) for x in (res_ev.get("errors") or [])],
            str(res_ev.get("result") or "") if res_ev.get("is_error") else "",
        ]
    )

    if rate_info.get("isUsingOverage"):
        status = "infrastructure"
        err_msg: str | None = "Aborted: Claude reported paid overage"
    elif rate_info.get("status") == "rejected" or re.search(
        r"rate[_ -]?limit|usage limit|out of .*usage|quota|hit your .* limit", reports, re.I
    ):
        status = "quota"
        err_msg = reports[:800]
    elif init_ev.get("apiKeySource") not in (None, "none"):
        status = "infrastructure"
        err_msg = f"Unexpected apiKeySource={init_ev.get('apiKeySource')!r}"
    elif any(c not in allowed_names for c in calls):
        status = "infrastructure"
        err_msg = f"Disallowed tool called: {sorted(set(calls) - set(allowed_names))}"
    elif timed_out:
        status = "timeout"
        err_msg = "Claude session timed out"
    elif rc == 0 and not res_ev.get("is_error") and res_ev.get("subtype") == "success":
        status = "completed"
        err_msg = None
    else:
        status = "infrastructure"
        err_msg = (reports.strip() or stderr_path.read_text(encoding="utf-8", errors="replace")[-800:])[:800]

    u = res_ev.get("usage") if isinstance(res_ev.get("usage"), dict) else {}
    usage = _split_input_usage(u, "cache_read_input_tokens")
    models = sorted(observed)
    served = next((m for m in models if m != requested), models[0] if models else (init_ev.get("model") or requested))
    return _receipt("claude-code", requested, init_ev.get("claude_code_version"),
                    status=status, rc=rc, elapsed=elapsed, calls=len(calls), usage=usage, error=err_msg,
                    observed=served, observed_models=models, api_key_source=init_ev.get("apiKeySource"))


def _codex_calls_match(activity: list[tuple[str, dict[str, Any]]], path: Path,
                       tools: dict[str, list[str]], *, allow_pending: bool = False) -> bool:
    """Reconcile direct and exec/wait-wrapped Codex MCP calls against the host ledger."""
    from timesense.models.history import OutputRead

    history = "history" in tools
    started, completed, calls = {}, set(), Counter()
    try:
        for phase, item in activity:
            key = item["id"]
            if not isinstance(key, str) or not key or key in completed:
                return False
            if item["type"] == "tool_call":
                if set(item) != {"id", "type", "tool"} or item["tool"] not in ("exec", "wait"):
                    return False
                signature = (item["tool"],)
            else:
                request = OutputRead.model_validate(item["arguments"]) if history else item["arguments"]["command"]
                if ((not history and not isinstance(request, str))
                        or item.get("error") is not None
                        or item["tool"] not in tools.get(item["server"], ())):
                    return False
                if phase == "item.started" and (item["status"] != "in_progress" or item.get("result") is not None):
                    return False
                signature = (item["server"], item["tool"], request)
            if phase == "item.started":
                if key in started:
                    return False
                started[key] = signature
                continue
            if started.pop(key, signature) != signature:
                return False
            completed.add(key)
            if item["type"] == "mcp_tool_call":
                result = item["result"]
                text = result["content"][0]["text"]
                if (item["status"] != "completed" or not isinstance(text, str)
                        or set(result) - {"content", "structured_content", "_meta"}
                        or result["content"] != [{"type": "text", "text": text}]
                        or result.get("structured_content", {"result": text}) != {"result": text}):
                    return False
                calls[request, text] += 1
        # A forced stop can interrupt a desk command and its exec/wait wrapper.
        unfinished = Counter(sig[2] for sig in started.values() if len(sig) == 3)
        if (started and not allow_pending) or (history and unfinished) or (activity and not (calls or unfinished)):
            return False

        pending, seen, recorded = {}, set(), Counter()
        for event in _iter_jsonl(path, strict=True):
            key = event["id"]
            if not isinstance(key, str) or not key:
                return False
            if "start" in event and key not in seen and (history or set(event) == {"id", "start", "command"}):
                seen.add(key)
                req = (OutputRead.model_validate({k: v for k, v in event.items() if k not in ("id", "start")})
                       if history else event["command"])
                if not history and not isinstance(req, str):
                    return False
                pending[key] = req
            elif set(event) == {"id", "end", "code", "result"}:
                recorded[pending.pop(key), event["result"]] += 1
            else:
                return False
        return (recorded, Counter(pending.values())) == (calls, unfinished)
    except (IndexError, KeyError, OSError, TypeError, ValueError):
        return False


def run_codex(ctx: dict[str, Any]) -> dict[str, Any]:
    codex_bin = resolve_binary("codex")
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
    events_path = raw_dir / "codex-events.jsonl"
    stderr_path = raw_dir / "codex-stderr.log"
    rc, elapsed, timed_out = _launch(ctx, cmd, env, events_path, stderr_path)

    errors: list[str] = []
    usage: dict[str, Any] = {}
    other_tools: list[Any] = []
    tool_calls = 0
    activity = []
    known_tools = (ctx["tools"] in ({}, {"desk": ["shell"]}, {"history": ["read_output"]})
                   and ctx["servers"].keys() == ctx["tools"].keys())
    try:
        events = _iter_jsonl(events_path, strict=True, allow_truncated=timed_out)
    except ValueError:
        events = []
        other_tools.append("malformed Codex event stream")
    for ev in events:
        etype = ev.get("type")
        if etype in ("turn.failed", "error"):
            errors.append(str(ev.get("error") or ev.get("message") or ""))
        elif etype == "turn.completed" and isinstance(ev.get("usage"), dict):
            usage = ev["usage"]
        elif etype in ("item.started", "item.completed"):
            item = ev.get("item")
            if not isinstance(item, dict):
                other_tools.append("malformed Codex item")
                continue
            itype = item.get("type")
            if itype in ("mcp_tool_call", "tool_call"):
                if itype == "mcp_tool_call" and etype == "item.completed":
                    tool_calls += 1
                activity.append((etype, item))
            elif itype not in ("agent_message", "reasoning", "todo_list", "plan_update"):
                other_tools.append(itype)

    err_str = " ".join(errors)
    stderr_tail = stderr_path.read_text(encoding="utf-8", errors="replace")[-2000:]
    combined_lower = (err_str + " " + stderr_tail).lower()
    is_quota = any(s in combined_lower for s in ("usage limit", "quota", "rate limit", "429 too many", "resets at"))
    allow_pending = (timed_out and rc not in (None, 0)) or (is_quota and not (rc == 0 and usage))
    if not other_tools and (
        not known_tools or not _codex_calls_match(
            activity, raw_dir.parent / "events.jsonl", ctx["tools"], allow_pending=allow_pending)
    ):
        other_tools.append("unverified Codex activity")
    if other_tools:
        status = "infrastructure"
        err_msg: str | None = f"Unexpected tools: {other_tools}"
    elif rc == 0 and usage:
        status = "completed"
        err_msg = None
    elif is_quota:
        status = "quota"
        err_msg = (err_str or stderr_tail)[-900:]
    elif timed_out:
        status = "timeout"
        err_msg = "Codex session timed out"
    else:
        status = "infrastructure"
        err_msg = (err_str or stderr_tail)[-900:]

    return _receipt("codex", model, cli_version, status=status, rc=rc, elapsed=elapsed,
                    calls=tool_calls, usage=usage, error=err_msg)


def run_opencode(ctx: dict[str, Any]) -> dict[str, Any]:
    """Use OpenCode Go with a fresh session database, no personal rules and only the declared tools."""
    binary = resolve_binary("opencode")
    raw = Path(ctx["raw_dir"])
    raw.mkdir(parents=True, exist_ok=True)
    home = Path(ctx["cwd"]) / "home"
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
    events, stderr = raw / "opencode-events.jsonl", raw / "opencode-stderr.log"
    rc, elapsed, timed_out = _launch(ctx, cmd, env, events, stderr)

    answer, errors = [], []
    reason, calls = None, 0
    usage = dict(input_tokens=0, output_tokens=0, cached_input_tokens=0)
    for event in _iter_jsonl(events, strict=True, allow_truncated=timed_out):
        kind, part = event["type"], event.get("part", {})
        if kind == "error":
            detail = event.get("error") or {}
            errors.append(detail.get("data", {}).get("message") or detail.get("name") or "OpenCode error")
        elif kind == "tool_use":
            if part["tool"] not in allowed or part["state"]["status"] != "completed":
                errors.append(f"Unexpected or failed OpenCode tool: {part['tool']}")
            calls += 1
        elif kind == "step_start":
            answer.clear()
            reason = None
        elif kind == "text":
            answer.append(part["text"])
        elif kind == "step_finish":
            reason = part["reason"]
            tokens = part["tokens"]
            cache = tokens["cache"]
            usage["input_tokens"] += tokens["input"] + cache["read"] + cache["write"]
            usage["cached_input_tokens"] += cache["read"]
            usage["output_tokens"] += tokens["output"] + tokens["reasoning"]
    (raw / "opencode-final.txt").write_text("".join(answer))
    # OpenCode can retry a quota error until the deadline with only a stderr log.
    error = "\n".join(errors) or stderr.read_text(errors="replace")
    if not errors and not timed_out and rc == 0 and reason == "stop":
        status = "completed"
    elif re.search(r"rate.?limit|usage limit|subscription has ended|quota|429 too many", error, re.I):
        status = "quota"
    elif timed_out and not errors:
        status = "timeout"
    else:
        status = "infrastructure"
    message = (error[:800] or "Incomplete OpenCode response") if status in ("quota", "infrastructure") else None
    return _receipt("opencode", model, version, status=status, rc=rc, elapsed=elapsed,
                    calls=calls, usage=usage, error=message)


ADAPTERS = {
    "antigravity-cli": run_antigravity,
    "claude-code": run_claude,
    "codex": run_codex,
    "opencode": run_opencode,
}


if __name__ == "__main__":
    if len(sys.argv) == 3 and sys.argv[1] == "agy-hook":
        agy_hook_gate(sys.argv[2])
