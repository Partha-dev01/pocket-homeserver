#!/usr/bin/env bash
#
# start-stack.sh — bring the WHOLE stack up (or restart it).
#
# Core, started first in dependency order:
#   1. matrix       — the Matrix homeserver (continuwuity); everything depends on it
#   2. caddy        — the loopback HTTP edge on ${CADDY_BIND}:${CADDY_PORT}
#                     (the Cloudflare Tunnel terminates public TLS)
#   3. cloudflared  — the Cloudflare Tunnel that forwards public traffic to Caddy
#
# Then every installed app / extra service (the auth gateway, the admin panel, and
# each enabled app) is brought up too, re-supervised from the launch command its
# install step recorded in ${POCKET_STATE_DIR}/<name>.cmd. That makes this the ONE
# command that restores the entire stack — after a reboot, or just on a re-run —
# without duplicating any launch lines (it shares the recorded command with
# scripts/ops/restart.sh, so it never drifts from the install scripts).
#
# Each service runs INSIDE the Debian userland via `proot-distro login` (the admin
# panel runs Termux-native) and is kept alive by the lib's supervisor (respawns on
# crash, identity-checked pidfile).
#
# Idempotent: `supervise` no-ops if a service is already running. Pass --restart to
# stop then re-start every service (a brief ingress outage while cloudflared cycles).
#
# Run without options, this is a deliberate start: the one thing that ends a panic
# stop. --restart refuses during a panic, because the admin bot and MCP clients can
# ask for it. --auto is for unattended runs (watchdog, boot, backups) and leaves
# stopped what a panic stopped. None of them starts a service whose files a running
# backup is copying.
#
# A module whose switch in .env is off (ENABLE_X=false) is not started, and loses its
# address when Caddy starts. --restart also stops it; the other two never stop a
# running service.
#
# The Cloudflare Tunnel token is passed to cloudflared via the TUNNEL_TOKEN
# environment variable — NEVER on argv (it would otherwise show in /proc/*/cmdline).
#
# Generalized from a working deployment; review before running on a fresh phone.

set -euo pipefail
. "$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)/lib/common.sh"

# Only .env decides what is on: the panel and the MCP server can pass on old switches.
unset ${!ENABLE_@} EXOBOT_UI MCP_TRANSPORT
load_env
require_var DATA_DIR        "folder on your large volume / SD card"
require_var CF_TUNNEL_TOKEN  "the Cloudflare Tunnel token"
require_cmd proot-distro

RESTART=0 AUTO=0
case "${1:-}" in
  --restart) RESTART=1 ;;
  --auto)    AUTO=1 ;;
  "") ;;
  *) die "usage: start-stack.sh [--restart | --auto]" ;;
esac

state_writable || die "nothing was started: ${STATE_UNWRITABLE}"
if is_held _everything; then
  if [ "${AUTO}" -eq 1 ]; then say "a restore is running — starting nothing"; exit 0; fi
  die "a restore is running — wait for it to finish"
fi
if [ -s "${POCKET_STATE_DIR}/restore-unfinished" ]; then
  die "a restore was interrupted, so the system is not complete. Run the restore again (scripts/ops/restore.sh), or go back to the system from before: $(cat "${POCKET_STATE_DIR}/restore-unfinished")"
fi
if [ "${RESTART}" -eq 1 ]; then refuse_during_panic; fi
[ "${AUTO}" -eq 1 ] || panic_clear
[ -z "$(panic_mode)" ] || warn "$(panic_mode) panic is active — end it with: bash ${POCKET_ROOT}/scripts/start-stack.sh"

may_start() {
  if is_held "$1"; then say "leaving $1 stopped — a backup is copying its files"; return 1; fi
  ! panic_stops "$1"
}
# This script can run for minutes. A panic or a backup that begins in the meantime stops
# what has a pidfile, so look again once the service has one: one of the two sees the other.
start() {
  supervise "$@" || return 0
  may_start "$1" || POCKET_DRAIN_SECS=3 unsupervise "$1" || true
}

