"""The server's `instructions` carry the one-project-per-directory rule.

The rule lives in `instructions` alone: a client that reads them (the MCP
`initialize` handshake) hands it to the model, and the tool descriptions stay
short instead of repeating it. Runs in process, with only `modal` and the MCP
SDK installed:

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


def test_workspace_is_the_persistent_root_shared_by_projects() -> None:
    text = instructions()
    assert "/workspace" in text
    assert "Modal Volume" in text, "the instructions must say where the workspace is kept"
    assert "HOME" in text, "bash runs with HOME=/workspace"
    assert "relative to /workspace" in text


def test_each_project_goes_in_its_own_subdirectory() -> None:
    text = instructions()
    assert "/workspace/<" in text, "the instructions must show /workspace/<repo> as the place for a project"
    lowered = text.lower()
    assert "never clone or init" in lowered, "cloning straight into /workspace must be refused by the instructions"


def test_tool_descriptions_do_not_repeat_the_rule() -> None:
    tools = asyncio.run(modal_mcp.make_server().list_tools())
    assert {tool.name for tool in tools} == {"bash", "read_file", "write_file", "edit_file", "list_files"}
    for tool in tools:
        description = (tool.description or "").lower()
        for phrase in ("subdirectory", "never clone", "init a repository"):
            assert phrase not in description, f"{tool.name} repeats the instructions rule: {phrase!r}"
