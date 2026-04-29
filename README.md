# opencode-mcp-bridge

[English](README.md) | [한국어](README.ko.md)

An **MCP stdio server** that bridges MCP-aware hosts (Claude Desktop, Claude Code,
Hermes Agent, Cursor, etc.) to a running [opencode](https://opencode.ai) HTTP server,
letting you delegate coding tasks via three MCP tools.

- **Single file**, Python stdlib only — no `pip install`, no virtualenv
- Works with any opencode server reachable over HTTP
- Tools: `opencode_run`, `opencode_list_agents`, `opencode_list_providers`
- Forwards opencode SSE events as MCP `notifications/progress`, honours `notifications/cancelled`

## Why

opencode exposes a coding-agent HTTP API (`POST /session`, `POST /session/{id}/message`,
`GET /agent`, `GET /provider`, SSE `GET /event`), but most MCP-aware agents have no
built-in client for it. This bridge speaks both sides:

```
MCP host (Hermes Agent / Claude Desktop / …)
        │  JSON-RPC over stdio (MCP)
        │  ▲ notifications/progress, notifications/cancelled
        ▼
opencode_mcp_bridge.py
        │  HTTP (POST /session, POST /session/{id}/message)
        │  SSE  (GET /event)
        ▼
opencode server (e.g. `opencode serve` on :4096)
```

## Install

Drop the script anywhere on the host that runs your MCP host:

```bash
curl -fsSLO https://raw.githubusercontent.com/happy-haki/opencode-mcp-bridge/main/opencode_mcp_bridge.py
chmod +x opencode_mcp_bridge.py
```

Requirements:

- Python 3.9+
- A reachable opencode HTTP server (try `opencode serve --port 4096`)

## Configure

Set `OPENCODE_API_URL` to the opencode server's base URL. The bridge falls back
to `OPENCODE_BASE_URL`, then to `http://localhost:4096`.

```bash
export OPENCODE_API_URL=http://localhost:4096
```

## Register with an MCP host

### Hermes Agent

In `~/.hermes/config.yaml`:

```yaml
mcp_servers:
  opencode_bridge:
    command: python3
    args:
      - /absolute/path/to/opencode_mcp_bridge.py
    env:
      OPENCODE_API_URL: ${OPENCODE_API_URL}
    enabled: true
    connect_timeout: 15
    timeout: 600
```

See [`examples/hermes-agent.config.yaml`](examples/hermes-agent.config.yaml).

### Claude Desktop

In `~/Library/Application Support/Claude/claude_desktop_config.json` (macOS) or
`%APPDATA%\Claude\claude_desktop_config.json` (Windows):

```json
{
  "mcpServers": {
    "opencode": {
      "command": "python3",
      "args": ["/absolute/path/to/opencode_mcp_bridge.py"],
      "env": {
        "OPENCODE_API_URL": "http://localhost:4096"
      }
    }
  }
}
```

See [`examples/claude_desktop_config.json`](examples/claude_desktop_config.json).

### Claude Code

```bash
claude mcp add opencode \
  --env OPENCODE_API_URL=http://localhost:4096 \
  -- python3 /absolute/path/to/opencode_mcp_bridge.py
```

## Tools

### `opencode_run`

Delegate a coding task to opencode. Creates (or reuses) a session, sends the
task as a message, and returns the assistant's response. Supports MCP progress
notifications and client cancellation.

| Field             | Type   | Required | Notes                                                 |
|-------------------|--------|----------|-------------------------------------------------------|
| `task`            | string | yes      | The instruction.                                      |
| `session_id`      | string | no       | Reuse an existing opencode session.                   |
| `cwd`             | string | no       | Working directory for a new session (opencode-side).  |
| `agent`           | string | no       | opencode agent name (e.g. `build`, `plan`).           |
| `providerID`      | string | no       | LLM provider id (e.g. `openai`, `minimax-coding-plan`). |
| `modelID`         | string | no       | Model id.                                             |
| `timeout_seconds` | number | no       | Per-message timeout (default 600).                    |

Returns the assistant's text plus a small header (session id, agent, model). On
opencode-side errors (auth failures, rate limits) it sets `isError: true` and
includes the error message.

### `opencode_list_agents`

`GET /agent` — returns the agents (name + permissions) that opencode exposes.

### `opencode_list_providers`

`GET /provider` — returns providers and models.

## Progress & cancellation

If the MCP host attaches `params._meta.progressToken` to its `tools/call` for
`opencode_run`, the bridge subscribes to opencode's SSE `/event` stream for the
session and forwards filtered events as `notifications/progress`. To keep the
host from drowning, only noteworthy events surface (`session.status`,
`session.error`, `session.idle`, `session.diff`, and non-text
`message.part.updated` such as tool calls); per-token text streams and repeated
`session.updated` are dropped.

Sending `notifications/cancelled` with the original `requestId` flips the
in-flight call's cancel flag, stops the SSE listener, and best-effort POSTs
`/session/{id}/abort` to opencode. The cancelled `tools/call` then returns with
`isError: true`.

## Caveats

- **The bridge is just a transport.** opencode itself must have working LLM
  credentials (via `opencode auth login`, env vars, or its own config). If
  opencode returns 401/403, that surfaces as an MCP `isError`.
- **Blocking response.** A `tools/call` returns only after opencode's
  `POST /session/{id}/message` finishes. Live progress is delivered via
  `notifications/progress`; the assistant's full text only arrives in the final
  `tools/call` response, not as a stream of MCP results.
- **Trust boundary.** opencode-side agents may run shell commands and edit
  files in their `cwd`. Make sure your opencode server's permissions/agent
  config matches what you want delegated.

## License

MIT — see [LICENSE](LICENSE).
