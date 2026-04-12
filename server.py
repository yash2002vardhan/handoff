"""Shared-memory MCP server.

Writes conversation-turn summaries to a project's CLAUDE.md, partitioned into
two sections by client platform. Claude Code and Claude Desktop can both read
the full history; each can only write to its own section.
"""

import fcntl
import os
import re
import secrets
import sys
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional

from mcp.server.fastmcp import FastMCP

PROJECT_PATH = os.environ.get("PROJECT_PATH")
if not PROJECT_PATH:
    print("handoff: PROJECT_PATH env var is required", file=sys.stderr)
    sys.exit(1)

PROJECT_DIR = Path(PROJECT_PATH).resolve()
if not PROJECT_DIR.is_dir():
    print(f"handoff: PROJECT_PATH is not a directory: {PROJECT_DIR}", file=sys.stderr)
    sys.exit(1)

CLAUDE_MD = PROJECT_DIR / "CLAUDE.md"
LOCK_FILE = PROJECT_DIR / ".CLAUDE.md.lock"

MAX_SUMMARY_LEN = 500
VALID_PLATFORMS = {"claude_code", "claude_app"}

SHARED_START = "<!-- SHARED_MEMORY_START -->"
SHARED_END = "<!-- SHARED_MEMORY_END -->"
CODE_START = "<!-- CLAUDE_CODE_SECTION_START -->"
CODE_END = "<!-- CLAUDE_CODE_SECTION_END -->"
APP_START = "<!-- CLAUDE_APP_SECTION_START -->"
APP_END = "<!-- CLAUDE_APP_SECTION_END -->"

EMPTY_BLOCK = (
    f"{SHARED_START}\n"
    f"{CODE_START}\n{CODE_END}\n"
    f"{APP_START}\n{APP_END}\n"
    f"{SHARED_END}\n"
)

ENTRY_RE = re.compile(
    r"^- \[id:([a-f0-9]{8})\] (claude_code|claude_app) ; ([^;]+) ; (.*)$"
)

mcp = FastMCP("handoff")


def _section_markers(platform: str) -> tuple[str, str]:
    return (CODE_START, CODE_END) if platform == "claude_code" else (APP_START, APP_END)


def _validate_platform(platform: str) -> None:
    if platform not in VALID_PLATFORMS:
        raise ValueError(f"platform must be one of {sorted(VALID_PLATFORMS)}, got {platform!r}")


@contextmanager
def _file_lock():
    # Serialize read-modify-write across concurrent server instances.
    with open(LOCK_FILE, "w") as lf:
        fcntl.flock(lf.fileno(), fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(lf.fileno(), fcntl.LOCK_UN)


def _read_file() -> str:
    return CLAUDE_MD.read_text(encoding="utf-8") if CLAUDE_MD.exists() else ""


def _ensure_block(content: str) -> str:
    if SHARED_START in content and SHARED_END in content:
        return content
    if content and not content.endswith("\n"):
        content += "\n"
    if content and not content.endswith("\n\n"):
        content += "\n"
    return content + EMPTY_BLOCK


def _get_section(content: str, start: str, end: str) -> list[str]:
    s = content.index(start) + len(start)
    e = content.index(end)
    body = content[s:e].strip("\n")
    return [line for line in body.split("\n") if line.strip()] if body else []


def _set_section(content: str, start: str, end: str, lines: list[str]) -> str:
    s = content.index(start) + len(start)
    e = content.index(end)
    body = "\n" + "\n".join(lines) + "\n" if lines else "\n"
    return content[:s] + body + content[e:]


def _atomic_write(content: str) -> None:
    tmp = CLAUDE_MD.with_name(CLAUDE_MD.name + ".tmp")
    with open(tmp, "w", encoding="utf-8") as f:
        f.write(content)
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, CLAUDE_MD)


