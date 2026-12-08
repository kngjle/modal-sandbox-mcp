"""deploy.sh: its arguments, the secret's idempotent handling, and the deploy.

Every test runs the script with a fake `modal` first on PATH that records each
call and keeps secrets in a file, so nothing here reaches Modal or the network.
"""

from __future__ import annotations

import os
import re
import shutil
import stat
import subprocess
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]
SCRIPT = REPO / "deploy.sh"
APP = REPO / "modal_mcp.py"

TOKEN = re.compile(r"[0-9a-f]{64}")

# A stand-in for the Modal CLI. `secret list --json` prints the JSON array that
# modal 1.7.0 prints (an object per secret with "name" first), `secret create`
# records the name, and `deploy` prints a deploy log carrying the web URL.
FAKE_MODAL = r"""#!/usr/bin/env bash
set -euo pipefail

log=${FAKE_MODAL_LOG:?}
state=${FAKE_MODAL_STATE:?}

record() {
  printf 'args:' >> "$log"
  for arg in "$@"; do printf ' %s' "$arg" >> "$log"; done
  printf '\n' >> "$log"
  printf 'SANDBOX_NAME=%s\n' "${SANDBOX_NAME-<unset>}" >> "$log"
}

case "${1-} ${2-}" in
  "secret list")
    record "$@"
    if [ -n "${FAKE_MODAL_FAIL_LIST-}" ]; then
      printf 'Error: not logged in\n' >&2
      exit 1
    fi
    if [ -s "$state/secrets.txt" ]; then
      printf '['
      first=1
      while IFS= read -r secret; do
        [ -z "$secret" ] && continue
        [ "$first" -eq 1 ] || printf ','
        first=0
        printf '\n  {\n    "name": "%s",\n    "created_at": "2026-12-07 10:00:00",\n    "created_by": "user@example.com",\n    "last_used_at": "-"\n  }' "$secret"
      done < "$state/secrets.txt"
      printf '\n]\n'
    else
      printf '[]\n'
    fi
    ;;
  "secret create")
    record "$@"
    name=${3-}
    [ "$name" = "--force" ] && name=${4-}
    printf '%s\n' "$name" >> "$state/secrets.txt"
    printf "Created a new secret '%s' with the key 'MCP_AUTH_TOKEN'\n" "$name"
    ;;
  "deploy "*)
    record "$@"
    if [ -n "${FAKE_MODAL_FAIL_DEPLOY-}" ]; then
      printf 'Error: deploy failed\n' >&2
      exit 1
    fi
    printf '\xe2\x9c\x93 Initialized.\n'
    printf '\xe2\x9c\x93 App deployed in 1.234s!\n'
    printf '\xe2\x94\x94\xe2\x94\x80\xe2\x94\x80 Created web function web => https://example-team--%s-sandbox-web.modal.run\n' \
      "${SANDBOX_NAME-<unset>}"
    ;;
  *)
    record "$@"
    printf 'fake modal: unsupported command\n' >&2
    exit 3
    ;;
esac
"""


