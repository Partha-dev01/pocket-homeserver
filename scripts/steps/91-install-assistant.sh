#!/usr/bin/env bash
#
# steps/91-install-assistant.sh: the Assistant of the admin panel (OPTIONAL, off by default).
#
# A small service (scripts/assistant/, Python, standard library only) that answers questions
# about this server with the tools of the MCP server, with or without a language model, and runs jobs. It
# listens on 127.0.0.1 only and answers only the admin panel. See docs/ASSISTANT.md.
#
# It runs in Termux, not in the Debian userland, like the panel and the MCP server: it
# restarts services and starts backups.
#
# What it does (safe to run again):
#   1. looks whether the MCP server starts, whose tools the assistant uses. It installs nothing
#      for that. ENABLE_MCP itself can stay off: it is for other AI programs,
#   2. makes the key for the panel (~/.pocket/assistant/panel.key, 0600),
#   3. writes the launcher and starts the service.
#
# It answers without a language model. One can be chosen on the Assistant page of the panel.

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
[[ "${PORT}" =~ ^[0-9]+$ ]] || die "ASSISTANT_PORT must be a number"
# Keys and chats: a memory card has no file permissions.
assert_ext4 "${FOLDER}" "the assistant's folder"
python3 -c 'import sys; sys.exit(sys.version_info < (3, 10))' || die "the assistant needs Python 3.10 or newer: pkg upgrade python"

# ── 1. The tools of the MCP server ───────────────────────────────────────────
# As the assistant starts it, with one line on its input. Without the MCP SDK it needs only the standard library
# (scripts/mcp/small_server.py), so there is nothing to install and nothing to build.
py="$(env -u ASSISTANT_MCP_PYTHON PYTHONPATH="${SRC}" PYTHONDONTWRITEBYTECODE=1 python3 -c 'import base; print(base.mcp_python())')" || die "the assistant's files are not complete: ${SRC}"
hello='{"jsonrpc":"2.0","id":1,"method":"initialize","params":{"protocolVersion":"2025-11-25","capabilities":{},"clientInfo":{"name":"install","version":"1"}}}'
said="$(printf '%s\n' "${hello}" | ENABLE_MCP=true MCP_TRANSPORT=stdio MCP_ALLOW_OPERATE=false MCP_ALLOW_DANGER=false "${py}" "${POCKET_ROOT}/scripts/mcp/pocket-mcp.py" 2>&1 || true)"
grep -q '"name": *"pocket-homeserver"' <<<"${said}" || die "the MCP server, whose tools the assistant uses, does not start: $(tail -n 3 <<<"${said}")"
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

# Asked without the key, so that no other program on this port gets it. The assistant refuses, and says who it is.
who() {
  python3 - "${PORT}" <<'PY' 2>/dev/null || true
import http.client, sys
c = http.client.HTTPConnection("127.0.0.1", int(sys.argv[1]), timeout=3)
try:
    c.connect()
except OSError:
    sys.exit()
try:
    c.request("GET", "/state")
    print("assistant" if (c.getresponse().getheader("Server") or "").startswith("pocket-assistant") else "another")
except (OSError, http.client.HTTPException):
    print("another")
PY
}
up=""
for i in $(seq 1 30); do
  up="$(who)"
  if [ "${up}" = assistant ] || { [ "${up}" = another ] && [ "$i" -ge 5 ]; }; then break; fi
  sleep 1
done
[ "${up}" != another ] || die "another program uses port ${PORT}, so the assistant can't start. Put a free one into .env as ASSISTANT_PORT and run this step again"
[ "${up}" = assistant ] || die "the assistant does not answer on 127.0.0.1:${PORT}: see ${POCKET_LOG_DIR}/assistant.log"

ok "the assistant is running: admin panel, page Assistant. It answers without a language model; on that page you can choose one"