# ── Modules that are off ─────────────────────────────────────────────────────
CADDY_DIR="$(debian_rootfs)/etc/caddy"

# still_used NAME — rc 0 if Caddy sends traffic of something else through NAME: chat
# through a filter, an app's sign-in through the gateway, site forms to the panel.
# Without NAME that would answer with an error. Also rc 0 if the config can't be read.
still_used() {
  local target f files=("${CADDY_DIR}/Caddyfile")
  case "$1" in
    auth-gw)      target="forward_auth 127.0.0.1:${AUTHGW_PORT:-9095}" ;;
    user-filter)  target="reverse_proxy 127.0.0.1:${USER_FILTER_PORT:-8449}" ;;
    media-filter) target="reverse_proxy 127.0.0.1:${MEDIA_FILTER_PORT:-8450}" ;;
    adminweb)     target="reverse_proxy 127.0.0.1:${ADMINWEB_PORT:-9000}" ;;
    *) return 1 ;;
  esac
  [ -r "${files[0]}" ] || return 0
  for f in "${CADDY_DIR}"/apps/*.caddy; do
    [ ! -f "$f" ] || [ "$f" = "${CADDY_DIR}/apps/admin.caddy" ] || files+=("$f")
  done
  target="${target/#forward_auth /forward_auth (@[a-z]+ )?}"
  grep -Eqs "^[^#]*${target//./\\.}([^0-9]|\$)" "${files[@]}"
}

# Take away the address of every module that is off, and give it back when the module
# is on again. Files are renamed, never deleted, because owners edit them: Caddy only
# reads *.caddy, and only when it starts. Files that no installer wrote are left alone.
sync_vhosts() {
  local f name reason route back=()
  shopt -s nullglob
  for f in "${CADDY_DIR}"/apps/*.caddy; do
    name="$(basename "$f" .caddy)"
    reason="$(module_off "${name}")" || continue
    grep -Eq 'scripts/(apps|steps)/|docs/[A-Z_]+\.md|pocket-homeserver' "$f" || continue
    mv -f "$f" "$f.off" && say "unpublished ${name} (${reason})"
  done
  for f in "${CADDY_DIR}"/apps/*.caddy.off; do
    name="$(basename "$f" .caddy.off)"
    if module_off "${name}" >/dev/null; then continue; fi
    # The installer has written a newer one since.
    if [ -e "${f%.off}" ]; then mv -f "$f" "${f%.off}.old" || true; continue; fi
    if [[ "${name}" = byo-* ]]; then
      # The owner may have dropped this route from the list in the meantime.
      route=""
      for route in ${PROXY_ROUTES:-}; do [ "byo-${route%%=*}" != "${name}" ] || break; done
      [ "byo-${route%%=*}" = "${name}" ] || continue
    fi
    mv "$f" "${f%.off}" && back+=("${f%.off}") && say "published ${name} again"
  done
  shopt -u nullglob
  [ "${#back[@]}" -gt 0 ] || return 0
  if ! proot-distro login debian -- bash -lc 'caddy validate --config /etc/caddy/Caddyfile --adapter caddyfile' >/dev/null 2>&1; then
    warn "Caddy rejects its configuration with these addresses, so they stay off: ${back[*]##*/} — run their installers again"
    for f in "${back[@]}"; do mv -f "$f" "$f.off" || true; done
  fi
}

# Acquire a wake-lock so Android doesn't doze the long-running stack (best effort).
command -v termux-wake-lock >/dev/null 2>&1 && { termux-wake-lock 2>/dev/null || true; }