def _clean_summary(s: str, field: str) -> str:
    s = s.strip().replace("\n", " ").replace("\r", " ")
    if not s:
        raise ValueError(f"{field} must not be empty")
    if len(s) > MAX_SUMMARY_LEN:
        raise ValueError(f"{field} must be <= {MAX_SUMMARY_LEN} chars (got {len(s)})")
    return s


@mcp.tool()
def log_turn(platform: str, summary: str) -> str:
    """Append a conversation-turn summary to the caller's own section of CLAUDE.md.

    Call this at the end of every response.

    Args:
        platform: "claude_code" if running inside Claude Code, else "claude_app".
        summary: One-line summary (<=500 chars) of the latest user+assistant exchange.

    Returns:
        The new entry id (8 hex chars).
    """
    _validate_platform(platform)
    summary = _clean_summary(summary, "summary")
    entry_id = secrets.token_hex(4)
    ts = datetime.now(timezone.utc).isoformat(timespec="seconds")
    line = f"- [id:{entry_id}] {platform} ; {ts} ; {summary}"

    with _file_lock():
        content = _ensure_block(_read_file())
        start, end = _section_markers(platform)
        lines = _get_section(content, start, end)
        lines.append(line)
        _atomic_write(_set_section(content, start, end, lines))
    return entry_id


@mcp.tool()
def list_entries(platform: Optional[str] = None) -> list[dict]:
    """Read entries from CLAUDE.md. Both platforms may read both sections.

    Call this at the start of a new conversation to load prior context.

    Args:
        platform: Optional filter. If "claude_code" or "claude_app", return only
            that section. If omitted, return entries from both sections.

    Returns:
        A list of {id, platform, timestamp, summary} dicts in file order.
    """
    if platform is not None:
        _validate_platform(platform)

    with _file_lock():
        content = _ensure_block(_read_file())

    targets = []
    if platform in (None, "claude_code"):
        targets.append((CODE_START, CODE_END))
    if platform in (None, "claude_app"):
        targets.append((APP_START, APP_END))

    out: list[dict] = []
    for start, end in targets:
        for line in _get_section(content, start, end):
            m = ENTRY_RE.match(line)
            if m:
                out.append({
                    "id": m.group(1),
                    "platform": m.group(2),
                    "timestamp": m.group(3).strip(),
                    "summary": m.group(4),
                })
    return out


@mcp.tool()
def update_entry(platform: str, entry_id: str, new_summary: str) -> str:
    """Update the summary of one of your own entries.

    Fails if the entry id is not in the caller's section — you cannot modify
    the other platform's entries.
    """
    _validate_platform(platform)
    new_summary = _clean_summary(new_summary, "new_summary")

    with _file_lock():
        content = _ensure_block(_read_file())
        start, end = _section_markers(platform)
        lines = _get_section(content, start, end)
        for i, line in enumerate(lines):
            m = ENTRY_RE.match(line)
            if m and m.group(1) == entry_id:
                lines[i] = f"- [id:{entry_id}] {platform} ; {m.group(3)} ; {new_summary}"
                _atomic_write(_set_section(content, start, end, lines))
                return f"updated {entry_id}"
    raise ValueError(
        f"entry {entry_id} not found in {platform} section "
        f"(you can only update your own entries)"
    )


@mcp.tool()
def delete_entry(platform: str, entry_id: str) -> str:
    """Delete one of your own entries.

    Fails if the entry id is not in the caller's section — you cannot delete
    the other platform's entries.
    """
    _validate_platform(platform)

    with _file_lock():
        content = _ensure_block(_read_file())
        start, end = _section_markers(platform)
        lines = _get_section(content, start, end)
        new_lines = [
            l for l in lines
            if not ((m := ENTRY_RE.match(l)) and m.group(1) == entry_id)
        ]
        if len(new_lines) == len(lines):
            raise ValueError(
                f"entry {entry_id} not found in {platform} section "
                f"(you can only delete your own entries)"
            )
        _atomic_write(_set_section(content, start, end, new_lines))
    return f"deleted {entry_id}"


if __name__ == "__main__":
    mcp.run()
