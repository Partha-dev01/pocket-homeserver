# first-account.sh: an app gets its owner before it gets an address.
#
# Some apps make whoever opens them first the administrator, and with a tunnel for
# *.DOMAIN that can be anybody. Their installers start them on loopback, make the first
# account from ADMIN_USER and ADMIN_PASSWORD, and write the Caddy vhost only after that.
# Source it after common.sh. What each app wants to hear is in first_account.py.

# shellcheck shell=bash

# app_owners APP DATABASE: print the administrators that the app's SQLite file names. Ask
# before the installer touches the app: after an update the server can be busy for minutes,
# and a slow start must not take the address of a working app away. Prints nothing if there
# is no owner, or if this can't be read; then the app itself is asked.
app_owners() { python3 "${POCKET_ROOT}/scripts/lib/first_account.py" owners "$1" "$2" 2>/dev/null || true; }

# first_account APP TITLE HOST PORT: make the first account unless there is one, and set
# owner_made (created or kept) and owner_note for the closing notes. Uses the installer's
# `owners` (from app_owners) and `healthy` (1 = the app answers). Without an owner there is
# no address, and it ends here.
# The password reaches python through the environment, which load_env has filled.
first_account() {
  local app="$1" title="$2" host="$3" port="$4"
  owner_made=kept
  if [ -z "${owners}" ]; then
    [ "${healthy}" -eq 1 ] || no_address "$app" "$title" "$host" "It does not answer, see ${POCKET_LOG_DIR}/${app}.log."
    owner_made="$(python3 "${POCKET_ROOT}/scripts/lib/first_account.py" claim "$app" "$port")" \
      || no_address "$app" "$title" "$host" "The line above says why."
  fi
  if [ "$owner_made" = created ]; then
    ok "${title}: the owner's account is made"
    owner_note="SIGN IN as '${ADMIN_USER:-admin}' with ADMIN_PASSWORD from .env, and change the password there."
  else
    ok "${title} has an owner already, no account was changed"
    owner_note="ADMINISTRATORS: ${owners:-look into the settings of ${title}}. Their passwords were not changed.
  Up to v1.1.0 the first visitor became the administrator. If you don't know one of
  them, or can't sign in, somebody else may have been first."
  fi
}

# no_address APP TITLE HOST REASON: take away the address that an older install may have,
# also from the running Caddy, and end the installer.
no_address() {
  local vhost="/etc/caddy/apps/$1.caddy"
  if proot-distro login debian -- bash -lc "[ -e ${vhost} ]"; then
    proot-distro login debian -- bash -lc "rm -f ${vhost}"
    if _supervisor_alive "${POCKET_STATE_DIR}/caddy.pid" caddy; then
      bash "${POCKET_ROOT}/scripts/ops/restart.sh" caddy \
        || warn "Caddy still serves $3. Restart it: bash ${POCKET_ROOT}/scripts/ops/restart.sh caddy"
    fi
  fi
  die "$2 has no owner yet, so $3 gets no address: the first visitor would become its administrator. $4 Then run this again: bash ${POCKET_ROOT}/scripts/apps/$1.sh"
}
