#!/usr/bin/env bash
#
# bootstrap/mint-invite-token.sh [N] — make N invites (default 1, at most 99). Each
# lets one person make one chat account, once.
#
# The server has no web address for this, only a command in its admin room, so it
# needs the administrator's access token from bootstrap/create-admin.sh.
#
# The server looks at invites only while its config allows registration. With
# registration closed, this switches it to "invites only": whoever has no unused
# invite is still refused. The server reads the new setting without a restart, so
# this never starts a server that a panic stopped.
#
# Closing registration cancels the invites nobody has used. Those are deleted here
# before invites work again, otherwise a new one would bring the old ones back.
#
# An invite has no expiry date: the server can limit the uses of a token or its age,
# not both. It stays valid until it is used or registration is closed.
#
# The invites are printed, and added to ${DATA_DIR}/secrets/invite-tokens.txt (0600).
# They also appear in the history of the admin room.
#
# Generalized from a working deployment; review before running on a fresh phone.

set -euo pipefail
. "$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)/lib/common.sh"
. "${POCKET_ROOT}/scripts/lib/registration.sh"

load_env
require_var DATA_DIR "folder on your large volume / SD card"
require_cmd proot-distro
require_cmd curl
require_cmd python3

N="${1:-1}"
[[ "${N}" =~ ^[1-9][0-9]?$ ]] || die "usage: $(basename "$0") [N]   (a number from 1 to 99)"

SECRETS_DIR="${DATA_DIR}/secrets"
OUT="${SECRETS_DIR}/invite-tokens.txt"
[ -s "${SECRETS_DIR}/admin-credentials.env" ] \
  || die "the administrator's chat account is not set up here yet. Do that once: bash scripts/bootstrap/create-admin.sh"
[ "$(register_answer)" != "000" ] || die "the homeserver is not running, so it can't make an invite"

reload() {
  local answer
  answer="$(matrix_admin server reload-config 2>&1)" && grep -q "Successfully reconfigured" <<<"${answer}" \
    || die "the homeserver did not read its new config: ${answer##*$'\n'}"
}

state="$(registration_state)"
[ -n "${state}" ] || die "Matrix is not installed yet (${MATRIX_TOML} is missing in the userland)"
if [ "${state}" = "closed" ]; then
  old="$(matrix_admin token list)" || die "the admin room does not list the old invites, so nothing was changed"
  for token in $(sed -n 's/^- `\([^` ]*\)` --- Token created by .*/\1/p' <<<"${old}"); do
    matrix_admin token revoke "${token}" >/dev/null || die "could not cancel an old invite, so nothing was changed"
  done
  say "registration was closed — allowing invites, and nothing else"
  set_registration invites
fi
# 401 means that the running server accepts tokens.
[ "$(register_answer)" = "401" ] || reload

answer="$(matrix_admin --times "${N}" token issue --once)" || die "the server made no invite: ${answer}"
mapfile -t tokens < <(sed -n 's/.*New registration token issued: `\([A-Za-z0-9]*\)`.*/\1/p' <<<"${answer}")
[ "${#tokens[@]}" -eq "${N}" ] || die "asked for ${N} invite(s) and got ${#tokens[@]}. The server said: ${answer}"
[ "$(register_answer)" = "401" ] \
  || die "the server made the invite but refuses new accounts — restart it, then the invite works: bash scripts/ops/restart.sh matrix"

umask 077
printf "%s  # made $(date -u +%FT%TZ), works once\n" "${tokens[@]}" >> "${OUT}"
chmod 600 "${OUT}" 2>/dev/null || true

ok "made ${N} invite(s), each for one person. Also saved in ${OUT}"
printf '%s\n' "${tokens[@]}"
say "send each person one of them, privately, and tell them: open https://chat.${DOMAIN}, choose"
say "\"Create an account\", pick a name and a password, and enter this as the registration token."
