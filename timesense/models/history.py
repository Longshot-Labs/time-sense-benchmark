"""Read-only MCP access to a single checkpoint. No workspace or build log access."""

import json
import sys
import time
import uuid
from pathlib import Path

from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from pydantic import AliasChoices, BaseModel, Field, ValidationError

PAGE_CHARS = 8_000


class OutputRead(BaseModel, extra="forbid", strict=True, frozen=True):
    """One request shared by the MCP server, the CLI audit and receipt verification."""

    command: str = Field(validation_alias=AliasChoices("command", "id"))
    offset: int = Field(default=0, ge=0, validation_alias=AliasChoices("offset", "start"))
    limit: int | None = Field(default=None, gt=0)


def lookup(outputs, command, *, inline_limit=0, **options):
    """Take a page from the frozen, already masked text."""
    request = OutputRead(command=command, **options)
    if command not in outputs:
        return None
    start = request.offset
    text = outputs[command]
    end = len(text) if request.limit is None else min(len(text), start + request.limit)
    if inline_limit and end - start > inline_limit:
        end = start + PAGE_CHARS
        return (text[start:end] + f'\n[Total length {len(text)} characters. '
                f'Continue with read_output(command="{command}", offset={end}).]')
    return text[start:end]


class HistoryServer(MCPServer):
    async def call_tool(self, name, arguments, context=None):
        # Validate before MCP drops extra fields or coerces a malformed offset.
        try:
            request = OutputRead.model_validate(arguments)
        except ValidationError:
            raise ToolError("Pass command, an optional zero-based offset and a positive limit.") from None
        return await super().call_tool(name, request.model_dump(), context)


history = HistoryServer("history")
inline_limit = 0


@history.tool()
def read_output(command: str, offset: int = 0, limit: int | None = None) -> str:
    """Read a command result by ID, or 'diff' for the captured edits.
    Offset counts characters from zero. Limit gives the maximum number of characters to return.
    """
    key = uuid.uuid4().hex
    request = dict(command=command)
    if offset or limit is not None:
        request.update(offset=offset, limit=limit)
    result = lookup(outputs, inline_limit=inline_limit, **request)
    text = result if result is not None else "No such output at this checkpoint."
    with log.open("a") as f:
        start = dict(id=key, start=time.monotonic(), **request)
        f.write(json.dumps(start) + "\n")
        f.write(json.dumps(dict(id=key, end=time.monotonic(), code=int(result is None), result=text)) + "\n")
    return text


if __name__ == "__main__":
    directory, inline_limit = Path(sys.argv[1]), int(sys.argv[2])
    outputs = json.loads((directory / "private/outputs.json").read_text())
    log = directory / "events.jsonl"
    history.run()
