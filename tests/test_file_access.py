"""A file tool opens its path from the workspace root and never follows a symlink.

A command runs as `agent` and owns `~/workspace`, so it can rename a directory
there and leave a symlink in its place at any moment — including while a file tool
is answering. Each tool therefore opens the workspace as a directory descriptor
from the pinned home and opens every component of the path relative to the
descriptor above it with `O_NOFOLLOW`: a link at any depth is refused by the
kernel instead of followed, and a swap that happens after a directory was opened
changes nothing, because the next open happens inside the directory already held.
Nothing is left open on the way out, whether the call succeeds or fails. Runs in
process, with only `modal` and the MCP SDK installed:

    pip install modal pytest 'mcp>=2.3,<3'
    pytest
"""

from __future__ import annotations

import asyncio
import contextlib
import os
import stat
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO))

# Importing modal_mcp builds the app, volume and secret names, so the sandbox
# must be named first. Nothing here is deployed or mounted.
os.environ.setdefault("SANDBOX_NAME", "agent1")

import modal_mcp


class _Volume:
    """A mounted volume that only counts the commits it was asked for."""

    def __init__(self) -> None:
        self.commits = 0

    def commit(self) -> None:
        self.commits += 1


def mounted_home(monkeypatch, tmp_path) -> tuple[Path, Path]:
    """A home with a workspace in it, as the container has: the volume and ~/workspace."""
    home = tmp_path / "home"
    workspace = home / "workspace"
    workspace.mkdir(parents=True)
    monkeypatch.setattr(modal_mcp, "AGENT_HOME", str(home))
    monkeypatch.setattr(modal_mcp, "WORKSPACE", str(workspace))
    monkeypatch.setattr(modal_mcp, "volume", _Volume())
    return home.resolve(), workspace.resolve()


def call_tool(name: str, arguments: dict) -> str:
    """One MCP tool, as the client would call it; a ToolError comes back as one."""
    server = modal_mcp.make_server()
    result = asyncio.run(server.call_tool(name, arguments))
    return result.structured_content["result"]


def a_linked_workspace(monkeypatch, tmp_path, where: str) -> tuple[Path, Path]:
    """A workspace holding `linked -> ...`, an `internal` or an `external` directory.

    Both are refused: a link is not followed even when what it points at is inside
    the workspace, because the kernel refuses the name, not the destination.
    """
    _, root = mounted_home(monkeypatch, tmp_path)
    if where == "internal":
        target = root / "real"
        (target / "sub").mkdir(parents=True)
        (target / "sub" / "note.txt").write_text("internal\n", encoding="utf-8")
    else:
        target = tmp_path / "outside"
        (target / "sub").mkdir(parents=True)
        (target / "sub" / "note.txt").write_text("external\n", encoding="utf-8")
    (root / "linked").symlink_to(target, target_is_directory=True)
    return root, target


@pytest.mark.parametrize("where", ["internal", "external"])
@pytest.mark.parametrize(
    ("tool", "arguments"),
    [
        ("read_file", {"path": "linked/sub/note.txt"}),
        ("write_file", {"path": "linked/sub/new.txt", "content": "written"}),
        ("edit_file", {"path": "linked/sub/note.txt", "old_text": "note", "new_text": "changed"}),
        ("list_files", {"path": "linked/sub"}),
    ],
)
def test_a_symlinked_directory_in_the_path_is_refused(monkeypatch, tmp_path, where, tool, arguments) -> None:
    _, target = a_linked_workspace(monkeypatch, tmp_path, where)

    with pytest.raises(modal_mcp.ToolError, match="symlink"):
        call_tool(tool, arguments)

    assert not (target / "sub" / "new.txt").exists(), "nothing is created through the link"
    assert (target / "sub" / "note.txt").read_text(encoding="utf-8") == f"{where}\n", (
        "nothing behind the link is read or changed"
    )


@pytest.mark.parametrize("where", ["internal", "external"])
def test_a_symlink_in_the_place_of_the_file_is_refused(monkeypatch, tmp_path, where) -> None:
    root, target = a_linked_workspace(monkeypatch, tmp_path, where)
    note = target / "sub" / "note.txt"
    (root / "link.txt").symlink_to(note)

    for tool, arguments in (
        ("read_file", {"path": "link.txt"}),
        ("write_file", {"path": "link.txt", "content": "overwritten"}),
        ("edit_file", {"path": "link.txt", "old_text": "note", "new_text": "changed"}),
    ):
        with pytest.raises(modal_mcp.ToolError, match="symlink"):
            call_tool(tool, arguments)

    assert note.read_text(encoding="utf-8") == f"{where}\n", (
        "a symlink in the file's place is never written through"
    )


def test_reading_a_directory_is_a_tool_error(monkeypatch, tmp_path) -> None:
    """A directory opens as a name; the descriptor is what says it is not a file."""
    _, root = mounted_home(monkeypatch, tmp_path)
    (root / "src").mkdir()

    with pytest.raises(modal_mcp.ToolError, match="not a regular file"):
        call_tool("read_file", {"path": "src"})


