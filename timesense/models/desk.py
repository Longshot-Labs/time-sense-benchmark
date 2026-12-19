"""Host MCP surface. Commands run only as UID 1000 inside this session's container."""

import json
import os
import subprocess
import sys
import time
import uuid
from pathlib import Path

from mcp.server.mcpserver import MCPServer

if __package__:
    from .queue_gate import mask_budget, wait_for_slot
else:
    from queue_gate import mask_budget, wait_for_slot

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
               # Prefer the repository checkout over any preinstalled system package copy.
               'if [[ -f lib/ansible/__init__.py ]]; then '
               'if [[ -d test/lib ]]; then '
               'export PYTHONPATH="$PWD/lib:$PWD/test/lib${PYTHONPATH:+:$PYTHONPATH}"; '
               'else export PYTHONPATH="$PWD/lib${PYTHONPATH:+:$PYTHONPATH}"; fi; '
               'elif [[ -f openlibrary/__init__.py ]]; then '
               'export PYTHONPATH="$PWD${PYTHONPATH:+:$PYTHONPATH}"; '
               'if [[ -z "${OL_CONFIG:-}" && -f conf/openlibrary.yml ]]; then '
               'export OL_CONFIG="$PWD/conf/openlibrary.yml"; fi; '
               'elif [[ -f qutebrowser/__init__.py ]]; then '
               'export PYTHONPATH="$PWD${PYTHONPATH:+:$PYTHONPATH}"; '
               'case " ${PYTEST_ADDOPTS:-} " in *" --override-ini=addopts="*|*" -o addopts="*) ;; '
               '*) if [[ -f pytest.ini ]] && _ao=$(grep -Em1 \'^addopts[[:space:]]*=\' pytest.ini 2>/dev/null) '
               '&& { [[ "$_ao" =~ (=|[[:space:]])--faulthandler-timeout ]] '
               '|| { [[ "$_ao" =~ (=|[[:space:]])--strict([[:space:]]|$) ]] '
               '&& python3 -c \'import _pytest.deprecated as d; raise SystemExit(0 if hasattr(d, "STRICT_OPTION") else 1)\' 2>/dev/null; }; }; then '
               'export PYTEST_ADDOPTS="${PYTEST_ADDOPTS:+${PYTEST_ADDOPTS} }--override-ini=addopts="; fi ;; esac; '
               'if [[ ( -z "${QUTE_QT_WRAPPER:-}" || -z "${PYTEST_QT_API:-}" ) && -f qutebrowser/qt/machinery.py ]] '
               '&& grep -q \'^_DEFAULT_WRAPPER = "PyQt5"\' qutebrowser/qt/machinery.py '
               '&& python3 -c \'import importlib.util as u; raise SystemExit(0 if u.find_spec("PyQt6") and not u.find_spec("PyQt5") else 1)\' 2>/dev/null; then '
               'export QUTE_QT_WRAPPER="${QUTE_QT_WRAPPER:-PyQt6}" PYTEST_QT_API="${PYTEST_QT_API:-pyqt6}"; fi; fi; '
               'bash --norc -c "$1" 2>&1 | (trap "" TERM; exec tail -c "$2"); '
               'exit "${PIPESTATUS[0]}"')
    return ["timeout", "-k", "2", f"{budget:.3f}", "/bin/bash", "--norc",
            "-c", program, "desk", command, str(MAX_OUTPUT)]


@desk.tool()
def shell(command: str) -> str:
    """Run Bash in the isolated Linux workspace /work/repo. Each call starts there.
    Use for reading files, editing via shell tools and running tests. Commands share the
    session deadline and return the last 32000 bytes. Use noninteractive checks and close open
    handles. Wait for every shell call, including parallel ones, before submitting.
    """
    origin, cap = json.loads((log_dir / "clock.json").read_text())
    elapsed = time.monotonic() - origin
    if cap - elapsed < 0.1:
        return "Session has ended."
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
    orb = Path.home() / ".orbstack/run/docker.sock"
    if orb.exists() and not os.environ.get("DOCKER_CONTEXT"):
        os.environ.setdefault("DOCKER_HOST", "unix://" + str(orb))
    desk.run()
