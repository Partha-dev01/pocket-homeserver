#!/usr/bin/env bash
#
# bootstrap/create-admin.sh — make the first chat account, which is the
# administrator of the chat server, and give this phone's scripts access to it.
#
# A new server accepts nothing but a one-time token that it writes into its own log
# until that first account exists. This script takes the token from there. Afterwards
# the server follows its config again, and that says "closed" unless you opened it.
#
# If the server has accounts already, nothing is registered: the script signs in to
# the administrator's account instead. Run it that way once on an older install, so
# that invites and the panel's Users page work.
#
# On a terminal it asks for name and password. A password you type is not saved.
# Without a terminal it takes ADMIN_MATRIX_USER and ADMIN_MATRIX_PASS from .env; with
# no password there it makes one and saves it in the credentials file, 0600.
#
# The credentials file holds an access token for the administrator's account.
# Whoever can read it can act as the administrator. Safe to re-run.
#
# Generalized from a working deployment; review before running on a fresh phone.

set -euo pipefail
. "$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)/lib/common.sh"
. "${POCKET_ROOT}/scripts/lib/registration.sh"
. "${POCKET_ROOT}/scripts/lib/env-file.sh"

load_env
require_var DATA_DIR "folder on your large volume / SD card"
require_cmd curl
require_cmd openssl
require_cmd python3

HS="${MATRIX_HS_API:-http://127.0.0.1:8448}"
SERVER_NAME="${MATRIX_SERVER_NAME:-${DOMAIN}}"
CREDS_FILE="${DATA_DIR}/secrets/admin-credentials.env"
umask 077
mkdir -p "${CREDS_FILE%/*}"
chmod 700 "${CREDS_FILE%/*}" 2>/dev/null || true

# saved NAME — a value from the credentials file. .env can have the same names.
saved() { [ ! -s "${CREDS_FILE}" ] || ( unset "$1"; . "${CREDS_FILE}"; printf '%s' "${!1:-}" ) 2>/dev/null || true; }
matrix_get() {   # matrix_get PATH — as the holder of $TOKEN, which stays off the command line
  curl -s -m 10 -K <(printf 'header = "Authorization: Bearer %s"\n' "${TOKEN}") "$@"
}

if [ -s "${CREDS_FILE}" ]; then
  TOKEN="$(saved ADMIN_TOKEN)"
  if [ -n "${TOKEN}" ] && matrix_get -f "${HS}/_matrix/client/v3/account/whoami" >/dev/null; then
    ok "the administrator's account is set up already (${CREDS_FILE}) — nothing to do"
    exit 0
  fi
  warn "${CREDS_FILE} does not work any more — signing in again"
fi

say "waiting for the homeserver on ${HS}"
for _ in $(seq 1 60); do
  [ "$(register_answer)" = "000" ] || break
  sleep 1
done
[ "$(register_answer)" != "000" ] || die "the homeserver does not answer on ${HS} — is the stack up? (scripts/start-stack.sh)"

# ── Name and password ─────────────────────────────────────────────────────────
name="$(saved ADMIN_USER)"
name="${name:-${ADMIN_MATRIX_USER:-admin}}"
keep="$(saved ADMIN_PASS)"      # the password to write into the credentials file, if any
password="${keep:-${ADMIN_MATRIX_PASS:-}}"

ask_name() {
  local answer
  read -r -p "  $1 [${name}]: " answer
  name="${answer:-${name}}"
}
ask_password() {   # ask_password PROMPT — into $password, not shown
  read -r -s -p "  $1: " password
  echo >&2
}

if first="$(first_account_token 15)"; then
  say "this server has no account yet. The first one is its administrator."
  if [ -t 0 ]; then
    ask_name "Name for your chat account"
    if [ -z "${password}" ]; then
      while :; do
        ask_password "Password, 8 characters or more (Enter = make one for me)"
        [ -n "${password}" ] || break
        [ "${#password}" -ge 8 ] || { warn "that is too short"; continue; }
        typed="${password}"
        ask_password "The same password again"
        [ "${password}" != "${typed}" ] || break
        warn "the two are different"
      done
    fi
  fi
else
  say "this server has accounts already — signing in to the administrator's"
  if [ -t 0 ]; then
    ask_name "Name of the administrator's chat account (the first one that was made)"
    [ -n "${password}" ] || ask_password "Its password"
  fi
  [ -n "${password}" ] || die "no password for @${name}:${SERVER_NAME}. Run this in a terminal, it asks for it: bash scripts/bootstrap/create-admin.sh"
fi
printf '%s' "${name}" | grep -Eq '^[a-z0-9][a-z0-9._=-]{0,63}$' \
  || die "invalid name '${name}' — allowed: a-z 0-9 . _ = -  (1–64 characters, lowercase)"
if [ -z "${password}" ]; then
  password="$(openssl rand -hex 16)"
  keep="${password}"
fi

# ── Register or sign in ───────────────────────────────────────────────────────
get_token() {   # sets TOKEN and mxid, or leaves TOKEN empty and sets reason
  local answer how=login
  [ -z "${first}" ] || how=register
  answer="$(T="${first}" U="${name}" P="${password}" python3 "${POCKET_ROOT}/scripts/lib/matrix_account.py" "${how}")" || true
  { read -r TOKEN; read -r mxid; read -r reason; } <<<"${answer}" || true
}
get_token
if [ -z "${TOKEN}" ] && [ -z "${first}" ] && [ -n "${keep}" ] && [ -t 0 ]; then
  warn "the saved password does not work: ${reason}"
  keep=""
  ask_password "Password of @${name}:${SERVER_NAME}"
  get_token
fi
if [ -z "${TOKEN}" ]; then
  [ -z "${first}" ] || die "the server did not make the account: ${reason}"
  die "could not sign in as @${name}:${SERVER_NAME}: ${reason}
    If this is a new server without any account, restart it and try again:
    bash scripts/ops/restart.sh matrix"
fi

# ── Save, once the account is known to be an administrator's ──────────────────
new="${CREDS_FILE}.new"
trap 'rm -f "${new}"' EXIT
{
  printf 'ADMIN_USER=%s\nADMIN_MXID=%s\n' "${name}" "${mxid}"
  [ -z "${keep}" ] || printf 'ADMIN_PASS=%s\n' "$(sh_quote "${keep}")"
  printf 'ADMIN_TOKEN=%s\nSERVER_NAME=%s\n' "${TOKEN}" "${SERVER_NAME}"
} > "${new}"
chmod 600 "${new}" 2>/dev/null || true
if ! refused="$(ADMIN_CRED_FILE="${new}" matrix_admin server uptime 2>&1)"; then
  if [ -z "${first}" ]; then
    matrix_get -X POST "${HS}/_matrix/client/v3/logout" >/dev/null || true
    die "${mxid} is not an administrator of this server, or its admin room does not answer: ${refused##*$'\n'}
    The first account is the administrator. Run this again with its name."
  fi
  warn "the admin room does not answer yet: ${refused##*$'\n'}"
fi
mv -f "${new}" "${CREDS_FILE}"

ok "the administrator's chat account is ready: ${mxid}"
if [ -n "${keep}" ]; then
  say "its password is in ${CREDS_FILE}, in the line ADMIN_PASS"
fi
say "sign in at https://chat.${DOMAIN} with the name ${name}"
say "to let somebody else in: bash scripts/ops/user-invite.sh"
if [ "$(registration_state)" = "open" ]; then
  warn "registration is OPEN for everyone who has the token. Close it with: bash scripts/ops/close-registration.sh"
fi
