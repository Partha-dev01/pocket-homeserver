# lib/registration.sh — read and change whether the homeserver accepts new accounts.
# Sourced after lib/common.sh. The setting lives in the config that steps/40 deploys
# into the userland; the template in config/ always says "closed".
# shellcheck shell=bash

MATRIX_TOML=/etc/conduwuit/conduwuit.toml

matrix_config() { proot-distro login debian -- bash -lc "cat $MATRIX_TOML 2>/dev/null" </dev/null; }

deploy_matrix_config() {
  proot-distro login debian -- bash -lc "umask 077; mkdir -p ${MATRIX_TOML%/*} && cat > $MATRIX_TOML.new && [ -s $MATRIX_TOML.new ] && mv -f $MATRIX_TOML.new $MATRIX_TOML"
}

# registration_state — "open", "closed", or nothing if Matrix is not installed.
registration_state() {
  matrix_config | awk '
    /^[[:space:]]*allow_registration[[:space:]]*=[[:space:]]*true/ { open = 1 }
    END { if (NR) print (open ? "open" : "closed") }'
}

# with_registration open|closed — copy a config from stdin to stdout with that
# setting. REG_LINE is the registration_token line to use. It comes from the
# environment, because a command line is visible in /proc.
with_registration() {
  REG_STATE="$1" awk '
    function put() {
      if (done++) return
      print "allow_registration = " (ENVIRON["REG_STATE"] == "open" ? "true" : "false")
      if (ENVIRON["REG_LINE"] != "") print ENVIRON["REG_LINE"]
    }
    /^[#[:space:]]*(allow_registration|registration_token)[[:space:]]*=/ { put(); next }
    /^[[:space:]]*\[/ && !/^[[:space:]]*\[global\]/ { put() }
    { print }
    END { put() }'
}

# set_registration open TOKEN | closed — change the deployed config.
set_registration() {
  local conf line=""
  conf="$(matrix_config || true)"
  [ -n "$conf" ] || die "Matrix is not installed yet ($MATRIX_TOML is missing in the userland)"
  [ "$1" = "closed" ] || line="registration_token = \"$2\""
  printf '%s\n' "$conf" | REG_LINE="$line" with_registration "$1" | deploy_matrix_config \
    || die "could not write $MATRIX_TOML"
  [ "$(registration_state)" = "$1" ] || die "$MATRIX_TOML does not say '$1' after the change"
}