# ── Launch commands (each runs inside the userland) ──────────────────────────
# Matrix: CONDUIT_CONFIG points at the deployed conduwuit.toml. The server doesn't use
# the bound folder: it keeps uploads in /var/lib/conduwuit/db/media, in the userland.
matrix_cmd=(
  proot-distro login debian
  --bind "${DATA_DIR}/media:/var/lib/conduwuit/media"
  -- env CONDUIT_CONFIG=/etc/conduwuit/conduwuit.toml /opt/conduwuit/conduwuit
)

# Caddy: serve the deployed Caddyfile (loopback HTTP edge; the tunnel does TLS).
# Bind the host log dir in at /var/log/pocket so Caddy's JSON access log lands on
# the large volume (and the optional native honeypot watcher can tail it).
mkdir -p "${POCKET_LOG_DIR}"
caddy_cmd=(
  proot-distro login debian
  --bind "${POCKET_LOG_DIR}:/var/log/pocket"
  -- caddy run --config /etc/caddy/Caddyfile --adapter caddyfile
)

# cloudflared: keep the tunnel token OFF every argv (/proc/*/cmdline). Stage it
# in a 0600 file inside the userland and read it via a small launcher, so neither
# the supervisor, proot-distro, nor cloudflared expose it on the command line.
# (The token still lives in the launcher's ENVIRON, readable only by the same
# user.) This mirrors the reference deployment's file-based token handling.
stage_cloudflared() {
  proot-distro login debian -- bash -lc '
    mkdir -p /etc/cloudflared && chmod 700 /etc/cloudflared
    cat > /etc/cloudflared/token && chmod 600 /etc/cloudflared/token
    cat > /usr/local/bin/pocket-cloudflared.sh <<"LAUNCH"
#!/bin/bash
export TUNNEL_TOKEN="$(cat /etc/cloudflared/token)"
exec /usr/local/bin/cloudflared tunnel --no-autoupdate --protocol http2 run
LAUNCH
    chmod 700 /usr/local/bin/pocket-cloudflared.sh
  ' <<<"${CF_TUNNEL_TOKEN}"
}
cloudflared_cmd=( proot-distro login debian -- /usr/local/bin/pocket-cloudflared.sh )

