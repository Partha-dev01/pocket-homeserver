#!/usr/bin/env bash
#
# ops/alerts.sh: say when something is wrong with the phone or the server, and when it is over.
#
#   bash scripts/ops/alerts.sh test            # send a test message and say whether it went out
#   bash scripts/ops/alerts.sh status          # what is wrong now, and the last results
#   bash scripts/ops/alerts.sh status --json   # the same for programs
#   bash scripts/ops/alerts.sh check           # one round; scripts/watchdog.sh runs it every 15 minutes
#   ... | bash scripts/ops/alerts.sh send      # send the text on stdin through the same channel
#
# Off unless .env has ENABLE_ALERTS=true (messages, sent with POCKET_ALERT_CMD) or a
# HEARTBEAT_URL. This script collects the facts; alerts.py compares them with the last round,
# sends at most one message, and keeps the result in ~/.pocket/health/health.json. That is on
# internal storage, so that a memory card that is gone can be reported too.
# See docs/ALERTS.md.

set -uo pipefail
_scripts="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
. "${_scripts}/lib/common.sh"
. "${_scripts}/lib/backup.sh"

load_env
require_cmd python3

export POCKET_HEALTH_FILE="${POCKET_HEALTH_FILE:-$HOME/.pocket/health/health.json}"
PY="${POCKET_ROOT}/scripts/ops/alerts.py"

case "${1:-}" in
  check) case "${ENABLE_ALERTS:-} ${ENABLE_ASSISTANT:-} " in *"true "*) ;; *) [ -n "${HEARTBEAT_URL:-}" ] || exit 0 ;; esac ;;
  test|status|send) exec python3 "$PY" "$@" ;;
  *) die "usage: alerts.sh test | status [--json] | check | send" ;;
esac

# ── Facts, one per line, fields separated by tabs ────────────────────────────
fact() { local IFS=$'\t'; printf '%s\n' "$*"; }

service_state() {
  local pid argv=()
  if is_held "$1" || panic_stops "$1"; then echo stopped
  elif is_degraded "$1"; then
    # The supervisor has sent its own message, if it was started with an alert command.
    pid="$(cat "$POCKET_STATE_DIR/$1.pid" 2>/dev/null)"
    mapfile -d '' -t argv 2>/dev/null < "/proc/${pid:-none}/cmdline" || true
    if [ -n "${argv[7]:-}" ]; then echo crashing-told; else echo crashing; fi
  elif _supervisor_alive "$POCKET_STATE_DIR/$1.pid" "$1"; then echo running
  else echo down; fi
}

answers() { ! command -v curl >/dev/null 2>&1 || curl -s -m 10 -o /dev/null "$1"; }

services() {
  local name state cmdfile names=(matrix caddy)
  if [ "${ENABLE_BACKUP_DAEMON:-false}" = "true" ]; then names+=(backup-daemon); fi
  shopt -s nullglob
  for cmdfile in "$POCKET_STATE_DIR"/*.cmd; do
    name="$(basename "$cmdfile" .cmd)"
    # exobot-ui runs only while somebody uses it; the tunnel has its own check.
    case "$name" in matrix|caddy|backup-daemon|cloudflared|exobot-ui) continue ;; esac
    module_off "$name" >/dev/null || names+=("$name")
  done
  shopt -u nullglob
  for name in "${names[@]}"; do
    state="$(service_state "$name")"
    case "$state $name" in
      "running matrix") answers "${MATRIX_HS_API:-http://127.0.0.1:8448}/_matrix/client/versions" || state=silent ;;
      "running caddy")  answers "http://${CADDY_BIND}:${CADDY_PORT}/" || state=silent ;;
    esac
    fact service "$name" "$state"
  done
}

# The number of connections to Cloudflare. A tunnel that was only just started gets time.
tunnel() {
  local state n port i
  state="$(service_state cloudflared)"
  if [ "$state" != "running" ]; then printf '%s\n' "${state%-told}"; return; fi
  for i in 1 2 3 4 5; do
    n="$(tunnel_connections 0)" || for port in 20241 20242 20243 20244 20245; do
      n="$(curl -s -m 2 "http://127.0.0.1:$port/ready" | sed -n 's/.*"readyConnections":[ ]*\([0-9][0-9]*\).*/\1/p')"
      [ -z "$n" ] || break
    done
    [ "${n:-0}" -eq 0 ] || break
    [ "$i" -eq 5 ] || sleep "${ALERT_TUNNEL_WAIT:-4}"
  done
  printf '%s\n' "${n:-unknown}"
}