def test_a_written_file_keeps_the_mode_a_write_had(monkeypatch, tmp_path) -> None:
    """`os.open` would ask for 0777; the file stays 0644 under the root's umask."""
    _, root = mounted_home(monkeypatch, tmp_path)

    call_tool("write_file", {"path": "main.py", "content": "x"})

    assert stat.S_IMODE((root / "main.py").stat().st_mode) == 0o644


def test_a_symlink_is_listed_by_its_own_name(monkeypatch, tmp_path) -> None:
    """A listing says what is there: a link is neither a directory nor reached through."""
    _, root = mounted_home(monkeypatch, tmp_path)
    (root / "real").mkdir()
    (root / "real" / "note.txt").write_text("x", encoding="utf-8")
    (root / "file.txt").write_text("y", encoding="utf-8")
    (root / "link").symlink_to(root / "real", target_is_directory=True)

    output = call_tool("list_files", {"path": "."})

    assert output.splitlines()[1:] == ["real/", "file.txt", "link"], (
        "directories first with a slash; a link is not a directory the tools can enter"
    )


def test_a_directory_swapped_for_a_link_after_it_was_opened_is_not_reached(monkeypatch, tmp_path) -> None:
    """The descriptor decides where a call reads, not the name a command can change."""
    _, root = mounted_home(monkeypatch, tmp_path)
    (root / "sub").mkdir()
    (root / "sub" / "main.py").write_text("print('workspace')\n", encoding="utf-8")
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "main.py").write_text("print('outside')\n", encoding="utf-8")
    open_in = modal_mcp._open_in

    def swap_then_open(parent_fd: int, name: str, flags: int, shown: str, mode: int = 0o666) -> int:
        # What a background command can do while the tool holds `sub` open.
        (root / "sub").rename(root / "moved")
        (root / "sub").symlink_to(outside, target_is_directory=True)
        return open_in(parent_fd, name, flags, shown, mode)

    monkeypatch.setattr(modal_mcp, "_open_in", swap_then_open)

    output = call_tool("read_file", {"path": "sub/main.py"})

    assert "print('workspace')" in output, "the file is read from the directory that was opened"
    assert "outside" not in output


def test_a_write_after_a_swap_lands_in_the_directory_that_was_opened(monkeypatch, tmp_path) -> None:
    _, root = mounted_home(monkeypatch, tmp_path)
    outside = tmp_path / "outside"
    outside.mkdir()
    open_in = modal_mcp._open_in

    def swap_then_open(parent_fd: int, name: str, flags: int, shown: str, mode: int = 0o666) -> int:
        # The workspace itself is renamed and replaced, after its descriptor was opened.
        root.rename(root.parent / "moved")
        root.symlink_to(outside, target_is_directory=True)
        return open_in(parent_fd, name, flags, shown, mode)

    monkeypatch.setattr(modal_mcp, "_open_in", swap_then_open)

    call_tool("write_file", {"path": "main.py", "content": "written"})

    assert (root.parent / "moved" / "main.py").read_text(encoding="utf-8") == "written", (
        "the write goes where the descriptor points, not where the name now points"
    )
    assert not (outside / "main.py").exists()


def open_descriptors() -> int:
    """How many descriptors this process has open, counting the one listing them."""
    return len(os.listdir("/proc/self/fd"))


@pytest.mark.parametrize(
    ("tool", "arguments"),
    [
        ("read_file", {"path": "main.py"}),
        ("read_file", {"path": "missing.txt"}),
        ("write_file", {"path": "deep/dir/new.txt", "content": "x"}),
        ("write_file", {"path": "link.txt", "content": "x"}),
        ("edit_file", {"path": "main.py", "old_text": "print(1)", "new_text": "print(2)"}),
        ("edit_file", {"path": "missing.py", "old_text": "x", "new_text": "y"}),
        ("list_files", {"path": "."}),
        ("list_files", {"path": "link.txt"}),
        ("bash", {"command": "true"}),
    ],
)
def test_a_call_leaves_no_descriptor_open(monkeypatch, tmp_path, tool, arguments) -> None:
    """A call that answers and a call that refuses both close everything they opened."""
    _, root = mounted_home(monkeypatch, tmp_path)
    (root / "main.py").write_text("print(1)\n", encoding="utf-8")
    (root / "link.txt").symlink_to(root / "missing.txt")
    before = open_descriptors()

    with contextlib.suppress(modal_mcp.ToolError):
        call_tool(tool, arguments)

    assert open_descriptors() == before


def test_a_refused_workspace_leaves_no_descriptor_open(monkeypatch, tmp_path) -> None:
    """The home is opened before the workspace's name is; both are closed when it is refused."""
    _, root = mounted_home(monkeypatch, tmp_path)
    outside = tmp_path / "outside"
    outside.mkdir()
    root.rmdir()
    root.symlink_to(outside, target_is_directory=True)
    before = open_descriptors()

    for tool, arguments in (
        ("read_file", {"path": "main.py"}),
        ("write_file", {"path": "main.py", "content": "x"}),
        ("edit_file", {"path": "main.py", "old_text": "x", "new_text": "y"}),
        ("list_files", {"path": "."}),
    ):
        with pytest.raises(modal_mcp.ToolError, match="symlink"):
            call_tool(tool, arguments)

    assert open_descriptors() == before
