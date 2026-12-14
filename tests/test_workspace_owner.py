"""The mounted home, workspace included, belongs to the user `bash` runs as, not root.

The volume is mounted at `/home/agent`, so one tree holds the command's home and
`~/workspace`. The server writes a file as root and a command runs as `agent`, so
a file the server writes, and the directories it makes for it, are handed over
through their descriptor as they are made; the home and workspace that an earlier
deploy filled as root are handed over once when the container starts. A test never
changes a real owner: `_chown` and `os.fchown` are replaced by recorders, and the
tree that is already the user's is checked against the ids a test file really has.
Runs in process, with only `modal` and the MCP SDK installed:

    pip install modal pytest 'mcp>=2.3,<3'
    pytest
"""

from __future__ import annotations

import asyncio
import os
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO))

# Importing modal_mcp builds the app, volume and secret names, so the sandbox
# must be named first. Nothing here is deployed or mounted.
os.environ.setdefault("SANDBOX_NAME", "agent1")

import modal_mcp

# A user no file of a test run belongs to, so every entry looks like one to hand over.
AGENT = (4242, 4342)


class _Volume:
    """A mounted volume that only counts the commits it was asked for."""

    def __init__(self) -> None:
        self.commits = 0

    def commit(self) -> None:
        self.commits += 1


def record_chown(monkeypatch) -> list[Path]:
    """Replace `_chown` with a recorder and return the list it fills."""
    items: list[Path] = []
    monkeypatch.setattr(modal_mcp, "_chown", lambda item, ids: items.append(item))
    return items


def record_fchown(monkeypatch) -> list[tuple[Path, tuple[int, int]]]:
    """Replace `os.fchown` with a recorder that names the descriptor's file.

    A tool hands over what it just opened, so the descriptor is the only handle it
    has; `/proc/self/fd` turns it back into the path for the assertion.
    """
    calls: list[tuple[Path, tuple[int, int]]] = []

    def fchown(fd: int, uid: int, gid: int) -> None:
        calls.append((Path(os.readlink(f"/proc/self/fd/{fd}")), (uid, gid)))

    monkeypatch.setattr(modal_mcp.os, "fchown", fchown)
    return calls


def call_tool(name: str, arguments: dict) -> str:
    server = modal_mcp.make_server()
    result = asyncio.run(server.call_tool(name, arguments))
    return result.structured_content["result"]


def mounted_home(monkeypatch, tmp_path) -> tuple[Path, Path]:
    """A home with a workspace in it, as the container has; returns both."""
    home = tmp_path / "home"
    workspace = home / "workspace"
    workspace.mkdir(parents=True)
    monkeypatch.setattr(modal_mcp, "AGENT_HOME", str(home))
    monkeypatch.setattr(modal_mcp, "WORKSPACE", str(workspace))
    return home.resolve(), workspace.resolve()


def test_claim_tree_hands_every_entry_over(monkeypatch, tmp_path) -> None:
    root = tmp_path / "workspace"
    (root / "repo").mkdir(parents=True)
    (root / "repo" / "main.py").write_text("x", encoding="utf-8")
    (root / "notes.txt").write_text("y", encoding="utf-8")
    items = record_chown(monkeypatch)

    changed = modal_mcp._claim_tree(root, AGENT)

    assert changed == 4
    assert set(items) == {root, root / "repo", root / "repo" / "main.py", root / "notes.txt"}


def test_claim_tree_leaves_a_tree_that_is_already_the_users(monkeypatch, tmp_path) -> None:
    root = tmp_path / "workspace"
    (root / "repo").mkdir(parents=True)
    (root / "repo" / "main.py").write_text("x", encoding="utf-8")
    items = record_chown(monkeypatch)
    mine = (os.getuid(), os.getgid())

    changed = modal_mcp._claim_tree(root, mine)

    assert changed == 0
    assert items == [], "a workspace the user already owns costs no chown"


def test_write_file_hands_the_new_file_and_its_directories_over(monkeypatch, tmp_path) -> None:
    _, root = mounted_home(monkeypatch, tmp_path)
    monkeypatch.setattr(modal_mcp, "volume", _Volume())
    monkeypatch.setattr(modal_mcp, "_bash_identity", lambda: AGENT)
    calls = record_fchown(monkeypatch)

    output = call_tool("write_file", {"path": "project/main.py", "content": "print(1)\n"})

    assert (root / "project" / "main.py").read_text(encoding="utf-8") == "print(1)\n"
    assert output.startswith("wrote 9 characters")
    assert calls == [(root / "project", AGENT), (root / "project" / "main.py", AGENT)], (
        "the directory made for the file, and the file, must be the command's"
    )


