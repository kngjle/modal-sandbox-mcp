"""`bash` runs with the allowlisted environment, never with the server's own.

The container's environment carries `MCP_AUTH_TOKEN` from the secret and Modal's
`MODAL_*` variables; a command the model types must not be able to read them,
while `PATH`, `HOME` and the locale still have to reach the shell. Runs in
process, with only `modal` and the MCP SDK installed:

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

SECRETS = {
    "MCP_AUTH_TOKEN": "s3cr3t-token",
    "GITHUB_TOKEN": "ghp_s3cr3t",
    "MODAL_TASK_ID": "ta-01ABC",
    "MODAL_IS_REMOTE": "1",
}


class _Volume:
    """`volume.commit()` on a mounted volume; here it has nothing to commit."""

    def commit(self) -> None:
        pass


def run_bash(command: str) -> str:
    """Run `command` through the real `bash` tool and return its output."""
    server = modal_mcp.make_server()
    result = asyncio.run(server.call_tool("bash", {"command": command}))
    return result.structured_content["result"]


def test_bash_env_copies_only_runtime_variables(monkeypatch) -> None:
    monkeypatch.setenv("PATH", "/usr/local/bin:/usr/bin:/bin")
    monkeypatch.setenv("LANG", "ko_KR.UTF-8")
    monkeypatch.setenv("TERM", "xterm-256color")
    monkeypatch.setenv("TZ", "Asia/Seoul")
    monkeypatch.setenv("HOME", "/root")
    for key, value in SECRETS.items():
        monkeypatch.setenv(key, value)

    env = modal_mcp._bash_env()

    assert env["PATH"] == "/usr/local/bin:/usr/bin:/bin"
    assert env["LANG"] == "ko_KR.UTF-8"
    assert env["TERM"] == "xterm-256color"
    assert env["TZ"] == "Asia/Seoul"
    assert env["HOME"] == modal_mcp.WORKSPACE, "~ must be the workspace, not the container's /root"
    assert set(env) <= set(modal_mcp.BASH_ENV_KEYS) | {"HOME"}, "nothing outside the allowlist may be copied"
    for key in SECRETS:
        assert key not in env, f"{key} must not be forwarded to bash"


def test_bash_env_skips_unset_variables(monkeypatch) -> None:
    for key in modal_mcp.BASH_ENV_KEYS:
        monkeypatch.delenv(key, raising=False)

    env = modal_mcp._bash_env()

    assert env == {"HOME": modal_mcp.WORKSPACE}


def test_secrets_are_not_visible_to_bash(monkeypatch) -> None:
    for key, value in SECRETS.items():
        monkeypatch.setenv(key, value)
    monkeypatch.setattr(modal_mcp, "volume", _Volume())

    output = run_bash("env")

    for key, value in SECRETS.items():
        assert key not in output, f"{key} reached bash"
        assert value not in output, f"{key}'s value reached bash"


def test_runtime_variables_reach_bash(monkeypatch) -> None:
    monkeypatch.setenv("PATH", "/usr/local/bin:/usr/bin:/bin")
    monkeypatch.setenv("LANG", "ko_KR.UTF-8")
    monkeypatch.setenv("TERM", "xterm-256color")
    monkeypatch.setenv("HOME", "/root")
    monkeypatch.setattr(modal_mcp, "volume", _Volume())

    output = run_bash("printf '%s|%s|%s|%s\\n' \"$PATH\" \"$LANG\" \"$TERM\" \"$HOME\"")

    assert output.splitlines()[0] == "/usr/local/bin:/usr/bin:/bin|ko_KR.UTF-8|xterm-256color|/workspace"
