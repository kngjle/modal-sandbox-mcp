# modal-sandbox-mcp

A remote [MCP](https://modelcontextprotocol.io) server that gives a coding agent a real place to
work: `~/workspace` (`/home/agent/workspace`) on a Modal Volume mounted at `/home/agent`, which
outlives the container, with a shell and four file tools. Any Streamable HTTP MCP client connects
with a URL and a Bearer token, so the agent can write code, run it, and come back to the same files
in the next conversation — from any machine, with nothing installed locally.

It is a single file (`modal_mcp.py`) deployed as one Modal function. The server is stateless (each
request stands alone) and stops when nobody calls it, so idle time costs only the volume's storage.
`SANDBOX_NAME` is required and names the sandbox: its app, volume, secret and MCP server all become
`<SANDBOX_NAME>-sandbox`, so one name covers everything, and one file can serve several independent
sandboxes — `agent1`, `agent2` and so on, each with its own app, workspace and token. See
[Several sandboxes](#several-sandboxes).

## Tools

| Tool | What it does |
| --- | --- |
| `bash` | Runs a command with `bash -lc` as the unprivileged `agent` user in a directory of `~/workspace`, returns stdout, stderr and the exit code. Killed after `timeout_s` (at most 600). |
| `read_file` | Reads a UTF-8 text file, one numbered line per line, with `offset`/`limit` for large files. |
| `write_file` | Creates or overwrites a file, making its parent directories. |
| `edit_file` | Replaces one exact piece of text that appears exactly once, leaving the rest of the file alone. |
| `list_files` | Lists a directory, directories ending in `/`. |

Around them:

- **Paths are opened, not resolved.** Each tool opens `~/workspace` as a directory descriptor from
  the mounted home (`O_DIRECTORY | O_NOFOLLOW`) and then opens every component of the path relative
  to the descriptor above it, also without following a symlink. A link anywhere in a path — even one
  that points back inside the workspace — is a tool error, and a command that swaps a directory for
  a link while a call is running changes nothing: the call keeps working in the directory it already
  opened. A relative path starts at the workspace, and `~/workspace/...` or `$HOME/workspace/...`
  start at the home, while `..`, `/root`, the home itself (`~/.ssh`) and `/workspace` are tool
  errors, not requests to the host.
- **The workspace root cannot be swapped.** A command owns the home and can rename `~/workspace`, so
  the root is opened by name from the home's descriptor and never resolved through: a symlink sitting
  there is a tool error rather than a new root, and the next container puts a real directory back —
  something else left in its place, a file say, is moved to `~/workspace.backup` rather than deleted.
- **Output is clipped.** A result over `MAX_TEXT` (30,000 characters) keeps its head and tail with a
  marker between, because every character is paid for again on the way to the model.
- **Writes persist.** `volume.commit()` runs after every tool that changes the volume, so the next
  container reads back what the last one wrote.
- **`~` is `/home/agent`.** The volume is mounted at the command's home, and `bash` runs with
  `HOME=/home/agent`, so `git config --global`, npm and pip caches live in the volume too — and so
  does `~/workspace`, where the files are.
- **`bash` runs as another user.** The server keeps root, and a command runs as `agent` (UID 1000, no
  supplementary groups), so it cannot read the server's own environment out of
  `/proc/$PPID/environ` either. Root-only steps are not a command's: put packages in the image.
- **The workspace is the command's.** `/home/agent` and everything in it belongs to `agent`: the tree
  is handed over when the container starts (home and workspace both), and `write_file`/`edit_file`
  hand over each file and directory they make, through the descriptor they opened, so a command can
  edit and delete what the server wrote. A missing `~/workspace` is made at start.
- **`bash` gets a small environment.** Only `PATH`, the locale (`LANG`, `LC_ALL`, `LC_CTYPE`), `TERM`,
  `TZ` and `TMPDIR` are copied from the container; `USER` and `LOGNAME` say `agent`, `HOME` is
  `/home/agent`, and `MCP_AUTH_TOKEN` and `MODAL_*` are not passed to a command.
- **One project per directory.** The server's `instructions`, sent in the MCP `initialize`
  handshake, tell the agent that `~/workspace` is shared by every project and that each repository
  belongs in its own subdirectory (`~/workspace/<repo>`) — never cloned or initialized straight into
  `~/workspace`. The rule lives there once; tool descriptions stay short.
- **Only the token gets in.** Every request needs `Authorization: Bearer <token>`: 401 without it
  or with a wrong one, and 503 from a container whose secret has no `MCP_AUTH_TOKEN`.

## Deploy

### One command

```bash
./deploy.sh agent1                  # creates the secret if it is missing, then deploys
./deploy.sh agent1 --rotate-token   # replaces the token, then deploys
```

`deploy.sh <sandbox-name>` does the four steps below, in order: it checks `modal secret list` for
`<sandbox-name>-sandbox`, makes a token with `openssl rand -hex 32` and stores it **the first time
only** — an existing token is kept, because that is the one the clients already hold — then runs
`SANDBOX_NAME=<sandbox-name> modal deploy modal_mcp.py`. It ends with the `…/mcp` endpoint and, when
it made one, the new token; a run that kept the token says so instead. `--rotate-token` makes a new
token and replaces the secret (`modal secret create --force`), so update the clients after it. A
missing or unusable name, or an unknown flag, prints the usage and exits non-zero without touching
Modal. The script uses `modal` from `PATH`, or `.venv/bin/modal` beside it when `PATH` has none, and
needs `openssl`.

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

`agent1` is the sandbox name used throughout this page: lowercase letters, digits and hyphens, at
most 30 characters, no leading or trailing hyphen (it also ends up in the app's `…modal.run`
address). Everything the sandbox owns takes the same name, so its secret is `agent1-sandbox`. Keep
the printed token: Modal never shows a secret's value again, and the client needs it in step 4. If it
is lost, run the same two commands again with `--force` on the second to replace the secret, then put
the new token in the client (see "Rotating the token" below).

### 3. Deploy

```bash
SANDBOX_NAME=agent1 modal deploy modal_mcp.py      # from the folder that holds the file
```

`SANDBOX_NAME` is required: without it the file stops with a `ValueError` that shows this command.
The output shows the web function's URL in its object tree, and the app is named after the sandbox —
for example `https://your-team--agent1-sandbox-web.modal.run`. The MCP endpoint is that URL plus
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
`<SANDBOX_NAME>-sandbox`; it is read while the file is loaded, so it belongs on the deploy command:

```bash
TOKEN=$(openssl rand -hex 32)
modal secret create agent2-sandbox MCP_AUTH_TOKEN="$TOKEN"
SANDBOX_NAME=agent2 modal deploy modal_mcp.py
```

or `./deploy.sh agent2`, which does the same three commands and keeps an existing token.

`agent1` gives app `agent1-sandbox`, volume `agent1-sandbox`, secret `agent1-sandbox` and MCP server
`agent1-sandbox`; `agent2` gives `agent2-sandbox` for all four. They are separate objects in Modal,
so the shared name is not a clash — it is one name to remember, and the sandbox's URL follows it:
`https://your-team--agent1-sandbox-web.modal.run`, with `/mcp` for the endpoint. Only that sandbox's
own secret token opens it.

A name follows the rule above — lowercase letters, digits and hyphens, at most 30 characters.
Deploying the same `SANDBOX_NAME` again updates that sandbox and keeps its volume; `modal app list`
and `modal volume list` show what exists. The volume is created by the first deploy, but the secret
has to exist first, so create it before deploying, as above.

## Cost

Modal's free Starter plan covers this. It includes $30 of compute credit every month, shared by the
whole workspace, and 1 TiB/month of Volume storage — a code workspace is nowhere near that, so an
idle sandbox costs $0. CPU and memory are billed by the second only while a container exists: during
a request and the 3-minute keep-warm window after it (`scaledown_window=180`), and nothing once the
app has scaled to zero. At Modal's minimum of 0.125 core and 128 MiB, an active minute costs a
fraction of a cent, so ordinary use stays well inside the credit. Current prices:
<https://modal.com/pricing>.

## What to know

**Files live in the volume.** Everything under `/home/agent` persists in `<SANDBOX_NAME>-sandbox`
(`agent1-sandbox` for `agent1`); anything else in the container (apt packages, a venv outside the
workspace) is gone when the container stops. The workspace is `~/workspace`, and the home's caches
and `.gitconfig` are kept beside it. Put what you need in the image, or inside `/home/agent`.
`modal volume ls agent1-sandbox` lists the volume and `modal volume get agent1-sandbox <path>`
downloads a file.

**Know your client's timeout.** Some clients give up on an MCP call after around 20 seconds, whatever
`timeout_s` asks for, so keep commands under that and start long work in the background —
`nohup pytest > test.log 2>&1 &` — then read the log in a later call. The function itself accepts a
request for up to 15 minutes.

**Cold starts.** After the 3-minute keep-warm window the container stops, and the next request
cold-starts in a few seconds. Raise `scaledown_window` if the agent is used in bursts and the wait
gets in the way.

**Rotating the token.** `modal secret create agent1-sandbox MCP_AUTH_TOKEN=<new> --force` (or
`./deploy.sh agent1 --rotate-token`) makes a new token, and the client's configuration has to take
it — a masked token cannot be edited in place. The old token stops working at once.

**Tune it in `modal_mcp.py`.** The image (git, curl, ripgrep, node, npm) and
`pip_install("mcp>=2.3,<3")` are at the top — add packages there to give the agent more to work
with. Anything imported from those packages goes inside the `with image.imports():` block just
below the image, which keeps `modal deploy` working on a machine where only `modal` is installed;
the imports there are resolved in the image. `AGENT_HOME` (`/home/agent`, where the volume is
mounted), `WORKSPACE` (`~/workspace`), `MAX_TEXT`, `MAX_FILE_BYTES` and the tool definitions are
below them. `NAME = f"{SANDBOX_NAME}-sandbox"` is the app, volume, secret and server name all at
once; changing it starts new objects, so the volume begins empty and the secret has to be created
under the new name first.

**MCP Python SDK 2.x.** The server is an `MCPServer`
(`from mcp.server.mcpserver import MCPServer`), served over Streamable HTTP by the `mcp>=2.3,<3`
package the image installs. `TransportSecuritySettings(enable_dns_rebinding_protection=False)` is
required because the endpoint is served at `<app>--<fn>.modal.run`, which the SDK's localhost guard
otherwise answers with 421 — the Bearer token is what guards the endpoint.

## Development

```bash
python -m venv .venv && . .venv/bin/activate
pip install modal pytest 'mcp>=2.3,<3'
pytest
```

Nothing is deployed and nothing reaches Modal. `tests/test_instructions.py` loads the server in
process with `SANDBOX_NAME=agent1` and checks that `instructions` carry the home and workspace, that
each project goes in its own subdirectory, that the five tools are listed, and that no tool
description repeats the rule. `tests/test_paths.py` checks that a tool path is split into components
below the workspace — `~/workspace`, `$HOME/workspace` and relative spellings name the same place —
and refuses the home, `/root`, `..`, and a workspace a command has replaced with a symlink, for every
tool. `tests/test_file_access.py` checks what a tool opens: a link as a directory in the path or in
the file's place is refused for every file tool (an internal link as well as an external one), a
directory swapped for a link after it was opened is not reached, and no descriptor is left open on
the success or the failure path. `tests/test_bash_env.py` checks the environment a command gets
(`HOME=/home/agent`) and the user it runs as. `tests/test_workspace_owner.py` replaces
`chown`/`fchown` with recorders and checks that the mounted home and the workspace made in it change
hands, that a written file and the directories made for it are handed over through their descriptor,
that a tree already owned costs no write, that nothing changes hands through a symlinked
workspace, and that a file left at `~/workspace` is moved aside and replaced by a directory. `tests/test_deploy_sh.py` runs `deploy.sh` with a fake `modal` first on `PATH`: name and
flag validation, the secret created once and kept on the next run, `--rotate-token`, and every
failure path.

## License

MIT — see [LICENSE](LICENSE).
