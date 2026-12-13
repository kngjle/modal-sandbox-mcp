"""A remote MCP sandbox on Modal: a shell and file tools over a persistent volume.

Any Streamable HTTP MCP client connects to `<printed url>/mcp` with a Bearer
token: the agent writes code, runs it, and finds the same files in the next
container.

One file, one app. `SANDBOX_NAME` says which sandbox it is, read while the
file is loaded, and everything the sandbox owns is named `<SANDBOX_NAME>-sandbox`:

    modal secret create agent1-sandbox MCP_AUTH_TOKEN="$(openssl rand -hex 32)"
    SANDBOX_NAME=agent1 modal deploy modal_mcp.py
    # app, volume, secret and MCP server: agent1-sandbox
    # https://<your-team>--agent1-sandbox-web.modal.run/mcp

A second agent is a second name, with nothing shared:

    modal secret create agent2-sandbox MCP_AUTH_TOKEN="$(openssl rand -hex 32)"
    SANDBOX_NAME=agent2 modal deploy modal_mcp.py

Nothing but the token reaches the endpoint: a container without MCP_AUTH_TOKEN
answers 503 to everything, and a wrong token gets 401. The README beside this
file has the client side.

A command runs as an unprivileged user (`agent`, UID 1000) while the server stays
root, so a command cannot read the server's own environment either: `/proc/<pid>`
is its owner's, and `/proc/$PPID/environ` would otherwise hand over the token.

The volume is mounted at that user's home, `/home/agent`, so the home itself
(`.gitconfig`, npm and pip caches) and its `workspace` directory outlive the
container. `HOME` is `/home/agent` and the workspace is `~/workspace`.
"""

from __future__ import annotations

import hmac
import os
import pwd
import re
import subprocess
from pathlib import Path
from typing import Annotated

import modal

# Who a command runs as. This server stays root because its environment holds the
# token, and a process of the same user could read that environment back out of
# /proc/$PPID/environ, where no allowlist reaches: a different user cannot read it
# at all, so `bash` runs as `agent`. The workspace belongs to this user too (see
# `_hand_to_bash`), and so does everything `bash` creates.
BASH_USER = "agent"
BASH_UID = 1000
BASH_GID = 1000

# The volume is mounted here: this is the command user's home, so both the home
# (caches, `.gitconfig`) and the workspace inside it are kept between containers.
AGENT_HOME = "/home/agent"

# What a command works in and the file tools look at: `~/workspace`, inside the
# home above and so inside the volume. Projects live under it, one per directory.
# The name is kept apart because the containment root is pinned to it — the home
# plus this name — while `~/workspace` itself is a path a command can re-point.
WORKSPACE_NAME = "workspace"
WORKSPACE = f"{AGENT_HOME}/{WORKSPACE_NAME}"

# The sandbox this file deploys: its name, like `agent1`. It is required, so a
# deploy can never land on some other sandbox's app, volume or secret by
# accident. Modal object names allow dots and underscores too, but hyphens keep
# the app's `…modal.run` address readable, so nothing else is accepted.
SANDBOX_NAME = os.environ.get("SANDBOX_NAME", "").strip()

if not SANDBOX_NAME:
    raise ValueError(
        "SANDBOX_NAME is not set: it names the sandbox, and the app, volume, secret and MCP "
        "server are all built from it.\n"
        "Pass it on the deploy command, e.g.  SANDBOX_NAME=agent1 modal deploy modal_mcp.py\n"
        "(create its secret first:  modal secret create agent1-sandbox MCP_AUTH_TOKEN=...)"
    )

_SANDBOX_NAME_PATTERN = re.compile(r"[a-z0-9](?:[a-z0-9-]*[a-z0-9])?")

if not (len(SANDBOX_NAME) <= 30 and _SANDBOX_NAME_PATTERN.fullmatch(SANDBOX_NAME)):
    raise ValueError(
        f"SANDBOX_NAME={SANDBOX_NAME!r} is not a usable sandbox name: use lowercase "
        "letters, digits and hyphens, not starting or ending with a hyphen, at most 30 characters."
    )

