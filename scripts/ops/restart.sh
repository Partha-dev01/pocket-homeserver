#!/usr/bin/env bash
#
# ops/restart.sh <service> — restart a single supervised service.
#
# Used by the web admin panel's per-service "restart" buttons (and handy by hand).
# It re-supervises the service from the launch command the supervisor recorded at
# start time (${POCKET_STATE_DIR}/<service>.cmd — written by `supervise` in
# lib/common.sh), so there is ONE source of truth for each service's launch line
# and this script never drifts from the install scripts.
#
# Known services: matrix, caddy, cloudflared, auth-gw, adminweb, backup-daemon,
# honeypot-watcher, user-filter, media-filter, and any enabled app (linkding,
# linkding-tasks, pingvin, freshrss, freshrss-refresh, searxng, memos, vikunja,
# gatus, wallabag, radicale, trilium, vaultwarden, navidrome, kavita,
# audiobookshelf, forgejo, adguard, tailscaled). A service that has
# never been started has no recorded command; this script then points you at the
# step/app script that first brings it up.
#
# Generalized from a working deployment; review before running on a fresh phone.

set -euo pipefail
. "$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)/lib/common.sh"

load_env

svc="${1:-}"
[ -n "$svc" ] || die "usage: ops/restart.sh <service>   (e.g. matrix, caddy, cloudflared, auth-gw, adminweb, linkding, …)"

if is_held "$svc" || is_held _everything; then
  die "'$svc' is stopped while a backup or restore uses its files — it starts again when that finishes"
fi
# A restart must not bring back what a panic stopped.
if panic_stops "$svc"; then refuse_during_panic; fi
[ "$svc" = "adminweb" ] || refuse_half_system
if data_dir_wrong; then die "'$svc' was not restarted: ${DATA_DIR_WRONG}"; fi

# Started by the very service it restarts (the MCP server can do that), this script would
# end with it. Go on in a session of its own; nobody reads the output any more.
if started_by "$svc" && command -v setsid >/dev/null 2>&1; then
  exec setsid bash "$0" "$svc" >>"${POCKET_LOG_DIR}/${svc}.log" 2>&1
fi

cmdfile="${POCKET_STATE_DIR}/${svc}.cmd"

if [ -f "$cmdfile" ]; then
  mapfile -t _cmd < "$cmdfile"
  [ "${#_cmd[@]}" -gt 0 ] || die "recorded launch command for '$svc' is empty ($cmdfile)"
  state_writable || die "'$svc' was not restarted: ${STATE_UNWRITABLE}"
  say "restarting '$svc'"
  unsupervise "$svc" || true
  # Stopping can take half a minute, and a panic may have come in that time.
  if panic_stops "$svc"; then refuse_during_panic; fi
  supervise "$svc" -- "${_cmd[@]}"
  if panic_stops "$svc"; then POCKET_DRAIN_SECS=3 unsupervise "$svc" || true; refuse_during_panic; fi
  ok "restart issued for '$svc'"
  exit 0
fi

# No recorded command — the service was never supervised on this host. Steer the
# operator to the script that first starts it (which records the command).
case "$svc" in
  matrix|caddy|cloudflared)
    die "'$svc' has no recorded launch command yet — start the core stack first: bash ${POCKET_ROOT}/scripts/start-stack.sh" ;;
  auth-gw)
    die "'auth-gw' has no recorded launch command yet — run: bash ${POCKET_ROOT}/scripts/steps/60-install-auth-gw.sh (needs ENABLE_AUTH_GATEWAY=true)" ;;
  adminweb)
    die "'adminweb' has no recorded launch command yet — run: bash ${POCKET_ROOT}/scripts/steps/70-install-admin.sh" ;;
  user-filter|media-filter)
    die "'$svc' has no recorded launch command yet — run: bash ${POCKET_ROOT}/scripts/steps/78-install-filters.sh (needs ENABLE_USER_FILTER or ENABLE_MEDIA_FILTER=true)" ;;
  maddy|mail-drain)
    die "'$svc' has no recorded launch command yet — run: bash ${POCKET_ROOT}/scripts/steps/85-install-email.sh (needs ENABLE_EMAIL=true)" ;;
  snappymail-fpm)
    die "'snappymail-fpm' has no recorded launch command yet — run: bash ${POCKET_ROOT}/scripts/steps/86-install-webmail.sh (needs ENABLE_EMAIL=true)" ;;
  *)
    die "'$svc' has no recorded launch command yet — run its install script (scripts/apps/${svc%-*}.sh) or scripts/install.sh first" ;;
esac
