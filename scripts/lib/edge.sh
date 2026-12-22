# edge.sh — put an app's new config live when its installer runs on a running stack.
#
# Source it after common.sh. `supervise` leaves a running service alone, so an installer
# that wrote new config stops the service first.

# shellcheck shell=bash

# Caddy runs with its admin API off, so a new vhost needs a restart. On a fresh
# install Caddy is not running yet; start-stack.sh starts it after the last app.
restart_caddy_if_running() {
  _supervisor_alive "${POCKET_STATE_DIR}/caddy.pid" caddy || return 0
  say "restarting Caddy so that it loads the new vhost"
  bash "${POCKET_ROOT}/scripts/ops/restart.sh" caddy \
    || warn "Caddy was not restarted — the new vhost goes live with: bash ${POCKET_ROOT}/scripts/ops/restart.sh caddy"
}

# ── php-fpm pools ────────────────────────────────────────────────────────────
# FastCGI has no login, and any Android app can connect to a loopback port, so each
# pool listens on a Unix socket that only the Termux user can open. Caddy and php-fpm
# both run in the Debian userland and see the same path.
#
# Keep the path under 30 characters: proot puts the rootfs path (77) in front of it,
# and a socket address holds 107. It cannot live in an app's data dir, which may be on
# an exFAT card.
FPM_SOCK_DIR=/run/pocket
fpm_socket() { printf '%s/%s.sock' "${FPM_SOCK_DIR}" "$1"; }

# fpm_launch BIN CONF — the last lines of a pool's launcher. php-fpm moves itself to a
# new session, so the signal that stops a service does not reach it, and proot ignores
# that signal. The launcher stays in between and passes it on.
fpm_launch() {
  cat <<LINES
mkdir -p -m 700 ${FPM_SOCK_DIR}
$1 -R -F -y '$2' &
trap 'kill -TERM \$!' TERM INT
wait \$!; rc=\$?
wait \$! 2>/dev/null
exit \$rc
LINES
}

# stop_fpm SERVICE CONF — stop a pool and wait until it is gone. Up to v1.1.0 the
# launcher did not pass the signal on: an old pool survives, and keeps its port open.
stop_fpm() {
  local title="php-fpm: master process \\($2\\)" i
  unsupervise "$1"
  for i in $(seq 1 20); do
    pgrep -f "${title}" >/dev/null 2>&1 || return 0
    [ "$i" -lt 20 ] || { pkill -KILL -f "${title}" || true; return 0; }
    pkill -TERM -f "${title}" 2>/dev/null || true
    sleep 0.5
  done
}

# wait_for_fpm NAME — rc 0 once the pool accepts connections. php-fpm leaves its socket
# behind when it is killed, so the file alone proves nothing.
wait_for_fpm() {
  local i
  for i in $(seq 1 20); do
    proot-distro login debian -- php -r \
      'exit(@stream_socket_client("unix://" . $argv[1], $e, $m, 2) ? 0 : 1);' "$(fpm_socket "$1")" \
      >/dev/null 2>&1 && return 0
    sleep 1
  done
  return 1
}
