"""A tool path starts at `~/workspace` and a tool reaches nothing outside it.

The server runs as root with `/root` for a home, while a command runs as `agent`
with `/home/agent`, where the volume is mounted; the workspace is `~/workspace`
inside it. So `~` and `$HOME` in a tool path must mean that home, not the
server's, and a relative path starts at the workspace; the home itself (`.ssh`,
`.gitconfig`) stays out of reach. A path is kept as components below the pinned
root and opened one component at a time, so what a symlink in it does is checked
here at the level of the tool. Runs in process, with only `modal` and the MCP
SDK installed:

    pip install modal pytest 'mcp>=2.3,<3'
    pytest
"""

from __future__ import annotations

import asyncio
import os
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO))

# Importing modal_mcp builds the app, volume and secret names, so the sandbox
# must be named first. Nothing here is deployed or mounted.
os.environ.setdefault("SANDBOX_NAME", "agent1")

import modal_mcp


def mounted_home(monkeypatch, tmp_path) -> tuple[Path, Path]:
    """A home with a workspace in it, as the container has: the volume and ~/workspace."""
    home = tmp_path / "home"
    workspace = home / "workspace"
    workspace.mkdir(parents=True)
    monkeypatch.setattr(modal_mcp, "AGENT_HOME", str(home))
    monkeypatch.setattr(modal_mcp, "WORKSPACE", str(workspace))
    return home.resolve(), workspace.resolve()


def call_tool(name: str, arguments: dict) -> str:
    """One MCP tool, as the client would call it; a ToolError comes back as one."""
    server = modal_mcp.make_server()
    result = asyncio.run(server.call_tool(name, arguments))
    return result.structured_content["result"]


def swap_workspace_for_a_symlink(workspace: Path, target: Path) -> None:
    """What a command can do in ~/workspace: rename it away, leave a symlink there."""
    workspace.rmdir()
    workspace.symlink_to(target, target_is_directory=True)


def test_a_relative_path_starts_at_the_workspace(monkeypatch, tmp_path) -> None:
    _, root = mounted_home(monkeypatch, tmp_path)

    assert modal_mcp._components("project/main.py") == ("project", "main.py")
    assert modal_mcp._resolve("project/main.py") == root / "project" / "main.py"
    assert modal_mcp._resolve(".") == root
    assert modal_mcp._resolve("") == root


def test_tilde_is_the_command_home(monkeypatch, tmp_path) -> None:
    _, root = mounted_home(monkeypatch, tmp_path)

    assert modal_mcp._resolve("~/workspace/project/main.py") == root / "project" / "main.py"
    assert modal_mcp._resolve("~/workspace") == root
    assert modal_mcp._resolve("~/workspace/project") == root / "project"
    assert modal_mcp._resolve("~/workspace/project") == modal_mcp._resolve("project"), (
        "both spellings must name the same place"
    )


def test_dollar_home_is_the_command_home(monkeypatch, tmp_path) -> None:
    _, root = mounted_home(monkeypatch, tmp_path)

    assert modal_mcp._resolve("$HOME/workspace/project/main.py") == root / "project" / "main.py"
    assert modal_mcp._resolve("${HOME}/workspace/project/main.py") == root / "project" / "main.py"
    assert modal_mcp._resolve("$HOME/workspace") == root


def test_an_absolute_workspace_path_is_inside(monkeypatch, tmp_path) -> None:
    _, root = mounted_home(monkeypatch, tmp_path)

    assert modal_mcp._resolve(str(root / "repo" / "main.py")) == root / "repo" / "main.py"
    assert modal_mcp._resolve(str(root)) == root
    assert modal_mcp._components(str(root)) == ()


