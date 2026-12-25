#!/usr/bin/env bash
#
# ops/rotate-registration-token.sh [-q] [--if-open] — mint a fresh Matrix
# registration token and OPEN token-gated signup.
#
# One token that any number of people can use. For one person at a time, use
# ops/user-invite.sh instead: that works once and leaves registration closed to
# everybody else. It can't make the first account; bootstrap/create-admin.sh does.
#
# This mints a new random token, writes it into the DEPLOYED conduwuit config inside the
# userland (/etc/conduwuit/conduwuit.toml) with `allow_registration = true`, then
# restarts the homeserver so it takes effect. The new token is persisted (0600) to
# ${DATA_DIR}/secrets/registration-token.txt and printed once.
#
# Registration then stays open, also across installer runs, until you close it with
# ops/close-registration.sh. With --if-open, a closed registration stays closed.
#
# DANGER: the OLD token stops working immediately; already-registered users are
# unaffected, but anyone mid-signup needs the new token. Restarting the homeserver
# causes ~tens of seconds of chat downtime.
#
# Generalized from a working deployment; review before running on a fresh phone.

set -euo pipefail
. "$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)/lib/common.sh"
. "${POCKET_ROOT}/scripts/lib/registration.sh"

load_env
require_var DATA_DIR "folder on your large volume / SD card"
require_cmd proot-distro
require_cmd openssl
require_cmd curl
require_cmd python3

QUIET=false IF_OPEN=false
for arg in "$@"; do
  case "$arg" in
    -q)        QUIET=true ;;
    --if-open) IF_OPEN=true ;;
    *) die "usage: rotate-registration-token.sh [-q] [--if-open]" ;;
  esac
done
if [ "${IF_OPEN}" = "true" ] && [ "$(registration_state)" != "open" ]; then
  ok "registration is closed, so there is no token to rotate"
  exit 0
fi
if [ "${IF_OPEN}" != "true" ] && first_account_token >/dev/null; then
  die "there is no chat account yet, and until then the server accepts no token of ours. Make the first account: bash scripts/bootstrap/create-admin.sh"
fi

SECRETS_DIR="${DATA_DIR}/secrets"
TOKEN_FILE="${SECRETS_DIR}/registration-token.txt"
umask 077
mkdir -p "${SECRETS_DIR}"
chmod 700 "${SECRETS_DIR}" 2>/dev/null || true

# Closed until now: an unused invite of before must not come back with the new token.
WAS="$(registration_state)"
if [ "${WAS}" = "closed" ] && ! cancel_invites; then
  warn "unused invites of before could not be cancelled: ${INVITES_LEFT}. With the new token they work again."
  warn "To cancel them, first solve that, then: bash scripts/ops/close-registration.sh, and rotate the token once more"
fi

OLD="$(cat "${TOKEN_FILE}" 2>/dev/null || true)"
NEW="$(openssl rand -hex 16)"

say "writing the new token to the deployed conduwuit.toml"
set_registration open "${NEW}"
printf '%s\n' "${NEW}" > "${TOKEN_FILE}"
chmod 600 "${TOKEN_FILE}" 2>/dev/null || true

# ── Restart the homeserver so the new token takes effect ──────────────────────
say "restarting the homeserver to load the new token"
bash "${POCKET_ROOT}/scripts/ops/restart.sh" matrix >/dev/null 2>&1 \
  || bash "${POCKET_ROOT}/scripts/start-stack.sh" --auto >/dev/null 2>&1 \
  || warn "homeserver restart reported a problem — check ${POCKET_LOG_DIR}/matrix.log"

ok "registration token rotated"
warn "registration is OPEN for everyone who has this token, until you run: bash scripts/ops/close-registration.sh"
if [ "${QUIET}" != "true" ]; then
  echo
  echo "  old: ${OLD:0:8}… (now invalid)"
  echo "  new: ${NEW}"
  echo
  echo "NEXT: share the new token with people you are inviting (private channel)."
  echo "      Already-registered users are unaffected."
fi