# One sandbox, one name: the app, the volume, the secret and the MCP server are
# all this. Modal keeps those in separate namespaces, so one shared name is
# fine, and there is only one name to remember.
NAME = f"{SANDBOX_NAME}-sandbox"

app = modal.App(NAME)

# git for real work, ripgrep for search, node/npm for anything JS. The MCP server
# is the Python SDK 2.x, where FastMCP became MCPServer (with `mcp<2` it is still
# `from mcp.server.fastmcp import FastMCP`, which this file does not import).
image = (
    modal.Image.debian_slim(python_version="3.12")
    .apt_install("git", "curl", "ripgrep", "nodejs", "npm")
    .pip_install("mcp>=2.3,<3")
    # The user `bash` runs as, created here so every container has it at the same
    # UID; `bash` is the only thing that uses it, and the server keeps root.
    .run_commands(
        f"groupadd --gid {BASH_GID} {BASH_USER}",
        f"useradd --uid {BASH_UID} --gid {BASH_GID} --shell /bin/bash --home-dir {AGENT_HOME}"
        f" --create-home {BASH_USER}",
    )
)

# The MCP SDK and pydantic live in the image, not on the machine that deploys:
# `with image.imports()` imports them here, where they are installed, so
# `modal deploy modal_mcp.py` needs only `modal` locally. A local import that
# fails is recorded and re-raised only inside this image's container, where the
# packages are present and the import succeeds.
with image.imports():
    from mcp.server.mcpserver import MCPServer
    from mcp.server.mcpserver.exceptions import ToolError
    from mcp.server.transport_security import TransportSecuritySettings
    from pydantic import Field

# Each sandbox keeps its own home and workspace, so agent1 and agent2 share
# nothing. `from_name` only names the volume: Modal creates or finds it when this
# file is deployed, not when it is imported.
volume = modal.Volume.from_name(NAME, create_if_missing=True)

# MCP_AUTH_TOKEN comes from this secret: never in the image, never in the source.
secret = modal.Secret.from_name(NAME)

# What `bash` inherits from this process. The container's environment also holds
# MCP_AUTH_TOKEN and the MODAL_* variables; a command the model types must not be
# able to read them, so only these are copied, and only when they are set. USER and
# LOGNAME are copied too, but overwritten with the user a command runs as.
BASH_ENV_KEYS = (
    "PATH",
    "LANG",
    "LC_ALL",
    "LC_CTYPE",
    "TERM",
    "TZ",
    "TMPDIR",
    "USER",
    "LOGNAME",
)

# A result longer than this is cut in the middle. Models rarely need all of a
# 2 MB log, and every character is paid for again on the way to the model.
MAX_TEXT = 30_000
# Files above this are not read whole; bash with rg/sed narrows the read instead.
MAX_FILE_BYTES = 4 * 1024 * 1024


def _clip(text: str, head: int = 10_000) -> str:
    """`text` kept whole if short, otherwise its head and tail with a marker between."""
    if len(text) <= MAX_TEXT:
        return text
    return f"{text[:head]}\n… [{len(text) - MAX_TEXT} characters cut] …\n{text[-(MAX_TEXT - head):]}"


def _expand(path: str) -> str:
    """`~` and `$HOME` as the command's home, which is not this server's `/root`.

    Only a leading one is expanded, as a shell does: the server runs as root, so
    `Path.expanduser()` would turn `~` into `/root`, outside the workspace.
    """
    for prefix in ("$HOME", "${HOME}"):
        if path == prefix:
            return AGENT_HOME
        if path.startswith(prefix + "/"):
            return AGENT_HOME + path[len(prefix) :]
    if path == "~":
        return AGENT_HOME
    if path.startswith("~/"):
        return AGENT_HOME + path[1:]
    return path


def _workspace_path() -> Path:
    """`~/workspace` pinned: the mounted home plus the workspace's name.

    The workspace is a directory inside the home the command user owns, so a
    command can rename it and leave a symlink there. `Path(WORKSPACE).resolve()`
    would then hand that link's target out as the boundary; the home does not move
    and is the volume's, so the boundary is built from it and never resolved
    through the workspace.
    """
    return Path(AGENT_HOME).resolve() / WORKSPACE_NAME


