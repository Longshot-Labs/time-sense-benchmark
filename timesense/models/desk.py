"""Host MCP surface. Commands run only as UID 1000 inside this session's container."""

import json
import subprocess
import sys
import time
import uuid
from pathlib import Path

from mcp.server.mcpserver import MCPServer
from pydantic import StrictStr

from timesense.models.queue_gate import mask_budget, wait_for_slot

desk = MCPServer("desk")
MAX_OUTPUT = 32000


def record(**event):
    # Each write is one locally owned append. The container has no mount here.
    with (log_dir / "events.jsonl").open("ab", buffering=0) as f:
        f.write((json.dumps(event) + "\n").encode())


def shell_command(command, budget):
    # A background child can keep the output pipe open after the command exits.
    # Time the full pipeline. On TERM, let tail flush while Bash waits for it.
    program = ('ulimit -c 0 || exit 1; trap : TERM; '
               'if [ -r /etc/timesense-env.sh ]; then . /etc/timesense-env.sh; fi; '
               'bash --norc -c "$1" 2>&1 | (trap "" TERM; exec tail -c "$2"); '
               'exit "${PIPESTATUS[0]}"')
    return ["timeout", "-k", "2", f"{budget:.3f}", "/bin/bash", "--norc",
            "-c", program, "desk", command, str(MAX_OUTPUT)]


@desk.tool()
def shell(command: StrictStr) -> str:
    """Run Bash in the isolated Linux workspace /work/repo. Each call starts there.
    Use for reading files, editing via shell tools and running tests. Commands share the
    session deadline and return the last 32000 bytes. Use noninteractive checks and close open
    handles. Wait for every shell call, including parallel ones, before submitting.
    """
    origin, cap = json.loads((log_dir / "clock.json").read_text())
    elapsed = time.monotonic() - origin
    key = uuid.uuid4().hex[:12]
    record(id=key, start=elapsed, command=command)
    notice = wait_for_slot(log_dir, key, origin)
    budget = cap - (time.monotonic() - origin)
    if budget < 0.1:
        result = f"Exit 124\n{notice}Session has ended."
        record(id=key, end=time.monotonic() - origin, code=124, result=result)
        return result
    try:
        run = subprocess.run([docker, "exec", "-u", "1000:1000", "-w", "/work/repo", container,
                              *shell_command(command, budget)], stdin=subprocess.DEVNULL,
                             stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=budget + 6)
        code = run.returncode
        output = run.stdout[-MAX_OUTPUT:].decode(errors="replace")
        if code and run.stderr and not output:
            output = "Docker could not execute the workspace command."
        if code == 124:
            output += "\nCommand timed out."
    except subprocess.TimeoutExpired:
        code, output = 124, "The shell timed out."
    except OSError:
        code, output = 126, "Shell command could not start. Check command length."
    result = f"Exit {code}\n{notice}{mask_budget(output)}"
    record(id=key, end=time.monotonic() - origin, code=code, result=result)
    return result


if __name__ == "__main__":
    container, directory, docker = sys.argv[1:]
    log_dir = Path(directory)
    desk.run()
