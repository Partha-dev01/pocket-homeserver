#!/usr/bin/env bash
#
# ops/close-registration.sh — stop accepting new Matrix accounts.
#
# The counterpart of ops/rotate-registration-token.sh, which opens registration for
# anyone who has the token. Run it once the accounts you want exist. It changes the
# deployed homeserver config, restarts the homeserver (tens of seconds of chat
# downtime) and then asks the server whether it still accepts registrations.
#
# Existing accounts are not affected. Invite tokens stop working too: the server
# only looks at tokens while registration is open.
#
# Generalized from a working deployment; review before running on a fresh phone.

set -euo pipefail
. "$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)/lib/common.sh"
. "${POCKET_ROOT}/scripts/lib/registration.sh"

load_env
require_var DATA_DIR "folder on your large volume / SD card"
require_cmd proot-distro
require_cmd curl

HS="${MATRIX_HS_API:-http://127.0.0.1:8448}"
# 403 = no new accounts, 401 = asks for a token, 000 = no answer.
register_answer() {
  curl -s -m 5 -o /dev/null -w '%{http_code}' -X POST -H 'Content-Type: application/json' \
    -d '{}' "$HS/_matrix/client/v3/register" || true
}

set_registration closed
# The token opens nothing any more; a copy would only be handed out by mistake.
rm -f "${DATA_DIR}/secrets/registration-token.txt"
ok "registration is closed in the homeserver config"

if [ "$(register_answer)" != "403" ]; then
  say "restarting the homeserver to apply it"
  if ! refused="$(bash "${POCKET_ROOT}/scripts/ops/restart.sh" matrix 2>&1)"; then
    [ "$(register_answer)" = "000" ] \
      || die "the homeserver still accepts new accounts: it could not be restarted, so it runs with the old setting. ${refused##*$'\n'}"
    warn "the homeserver is not running — registration is closed from its next start on"
    exit 0
  fi
  for _ in $(seq 1 "${REGISTRATION_WAIT_SECS:-60}"); do
    answer="$(register_answer)"
    [ "$answer" != "403" ] || break
    sleep 1
  done
  case "$answer" in
    403) ;;
    000) die "the homeserver does not answer yet, so this is not confirmed — see ${POCKET_LOG_DIR}/matrix.log and run this again" ;;
    *)   die "the homeserver still accepts a registration (HTTP $answer). A server without any account always accepts the first one; otherwise see ${POCKET_LOG_DIR}/matrix.log" ;;
  esac
fi
ok "the homeserver refuses new accounts. Open it again with: bash scripts/ops/rotate-registration-token.sh"
