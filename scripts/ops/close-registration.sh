#!/usr/bin/env bash
#
# ops/close-registration.sh — stop accepting new Matrix accounts.
#
# The counterpart of ops/rotate-registration-token.sh, which opens registration for
# anyone who has the token. Run it once the accounts you want exist. It changes the
# deployed homeserver config, restarts the homeserver (tens of seconds of chat
# downtime) and then asks the server whether it still accepts registrations.
#
# Existing accounts are not affected. Invites that nobody has used are cancelled for good.
# If the server can't be asked for that now, this says so: they don't work while
# registration is closed, but the server still has them.
#
# Generalized from a working deployment; review before running on a fresh phone.

set -euo pipefail
. "$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)/lib/common.sh"
. "${POCKET_ROOT}/scripts/lib/registration.sh"

load_env
require_var DATA_DIR "folder on your large volume / SD card"
require_cmd proot-distro
require_cmd curl

set_registration closed
# The token opens nothing any more; a copy would only be handed out by mistake.
rm -f "${DATA_DIR}/secrets/registration-token.txt"
ok "registration is closed in the homeserver config"

invites() {
  if [ -z "${INVITES_LEFT}" ]; then
    ok "unused invites are cancelled"
  else
    warn "unused invites could not be cancelled: ${INVITES_LEFT}. They don't work while registration is closed."
    warn "To cancel them for good, run this again when that is solved: bash scripts/ops/close-registration.sh"
  fi
}
cancel_invites || true          # before the restart, while the server answers

if [ "$(register_answer)" != "403" ]; then
  say "restarting the homeserver to apply it"
  if ! refused="$(bash "${POCKET_ROOT}/scripts/ops/restart.sh" matrix 2>&1)"; then
    [ "$(register_answer)" = "000" ] \
      || die "the homeserver still accepts new accounts: it could not be restarted, so it runs with the old setting. ${refused##*$'\n'}"
    warn "the homeserver is not running — registration is closed from its next start on"
    invites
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
invites
ok "the homeserver refuses new accounts. To let one person in: bash scripts/ops/user-invite.sh"
