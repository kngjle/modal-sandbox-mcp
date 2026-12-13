"""The server's `instructions` carry the home, the workspace and the one-project rule.

The rule lives in `instructions` alone: a client that reads them (the MCP
`initialize` handshake) hands it to the model, and the tool descriptions stay
short instead of repeating it.

The workspace is `~/workspace` inside the mounted home `/home/agent`: the server
itself runs as root, so `~` in a tool path must mean that home, and the
instructions say so. Runs in process, with only `modal` and the MCP SDK
installed:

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


def instructions() -> str:
    return modal_mcp.make_server().instructions or ""


def test_the_home_is_the_volume_and_the_workspace_is_inside_it() -> None:
    text = instructions()
    assert "/home/agent" in text, "the instructions must name the home `bash` runs with"
    assert "/home/agent/workspace" in text, "the instructions must name the workspace in full"
    assert "Modal Volume" in text, "the instructions must say where the home is kept"
    assert "HOME" in text, "bash runs with HOME=/home/agent"


def test_tool_paths_are_inside_the_workspace() -> None:
    text = instructions()
    assert "inside ~/workspace" in text, "the instructions must say where a tool path may point"
    assert "~/workspace/" in text and "$HOME/workspace/" in text, (
        "both spellings an agent may write must be named"
    )


def test_each_project_goes_in_its_own_subdirectory() -> None:
    text = instructions()
    assert "~/workspace/<" in text, "the instructions must show ~/workspace/<repo> as a project's place"
    lowered = text.lower()
    assert "never clone or init" in lowered, "cloning straight into ~/workspace must be refused by the instructions"


def test_tool_descriptions_do_not_repeat_the_rule() -> None:
    tools = asyncio.run(modal_mcp.make_server().list_tools())
    assert {tool.name for tool in tools} == {"bash", "read_file", "write_file", "edit_file", "list_files"}
    for tool in tools:
        description = (tool.description or "").lower()
        for phrase in ("subdirectory", "never clone", "init a repository"):
            assert phrase not in description, f"{tool.name} repeats the instructions rule: {phrase!r}"
