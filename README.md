# modal-sandbox-mcp

A remote [MCP](https://modelcontextprotocol.io) server that gives a coding agent a real place to
work: `/workspace`, a Modal Volume that outlives the container, with a shell and four file tools.
Any Streamable HTTP MCP client connects with a URL and a Bearer token, so the agent can write code,
run it, and come back to the same files in the next conversation — from any machine, with nothing
installed locally.

It is a single file (`modal_mcp.py`) deployed as one Modal function. The server is stateless (each
request stands alone) and stops when nobody calls it, so idle time costs only the volume's storage.
`SANDBOX_NAME` is required and names the sandbox: its app, volume, secret and MCP server all become
`<SANDBOX_NAME>-sandbox`, so one name covers everything. One file serves several independent
sandboxes — `agent1`, `agent2` and so on, each with its own app, workspace and token. See
[Several sandboxes](#several-sandboxes).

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
- **One project per directory.** The server's `instructions`, sent in the MCP `initialize`
  handshake, tell the agent that `/workspace` is the root shared by every project and that each
  repository belongs in its own subdirectory (`/workspace/<repo>`) — never cloned or initialized
  straight into `/workspace`. The rule lives there once; tool descriptions stay short.
- **Only the token gets in.** Every request needs `Authorization: Bearer <token>`; a container whose
  secret has no `MCP_AUTH_TOKEN` answers 503 to everything rather than running open.

## Deploy

### One command

```bash
./deploy.sh agent1                  # creates the secret if it is missing, then deploys
./deploy.sh agent1 --rotate-token   # replaces the token, then deploys
```

`deploy.sh <sandbox-name>` does the four steps below, in order: it checks `modal secret list` for
`<sandbox-name>-sandbox`, makes a token with `openssl rand -hex 32` and stores it **the first time
only** — an existing token is kept, because that is the one the clients already hold — then runs
`SANDBOX_NAME=<sandbox-name> modal deploy modal_mcp.py`. It ends with the `…/mcp` endpoint and,
when it made one, the new token; a run that kept the token says so instead. `--rotate-token` makes
a new token and replaces the secret (`modal secret create --force`), so update the clients after it.
The name follows the same rule as `SANDBOX_NAME` (lowercase letters, digits and hyphens, at most
30 characters, no leading or trailing hyphen); a missing or unusable name, or an unknown flag,
prints the usage and exits non-zero without touching Modal. The script uses `modal` from `PATH`, or
`.venv/bin/modal` beside it when `PATH` has none, and needs `openssl`.

By hand, the same thing in four steps:

### 1. Install the Modal client and sign in

```bash
pip install modal
modal setup        # opens the browser; the free plan is enough
```

### 2. Make the token and store it as a Modal secret

```bash
TOKEN=$(openssl rand -hex 32)
modal secret create agent1-sandbox MCP_AUTH_TOKEN="$TOKEN"
echo "$TOKEN"
```

`agent1` is the sandbox name used throughout this page; pick any name that is lowercase letters,
digits and hyphens. The secret is called `agent1-sandbox`, like everything else the sandbox owns.
Keep the printed token: Modal never shows a secret's value again, and the client needs it in step 4.
If it is lost, run the same two commands again with `--force` on the second one to replace the
secret, then update the token in the client (see "The token is the only door" below).

### 3. Deploy

```bash
SANDBOX_NAME=agent1 modal deploy modal_mcp.py      # from the folder that holds the file
```

`SANDBOX_NAME` is required: without it the file stops with a `ValueError` that shows this command.
The output shows the web function's URL in its object tree, and the app is named after the sandbox
— for example `https://your-team--agent1-sandbox-web.modal.run`. The MCP endpoint is that URL plus
`/mcp`:

```
https://your-team--agent1-sandbox-web.modal.run/mcp
```

`SANDBOX_NAME=agent1 modal serve modal_mcp.py` gives a hot-reloading `-dev` URL instead, for trying
changes before deploying.

### 4. Connect a client

A client needs two things: the `…/mcp` URL and `Authorization: Bearer <token>` as a request header.
In Claude Code:

```bash
claude mcp add --transport http agent1-sandbox https://your-team--agent1-sandbox-web.modal.run/mcp \
  --header "Authorization: Bearer $TOKEN"
```

or the same entry in a `.mcp.json`:

```json
{
  "mcpServers": {
    "agent1-sandbox": {
      "type": "http",
      "url": "https://your-team--agent1-sandbox-web.modal.run/mcp",
      "headers": { "Authorization": "Bearer <token>" }
    }
  }
}
```

Other clients (Cursor, VS Code, your own agent) take the same URL and header in whatever field they
keep a remote server and its headers in. The server lists five tools — `bash`, `read_file`,
`write_file`, `edit_file`, `list_files` — which the client exposes as `mcp__<server>__<tool>`. A
client that reports a failed connection was refused: 401 for a missing or wrong token, 503 when the
container has no `MCP_AUTH_TOKEN`.

## Several sandboxes

Each sandbox has its own app, volume and token, so two agents share no files and cannot call each
other's endpoint. `SANDBOX_NAME` chooses the sandbox, and everything it deploys is
`<SANDBOX_NAME>-sandbox`. It is read while the file is loaded, so it belongs on the deploy command:

```bash
TOKEN=$(openssl rand -hex 32)
modal secret create agent2-sandbox MCP_AUTH_TOKEN="$TOKEN"
SANDBOX_NAME=agent2 modal deploy modal_mcp.py
```

or `./deploy.sh agent2`, which does the same three commands and keeps an existing token.

`SANDBOX_NAME=agent1` gives app `agent1-sandbox`, volume `agent1-sandbox`, secret `agent1-sandbox`
and MCP server `agent1-sandbox`; `agent2` gives `agent2-sandbox` for all four. They are separate
objects in Modal, so the same name in each is not a clash — it is one name to remember, and the
sandbox's URL follows it: `https://your-team--agent1-sandbox-web.modal.run`, with `/mcp` for the
endpoint. Only that sandbox's own secret token opens it.

A name is lowercase letters, digits and hyphens, up to 30 characters (`agent1`, `coding-2`), because
it also ends up in the app's `…modal.run` address. Deploying the same `SANDBOX_NAME` again updates
that sandbox and keeps its volume; `modal app list` and `modal volume list` show what exists. The
volume is created by the first deploy; the secret has to exist first, so create it before deploying,
as above.

## What to know

**Files live in the volume.** Everything under `/workspace` persists in `<SANDBOX_NAME>-sandbox`
(`agent1-sandbox` for `agent1`); anything else in the container (apt packages, a venv outside the
workspace) is gone when the container stops. Put what you need in the image, or inside
`/workspace`. `modal volume ls agent1-sandbox` lists the volume and `modal volume get agent1-sandbox
<path>` downloads a file.

**Know your client's timeout.** Some clients give up on an MCP call after around 20 seconds, whatever
`timeout_s` asks for, so keep commands under that and start long work in the background —
`nohup pytest > test.log 2>&1 &` — then read the log in a later call. The function itself accepts a
request for up to 15 minutes.

**Idle costs almost nothing.** `scaledown_window=180` keeps the container warm for 3 minutes after
the last request and then lets it stop, so idle time is storage only; the next request cold-starts
in a few seconds. Raise it if the agent is used in bursts and the wait gets in the way.

**The token is the only door.** Every request needs `Authorization: Bearer <token>`, or it gets
401. A container whose secret has no `MCP_AUTH_TOKEN` answers 503 to everything rather than running
open. To rotate the token, `modal secret create agent1-sandbox MCP_AUTH_TOKEN=<new> --force` (or
`./deploy.sh agent1 --rotate-token`) and put the new value in the client's configuration (a masked
token cannot be edited in place).

**Tune it in `modal_mcp.py`.** The image (git, curl, ripgrep, node, npm) and
`pip_install("mcp>=2.3,<3")` are at the top — add packages there to give the agent more to work
with. Anything imported from those packages goes inside the `with image.imports():` block just
below the image, which keeps `modal deploy` working on a machine where only `modal` is installed;
the imports there are resolved in the image. `MAX_TEXT`, `MAX_FILE_BYTES` and the tool definitions
are below them. `NAME = f"{SANDBOX_NAME}-sandbox"`
is the app, volume, secret and server name all at once; changing it starts new objects, so the
volume begins empty and the secret has to be created under the new name first.

**MCP Python SDK 2.x.** `FastMCP` was renamed `MCPServer`
(`from mcp.server.mcpserver import MCPServer`), which is what this file uses. On `mcp<2`, pin it and
import `FastMCP` from `mcp.server.fastmcp` instead. `TransportSecuritySettings(enable_dns_rebinding_protection=False)`
is required because the endpoint is served at `<app>--<fn>.modal.run`, which the SDK's localhost
guard otherwise answers with 421 — the Bearer token is what guards the endpoint.

**Verified.** In process against the MCP Python SDK 2.3.0 and modal 1.7.0: `pytest` (`tests/`)
checks that `instructions` name `/workspace` as the shared root kept in a Modal Volume, require a
subdirectory per project and refuse cloning into `/workspace`, and that no tool description
repeats that rule; a real MCP client over Streamable HTTP receives those `instructions` in
`initialize` and lists the five tools. `SANDBOX_NAME=agent1`,
`agent2` and `coding-2` give app, volume, secret and MCP server all `<name>-sandbox`, and the
deploy-time `VolumeGetOrCreate`/`SecretGetOrCreate` requests carry that same name; an unset, empty
or whitespace-only `SANDBOX_NAME` stops with a `ValueError` that shows the deploy command, while
`Agent1`, `agent_1`, `-agent`, `agent-`, 31 characters, a space and a dot are rejected and
surrounding whitespace is stripped; `SANDBOX_NAME` reaches the container as an environment variable;
401 without or with a wrong token, 200 on `initialize`, `tools/list` with the five tools, 503
without the secret, and every tool exercised against a temporary workspace (including a refused
path outside it and the bash timeout). The protocol and auth path was also checked over Streamable
HTTP with `@modelcontextprotocol/client` 2.4.0 against a deployed URL before the renaming.

**The deploy script.** `tests/test_deploy_sh.py` runs `deploy.sh` against a fake `modal` first on
`PATH` that records each call and keeps the secrets it is given, so none of it reaches Modal: a
missing name, an unusable name and an unknown flag print the usage and exit 2 without calling
`modal`; a first deploy calls `secret list --json`, then `secret create agent1-sandbox
MCP_AUTH_TOKEN=…` once, then `SANDBOX_NAME=agent1 modal deploy …/modal_mcp.py`, and prints the
created token and the `…/mcp` URL; a second deploy with the secret present calls no `secret create`,
deploys, and prints no token; `--rotate-token` calls `secret create --force` and prints the new
token; a secret named `agent1-sandbox2` does not count as `agent1-sandbox`; a failing `secret list`
stops before creating anything, a failing deploy exits with its status, a missing `modal` points at
`pip install modal`, and a repo with only `.venv/bin/modal` deploys through it. `modal secret list
--json` prints a JSON array of objects whose first key is `name` in modal 1.7.0, which is what the
script matches.
