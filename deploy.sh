#!/usr/bin/env bash
# Deploy one sandbox of modal_mcp.py: its secret, then its app.
#
#   ./deploy.sh agent1                  # first run creates the secret, later runs keep it
#   ./deploy.sh agent1 --rotate-token   # replace the token, then deploy
#
# Everything the sandbox owns is <name>-sandbox: the app, the volume, the secret
# (holding MCP_AUTH_TOKEN) and the MCP server. The token is made once and kept
# across deploys, because it is the only thing a client needs to keep; rotate it
# when it is lost or leaked and update the clients.
#
# Needs the Modal CLI — `modal` on PATH, or `.venv/bin/modal` beside this
# script — and openssl for the token.
set -euo pipefail

SCRIPT_DIR=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)
APP_FILE="$SCRIPT_DIR/modal_mcp.py"

usage() {
  cat <<'EOF'
Usage: ./deploy.sh <sandbox-name> [--rotate-token]

  <sandbox-name>  lowercase letters, digits and hyphens, at most 30 characters,
                  not starting or ending with a hyphen (e.g. agent1). The app,
                  volume, secret and MCP server all become <name>-sandbox.

  --rotate-token  replace the sandbox's MCP_AUTH_TOKEN with a new one.
                  Without it an existing token is kept as it is.
EOF
}

fail() {
  printf 'deploy.sh: %s\n' "$*" >&2
}

NAME=""
ROTATE=0
for arg in "$@"; do
  case "$arg" in
    --rotate-token) ROTATE=1 ;;
    -h | --help) usage; exit 0 ;;
    -?*) fail "unknown option: $arg"; usage >&2; exit 2 ;;
    *)
      if [ -n "$NAME" ]; then
        fail "unexpected argument: $arg"
        usage >&2
        exit 2
      fi
      NAME=$arg
      ;;
  esac
done

if [ -z "$NAME" ]; then
  fail "missing <sandbox-name>"
  usage >&2
  exit 2
fi

# The same rule modal_mcp.py applies, so a name that deploys here is one the
# file accepts too.
if [ "${#NAME}" -gt 30 ] || ! [[ $NAME =~ ^[a-z0-9]([a-z0-9-]*[a-z0-9])?$ ]]; then
  fail "not a usable sandbox name: $NAME (lowercase letters, digits and hyphens, not starting or ending with a hyphen, at most 30 characters)"
  exit 2
fi

SECRET="$NAME-sandbox"

if command -v modal > /dev/null 2>&1; then
  MODAL=$(command -v modal)
elif [ -x "$SCRIPT_DIR/.venv/bin/modal" ]; then
  MODAL="$SCRIPT_DIR/.venv/bin/modal"
else
  fail "modal CLI not found: pip install modal && modal setup, or put it in $SCRIPT_DIR/.venv/bin/modal"
  exit 1
fi

if ! secret_list=$("$MODAL" secret list --json); then
  fail "could not list Modal secrets: is the CLI signed in (modal setup)?"
  exit 1
fi

# `modal secret list --json` prints a JSON array of objects whose first key is
# "name"; the name is matched with its quotes so agent1-sandbox never matches
# agent1-sandbox2.
if printf '%s\n' "$secret_list" | grep -Eq "\"name\"[[:space:]]*:[[:space:]]*\"$SECRET\""; then
  HAS_SECRET=1
else
  HAS_SECRET=0
fi

TOKEN=""
if [ "$HAS_SECRET" -eq 0 ]; then
  if ! command -v openssl > /dev/null 2>&1; then
    fail "openssl not found: it makes the token (openssl rand -hex 32)"
    exit 1
  fi
  TOKEN=$(openssl rand -hex 32)
  printf 'Creating secret %s (first deploy of %s).\n' "$SECRET" "$NAME"
  "$MODAL" secret create "$SECRET" "MCP_AUTH_TOKEN=$TOKEN" > /dev/null
  TOKEN_NOTE="new (copy it into the client; Modal never shows it again)"
elif [ "$ROTATE" -eq 1 ]; then
  if ! command -v openssl > /dev/null 2>&1; then
    fail "openssl not found: it makes the token (openssl rand -hex 32)"
    exit 1
  fi
  TOKEN=$(openssl rand -hex 32)
  printf 'Rotating the token in secret %s.\n' "$SECRET"
  "$MODAL" secret create --force "$SECRET" "MCP_AUTH_TOKEN=$TOKEN" > /dev/null
  TOKEN_NOTE="new (the previous one no longer works; update the clients)"
else
  TOKEN_NOTE="unchanged (secret $SECRET kept; --rotate-token replaces it)"
fi

printf 'Deploying %s ...\n\n' "$SECRET"
LOG=$(mktemp "${TMPDIR:-/tmp}/deploy-$NAME.XXXXXX")
trap 'rm -f "$LOG"' EXIT

# Streamed through tee so the deploy output stays visible while the URL in it
# can be read back for the endpoint below.
STATUS=0
SANDBOX_NAME="$NAME" "$MODAL" deploy "$APP_FILE" 2>&1 | tee "$LOG" || STATUS=$?
if [ "$STATUS" -ne 0 ]; then
  fail "modal deploy failed (exit $STATUS); the sandbox's secret was left as it is"
  exit "$STATUS"
fi

ENDPOINT=$(grep -oE 'https://[A-Za-z0-9.-]+\.modal\.run[/A-Za-z0-9._~-]*' "$LOG" | head -n 1 || true)
case "$ENDPOINT" in
  "") ENDPOINT="(the modal.run address above) + /mcp" ;;
  */mcp) ;;
  *) ENDPOINT="$ENDPOINT/mcp" ;;
esac

printf '\n%s is deployed.\n' "$SECRET"
printf '  MCP URL: %s\n' "$ENDPOINT"
if [ -n "$TOKEN" ]; then
  printf '  Token:   %s\n' "$TOKEN"
  printf '           %s\n' "$TOKEN_NOTE"
else
  printf '  Token:   %s\n' "$TOKEN_NOTE"
fi