def test_edit_file_hands_the_file_over(monkeypatch, tmp_path) -> None:
    _, root = mounted_home(monkeypatch, tmp_path)
    monkeypatch.setattr(modal_mcp, "volume", _Volume())
    monkeypatch.setattr(modal_mcp, "_bash_identity", lambda: AGENT)
    target = root / "main.py"
    target.write_text("print(1)\n", encoding="utf-8")
    calls = record_fchown(monkeypatch)

    call_tool("edit_file", {"path": "main.py", "old_text": "print(1)", "new_text": "print(2)"})

    assert target.read_text(encoding="utf-8") == "print(2)\n"
    assert calls == [(target, AGENT)]


def test_write_file_hands_over_the_workspace_it_makes(monkeypatch, tmp_path) -> None:
    """A volume whose workspace is missing gets one that the command can write in."""
    _, root = mounted_home(monkeypatch, tmp_path)
    root.rmdir()
    monkeypatch.setattr(modal_mcp, "volume", _Volume())
    monkeypatch.setattr(modal_mcp, "_bash_identity", lambda: AGENT)
    calls = record_fchown(monkeypatch)

    call_tool("write_file", {"path": "main.py", "content": "x"})

    assert root.is_dir()
    assert calls == [(root, AGENT), (root / "main.py", AGENT)]


def test_write_file_leaves_ownership_alone_without_the_agent_user(monkeypatch, tmp_path) -> None:
    mounted_home(monkeypatch, tmp_path)
    monkeypatch.setattr(modal_mcp, "volume", _Volume())
    monkeypatch.setattr(modal_mcp, "_bash_identity", lambda: None)
    calls = record_fchown(monkeypatch)

    call_tool("write_file", {"path": "main.py", "content": "x"})

    assert calls == [], "with no user to switch to, the file stays the server's"


def test_prepare_workspace_makes_the_workspace_and_hands_the_home_over(monkeypatch, tmp_path) -> None:
    home = tmp_path / "home"
    home.mkdir()
    workspace = home / "workspace"
    monkeypatch.setattr(modal_mcp, "AGENT_HOME", str(home))
    monkeypatch.setattr(modal_mcp, "WORKSPACE", str(workspace))
    monkeypatch.setattr(modal_mcp, "_prepared", False)
    monkeypatch.setattr(modal_mcp, "_bash_identity", lambda: AGENT)
    volume = _Volume()
    monkeypatch.setattr(modal_mcp, "volume", volume)
    (home / ".gitconfig").write_text("x", encoding="utf-8")
    items = record_chown(monkeypatch)

    modal_mcp._prepare_workspace()

    assert workspace.is_dir(), "a workspace the volume does not have yet is made inside the home"
    assert set(items) == {home, workspace, home / ".gitconfig"}, (
        "the home (for caches) and the workspace are both handed over"
    )
    assert volume.commits == 1, "a new owner is a change the volume has to keep"

    modal_mcp._prepare_workspace()

    assert volume.commits == 1, "the walk belongs to the container's start, not to every request"


def test_prepare_workspace_commits_nothing_when_the_tree_is_the_users(monkeypatch, tmp_path) -> None:
    home = tmp_path / "home"
    home.mkdir()
    workspace = home / "workspace"
    monkeypatch.setattr(modal_mcp, "AGENT_HOME", str(home))
    monkeypatch.setattr(modal_mcp, "WORKSPACE", str(workspace))
    monkeypatch.setattr(modal_mcp, "_prepared", False)
    monkeypatch.setattr(modal_mcp, "_bash_identity", lambda: (os.getuid(), os.getgid()))
    volume = _Volume()
    monkeypatch.setattr(modal_mcp, "volume", volume)
    (home / "main.py").write_text("x", encoding="utf-8")

    modal_mcp._prepare_workspace()

    assert volume.commits == 0


def test_prepare_workspace_makes_the_workspace_without_the_agent_user(monkeypatch, tmp_path) -> None:
    home = tmp_path / "home"
    home.mkdir()
    workspace = home / "workspace"
    monkeypatch.setattr(modal_mcp, "AGENT_HOME", str(home))
    monkeypatch.setattr(modal_mcp, "WORKSPACE", str(workspace))
    monkeypatch.setattr(modal_mcp, "_prepared", False)
    monkeypatch.setattr(modal_mcp, "_bash_identity", lambda: None)
    volume = _Volume()
    monkeypatch.setattr(modal_mcp, "volume", volume)
    items = record_chown(monkeypatch)

    modal_mcp._prepare_workspace()

    assert workspace.is_dir(), "the workspace exists for the file tools even without the user"
    assert items == []
    assert volume.commits == 0


