"""Multi-user shared-memory MCP server.

Multiple humans share one CLAUDE.md on a host machine. Each entry carries a
user_id and the server prevents users from editing each other's entries.
Identity (user_id) is a plain tool arg on the honor system; the transport
layer gates strangers with a bearer token when running in HTTP mode.

Transports:
  - stdio (default): launch per-client — useful for local testing only.
  - http: streamable-http on host:port, bearer-token-authenticated. The host
    typically exposes the port to teammates via ngrok.

For the single-user (Claude Code + Claude Desktop, stdio) variant, see
server.py. Shared helpers live in handoff_common.py.
"""

import os
import re
import secrets
import sys
from datetime import datetime, timezone
from typing import Optional

from mcp.server.fastmcp import FastMCP

from handoff_common import (
    SHARED_END,
    SHARED_START,
    atomic_write,
    clean_summary,
    ensure_block,
    file_lock,
    get_section,
    read_file,
    set_section,
)

MAX_USER_ID_LEN = 32
USER_ID_RE = re.compile(r"^[a-zA-Z0-9_-]{1,%d}$" % MAX_USER_ID_LEN)

EMPTY_BLOCK = f"{SHARED_START}\n{SHARED_END}\n"

ENTRY_RE = re.compile(
    r"^- \[id:([a-f0-9]{8})\] user:([a-zA-Z0-9_-]+) ; ([^;]+) ; (.*)$"
)

mcp = FastMCP("handoff")


def _validate_user_id(user_id: str) -> None:
    if not isinstance(user_id, str) or not USER_ID_RE.match(user_id):
        raise ValueError(
            f"user_id must match ^[a-zA-Z0-9_-]{{1,{MAX_USER_ID_LEN}}}$, got {user_id!r}"
        )


@mcp.tool()
def log_turn(user_id: str, summary: str) -> str:
    """Append a conversation-turn summary to the shared CLAUDE.md.

    Call this at the end of every response.

    Args:
        user_id: Your identifier (e.g. "alice"). Must match ^[a-zA-Z0-9_-]{1,32}$.
        summary: One-line summary (<=500 chars) of the latest user+assistant exchange.

    Returns:
        The new entry id (8 hex chars).
    """
    _validate_user_id(user_id)
    summary = clean_summary(summary, "summary")
    entry_id = secrets.token_hex(4)
    ts = datetime.now(timezone.utc).isoformat(timespec="seconds")
    line = f"- [id:{entry_id}] user:{user_id} ; {ts} ; {summary}"

    with file_lock():
        content = ensure_block(read_file(), EMPTY_BLOCK)
        lines = get_section(content, SHARED_START, SHARED_END)
        lines.append(line)
        atomic_write(set_section(content, SHARED_START, SHARED_END, lines))
    return entry_id


@mcp.tool()
def list_entries(user_id: Optional[str] = None) -> list[dict]:
    """Read entries from CLAUDE.md.

    Call this at the start of a new conversation to load prior context.

    Args:
        user_id: Optional filter. If provided, return only that user's entries.
            If omitted, return every user's entries.

    Returns:
        A list of {id, user_id, timestamp, summary} dicts in file order.
    """
    if user_id is not None:
        _validate_user_id(user_id)

    with file_lock():
        content = ensure_block(read_file(), EMPTY_BLOCK)

    out: list[dict] = []
    for line in get_section(content, SHARED_START, SHARED_END):
        m = ENTRY_RE.match(line)
        if not m:
            continue
        if user_id is not None and m.group(2) != user_id:
            continue
        out.append({
            "id": m.group(1),
            "user_id": m.group(2),
            "timestamp": m.group(3).strip(),
            "summary": m.group(4),
        })
    return out


@mcp.tool()
def update_entry(user_id: str, entry_id: str, new_summary: str) -> str:
    """Update the summary of one of your own entries.

    Fails if the entry id isn't owned by user_id.
    """
    _validate_user_id(user_id)
    new_summary = clean_summary(new_summary, "new_summary")

    with file_lock():
        content = ensure_block(read_file(), EMPTY_BLOCK)
        lines = get_section(content, SHARED_START, SHARED_END)
        for i, line in enumerate(lines):
            m = ENTRY_RE.match(line)
            if not m or m.group(1) != entry_id:
                continue
            if m.group(2) != user_id:
                raise ValueError(
                    f"entry {entry_id} is owned by user:{m.group(2)}, not {user_id} "
                    f"(you can only update your own entries)"
                )
            lines[i] = f"- [id:{entry_id}] user:{user_id} ; {m.group(3)} ; {new_summary}"
            atomic_write(set_section(content, SHARED_START, SHARED_END, lines))
            return f"updated {entry_id}"
    raise ValueError(f"entry {entry_id} not found")


@mcp.tool()
def delete_entry(user_id: str, entry_id: str) -> str:
    """Delete one of your own entries.

    Fails if the entry id isn't owned by user_id.
    """
    _validate_user_id(user_id)

    with file_lock():
        content = ensure_block(read_file(), EMPTY_BLOCK)
        lines = get_section(content, SHARED_START, SHARED_END)
        for i, line in enumerate(lines):
            m = ENTRY_RE.match(line)
            if not m or m.group(1) != entry_id:
                continue
            if m.group(2) != user_id:
                raise ValueError(
                    f"entry {entry_id} is owned by user:{m.group(2)}, not {user_id} "
                    f"(you can only delete your own entries)"
                )
            del lines[i]
            atomic_write(set_section(content, SHARED_START, SHARED_END, lines))
            return f"deleted {entry_id}"
    raise ValueError(f"entry {entry_id} not found")


def _run_http() -> None:
    import uvicorn
    from starlette.responses import PlainTextResponse
    from starlette.types import Receive, Scope, Send

    token = os.environ.get("AUTH_TOKEN")
    if not token:
        print("handoff: AUTH_TOKEN env var is required when TRANSPORT=http", file=sys.stderr)
        sys.exit(1)

    host = os.environ.get("HOST", "0.0.0.0")
    port = int(os.environ.get("PORT", "8000"))

    mcp.settings.host = host
    mcp.settings.port = port
    # ngrok forwards arbitrary Host headers that the default DNS-rebinding
    # check would reject; we gate access with a bearer token instead.
    mcp.settings.transport_security.enable_dns_rebinding_protection = False

    inner = mcp.streamable_http_app()
    expected = f"Bearer {token}".encode()

    async def app(scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await inner(scope, receive, send)
            return
        got = b""
        for name, value in scope.get("headers") or []:
            if name == b"authorization":
                got = value
                break
        if not secrets.compare_digest(got, expected):
            await PlainTextResponse("unauthorized", status_code=401)(scope, receive, send)
            return
        await inner(scope, receive, send)

    endpoint = mcp.settings.streamable_http_path
    print(f"handoff: listening on http://{host}:{port}{endpoint}", file=sys.stderr)
    uvicorn.run(app, host=host, port=port, log_level=mcp.settings.log_level.lower())


if __name__ == "__main__":
    transport = os.environ.get("TRANSPORT", "stdio").lower()
    if transport == "stdio":
        mcp.run()
    elif transport == "http":
        _run_http()
    else:
        print(f"handoff: TRANSPORT must be 'stdio' or 'http', got {transport!r}", file=sys.stderr)
        sys.exit(1)
