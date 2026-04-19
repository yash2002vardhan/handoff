# handoff

A lightweight MCP server that gives **Claude Code** and **Claude Desktop** shared conversation memory via a project's `CLAUDE.md`.

Every turn-summary is appended to the project's `CLAUDE.md` — Claude Code auto-loads it, and Claude Desktop can read it via the same MCP server. Each client can only write to its own section; both can read the whole file.

## Video Demo

https://www.loom.com/share/4cfc5e534ad14e539844a4acdf99910c

## How it works

The server maintains a fenced block inside `CLAUDE.md`:

```
<!-- SHARED_MEMORY_START -->
<!-- CLAUDE_CODE_SECTION_START -->
- [id:a1b2c3d4] claude_code ; 2026-04-11T21:30:00+00:00 ; user asked X, I did Y
<!-- CLAUDE_CODE_SECTION_END -->
<!-- CLAUDE_APP_SECTION_START -->
- [id:e5f6g7h8] claude_app  ; 2026-04-11T21:35:00+00:00 ; discussed Z, decided W
<!-- CLAUDE_APP_SECTION_END -->
<!-- SHARED_MEMORY_END -->
```

Anything outside those markers (your own instructions, project docs, etc.) is
preserved untouched on every write.

## Tools exposed

| Tool | Who can call | What it does |
|---|---|---|
| `log_turn(platform, summary)` | both | Append a new entry to the caller's own section. Returns the entry id. |
| `list_entries(platform=None)` | both | Read entries from one section or both. |
| `update_entry(platform, entry_id, new_summary)` | both | Edit one of your own entries. Fails on cross-platform access. |
| `delete_entry(platform, entry_id)` | both | Delete one of your own entries. Fails on cross-platform access. |

`platform` must be `"claude_code"` or `"claude_app"`. Summaries are capped at
500 chars and newlines are stripped.

> **Ownership is trust-based**: the MCP protocol has no built-in client
> identity, so the server trusts the `platform` string the caller passes.

## Install

```bash
git clone https://github.com/yash2002vardhan/handoff.git
cd handoff
python3 -m venv .venv
source .venv/bin/activate
pip install -e .
```

The server is a single module, `server.py`. Run it directly:

```bash
PROJECT_PATH=/path/to/your/project .venv/bin/python server.py
```

It speaks MCP over stdio, so you won't see any output unless you pipe JSON-RPC
into it. That's normal — you register it with a client instead of running it
by hand.

## Wiring it into Claude Code

Create `.mcp.json` in the root of whichever project you want shared-memory on.
Use **absolute paths** — this removes any ambiguity about what cwd the client
launches the server with:

```json
{
  "mcpServers": {
    "handoff": {
      "command": "/absolute/path/to/handoff/.venv/bin/python",
      "args": ["/absolute/path/to/handoff/server.py"],
      "env": {
        "PROJECT_PATH": "/absolute/path/to/your/project"
      }
    }
  }
}
```

Replace the paths with your actual absolute paths. The downside vs. `"."` is
that `.mcp.json` is no longer portable across machines — you'll edit
`PROJECT_PATH` per project. The upside is zero surprises.

## Wiring it into Claude Desktop

Edit `~/Library/Application Support/Claude/claude_desktop_config.json` and add
one entry **per project** you want shared memory on:

```json
{
  "mcpServers": {
    "handoff-myapp": {
      "command": "/absolute/path/to/handoff/.venv/bin/python",
      "args": ["/absolute/path/to/handoff/server.py"],
      "env": {
        "PROJECT_PATH": "/absolute/path/to/your/project"
      }
    }
  }
}
```

Claude Desktop has no project concept, so `PROJECT_PATH` must be an absolute
path. Restart Claude Desktop after editing the config.

## Making it actually fire on every message

**MCP tools do not auto-fire.** The calling model has to *decide* to call
`log_turn` and `list_entries`. To make that happen reliably, paste this block
at the top of the target project's `CLAUDE.md`, *above* the shared-memory
fence:

```markdown
## Handoff protocol

- Identify yourself as `platform="claude_code"` (if in Claude Code) or
  `platform="claude_app"` (if in Claude Desktop) on every tool call.
- At the start of a new conversation, call `list_entries()` to load prior
  context from both platforms.
- At the end of every response, call `log_turn(platform=..., summary=...)`
  with a one-line summary (<=500 chars) of the latest user+assistant exchange.
  Lead with user intent; include concrete file/function names so it's greppable.
- Use `update_entry` / `delete_entry` to fix your own past entries. You cannot
  modify the other platform's entries.
- Never edit the `<!-- SHARED_MEMORY_* -->` block by hand — always go through
  the MCP tools.
```