def test_prepare_workspace_needs_the_mounted_home(monkeypatch, tmp_path) -> None:
    home = tmp_path / "unmounted"
    workspace = home / "workspace"
    monkeypatch.setattr(modal_mcp, "AGENT_HOME", str(home))
    monkeypatch.setattr(modal_mcp, "WORKSPACE", str(workspace))
    monkeypatch.setattr(modal_mcp, "_prepared", False)
    monkeypatch.setattr(modal_mcp, "_bash_identity", lambda: AGENT)
    volume = _Volume()
    monkeypatch.setattr(modal_mcp, "volume", volume)
    items = record_chown(monkeypatch)

    modal_mcp._prepare_workspace()

    assert not workspace.exists(), "without the mounted home nothing is made outside it"
    assert items == []
    assert volume.commits == 0


def test_prepare_workspace_moves_a_file_aside_and_makes_the_workspace(monkeypatch, tmp_path) -> None:
    """A file left at ~/workspace would stop every cold start; it is moved, not lost."""
    home = tmp_path / "home"
    home.mkdir()
    workspace = home / "workspace"
    monkeypatch.setattr(modal_mcp, "AGENT_HOME", str(home))
    monkeypatch.setattr(modal_mcp, "WORKSPACE", str(workspace))
    monkeypatch.setattr(modal_mcp, "_prepared", False)
    monkeypatch.setattr(modal_mcp, "_bash_identity", lambda: AGENT)
    volume = _Volume()
    monkeypatch.setattr(modal_mcp, "volume", volume)
    workspace.write_text("left by a command\n", encoding="utf-8")
    items = record_chown(monkeypatch)

    modal_mcp._prepare_workspace()

    assert workspace.is_dir(), "the workspace is a real directory again, not a file"
    assert list(workspace.iterdir()) == [], "nothing is put inside the repaired workspace"
    backup = home / "workspace.backup"
    assert backup.read_text(encoding="utf-8") == "left by a command\n", (
        "the file is moved aside inside the home, so it is kept rather than deleted"
    )
    assert set(items) == {home, workspace, backup}, "the home, the workspace and the moved file are the command's"
    assert volume.commits == 1

    modal_mcp._prepare_workspace()

    assert volume.commits == 1, "once repaired, the next request finds nothing to do"


def test_prepare_workspace_keeps_an_earlier_backup(monkeypatch, tmp_path) -> None:
    """A second repair takes a fresh name, so the first repair's file is still there."""
    home = tmp_path / "home"
    home.mkdir()
    workspace = home / "workspace"
    (home / "workspace.backup").write_text("first\n", encoding="utf-8")
    (home / "workspace.backup.1").write_text("second\n", encoding="utf-8")
    monkeypatch.setattr(modal_mcp, "AGENT_HOME", str(home))
    monkeypatch.setattr(modal_mcp, "WORKSPACE", str(workspace))
    monkeypatch.setattr(modal_mcp, "_prepared", False)
    monkeypatch.setattr(modal_mcp, "_bash_identity", lambda: AGENT)
    monkeypatch.setattr(modal_mcp, "volume", _Volume())
    workspace.write_text("third\n", encoding="utf-8")
    record_chown(monkeypatch)

    modal_mcp._prepare_workspace()

    assert workspace.is_dir()
    assert (home / "workspace.backup").read_text(encoding="utf-8") == "first\n"
    assert (home / "workspace.backup.1").read_text(encoding="utf-8") == "second\n"
    assert (home / "workspace.backup.2").read_text(encoding="utf-8") == "third\n"


def test_prepare_workspace_puts_a_real_directory_back_for_a_symlinked_workspace(monkeypatch, tmp_path) -> None:
    """A command that swapped ~/workspace for a link costs itself the link, not the home."""
    home, root = mounted_home(monkeypatch, tmp_path)
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "kept.txt").write_text("x", encoding="utf-8")
    (home / ".gitconfig").write_text("x", encoding="utf-8")
    root.rmdir()
    root.symlink_to(outside, target_is_directory=True)
    monkeypatch.setattr(modal_mcp, "_prepared", False)
    monkeypatch.setattr(modal_mcp, "_bash_identity", lambda: AGENT)
    volume = _Volume()
    monkeypatch.setattr(modal_mcp, "volume", volume)
    items = record_chown(monkeypatch)

    modal_mcp._prepare_workspace()

    assert root.is_dir() and not root.is_symlink(), "the workspace is a real directory again"
    assert list(root.iterdir()) == [], "nothing is created through the link it replaced"
    assert (outside / "kept.txt").read_text(encoding="utf-8") == "x", "what the link pointed at is untouched"
    assert set(items) == {home, root, home / ".gitconfig"}, "the home and the new workspace are the command's"
    assert volume.commits == 1