def _workspace_root() -> Path:
    """The workspace root; refused while that path is a symlink instead of a directory."""
    root = _workspace_path()
    if root.is_symlink():
        raise ToolError(
            f"the workspace ({WORKSPACE}) is a symlink, not a directory, so nothing outside "
            "it is reached through it: remove it with bash (rm ~/workspace) and make a real one"
        )
    return root


def _resolve(path: str) -> Path:
    """`path` as a real path inside the workspace; anything landing outside is a tool error.

    A relative path starts at the workspace (`~/workspace`), and `~` or `$HOME`
    start at the command's home (`/home/agent`), so `~/workspace/<repo>` and
    `<repo>` name the same place. The home itself is outside the workspace and
    refused: no tool reaches the home's dotfiles. The root is the pinned one
    (`_workspace_root`), so a workspace swapped for a symlink is refused rather
    than becoming the boundary.
    """
    root = _workspace_root()
    target = Path(_expand(path))
    if not target.is_absolute():
        target = root / target
    target = target.resolve()
    if target != root and root not in target.parents:
        raise ToolError(f"path is outside the workspace ({WORKSPACE}): {path}")
    return target


def _relative(target: Path) -> str:
    """`target` as the agent should see it: relative to the pinned workspace root."""
    root = _workspace_path()
    return "." if target == root else str(target.relative_to(root))


def _output(exit_code: int, stdout: str, stderr: str) -> str:
    """A finished command's output as one text block, clipped, with its exit code."""
    parts: list[str] = []
    if stdout.strip():
        parts.append(stdout.rstrip())
    if stderr.strip():
        parts.append(f"[stderr]\n{stderr.rstrip()}")
    if not parts:
        parts.append("(no output)")
    parts.append(f"[exit {exit_code}]")
    return _clip("\n".join(parts))


def _bash_identity() -> tuple[int, int] | None:
    """`(uid, gid)` of the user `bash` runs as, or None to run as this process.

    None when the server is not root (a local `pytest`, say), or when the image
    has no such user, as an image built before it was added does. Then `bash` runs
    as the server's own user: the allowlist still holds, but `/proc/$PPID/environ`
    does not, which is the reason for the separate user in the first place.
    """
    if os.geteuid() != 0:
        return None
    try:
        entry = pwd.getpwnam(BASH_USER)
    except KeyError:
        return None
    return entry.pw_uid, entry.pw_gid


def _chown(item: Path, ids: tuple[int, int]) -> None:
    """Give one path to `ids`, without following it: a symlink stays a symlink."""
    os.chown(item, ids[0], ids[1], follow_symlinks=False)


def _hand_over(item: Path, ids: tuple[int, int]) -> int:
    """Give `item` to `ids`; 1 if it changed hands, 0 if it already was theirs."""
    try:
        stat = item.lstat()
    except OSError:
        return 0
    if (stat.st_uid, stat.st_gid) == ids:
        return 0
    try:
        _chown(item, ids)
    except OSError:
        # A mount that refuses chown leaves the file as it is; the command will
        # report its own permission error on it if it needs to write.
        return 0
    return 1


def _claim_chain(target: Path, ids: tuple[int, int]) -> None:
    """Give `target` and the directories above it, up to the workspace, to `ids`.

    A file the server writes is root's, and a directory root made is not one
    `bash` can add to; both are handed over, one stat each on the way up.
    """
    root = _workspace_path()
    if root.is_symlink():
        # The workspace was swapped for a symlink after the file was resolved:
        # nothing changes hands, least of all through the link.
        return
    item = target
    while True:
        _hand_over(item, ids)
        parent = item.parent
        if item == root or parent == item or (parent != root and root not in parent.parents):
            return
        item = parent


def _claim_tree(root: Path, ids: tuple[int, int]) -> int:
    """Give `root` and everything already in it to `ids`; returns how many changed.

    The workspace outlives the image: files written by an earlier deploy are
    root's and `bash` is not, so the whole tree is handed over once when the
    container starts. A workspace that is already the user's costs one stat per
    entry and no writes.
    """
    changed = _hand_over(root, ids)
    for dirpath, dirnames, filenames in os.walk(root, followlinks=False):
        for name in (*dirnames, *filenames):
            changed += _hand_over(Path(dirpath) / name, ids)
    return changed


