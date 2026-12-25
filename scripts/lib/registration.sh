# lib/registration.sh — read and change whether the homeserver accepts new accounts.
# Sourced after lib/common.sh. The setting lives in the config that steps/40 deploys
# into the userland; the template in config/ always says "closed".
# shellcheck shell=bash

MATRIX_TOML=/etc/conduwuit/conduwuit.toml

matrix_config() { proot-distro login debian -- bash -lc "cat $MATRIX_TOML 2>/dev/null" </dev/null; }

deploy_matrix_config() {
  proot-distro login debian -- bash -lc "umask 077; mkdir -p ${MATRIX_TOML%/*} && cat > $MATRIX_TOML.new && [ -s $MATRIX_TOML.new ] && mv -f $MATRIX_TOML.new $MATRIX_TOML"
}

# registration_state — nothing if Matrix is not installed, else one of:
#   closed   nobody can make an account; the server refuses invites too
#   invites  only with an unused invite; without one the server answers like "closed"
#   open     everybody who has the shared registration token
registration_state() {
  matrix_config | awk '
    /^[[:space:]]*allow_registration[[:space:]]*=[[:space:]]*true/ { allowed = 1 }
    /^[[:space:]]*registration_token[[:space:]]*=/                 { shared = 1 }
    END { if (NR) print (!allowed ? "closed" : shared ? "open" : "invites") }'
}

# with_registration open|invites|closed — copy a config from stdin to stdout with that
# setting. REG_LINE is the registration_token line to use. It comes from the
# environment, because a command line is visible in /proc.
with_registration() {
  REG_STATE="$1" awk '
    function put() {
      if (done++) return
      print "allow_registration = " (ENVIRON["REG_STATE"] == "closed" ? "false" : "true")
      if (ENVIRON["REG_LINE"] != "") print ENVIRON["REG_LINE"]
    }
    /^[#[:space:]]*(allow_registration|registration_token)[[:space:]]*=/ { put(); next }
    /^[[:space:]]*\[/ && !/^[[:space:]]*\[global\]/ { put() }
    { print }
    END { put() }'
}

# set_registration open TOKEN | invites | closed — change the deployed config.
set_registration() {
  local conf line=""
  conf="$(matrix_config || true)"
  [ -n "$conf" ] || die "Matrix is not installed yet ($MATRIX_TOML is missing in the userland)"
  [ "$1" != "open" ] || line="registration_token = \"$2\""
  printf '%s\n' "$conf" | REG_LINE="$line" with_registration "$1" | deploy_matrix_config \
    || die "could not write $MATRIX_TOML"
  [ "$(registration_state)" = "$1" ] || die "$MATRIX_TOML does not say '$1' after the change"
}

# register_answer — 403 = no new accounts, 401 = asks for a token, 000 = no answer.
register_answer() {
  curl -s -m 5 -o /dev/null -w '%{http_code}' -X POST -H 'Content-Type: application/json' \
    -d '{}' "${MATRIX_HS_API:-http://127.0.0.1:8448}/_matrix/client/v3/register" || true
}

# matrix_answers SECONDS — wait for a server that was started a moment ago, for example by a
# backup. rc 1 if it does not answer in time, and at once if it is not running.
matrix_answers() {
  local end=$((SECONDS + $1))
  while [ "$(register_answer)" = "000" ]; do
    _service_group matrix >/dev/null && [ "$SECONDS" -lt "$end" ] || return 1
    sleep 1
  done
}

# first_account_token [SECONDS] — print the token that makes the first account, or fail
# if there is an account already. The server writes a new one into its log at every
# start, shortly after it begins to answer, and accepts no other until it was used.
first_account_token() {
  local token _
  for _ in $(seq 1 "${1:-1}"); do
    [ "$(register_answer)" = "401" ] || return 1
    token="$(LC_ALL=C sed -n 's/\x1b\[[0-9;]*m//g; s/.*using the registration token \([A-Za-z0-9]\{1,\}\) .*/\1/p' \
      "${POCKET_LOG_DIR}/matrix.log" 2>/dev/null | tail -n 1)"
    if [ -n "$token" ] && T="$token" python3 "${POCKET_ROOT}/scripts/lib/matrix_account.py" is-first-token; then
      printf '%s\n' "$token"; return 0
    fi
    sleep 1
  done
  return 1
}

# matrix_admin COMMAND... — send a command to the server's admin room, print its answer.
matrix_admin() { python3 "${POCKET_ROOT}/scripts/lib/matrix_admin.py" "$@"; }

# cancel_invites — delete the invites nobody has used. Closing registration alone does not:
# the server keeps them, and takes them again as soon as registration is opened in any way.
# rc 1, with the reason in INVITES_LEFT, if the server could not be asked.
cancel_invites() {
  local old token
  INVITES_LEFT="the administrator's chat account is not set up here (bash scripts/bootstrap/create-admin.sh)"
  [ -s "${DATA_DIR}/secrets/admin-credentials.env" ] || return 1
  INVITES_LEFT="the homeserver does not answer"
  matrix_answers 30 || return 1
  INVITES_LEFT="the admin room does not list them"
  old="$(matrix_admin token list 2>/dev/null)" && grep -q 'registration token' <<<"${old}" || return 1
  INVITES_LEFT="the server did not cancel all of them"
  for token in $(sed -n 's/^- `\([^` ]*\)` --- Token created by .*/\1/p' <<<"${old}"); do
    matrix_admin token revoke "${token}" >/dev/null 2>&1 || return 1
  done
  INVITES_LEFT=""
}
