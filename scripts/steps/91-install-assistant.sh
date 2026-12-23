#!/usr/bin/env bash
#
# steps/91-install-assistant.sh: the Assistant of the admin panel (OPTIONAL, off by default).
#
# A small service (scripts/assistant/, Python, standard library only) that answers questions
# about this server with a language model and the tools of the MCP server, and runs jobs. It
# listens on 127.0.0.1 only and answers only the admin panel. See docs/ASSISTANT.md.
#
# It runs in Termux, not in the Debian userland, like the panel and the MCP server: it
# restarts services and starts backups.
#
# What it does (safe to run again):
#   1. makes the Python environment of the MCP server (~/pocket-mcp/.venv), if ENABLE_MCP has
#      not made it already. ENABLE_MCP itself can stay off: it is for other AI programs,
#   2. makes the key for the panel (~/.pocket/assistant/panel.key, 0600),
#   3. writes the launcher and starts the service.
#
# The model is chosen on the Assistant page of the panel.

set -euo pipefail
. "$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)/lib/common.sh"

load_env

if [ "${ENABLE_ASSISTANT:-false}" != "true" ]; then
  ok "assistant disabled (ENABLE_ASSISTANT != true) — skipping (this is the default)"
  exit 0
fi

require_var DATA_DIR "folder on your large volume / SD card"
require_cmd python3

SRC="${POCKET_ROOT}/scripts/assistant"
PORT="${ASSISTANT_PORT:-9140}"
FOLDER="${ASSISTANT_HOME:-$HOME/.pocket/assistant}"
VENV="${HOME}/pocket-mcp/.venv"
[[ "${PORT}" =~ ^[0-9]+$ ]] || die "ASSISTANT_PORT must be a number"
# Keys and chats: a memory card has no file permissions.
assert_ext4 "${FOLDER}" "the assistant's folder"
python3 -c 'import sys; sys.exit(sys.version_info < (3, 10))' || die "the assistant needs Python 3.10 or newer: pkg upgrade python"

# ── 1. The MCP server's Python environment ───────────────────────────────────
# The same as in 87-install-mcp.sh, which has the notes for a phone that must build a part of it.
if ! "${VENV}/bin/python" -c 'import mcp' >/dev/null 2>&1; then
  say "making the Python environment of the MCP server (the first time this can take some minutes)"
  mkdir -p "${HOME}/pocket-mcp"
  [ -x "${VENV}/bin/python" ] || python3 -m venv "${VENV}" || die "could not make ${VENV}"
  "${VENV}/bin/pip" install -r "${POCKET_ROOT}/scripts/mcp/requirements.txt" >/dev/null \
    || die "could not install the MCP SDK (on a phone a part of it may have to be built: see docs/MCP.md)"
  "${VENV}/bin/python" -c 'import mcp' || die "the MCP SDK is installed, but doesn't start: see docs/MCP.md"
fi
ok "the MCP server's tools are ready"

# ── 2. The panel's key ───────────────────────────────────────────────────────
mkdir -p "${FOLDER}"
chmod 700 "${FOLDER}"
if [ ! -s "${FOLDER}/panel.key" ]; then
  ( umask 077; python3 -c 'import secrets; print(secrets.token_urlsafe(32))' > "${FOLDER}/panel.key" ) || die "could not write ${FOLDER}/panel.key"
fi
chmod 600 "${FOLDER}/panel.key"

# ── 3. Launcher and service ──────────────────────────────────────────────────
# Whoever starts the stack has all of .env in its environment, passwords too. The assistant
# needs none of them, so the launcher first drops every name that .env sets.
LAUNCHER="${FOLDER}/run.sh"
{
  echo "#!${PREFIX:-/usr}/bin/bash"
  echo "# Written by scripts/steps/91-install-assistant.sh. Run that again after a change in .env."
  # shellcheck disable=SC2016
  printf 'unset $(sed -nE "s/^(export )?([A-Za-z_][A-Za-z0-9_]*)=.*/\\2/p" %q 2>/dev/null)\n' "${POCKET_ENV:-$POCKET_ROOT/.env}"
  for name in POCKET_ROOT DATA_DIR POCKET_STATE_DIR POCKET_LOG_DIR BACKUP_DIR TZ ENABLE_ASSISTANT ENABLE_EXOBOT \
      LLAMA_SERVER_BIN MODEL_PATH LLAMA_SERVER_PORT EXOBOT_PROOT_DISTRO N_THREADS N_THREADS_BATCH ASSISTANT_CTX \
      ALERT_BATTERY_LOW ALERT_BATTERY_HOT; do
    [ -z "${!name+x}" ] || printf 'export %s=%q\n' "${name}" "${!name}"
  done
  [ -z "${POCKET_ENV:-}" ] || printf 'export POCKET_ENV=%q\n' "${POCKET_ENV}"
  printf 'export ASSISTANT_PORT=%q ASSISTANT_HOME=%q\n' "${PORT}" "${FOLDER}"
  printf 'exec python3 %q\n' "${SRC}/pocket-assistant.py"
} > "${LAUNCHER}.tmp"
chmod 700 "${LAUNCHER}.tmp"
mv -f "${LAUNCHER}.tmp" "${LAUNCHER}"

was="$(cat "${POCKET_STATE_DIR}/assistant.pid" 2>/dev/null || true)"
supervise assistant -- bash "${LAUNCHER}"
# A second run brings new settings or a new version: a running service has the old ones.
if [ -n "${was}" ] && [ "${was}" = "$(cat "${POCKET_STATE_DIR}/assistant.pid" 2>/dev/null)" ]; then
  bash "${POCKET_ROOT}/scripts/ops/restart.sh" assistant || die "the assistant could not be restarted"
fi

up=0
for _ in $(seq 1 30); do
  if python3 -c "import socket; socket.create_connection(('127.0.0.1', ${PORT}), 2)" >/dev/null 2>&1; then up=1; break; fi
  sleep 1
done
[ "${up}" = 1 ] || die "the assistant does not answer on 127.0.0.1:${PORT}: see ${POCKET_LOG_DIR}/assistant.log"

ok "the assistant is running. Open the admin panel, page Assistant, and choose a model"