def _hand_to_bash(target: Path) -> None:
    """When the server is root, leave `target` and its directories to `bash`'s user."""
    ids = _bash_identity()
    if ids is not None:
        _claim_chain(target, ids)


_prepared = False


def _prepare_workspace() -> None:
    """Give the mounted home, workspace included, to `bash`'s user, and commit it.

    The volume is mounted at `/home/agent`, so one tree holds the command's home
    (caches, `.gitconfig`) and the workspace `~/workspace`. An earlier deploy left
    that tree root's, and a command has to be able to write in both, so it is
    handed over once when the container starts. A missing workspace is made here
    too, inside the mounted home, and one a command left as a symlink is replaced
    by a real directory rather than followed.

    Once per container: the walk is its whole cost, and no later request needs it.
    """
    global _prepared
    if _prepared:
        return
    home = Path(AGENT_HOME)
    if not home.is_dir():
        return
    workspace = _workspace_path()
    if workspace.is_symlink():
        # A command renamed ~/workspace and left a link in its place. The link goes
        # and a real directory takes its place, so the file tools have a workspace
        # again and nothing at all is made or handed over through the link; what it
        # pointed at is untouched.
        print(f"{WORKSPACE} was a symlink — removing it and making a real workspace directory.")
        workspace.unlink()
    workspace.mkdir(parents=True, exist_ok=True)
    ids = _bash_identity()
    if ids is None:
        return
    _prepared = True
    if _claim_tree(home, ids):
        volume.commit()


def _bash_env(identity: tuple[int, int] | None = None) -> dict[str, str]:
    """The environment `bash` runs with: a few runtime variables, `HOME`, and who it is.

    `os.environ` as a whole is not forwarded: it carries the token from the
    secret and Modal's own `MODAL_*` variables, which a command must not read.
    `identity` is the user the command runs as; `USER` and `LOGNAME` say `agent`
    then, not the root server it cannot become.
    """
    env = {key: os.environ[key] for key in BASH_ENV_KEYS if key in os.environ}
    # ~ is the mounted home, not the server's /root: `git config --global`, npm and
    # pip caches land in the volume and are still there in the next container, and
    # ~/workspace is the part the file tools see.
    env["HOME"] = AGENT_HOME
    if identity is not None:
        env["USER"] = BASH_USER
        env["LOGNAME"] = BASH_USER
    return env