def _executable(path: Path, body: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(body)
    path.chmod(path.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)


def run(
    tmp_path: Path,
    *args: str,
    secrets: tuple[str, ...] = (),
    modal_on_path: bool = True,
    venv_modal: bool = False,
    script: Path = SCRIPT,
    extra_env: dict[str, str] | None = None,
) -> subprocess.CompletedProcess[str]:
    """Run `deploy.sh` against a fake modal; returns the run and the calls made."""
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir(exist_ok=True)
    state = tmp_path / "state"
    state.mkdir(exist_ok=True)
    log = tmp_path / "modal.log"
    log.touch()
    (tmp_path / "home").mkdir(exist_ok=True)
    if secrets:
        (state / "secrets.txt").write_text("".join(f"{name}\n" for name in secrets))

    if modal_on_path:
        _executable(bin_dir / "modal", FAKE_MODAL)
    if venv_modal:
        _executable(script.parent / ".venv" / "bin" / "modal", FAKE_MODAL)

    env = {
        "PATH": f"{bin_dir}:/usr/local/bin:/usr/bin:/bin",
        "HOME": str(tmp_path / "home"),
        "TMPDIR": str(tmp_path),
        "FAKE_MODAL_LOG": str(log),
        "FAKE_MODAL_STATE": str(state),
    }
    env.update(extra_env or {})

    done = subprocess.run(
        ["bash", str(script), *args],
        cwd=tmp_path,
        check=False,
        env=env,
        capture_output=True,
        text=True,
    )
    return done, log.read_text()


def calls(record: str) -> list[str]:
    return [line[len("args:") :].strip() for line in record.splitlines() if line.startswith("args:")]


def test_script_is_executable() -> None:
    assert os.access(SCRIPT, os.X_OK), "deploy.sh must be committed with the executable bit set"


def test_missing_name_shows_usage_and_runs_nothing(tmp_path: Path) -> None:
    done, record = run(tmp_path)
    assert done.returncode == 2
    assert "Usage: ./deploy.sh" in done.stderr
    assert calls(record) == []


def test_rotate_without_a_name_shows_usage(tmp_path: Path) -> None:
    done, record = run(tmp_path, "--rotate-token")
    assert done.returncode == 2
    assert "Usage: ./deploy.sh" in done.stderr
    assert calls(record) == []


@pytest.mark.parametrize("name", ["Agent1", "agent_1", "agent-", "a" * 31, "agent 1", "agent.1"])
def test_unusable_name_is_refused(tmp_path: Path, name: str) -> None:
    done, record = run(tmp_path, name)
    assert done.returncode == 2
    assert "not a usable sandbox name" in done.stderr
    assert calls(record) == []


def test_unknown_option_is_refused(tmp_path: Path) -> None:
    done, record = run(tmp_path, "agent1", "--rotate")
    assert done.returncode == 2
    assert "unknown option: --rotate" in done.stderr
    assert "Usage: ./deploy.sh" in done.stderr
    assert calls(record) == []


def test_a_leading_hyphen_is_refused_either_way(tmp_path: Path) -> None:
    done, record = run(tmp_path, "-agent")
    assert done.returncode == 2
    assert "Usage: ./deploy.sh" in done.stderr
    assert calls(record) == []


def test_a_second_name_is_refused(tmp_path: Path) -> None:
    done, record = run(tmp_path, "agent1", "agent2")
    assert done.returncode == 2
    assert "unexpected argument: agent2" in done.stderr
    assert calls(record) == []


def test_help_prints_usage_and_exits_zero(tmp_path: Path) -> None:
    done, record = run(tmp_path, "--help")
    assert done.returncode == 0
    assert "Usage: ./deploy.sh" in done.stdout
    assert calls(record) == []


def test_first_deploy_creates_the_secret_and_prints_the_token(tmp_path: Path) -> None:
    done, record = run(tmp_path, "agent1")
    assert done.returncode == 0, done.stderr

    made = [call for call in calls(record) if call.startswith("secret create")]
    assert len(made) == 1, calls(record)
    assert "--force" not in made[0], "a first deploy must not overwrite anything"
    token = TOKEN.search(made[0])
    assert token, f"secret create must carry a generated token: {made[0]}"
    assert made[0].startswith("secret create agent1-sandbox MCP_AUTH_TOKEN=")

    assert "secret list --json" in calls(record)
    assert "deploy " + str(APP) in calls(record)
    assert "SANDBOX_NAME=agent1" in record

    assert token.group(0) in done.stdout, "the new token must be printed for the client"
    assert "https://example-team--agent1-sandbox-web.modal.run/mcp" in done.stdout


def test_redeploy_keeps_the_existing_secret(tmp_path: Path) -> None:
    done, record = run(tmp_path, "agent1", secrets=("agent1-sandbox", "other-secret"))
    assert done.returncode == 0, done.stderr

    assert not [call for call in calls(record) if call.startswith("secret create")]
    assert "deploy " + str(APP) in calls(record)
    assert "SANDBOX_NAME=agent1" in record
    assert not TOKEN.search(done.stdout), "no token is printed when the secret is kept"
    assert "unchanged" in done.stdout
    assert "https://example-team--agent1-sandbox-web.modal.run/mcp" in done.stdout


def test_a_similar_secret_name_does_not_count(tmp_path: Path) -> None:
    done, record = run(tmp_path, "agent1", secrets=("agent1-sandbox2",))
    assert done.returncode == 0, done.stderr
    made = [call for call in calls(record) if call.startswith("secret create")]
    assert len(made) == 1, calls(record)
    assert made[0].startswith("secret create agent1-sandbox ")
    assert TOKEN.search(done.stdout)


def test_rotate_replaces_the_token_and_prints_the_new_one(tmp_path: Path) -> None:
    done, record = run(tmp_path, "agent1", "--rotate-token", secrets=("agent1-sandbox",))
    assert done.returncode == 0, done.stderr

    made = [call for call in calls(record) if call.startswith("secret create")]
    assert len(made) == 1, calls(record)
    assert made[0].startswith("secret create --force agent1-sandbox MCP_AUTH_TOKEN=")
    token = TOKEN.search(made[0])
    assert token
    assert token.group(0) in done.stdout
    assert "deploy " + str(APP) in calls(record)


def test_rotate_creates_the_secret_when_it_is_missing(tmp_path: Path) -> None:
    done, record = run(tmp_path, "agent1", "--rotate-token")
    assert done.returncode == 0, done.stderr
    made = [call for call in calls(record) if call.startswith("secret create")]
    assert len(made) == 1, calls(record)
    assert "--force" not in made[0]
    assert TOKEN.search(done.stdout)


def test_venv_modal_is_used_when_modal_is_not_on_path(tmp_path: Path) -> None:
    script = tmp_path / "repo" / "deploy.sh"
    script.parent.mkdir()
    shutil.copy(SCRIPT, script)

    done, record = run(tmp_path, "agent2", script=script, modal_on_path=False, venv_modal=True)
    assert done.returncode == 0, done.stderr
    assert "deploy " + str(script.parent / "modal_mcp.py") in calls(record)
    assert "SANDBOX_NAME=agent2" in record
    assert "https://example-team--agent2-sandbox-web.modal.run/mcp" in done.stdout


def test_without_any_modal_it_says_how_to_install(tmp_path: Path) -> None:
    done, record = run(tmp_path, "agent1", modal_on_path=False)
    assert done.returncode == 1
    assert "pip install modal" in done.stderr
    assert calls(record) == []


def test_secret_listing_failure_stops_before_creating_or_deploying(tmp_path: Path) -> None:
    done, record = run(tmp_path, "agent1", extra_env={"FAKE_MODAL_FAIL_LIST": "1"})
    assert done.returncode == 1
    assert "could not list Modal secrets" in done.stderr
    assert calls(record) == ["secret list --json"]


def test_failed_deploy_exits_non_zero(tmp_path: Path) -> None:
    done, record = run(tmp_path, "agent1", extra_env={"FAKE_MODAL_FAIL_DEPLOY": "1"})
    assert done.returncode == 1
    assert "modal deploy failed" in done.stderr
    assert "is deployed" not in done.stdout
    assert "deploy " + str(APP) in calls(record)
