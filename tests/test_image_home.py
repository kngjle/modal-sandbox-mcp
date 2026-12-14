"""The image leaves `/home/agent` empty, so the volume can mount there.

The volume mounts at the command user's home, and Modal refuses a mount point
that already holds anything with `cannot mount volume on non-empty path`. A
`useradd --create-home` fills the home with the skeleton files (`/etc/skel`:
`.bashrc`, `.profile`, …) and breaks the deploy, so the user is made with
`--no-create-home` and the home is made by hand as an empty directory. Only
non-interactive `bash -c` runs as this user, so no shell start-up files are
needed.

`modal.Image` keeps its build steps to itself, so these read the image block of
`modal_mcp.py` rather than a deployed image. Runs in process:

    pip install modal pytest 'mcp>=2.3,<3'
    pytest
"""

from __future__ import annotations

import os
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO))

os.environ.setdefault("SANDBOX_NAME", "agent1")


def image_source() -> str:
    """The `image = (…)` block of `modal_mcp.py`, comments and all."""
    text = (REPO / "modal_mcp.py").read_text(encoding="utf-8")
    start = text.index("\nimage = (")
    end = text.index("\n)\n", start)
    return text[start:end]


def run_commands_source() -> str:
    """Just the `.run_commands(…)` call of that block: the commands, not the comment."""
    block = image_source()
    start = block.index(".run_commands(")
    return block[start : block.index("\n    )", start)]


def test_the_user_is_made_without_skeleton_files() -> None:
    commands = run_commands_source()
    assert "--no-create-home" in commands, "useradd must not fill the home with /etc/skel files"
    assert "--create-home" not in commands, "`--create-home` leaves files where the volume mounts"


def test_the_empty_home_is_made_and_given_to_the_command_user() -> None:
    commands = run_commands_source()
    mkdir = commands.index("mkdir -p {AGENT_HOME}")
    chown = commands.index("chown {BASH_UID}:{BASH_GID} {AGENT_HOME}")
    assert mkdir < chown, "the home must exist before it is handed over"
    assert commands.index("useradd") < mkdir, "the user must exist before its home is handed over"


def test_the_home_is_the_volume_mount_point() -> None:
    import modal_mcp

    assert modal_mcp.AGENT_HOME == "/home/agent", "the mount point these commands leave empty moved"