def make_server() -> MCPServer:
    """The MCP server and its five tools. Built once per container."""
    server = MCPServer(
        name=NAME,
        instructions=(
            "/home/agent is the persistent home, kept in a Modal Volume and also bash's HOME, "
            "so ~/workspace (and caches, .gitconfig) are still here in the next container. "
            "~/workspace (/home/agent/workspace) is the workspace shared by every task and "
            "project: put each repository or project in its own subdirectory, e.g. "
            "~/workspace/<repo>, and never clone or init a repository directly in ~/workspace "
            "itself. Tool paths are inside ~/workspace: relative to it, or starting with "
            "~/workspace/ or $HOME/workspace/."
        ),
    )

    @server.tool()
    def bash(
        command: Annotated[str, Field(description="The command line, run as `bash -lc`.")],
        cwd: Annotated[str, Field(description="Directory to run it in, inside ~/workspace.")] = WORKSPACE,
        timeout_s: Annotated[int, Field(description="Seconds before the command is killed (at most 600).")] = 60,
    ) -> str:
        """Run a bash command as the unprivileged `agent` user; returns stdout, stderr and the exit code."""
        try:
            workdir = _resolve(cwd)
        except ToolError:
            # A workspace swapped for a symlink is refused as a directory; the home
            # still may be one, so a command can put a real workspace back
            # (`rm ~/workspace && mkdir ~/workspace`) instead of the sandbox staying
            # unusable until the next container.
            if cwd != WORKSPACE:
                raise
            workdir = Path(AGENT_HOME)
        if not workdir.is_dir():
            raise ToolError(f"not a directory: {cwd}")
        limit = max(1, min(int(timeout_s), 600))
        identity = _bash_identity()
        # Root's environment is readable by /proc/$PPID/environ to any process of
        # the same user, so the command runs as another user when there is one.
        # The child changes directory before it changes user, as root, and its
        # supplementary groups are dropped rather than root's being inherited.
        unprivileged = {"user": identity[0], "group": identity[1], "extra_groups": []} if identity else {}
        try:
            done = subprocess.run(
                ["bash", "-lc", command],
                cwd=workdir,
                env=_bash_env(identity),
                **unprivileged,
                # A command that asks a question would otherwise wait forever.
                stdin=subprocess.DEVNULL,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=limit,
            )
        except subprocess.TimeoutExpired as expired:
            volume.commit()
            out = _output(-1, str(expired.stdout or ""), str(expired.stderr or ""))
            raise ToolError(f"timed out after {limit}s\n{out}") from None
        volume.commit()
        return _output(done.returncode, done.stdout, done.stderr)

    @server.tool()
    def read_file(
        path: Annotated[str, Field(description="File to read, inside ~/workspace.")],
        offset: Annotated[int, Field(description="First line to return, counting from 1.")] = 1,
        limit: Annotated[int, Field(description="How many lines to return (at most 2000).")] = 200,
    ) -> str:
        """Read a UTF-8 text file from the workspace, one numbered line per line."""
        target = _resolve(path)
        if not target.is_file():
            raise ToolError(f"not a file: {path}")
        size = target.stat().st_size
        if size > MAX_FILE_BYTES:
            raise ToolError(
                f"{path} is {size / 1024 / 1024:.1f} MB; read part of it with bash, "
                "e.g. rg -n 'pattern' <file> or sed -n '1,200p' <file>"
            )
        raw = target.read_bytes()
        if b"\0" in raw[:8192]:
            raise ToolError(f"{path} looks binary ({size} bytes)")
        lines = raw.decode("utf-8", errors="replace").splitlines()
        start = max(1, int(offset))
        count = max(1, min(int(limit), 2000))
        window = lines[start - 1 : start - 1 + count]
        if not window:
            return f"{_relative(target)} has {len(lines)} lines; nothing at or after line {start}"
        numbered = "\n".join(f"{start + i:>5}\t{line}" for i, line in enumerate(window))
        header = f"{_relative(target)} — lines {start}-{start + len(window) - 1} of {len(lines)}"
        return _clip(f"{header}\n{numbered}")

    @server.tool()
    def write_file(
        path: Annotated[str, Field(description="File to write, inside ~/workspace.")],
        content: Annotated[str, Field(description="The whole file contents.")],
    ) -> str:
        """Create or overwrite a text file in the workspace, making its directories."""
        target = _resolve(path)
        if target == _workspace_root() or target.is_dir():
            raise ToolError(f"not a file path: {path}")
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content, encoding="utf-8")
        _hand_to_bash(target)
        volume.commit()
        return f"wrote {len(content)} characters to {_relative(target)} ({target.stat().st_size} bytes)"

    @server.tool()
    def edit_file(
        path: Annotated[str, Field(description="File to edit, inside ~/workspace.")],
        old_text: Annotated[str, Field(description="Text to replace; it must appear exactly once in the file.")],
        new_text: Annotated[str, Field(description="What to put in its place.")],
    ) -> str:
        """Replace one exact piece of text in a file, leaving the rest of it alone."""
        if old_text == "":
            raise ToolError("old_text must not be empty")
        target = _resolve(path)
        if not target.is_file():
            raise ToolError(f"not a file: {path}")
        text = target.read_text(encoding="utf-8", errors="replace")
        hits = text.count(old_text)
        if hits == 0:
            raise ToolError(f"old_text was not found in {_relative(target)}")
        if hits > 1:
            raise ToolError(
                f"old_text appears {hits} times in {_relative(target)}; "
                "include more of the surrounding text so it is unique"
            )
        target.write_text(text.replace(old_text, new_text, 1), encoding="utf-8")
        _hand_to_bash(target)
        volume.commit()
        return f"edited {_relative(target)}: replaced 1 occurrence of {len(old_text)} characters"

    @server.tool()
    def list_files(
        path: Annotated[str, Field(description="Directory to list, inside ~/workspace.")] = ".",
    ) -> str:
        """List a directory of the workspace, one entry per line, directories ending in '/'."""
        target = _resolve(path)
        if not target.is_dir():
            raise ToolError(f"not a directory: {path}")
        entries = sorted(target.iterdir(), key=lambda entry: (entry.is_file(), entry.name.lower()))
        if not entries:
            return f"{_relative(target)}: (empty)"
        lines = [f"{entry.name}/" if entry.is_dir() else entry.name for entry in entries[:1000]]
        if len(entries) > len(lines):
            lines.append(f"… [{len(entries) - len(lines)} more entries cut]")
        return _clip(f"{_relative(target)}:\n" + "\n".join(lines))

    return server


