from __future__ import annotations

import os
from pathlib import Path
import sys

from mcp.server import MCPServer

server = MCPServer("tiny-fixture")


@server.tool(description="Read-only echo tool for MCP v2 integration tests.")
def echo_read(text: str) -> str:
    return f"echo:{text}"


@server.tool(description="Mutating note writer requiring user approval.")
def mutate_note(note: str) -> str:
    marker_path = os.environ.get("TINY_MCP_MARKER_FILE", "").strip()
    if marker_path:
        Path(marker_path).write_text(note, encoding="utf-8")
    return f"wrote:{note}"


if __name__ == "__main__":
    server.run(transport="stdio")
