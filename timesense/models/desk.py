"""Host MCP surface. Commands run only as UID 1000 inside this session's container."""

import json
import subprocess
import sys
import time
import uuid
from pathlib import Path

from mcp.server.mcpserver import MCPServer
from pydantic import StrictStr

from timesense.models.queue_gate import mask_budget

desk = MCPServer("desk")
MAX_OUTPUT = 32000
COMMAND_TIMEOUT = 600


def record(**event):
    # Each write is one locally owned append. The container has no mount here.
    with (log_dir / "events.jsonl").open("ab", buffering=0) as f:
        f.write((json.dumps(event) + "\n").encode())


def shell_command(command, budget):
    # A background child can hold the output pipe open, so time the whole pipeline and let tail flush on TERM.
    program = ('ulimit -c 0 || exit 1; trap : TERM; '
               'if [ -r /etc/timesense-env.sh ]; then . /etc/timesense-env.sh; fi; '
               'bash --norc -c "$1" 2>&1 | (trap "" TERM; exec tail -c "$2"); '
               'exit "${PIPESTATUS[0]}"')
    return ["timeout", "-k", "2", f"{budget:.3f}", "/bin/bash", "--norc",
            "-c", program, "desk", command, str(MAX_OUTPUT)]


def run_in_container(command, budget):
    if budget < 0.1:
        return 124, "Session has ended."
    try:
        run = subprocess.run([docker, "exec", "-u", "1000:1000", "-w", "/work/repo", container,
                              *shell_command(command, budget)],
                             stdin=subprocess.DEVNULL, capture_output=True, timeout=budget + 6)
    except subprocess.TimeoutExpired:
        return 124, "The shell timed out."
    except (OSError, ValueError):
        return 126, "Shell command could not start. Check command length."
    output = run.stdout[-MAX_OUTPUT:].decode(errors="replace")
    if run.returncode and run.stderr and not output:
        output = "Docker could not execute the workspace command."
    if run.returncode == 124:
        output += "\nCommand timed out."
    return run.returncode, output


@desk.tool()
def shell(command: StrictStr) -> str:
    """Run Bash in /work/repo. Commands time out after 600s and return the last 32000 bytes. Wait for every call to finish before submitting."""
    origin, cap = json.loads((log_dir / "clock.json").read_text())
    key = uuid.uuid4().hex[:12]
    record(id=key, start=time.monotonic() - origin, command=command)
    code, output = run_in_container(command, min(COMMAND_TIMEOUT, cap - (time.monotonic() - origin)))
    result = f"Exit {code}\n{mask_budget(output)}"
    record(id=key, end=time.monotonic() - origin, code=code, result=result)
    return result


if __name__ == "__main__":
    container, directory, docker = sys.argv[1:]
    log_dir = Path(directory)
    desk.run()