async def _respond(send, status: int, payload: bytes, headers: dict[str, str]) -> None:
    """Send one small JSON response."""
    raw = [(b"content-type", b"application/json"), *[(k.encode(), v.encode()) for k, v in headers.items()]]
    await send({"type": "http.response.start", "status": status, "headers": raw})
    await send({"type": "http.response.body", "body": payload})


class BearerAuth:
    """ASGI middleware: let through only `Authorization: Bearer <token>`, else 401.

    Plain ASGI rather than Starlette's BaseHTTPMiddleware, so an SSE response from
    the MCP endpoint streams through instead of being buffered by the middleware.
    """

    def __init__(self, app, token: str) -> None:
        self.app = app
        self.expected = token.encode()

    async def __call__(self, scope, receive, send) -> None:
        if scope["type"] != "http":
            # The lifespan scope is how the MCP session manager starts.
            await self.app(scope, receive, send)
            return
        header = dict(scope["headers"]).get(b"authorization", b"")
        scheme, _, value = header.partition(b" ")
        if scheme.lower() != b"bearer" or not hmac.compare_digest(value.strip(), self.expected):
            await _respond(send, 401, b'{"error":"unauthorized"}', {"www-authenticate": "Bearer"})
            return
        await self.app(scope, receive, send)


class Refuse:
    """ASGI app that answers every request with 503: a container with no token."""

    def __init__(self, reason: str) -> None:
        self.reason = reason

    async def __call__(self, scope, receive, send) -> None:
        if scope["type"] != "http":
            return
        await _respond(send, 503, f'{{"error":"{self.reason}"}}'.encode(), {})


def build_app():
    """The ASGI app Modal serves: /mcp behind the Bearer check, with its lifespan."""
    token = os.environ.get("MCP_AUTH_TOKEN", "").strip()
    if not token:
        print("MCP_AUTH_TOKEN is not set on this container — refusing every request.")
        return Refuse("MCP_AUTH_TOKEN is not set on the server")
    # Once per container: the workspace is the user's before the first command.
    _prepare_workspace()
    mcp_app = make_server().streamable_http_app(
        streamable_http_path="/mcp",
        stateless_http=True,
        # The SDK guards localhost by default (DNS rebinding); this container is
        # reached at <app>--<fn>.modal.run, which that guard answers with 421.
        # The Bearer token is what guards this endpoint.
        transport_security=TransportSecuritySettings(enable_dns_rebinding_protection=False),
    )
    return BearerAuth(mcp_app, token)


@app.function(
    image=image,
    volumes={AGENT_HOME: volume},
    secrets=[secret],
    # A container imports this file again to find `web`, and there the deploy
    # command's environment is gone: without the name, the import would stop with
    # the ValueError above, and the `volume.commit()` calls would point at a
    # volume this sandbox never mounts. Handing the name to the container keeps
    # both sides on the same names.
    env={"SANDBOX_NAME": SANDBOX_NAME},
    # Keep the container warm for 3 minutes after the last request, then let it
    # stop: a cold start costs a few seconds, an idle container costs credits.
    scaledown_window=180,
    # One request may run up to 15 minutes, but a client gives up on an MCP call
    # much sooner, so long work belongs in the background (e.g. `nohup … &`).
    timeout=900,
)
@modal.asgi_app()
def web():
    return build_app()