Claude Code auto-loads `CLAUDE.md`, so Claude Code picks this up for free.

### Claude Desktop

Claude Desktop doesn't auto-load `CLAUDE.md`, so you need to explicitly
instruct it. Paste this into the **Project's custom instructions** (or the
first message of a new chat):

```
On every new message, first fetch context using list_entries(), then after
every response log/update/delete the conversation using the provided tool(s)
(log_turn, update_entry, delete_entry — whichever is appropriate). Always use
platform="claude_app". Do this automatically without being asked.
```

Best-effort compliance. For deterministic logging on the Claude Code side, you
can wire a `Stop` hook in `~/.claude/settings.json` to call `log_turn` via a
shell script — out of scope for this README.

## Multi-user mode (HTTP transport, multiple humans)

`server.py` partitions by **platform** (Claude Code vs. Claude Desktop) and
runs over stdio, so each client launches its own local process. That's the
right shape for one person using two Claude clients on one machine.

For a **team** (multiple humans sharing one `CLAUDE.md`, e.g. during a
hackathon), use `server_multiuser.py` instead. It:

- partitions by `user_id` (a plain string per person) instead of platform,
- speaks either stdio or **streamable-http**,
- gates HTTP access with a bearer token,
- is designed to be exposed via ngrok so teammates can connect to a single
  host machine that owns the shared `CLAUDE.md`.

### Tools exposed (multi-user)

| Tool | What it does |
|---|---|
| `log_turn(user_id, summary)` | Append a new entry tagged with `user_id`. Returns the entry id. |
| `list_entries(user_id=None)` | Read all entries, or filter by `user_id`. |
| `update_entry(user_id, entry_id, new_summary)` | Edit one of your own entries. Fails if the entry is owned by someone else. |
| `delete_entry(user_id, entry_id)` | Delete one of your own entries. Fails if the entry is owned by someone else. |

`user_id` must match `^[a-zA-Z0-9_-]{1,32}$`. Ownership is trust-based: the
server believes whatever `user_id` the caller passes, just like the single-user
variant trusts the `platform` string. The bearer token is what keeps strangers
off the server; pick a long random value and share it only with your team.

### Host side: running the server

```bash
PROJECT_PATH=/absolute/path/to/shared/project \
TRANSPORT=http \
AUTH_TOKEN=$(python3 -c 'import secrets; print(secrets.token_urlsafe(32))') \
HOST=127.0.0.1 \
PORT=8000 \
.venv/bin/python server_multiuser.py
```

Defaults: `HOST=0.0.0.0`, `PORT=8000`. The MCP endpoint is `/mcp`.

Then expose it with ngrok:

```bash
ngrok http 8000
```

Give teammates the resulting `https://<subdomain>.ngrok-free.app/mcp` URL and
the `AUTH_TOKEN`. Note: free ngrok URLs rotate every session — use a reserved
domain if you want a stable URL.

### Client side: wiring it into Claude Code

In the target project's `.mcp.json`:

```json
{
  "mcpServers": {
    "handoff": {
      "type": "http",
      "url": "https://<your-subdomain>.ngrok-free.app/mcp",
      "headers": {
        "Authorization": "Bearer <AUTH_TOKEN the host shared with you>"
      }
    }
  }
}
```

Each teammate picks their own `user_id` (e.g. `alice`, `bob`) and passes it on
every tool call. Drop this block in the shared `CLAUDE.md` so both Claudes
know the protocol:

```markdown
## Handoff protocol (multi-user)

- Identify yourself as `user_id="<your-handle>"` (e.g. `alice`, `bob`) on every tool call.
- At the start of a new conversation, call `list_entries()` to load prior context from all teammates.
- At the end of every response, call `log_turn(user_id=..., summary=...)` with a one-line summary.
- Use `update_entry` / `delete_entry` only for entries you own.
```

### Env vars (multi-user)

| Var | Required | Default | Notes |
|---|---|---|---|
| `PROJECT_PATH` | yes | — | Absolute path to the project whose `CLAUDE.md` is shared. |
| `TRANSPORT` | no | `stdio` | Set to `http` for the team setup. |
| `AUTH_TOKEN` | yes (if `TRANSPORT=http`) | — | Shared bearer token. |
| `HOST` | no | `0.0.0.0` | Bind address. |
| `PORT` | no | `8000` | Listen port. |
