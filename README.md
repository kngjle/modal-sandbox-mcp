# modal-sandbox-mcp

A remote [MCP](https://modelcontextprotocol.io) server that gives a coding agent a real place to
work: `/workspace`, a Modal Volume that outlives the container, with a shell and four file tools.
An MCP client connects over Streamable HTTP, so the agent can write code, run it, and come back to
the same files in the next conversation — from any machine, with nothing installed locally.

It is a single file (`modal_mcp.py`) deployed as one Modal function. The server is stateless (each
request stands alone) and stops when nobody calls it, so idle time costs only the volume's storage.

## Tools

| Tool | What it does |
| --- | --- |
| `bash` | Runs a command with `bash -lc` in a directory of the workspace, returns stdout, stderr and the exit code. Killed after `timeout_s` (at most 600). |
| `read_file` | Reads a UTF-8 text file, one numbered line per line, with `offset`/`limit` for large files. |
| `write_file` | Creates or overwrites a file, making its parent directories. |
| `edit_file` | Replaces one exact piece of text that appears exactly once, leaving the rest of the file alone. |
| `list_files` | Lists a directory, directories ending in `/`. |

Around them:

- **Paths are confined.** Every path is resolved first and must stay inside `/workspace`; `..`,
  absolute paths elsewhere and symlinks pointing outside are tool errors, not requests to the host.
- **Output is clipped.** A result over `MAX_TEXT` (30,000 characters) keeps its head and tail with a
  marker between, because every character is paid for again on the way to the model.
- **Writes persist.** `volume.commit()` runs after every tool that changes the volume, so the next
  container reads back what the last one wrote.
- **`~` is `/workspace`.** `bash` runs with `HOME=/workspace`, so `git config --global`, npm and pip
  caches live in the volume too.
- **Only the token gets in.** Every request needs `Authorization: Bearer <token>`; a container whose
  secret has no `MCP_AUTH_TOKEN` answers 503 to everything rather than running open.

## Deploy in 4 steps

### 1. Install the Modal client and sign in

```bash
pip install modal
modal setup        # opens the browser; the free plan is enough
```

### 2. Make the token and store it as a Modal secret

```bash
TOKEN=$(openssl rand -hex 32)
modal secret create ownagent-mcp-secret MCP_AUTH_TOKEN="$TOKEN"
echo "$TOKEN"
```

Keep the printed token: Modal never shows a secret's value again, and the client needs it in step 4.
If it is lost, run the same two commands again with `--force` on the second one to replace the
secret, then update the token in the client (see "The token is the only door" below).

### 3. Deploy

```bash
modal deploy modal_mcp.py      # from the folder that holds the file
```

The output ends with the web function's URL — for example
`https://your-team--ownagent-modal-mcp-web.modal.run`. The MCP endpoint is that URL plus `/mcp`:

```
https://your-team--ownagent-modal-mcp-web.modal.run/mcp
```

`modal serve modal_mcp.py` gives a hot-reloading `-dev` URL instead, for trying changes before
deploying.

### 4. Connect a client

Any Streamable HTTP MCP client works: give it the `…/mcp` URL and the token as a Bearer header.
In [OwnAgent](https://github.com/kngjle/ownagent), open the agent's web UI, then `Extensions` in the
sidebar → `+ Add server`:

| Field | Value |
| --- | --- |
| Name | `modal-workspace` (or anything; it labels the card) |
| Server URL | the `…/mcp` URL from step 3, with no trailing slash |
| Authentication | `Bearer token` |
| Token | the token printed in step 2 |

Press `Add server`. The card should say `connected` and `5 tools`: `bash`, `read_file`,
`write_file`, `edit_file`, `list_files`, installed as `mcp__<server>__<tool>`. A card that says
`error` was refused — the line under it says what the server answered, and `Reconnect` tries again
once the URL or token is fixed.

## What to know

**Files live in the volume.** Everything under `/workspace` persists in `ownagent-workspace`;
anything else in the container (apt packages, a venv outside the workspace) is gone when the
container stops. Put what you need in the image, or inside `/workspace`. `modal volume ls
ownagent-workspace` lists the volume and `modal volume get ownagent-workspace <path>` downloads a
file.

**Know your client's timeout.** OwnAgent waits 20 seconds for any MCP answer (`MCP_TIMEOUT_MS` in
`src/agent/mcp.ts`), whatever `timeout_s` asks for, so keep commands under that and start long work
in the background — `nohup pytest > test.log 2>&1 &` — then read the log in a later call.

**Idle costs almost nothing.** `scaledown_window=180` keeps the container warm for 3 minutes after
the last request and then lets it stop, so idle time is storage only; the next request cold-starts
in a few seconds. Raise it if the agent is used in bursts and the wait gets in the way.

**The token is the only door.** Every request needs `Authorization: Bearer <token>`, or it gets
401. A container whose secret has no `MCP_AUTH_TOKEN` answers 503 to everything rather than running
open. To rotate the token, `modal secret create ownagent-mcp-secret MCP_AUTH_TOKEN=<new> --force`
and paste the new value into the Extensions form (the card's token is masked, so delete the server
and add it again).

**Tune it in `modal_mcp.py`.** The image (git, curl, ripgrep, node, npm) and
`pip_install("mcp>=2.3,<3")` are at the top — add packages there to give the agent more to work
with. `MAX_TEXT`, `MAX_FILE_BYTES` and the tool definitions are below them. The app, volume, secret
and server names (`ownagent-modal-mcp`, `ownagent-workspace`, `ownagent-mcp-secret`) are set in the
same file; rename them freely, but keep the secret name in step 2 and the volume name in this
section in sync.

**MCP Python SDK 2.x.** `FastMCP` was renamed `MCPServer`
(`from mcp.server.mcpserver import MCPServer`), which is what this file uses. On `mcp<2`, pin it and
import `FastMCP` from `mcp.server.fastmcp` instead. `TransportSecuritySettings(enable_dns_rebinding_protection=False)`
is required because the endpoint is served at `<app>--<fn>.modal.run`, which the SDK's localhost
guard otherwise answers with 421 — the Bearer token is what guards the endpoint.

**Verified.** Over Streamable HTTP with `@modelcontextprotocol/client` 2.4.0 — the handshake,
`tools/list`, all five tools, 401 without or with a wrong token, 503 without the secret, refusals
for paths outside the workspace, and the bash timeout — and again in process against the MCP Python
SDK 2.3.0: 401/401/200 on `initialize`, `tools/list` with the five tools, 503 without the secret,
and every tool exercised against a temporary workspace.