def test_dotdot_is_folded_before_the_workspace_is_entered(monkeypatch, tmp_path) -> None:
    _, root = mounted_home(monkeypatch, tmp_path)

    assert modal_mcp._components("project/../main.py") == ("main.py",)
    assert modal_mcp._components("project/src/../../main.py") == ("main.py",), (
        "a path that walks back inside the workspace is inside it"
    )
    assert modal_mcp._resolve("project/src/../../main.py") == root / "main.py"


def test_the_home_itself_is_outside_the_workspace(monkeypatch, tmp_path) -> None:
    home, _ = mounted_home(monkeypatch, tmp_path)

    for path in ("~", "$HOME", "${HOME}", str(home)):
        with pytest.raises(modal_mcp.ToolError):
            modal_mcp._components(path)


@pytest.mark.parametrize(
    "path",
    [
        "/root/.ssh/id_rsa",
        "/workspace/main.py",
        str(Path("/home/agent/.gitconfig")),
        "~/other",
        "~/workspace/../.ssh/id_rsa",
        "../escape.txt",
        "project/../../escape.txt",
    ],
)
def test_a_path_outside_the_workspace_is_refused(monkeypatch, tmp_path, path) -> None:
    mounted_home(monkeypatch, tmp_path)

    with pytest.raises(modal_mcp.ToolError):
        modal_mcp._components(path)


@pytest.mark.parametrize(
    ("tool", "arguments"),
    [
        ("read_file", {"path": "../outside/secret.txt"}),
        ("write_file", {"path": "/root/.ssh/id_rsa", "content": "x"}),
        ("edit_file", {"path": "/workspace/main.py", "old_text": "x", "new_text": "y"}),
        ("list_files", {"path": "~/other"}),
    ],
)
def test_a_tool_refuses_a_path_outside_the_workspace(monkeypatch, tmp_path, tool, arguments) -> None:
    mounted_home(monkeypatch, tmp_path)
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "secret.txt").write_text("outside", encoding="utf-8")

    with pytest.raises(modal_mcp.ToolError, match="outside the workspace"):
        call_tool(tool, arguments)

    assert (outside / "secret.txt").read_text(encoding="utf-8") == "outside"


def test_a_tilde_inside_a_path_is_left_alone(monkeypatch, tmp_path) -> None:
    _, root = mounted_home(monkeypatch, tmp_path)

    assert modal_mcp._resolve("project/~draft/notes.md") == root / "project" / "~draft" / "notes.md", (
        "only a leading ~ is a home, as in a shell"
    )


def test_a_workspace_symlinked_inside_the_home_is_refused_too(monkeypatch, tmp_path) -> None:
    """The name is opened from the home without following a link, wherever it points."""
    home, root = mounted_home(monkeypatch, tmp_path)
    elsewhere = home / "elsewhere"
    (elsewhere / "repo").mkdir(parents=True)
    swap_workspace_for_a_symlink(root, elsewhere)

    with pytest.raises(modal_mcp.ToolError, match="symlink"):
        call_tool("list_files", {"path": "repo"})


@pytest.mark.parametrize(
    ("tool", "arguments"),
    [
        ("bash", {"command": "cat ../outside/secret.txt", "cwd": "."}),
        ("read_file", {"path": "secret.txt"}),
        ("write_file", {"path": "secret.txt", "content": "overwritten"}),
        ("edit_file", {"path": "secret.txt", "old_text": "x", "new_text": "y"}),
        ("list_files", {"path": "."}),
    ],
)
def test_the_file_tools_refuse_a_workspace_replaced_by_a_symlink(monkeypatch, tmp_path, tool, arguments) -> None:
    _, root = mounted_home(monkeypatch, tmp_path)
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "secret.txt").write_text("outside", encoding="utf-8")
    swap_workspace_for_a_symlink(root, outside)

    with pytest.raises(modal_mcp.ToolError, match="symlink"):
        call_tool(tool, arguments)

    assert (outside / "secret.txt").read_text(encoding="utf-8") == "outside", (
        "nothing outside the workspace is read or written once the root is a symlink"
    )