# ── --restart: stop everything first ─────────────────────────────────────────
# The panel, the bot and the MCP server run --restart as their own child, in the process
# group that stopping them would kill. Whichever one asked keeps running.
if [ "${RESTART}" -eq 1 ]; then
  say "== stopping the stack =="
  names=(cloudflared caddy matrix backup-daemon)
  shopt -s nullglob
  for cmdfile in "${POCKET_STATE_DIR}"/*.cmd; do
    name="$(basename "${cmdfile}" .cmd)"
    case " ${names[*]} " in *" ${name} "*) continue ;; esac
    # Only what the loop below starts again: not the lazy exobot-ui, unless it is off.
    if [ ! -s "${cmdfile}" ] || is_held "${name}" || started_by "${name}"; then continue; fi
    if [ "${name}" = "exobot-ui" ] && ! module_off "${name}" >/dev/null; then continue; fi
    names+=("${name}")
  done
  shopt -u nullglob
  unsupervise "${names[@]}" || true
fi

# ── Start in dependency order (supervise no-ops if already running) ──────────
say "== starting core stack =="
if may_start matrix; then start matrix -- "${matrix_cmd[@]}"; fi
if may_start caddy; then
  _supervisor_alive "${POCKET_STATE_DIR}/caddy.pid" caddy || sync_vhosts
  start caddy -- "${caddy_cmd[@]}"
fi
if may_start cloudflared; then
  say "staging cloudflared token (0600, kept off argv)"
  stage_cloudflared || die "failed to stage the cloudflared token in the userland"
  if may_start cloudflared; then start cloudflared -- "${cloudflared_cmd[@]}"; fi
fi

# ── Scheduled backup daemon (opt-in; flag-gated, NOT .cmd-driven) ─────────────
# Controlled by ENABLE_BACKUP_DAEMON, not by a lingering .cmd, so it is supervised
# here explicitly and skipped by the *.cmd glob below. Started after core (a
# snapshot stops/starts the homeserver, so core should be up first).
if [ "${ENABLE_BACKUP_DAEMON:-false}" = "true" ] && may_start backup-daemon; then
  say "== starting scheduled backup daemon =="
  start backup-daemon -- bash "${POCKET_ROOT}/scripts/ops/backup-daemon.sh"
fi

# ── Bring up every installed app / extra service ─────────────────────────────
# Re-supervise anything that recorded a launch command at install time
# (${POCKET_STATE_DIR}/<name>.cmd — written by `supervise` in lib/common.sh),
# skipping the core services we just handled. supervise() is idempotent, so this
# is a no-op for anything already running and a respawn for anything that's down
# (e.g. after a reboot). New installs add their .cmd, so they get picked up here
# on the next bring-up automatically.
say "== bringing up installed apps =="
extras=0
shopt -s nullglob
for cmdfile in "${POCKET_STATE_DIR}"/*.cmd; do
  name="$(basename "${cmdfile}" .cmd)"
  # Skip core (handled above) AND exobot-ui: the heavy Gradio UI is lazily
  # started + idle-stopped by exobot-waker, so pinning it up here on every
  # bring-up would defeat its on-demand design. The waker itself stays .cmd-driven.
  # A UI that is switched off is stopped like everything else.
  case " matrix caddy cloudflared backup-daemon " in *" ${name} "*) continue ;; esac
  mapfile -t _cmd < "${cmdfile}"
  [ "${#_cmd[@]}" -gt 0 ] || { warn "empty launch command for '${name}' (${cmdfile}) — skipping"; continue; }
  off="$(module_off "${name}" || true)"
  if [ "${name}" = "exobot-ui" ] && [ -z "${off}" ]; then continue; fi
  if [ -n "${off}" ] && still_used "${name}"; then
    warn "${name} is off (${off}), but Caddy still sends traffic through it — leaving it on; see 'Disable' in docs/APPS.md"
    off=""
  fi
  if [ -z "${off}" ] && ! may_start "${name}"; then extras=1; continue; fi
  if [ "${RESTART}" -eq 1 ] && started_by "${name}"; then
    say "leaving ${name} running — this restart was started from it"; extras=1; continue
  fi
  if [ -n "${off}" ]; then
    extras=1
    if _supervisor_alive "${POCKET_STATE_DIR}/${name}.pid" "${name}"; then
      say "${name} is off (${off}) but still running — stop it with: bash ${POCKET_ROOT}/scripts/start-stack.sh --restart"
    else
      rm -f "${POCKET_STATE_DIR}/${name}.pid"     # otherwise the status below calls it DOWN
      say "${name} is off (${off}) — not starting it"
    fi
    continue
  fi
  for var in $(module_switches "${name}"); do
    [ -n "${!var:-}" ] || [ "${var}" = "ENABLE_ADMIN" ] \
      || warn "${var} is not set in .env, so ${name} starts — set it to true, or to false to turn it off"
  done
  start "${name}" -- "${_cmd[@]}"
  extras=1
done
shopt -u nullglob
[ "${extras}" -eq 0 ] && say "(no apps installed yet — enable some in .env and run scripts/install.sh)"

# ── Final status ─────────────────────────────────────────────────────────────
echo
say "== stack status =="
shopt -s nullglob
for pidfile in "${POCKET_STATE_DIR}"/*.pid; do
  name="$(basename "${pidfile}" .pid)"
  pid="$(cat "${pidfile}" 2>/dev/null || true)"
  if [ -n "${pid}" ] && kill -0 "${pid}" 2>/dev/null; then
    printf '  %-16s : RUNNING (pid %s)\n' "${name}" "${pid}"
  else
    printf '  %-16s : DOWN\n' "${name}"
  fi
done
shopt -u nullglob

echo
ok "stack start complete (logs under ${POCKET_LOG_DIR})"
