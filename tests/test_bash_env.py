"""`bash` runs with the allowlisted environment, as a user that is not the server.

The container's environment carries `MCP_AUTH_TOKEN` from the secret and Modal's
`MODAL_*` variables; a command the model types must not be able to read them,
while `PATH`, `HOME` and the locale still have to reach the shell — and neither
must it be able to read them back out of `/proc/$PPID/environ`, which is why it
runs as another user. `HOME` is that user's home, `/home/agent`, not the
server's `/root`. Runs in process, with only `modal` and the MCP SDK installed:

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


class _Completed:
    """What `subprocess.run` hands back; the command itself never ran."""

    returncode = 0
    stdout = "ok\n"
    stderr = ""


class _User:
    """The `pwd` entry of a user, as much of it as `_bash_identity` reads."""

    def __init__(self, uid: int, gid: int) -> None:
        self.pw_uid = uid
        self.pw_gid = gid


def capture_run(monkeypatch) -> dict:
    """Record how `subprocess.run` was called instead of running anything."""
    calls: dict = {}

    def run(*args, **kwargs):
        calls["args"] = args
        calls["kwargs"] = kwargs
        return _Completed()

    monkeypatch.setattr(modal_mcp.subprocess, "run", run)
    monkeypatch.setattr(modal_mcp, "volume", _Volume())
    return calls


def run_bash(command: str, cwd: str | None = None) -> str:
    """Run `command` through the real `bash` tool and return its output."""
    server = modal_mcp.make_server()
    arguments = {"command": command} if cwd is None else {"command": command, "cwd": cwd}
    result = asyncio.run(server.call_tool("bash", arguments))
    return result.structured_content["result"]


def swap_workspace_for_a_symlink(workspace: Path, target: Path) -> None:
    """What a command can do in ~/workspace: rename it away, leave a symlink there."""
    workspace.rmdir()
    workspace.symlink_to(target, target_is_directory=True)


def mounted_workspace(monkeypatch, tmp_path) -> Path:
    """A home with a workspace in it, as the container has; returns the workspace."""
    home = tmp_path / "home"
    workspace = home / "workspace"
    workspace.mkdir(parents=True)
    monkeypatch.setattr(modal_mcp, "AGENT_HOME", str(home))
    monkeypatch.setattr(modal_mcp, "WORKSPACE", str(workspace))
    return workspace.resolve()


def test_bash_env_names_the_user_bash_runs_as(monkeypatch) -> None:
    monkeypatch.setenv("PATH", "/usr/local/bin:/usr/bin:/bin")
    monkeypatch.setenv("USER", "root")
    monkeypatch.setenv("LOGNAME", "root")
    for key, value in SECRETS.items():
        monkeypatch.setenv(key, value)

    env = modal_mcp._bash_env((4242, 4342))

    assert env["USER"] == "agent"
    assert env["LOGNAME"] == "agent"
    assert env["HOME"] == modal_mcp.AGENT_HOME
    assert set(env) <= set(modal_mcp.BASH_ENV_KEYS) | {"HOME"}
    for key in SECRETS:
        assert key not in env, f"{key} must not be forwarded to bash"


def test_bash_identity_is_none_when_the_server_is_not_root(monkeypatch) -> None:
    def unexpected(name: str) -> None:
        raise AssertionError(f"the user was looked up ({name}) although only root can change user")

    monkeypatch.setattr(modal_mcp.os, "geteuid", lambda: 1000)
    monkeypatch.setattr(modal_mcp.pwd, "getpwnam", unexpected)

    assert modal_mcp._bash_identity() is None, "nothing to switch to without root"


def test_bash_identity_is_the_agent_user_when_root(monkeypatch) -> None:
    monkeypatch.setattr(modal_mcp.os, "geteuid", lambda: 0)
    monkeypatch.setattr(modal_mcp.pwd, "getpwnam", lambda name: _User(4242, 4342))

    assert modal_mcp._bash_identity() == (4242, 4342)


def test_bash_identity_is_none_when_the_image_has_no_such_user(monkeypatch) -> None:
    def missing(name: str) -> None:
        raise KeyError(name)

    monkeypatch.setattr(modal_mcp.os, "geteuid", lambda: 0)
    monkeypatch.setattr(modal_mcp.pwd, "getpwnam", missing)

    assert modal_mcp._bash_identity() is None


def test_bash_runs_as_the_unprivileged_user(monkeypatch, tmp_path) -> None:
    workspace = mounted_workspace(monkeypatch, tmp_path)
    monkeypatch.setattr(modal_mcp, "_bash_identity", lambda: (4242, 4342))
    calls = capture_run(monkeypatch)

    output = run_bash("id")

    assert output == "ok\n[exit 0]"
    kwargs = calls["kwargs"]
    assert kwargs["user"] == 4242, "the command must not run as the root server"
    assert kwargs["group"] == 4342
    assert kwargs["extra_groups"] == [], "root's supplementary groups must not follow the command"
    assert kwargs["env"]["USER"] == "agent"
    assert kwargs["env"]["LOGNAME"] == "agent"
    assert kwargs["env"]["HOME"] == modal_mcp.AGENT_HOME, "~ is the command's home, not the server's /root"
    assert kwargs["cwd"] == workspace, "a command starts in the workspace"


def test_bash_runs_as_its_own_user_without_the_agent_user(monkeypatch, tmp_path) -> None:
    mounted_workspace(monkeypatch, tmp_path)
    monkeypatch.setattr(modal_mcp, "_bash_identity", lambda: None)
    calls = capture_run(monkeypatch)

    run_bash("id")

    kwargs = calls["kwargs"]
    for key in ("user", "group", "extra_groups"):
        assert key not in kwargs, f"a local run must not ask to switch {key} it cannot switch"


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
    assert env["HOME"] == modal_mcp.AGENT_HOME, "~ must be the command's home, not the container's /root"
    assert set(env) <= set(modal_mcp.BASH_ENV_KEYS) | {"HOME"}, "nothing outside the allowlist may be copied"
    for key in SECRETS:
        assert key not in env, f"{key} must not be forwarded to bash"


def test_bash_env_skips_unset_variables(monkeypatch) -> None:
    for key in modal_mcp.BASH_ENV_KEYS:
        monkeypatch.delenv(key, raising=False)

    env = modal_mcp._bash_env()

    assert env == {"HOME": modal_mcp.AGENT_HOME}


def test_secrets_are_not_visible_to_bash(monkeypatch, tmp_path) -> None:
    mounted_workspace(monkeypatch, tmp_path)
    for key, value in SECRETS.items():
        monkeypatch.setenv(key, value)
    monkeypatch.setattr(modal_mcp, "volume", _Volume())

    output = run_bash("env")

    for key, value in SECRETS.items():
        assert key not in output, f"{key} reached bash"
        assert value not in output, f"{key}'s value reached bash"


def test_runtime_variables_reach_bash(monkeypatch, tmp_path) -> None:
    mounted_workspace(monkeypatch, tmp_path)
    monkeypatch.setenv("PATH", "/usr/local/bin:/usr/bin:/bin")
    monkeypatch.setenv("LANG", "ko_KR.UTF-8")
    monkeypatch.setenv("TERM", "xterm-256color")
    monkeypatch.setenv("HOME", "/root")
    monkeypatch.setattr(modal_mcp, "volume", _Volume())

    output = run_bash("printf '%s|%s|%s|%s\\n' \"$PATH\" \"$LANG\" \"$TERM\" \"$HOME\"")

    expected = f"/usr/local/bin:/usr/bin:/bin|ko_KR.UTF-8|xterm-256color|{modal_mcp.AGENT_HOME}"
    assert output.splitlines()[0] == expected


def test_bash_starts_in_the_home_when_the_workspace_is_a_symlink(monkeypatch, tmp_path) -> None:
    """The workspace is refused, but the home still is one: a command can put a real workspace back."""
    workspace = mounted_workspace(monkeypatch, tmp_path)
    outside = tmp_path / "outside"
    outside.mkdir()
    swap_workspace_for_a_symlink(workspace, outside)
    calls = capture_run(monkeypatch)

    output = run_bash("rm ~/workspace && mkdir ~/workspace")

    assert output == "ok\n[exit 0]"
    assert calls["kwargs"]["cwd"] == Path(modal_mcp.AGENT_HOME), "a command runs where it can repair the workspace"


def test_bash_refuses_a_working_directory_inside_a_symlinked_workspace(monkeypatch, tmp_path) -> None:
    workspace = mounted_workspace(monkeypatch, tmp_path)
    outside = tmp_path / "outside"
    outside.mkdir()
    swap_workspace_for_a_symlink(workspace, outside)
    calls = capture_run(monkeypatch)

    with pytest.raises(modal_mcp.ToolError, match="symlink"):
        run_bash("id", cwd="~/workspace")

    assert "args" not in calls, "nothing ran in a directory reached through the link"