# Without the Termux:API app this command waits for an answer that never comes.
battery() {
  command -v termux-battery-status >/dev/null 2>&1 || return 0
  timeout -k 5 "${TERMUX_API_WAIT_SECS:-15}" termux-battery-status 2>/dev/null </dev/null | tr -d '\n\t'
}

# The newest archive of an app, and if the app's data is not in it: what is missing, and the last archive that has it.
app_backup() {
  local arc good now before; arc="$(latest_archive "${BACKUP_DIR}/apps" "$1-")"
  if [ "$(holds_of "$arc")" != no ]; then
    good="$(kept_by_size "$1" | tail -n 1)" now="$(noted_bytes "$arc")" before="$(noted_bytes "$good")"
    [ $(( 2 * ${now:-0} )) -lt "${before:-0}" ] || good=""       # it was restored, or has grown again
    fact backup "$1" "$arc" "$(holds_of "$arc")" "" "${good##*/}"
    return
  fi
  good="$(newest_with_data "${BACKUP_DIR}/apps" "$1-")"
  fact backup "$1" "$arc" no "$(head -n 1 "${arc%.age}.holds" | cut -f 2 -s)" "${good##*/}"
}

backups() {
  local app good
  fact backup chat "$(latest_archive "${BACKUP_DIR}/db" db-)"
  for app in "${POCKET_DATA_APPS[@]}"; do
    case " ${BACKUP_APPS_SKIP:-} " in *" $app "*) continue ;; esac
    if app_has_data "$app"; then no_key_for "$app" || app_backup "$app"
    elif app_gone "$app"; then
      good="$(newest_with_data "${BACKUP_DIR}/apps" "$app-")"
      [ -f "${good%.age}.keep" ] || keep_for_gone "$app" 2>/dev/null
      fact backup "$app" "$good" gone "its folder is empty or gone. If you removed the app yourself: $(app_switch "$app")=false in .env" "${good##*/}"
    fi
  done
  # The settings and keys are only saved encrypted, so only with a key.
  if [ -n "${BACKUP_AGE_RECIPIENT:-}" ] && [ -f "${POCKET_ROOT}/scripts/ops/backup-settings.sh" ]; then
    case " ${BACKUP_APPS_SKIP:-} " in *" settings "*) ;; *) fact backup settings "$(latest_archive "${BACKUP_DIR}/apps" settings-)" ;; esac
  fi
  if [ "${ENABLE_BACKUP_DAEMON:-false}" = "true" ]; then
    fact backup system "$(latest_archive "${BACKUP_DIR}/rootfs" rootfs-)"
  fi
}

facts() {
  fact battery "$(battery)"
  fact disk phone "$HOME"
  fact disk card "${DATA_DIR:-}"
  fact panic "$(panic_mode)"
  if [ ! -d "${DATA_DIR:-}" ]; then return; fi       # everything below is kept there
  if data_dir_wrong; then fact unwritable another; return; fi
  state_writable || fact unwritable
  if is_held _everything; then return; fi            # a restore is running
  if [ -s "$POCKET_STATE_DIR/restore-unfinished" ]; then fact interrupted yes; return; fi
  fact interrupted no
  services
  fact tunnel "$(tunnel)"
  backups
}

# Once a day: is an app open to everybody?
case " ${ALERT_SKIP:-} $(panic_mode) " in
  *" exposed "*|*" soft "*|*" hard "*) ;;
  *) if [ "${ENABLE_ALERTS:-}" = "true" ] || [ "${ENABLE_ASSISTANT:-}" = "true" ]; then
       bash "${POCKET_ROOT}/scripts/ops/exposure-check.sh" --if-due
     fi ;;
esac

facts | python3 "$PY" check
