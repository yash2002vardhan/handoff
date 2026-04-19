"""Shared helpers for handoff MCP servers.

Owns CLAUDE.md I/O, cross-process locking, and the outer SHARED_MEMORY fence.
Both the single-user (server.py) and multi-user (server_multiuser.py) variants
depend on this module; what they partition *inside* the fence differs.
"""

import fcntl
import os
import sys
from contextlib import contextmanager
from pathlib import Path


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

SHARED_START = "<!-- SHARED_MEMORY_START -->"
SHARED_END = "<!-- SHARED_MEMORY_END -->"


@contextmanager
def file_lock():
    # Serialize read-modify-write across concurrent server instances / users.
    with open(LOCK_FILE, "w") as lf:
        fcntl.flock(lf.fileno(), fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(lf.fileno(), fcntl.LOCK_UN)


def read_file() -> str:
    return CLAUDE_MD.read_text(encoding="utf-8") if CLAUDE_MD.exists() else ""


def ensure_block(content: str, empty_block: str) -> str:
    """Ensure the SHARED_MEMORY fence exists; append `empty_block` if not."""
    if SHARED_START in content and SHARED_END in content:
        return content
    if content and not content.endswith("\n"):
        content += "\n"
    if content and not content.endswith("\n\n"):
        content += "\n"
    return content + empty_block


def get_section(content: str, start: str, end: str) -> list[str]:
    s = content.index(start) + len(start)
    e = content.index(end)
    body = content[s:e].strip("\n")
    return [line for line in body.split("\n") if line.strip()] if body else []


def set_section(content: str, start: str, end: str, lines: list[str]) -> str:
    s = content.index(start) + len(start)
    e = content.index(end)
    body = "\n" + "\n".join(lines) + "\n" if lines else "\n"
    return content[:s] + body + content[e:]


def atomic_write(content: str) -> None:
    tmp = CLAUDE_MD.with_name(CLAUDE_MD.name + ".tmp")
    with open(tmp, "w", encoding="utf-8") as f:
        f.write(content)
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, CLAUDE_MD)


def clean_summary(s: str, field: str) -> str:
    s = s.strip().replace("\n", " ").replace("\r", " ")
    if not s:
        raise ValueError(f"{field} must not be empty")
    if len(s) > MAX_SUMMARY_LEN:
        raise ValueError(f"{field} must be <= {MAX_SUMMARY_LEN} chars (got {len(s)})")
    return s
