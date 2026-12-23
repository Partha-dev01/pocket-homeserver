#!/usr/bin/env bash
#
# install.sh — bring up pocket-homeserver from .env (resumable + idempotent).
#
# Usage:
#   scripts/install.sh            # run the install/bring-up plan (resumes)
#   scripts/install.sh --status   # show what's installed + what's running
#   scripts/install.sh --check    # validate config + print the plan, run nothing
#   scripts/install.sh --force     # an update: redo every step, then restart everything
#   scripts/install.sh --reset     # forget what is installed, for example on another phone
#   scripts/install.sh --new-data-dir   # DATA_DIR is a new, empty folder, and that is meant so
#
# Persistence: each step that finishes successfully is recorded with a marker file
# under ${POCKET_STATE_DIR}. On the next run a recorded step is SKIPPED, so re-runs
# are fast and an interrupted install resumes exactly where it stopped — you can
# run this again and again from Termux. --force forgets the markers first, so a run after
# an interrupted --force goes on in the same way. Two steps always run regardless (they are
# cheap and idempotent): `render-config` (regenerates configs from .env) and
# `start` (brings the whole stack up). If you change .env — a new domain, ports, or
# an app's settings — re-run with --force so the install steps pick the change up.
#
# App steps run only when their ENABLE_<APP> flag is true. A step that isn't
# present yet is reported and skipped, so the framework can land incrementally.

set -euo pipefail
HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
. "$HERE/lib/common.sh"
. "$HERE/lib/registration.sh"

CHECK=0 STATUS=0 FORCE=0 RESET=0 NEW_DATA_DIR=0
case "${1:-}" in
  --check)  CHECK=1 ;;
  --status) STATUS=1 ;;
  --force)  FORCE=1 ;;
  --reset)  RESET=1 ;;
  --new-data-dir) NEW_DATA_DIR=1 ;;
  "") ;;
  *) die "usage: install.sh [--status | --check | --force | --reset | --new-data-dir]" ;;
esac

load_env

# ── Step plan ─────────────────────────────────────────────────────────────────
# Ordered core PROVISION plan: "label:relative-script-path". These install and
# configure components but do NOT start the long-running stack — that happens
# last (start-stack.sh below), AFTER every enabled app has dropped its Caddy
# vhost, so the edge comes up already aware of all the apps.
core_steps=(
  "prereqs:steps/00-prereqs.sh"
  "userland:steps/10-install-userland.sh"
  "cloudflared:steps/20-install-cloudflared.sh"
  "render-config:render-config.sh"      # before the two that deploy what it writes
  "caddy:steps/30-install-caddy.sh"
  "matrix:steps/40-install-matrix.sh"
  "element:steps/50-install-element.sh"
  "auth-gateway:steps/60-install-auth-gw.sh"
  "admin:steps/70-install-admin.sh"
  "boot:steps/75-install-boot.sh"
  "honeypot:steps/77-install-honeypot.sh"
  "filters:steps/78-install-filters.sh"
  "cloud-bots:steps/80-install-cloud-bots.sh"
  "exobot:steps/81-install-exobot.sh"
  "stickers:steps/82-install-stickers.sh"
  "adminbot:steps/83-install-adminbot.sh"
  "landing:steps/84-install-landing.sh"
  "email:steps/85-install-email.sh"
  "webmail:steps/86-install-webmail.sh"
  "mcp:steps/87-install-mcp.sh"
  "metrics:steps/88-install-metrics.sh"
  "syncthing:steps/89-install-syncthing.sh"
  "tailscale:steps/90-install-tailscale.sh"
  "assistant:steps/91-install-assistant.sh"
)

# Optional apps, in install order, each gated by ENABLE_<APP>.
# DUFS and FILEBROWSER both serve files.${DOMAIN} and are MUTUALLY EXCLUSIVE —
# each script dies fail-closed if the other is also enabled.
app_order=(LINKDING PINGVIN FRESHRSS MEMOS VIKUNJA SEARXNG ITTOOLS GATUS SITES DUFS FILEBROWSER WALLABAG RADICALE TRILIUM VAULTWARDEN NAVIDROME KAVITA AUDIOBOOKSHELF FORGEJO ADGUARD PROXY_ROUTES)
declare -A app_step=(
  [LINKDING]="apps/linkding.sh"
  [PINGVIN]="apps/pingvin.sh"
  [FRESHRSS]="apps/freshrss.sh"
  [MEMOS]="apps/memos.sh"
  [VIKUNJA]="apps/vikunja.sh"
  [SEARXNG]="apps/searxng.sh"
  [ITTOOLS]="apps/ittools.sh"
  [GATUS]="apps/gatus.sh"
  [SITES]="apps/sites.sh"
  [DUFS]="apps/dufs.sh"
  [FILEBROWSER]="apps/filebrowser.sh"
  [WALLABAG]="apps/wallabag.sh"
  [RADICALE]="apps/radicale.sh"
  [TRILIUM]="apps/trilium.sh"
  [VAULTWARDEN]="apps/vaultwarden.sh"
  [NAVIDROME]="apps/navidrome.sh"
  [KAVITA]="apps/kavita.sh"
  [AUDIOBOOKSHELF]="apps/audiobookshelf.sh"
  [FORGEJO]="apps/forgejo.sh"
  [ADGUARD]="apps/adguard.sh"
  [PROXY_ROUTES]="apps/proxy-routes.sh"
)

# ── Persistence helpers ───────────────────────────────────────────────────────
# A marker key derived from the step label, sanitized to characters that are
# legal in a filename on every filesystem we run on — the SD card is often exFAT,
# which forbids ':' and '/', and labels like "app:linkding" contain a colon.
step_key() { printf 'step-%s' "${1//[^A-Za-z0-9_.-]/-}"; }
# Steps that must run on EVERY invocation (cheap + idempotent): config rendering
# (so .env changes to the core config take effect) and the stack bring-up.
is_always() { case "$1" in render-config|start) return 0 ;; *) return 1 ;; esac; }

# ── --reset: forget what's done ───────────────────────────────────────────────
# Also what steps do only once (run_once), such as installing Caddy: on another phone with
# the old card, none of it is there.
if [ "$RESET" -eq 1 ]; then
  n=0
  shopt -s nullglob
  for f in "$POCKET_STATE_DIR"/*.done; do rm -f "$f"; n=$((n + 1)); done
  shopt -u nullglob
  ok "cleared $n marker(s) under $POCKET_STATE_DIR — the next install will run every step"
  exit 0
fi

# ── --status: what's installed + what's running ───────────────────────────────
if [ "$STATUS" -eq 1 ]; then
  echo "pocket-homeserver — status for ${DOMAIN:-<no domain set>}"
  echo
  echo "  install steps:"
  status_step() {  # status_step label relpath
    local label="$1" rel="$2" path="$HERE/$2" key state
    key="$(step_key "$label")"
    if [ ! -f "$path" ]; then state="absent "
    elif is_always "$label"; then state="always "
    elif is_done "$key"; then state="done   "
    else state="pending"; fi
    printf '    [%s] %-14s %s\n' "$state" "$label" "$rel"
  }
  for entry in "${core_steps[@]}"; do status_step "${entry%%:*}" "${entry#*:}"; done
  for app in "${app_order[@]}"; do
    flag="ENABLE_${app}"
    [ "${!flag:-false}" = "true" ] && status_step "app:${app,,}" "${app_step[$app]}"
  done
  status_step "start" "start-stack.sh"
  echo
  echo "  services (supervisor pidfiles in ${POCKET_STATE_DIR}):"
  shopt -s nullglob
  any=0
  for pidfile in "${POCKET_STATE_DIR}"/*.pid; do
    any=1
    name="$(basename "${pidfile}" .pid)"
    pid="$(cat "${pidfile}" 2>/dev/null || true)"
    if [ -n "${pid}" ] && kill -0 "${pid}" 2>/dev/null; then
      printf '    %-16s RUNNING (pid %s)\n' "${name}" "${pid}"
    else
      printf '    %-16s DOWN\n' "${name}"
    fi
  done
  shopt -u nullglob
  [ "${any}" -eq 0 ] && echo "    (nothing supervised yet — run scripts/install.sh)"
  echo
  exit 0
fi

# Required before anything runs.
require_var DOMAIN          "your apex domain (DNS on Cloudflare)"
require_var DATA_DIR        "folder on your large volume / SD card"
require_var CF_TUNNEL_TOKEN "the Cloudflare Tunnel token"
require_var ADMIN_PASSWORD  "the admin panel password"

# ── DATA_DIR: missing or empty although this phone has a server ───────────────
if data_dir_wrong; then
  [ "$CHECK" -eq 0 ] || { warn "${DATA_DIR_WRONG}"; NEW_DATA_DIR=1; }
  [ "$NEW_DATA_DIR" -eq 1 ] || die "nothing was done: ${DATA_DIR_WRONG}"
  # The pidfiles of what still runs were in the old folder. It would all be started a second time.
  [ "$CHECK" -eq 1 ] || [ -z "$(running_supervisors)" ] \
    || die "nothing was done: the server still runs with the old folder. Restart the phone, then run this again"
fi
# The steps ask the same question, and until the first of them is done nothing else is in the new folder.
if [ "$CHECK" -eq 0 ] && [ "$NEW_DATA_DIR" -eq 1 ]; then mark_done data-dir || die "cannot write to ${DATA_DIR} — is the memory card there?"; fi

run_step() {   # run_step label relpath
  local label="$1" rel="$2" path="$HERE/$2" key rc
  key="$(step_key "$label")"
  if [ ! -f "$path" ]; then
    warn "step not present yet: $label ($rel) — skipping"
    return 0
  fi
  if [ "$CHECK" -eq 1 ]; then
    if is_always "$label"; then say "would run (always): $label ($rel)"
    elif [ "$FORCE" -eq 0 ] && is_done "$key"; then say "would skip (already done): $label ($rel)"
    else say "would run: $label ($rel)"; fi
    return 0
  fi
  if [ "$FORCE" -eq 0 ] && ! is_always "$label" && is_done "$key"; then
    ok "skip (already done): $label  —  re-run with --force to redo it"
    return 0
  fi
  say "=== $label ==="
  bash "$path" || { rc=$?; warn "the step $label stopped, the reason is above. This goes on from there: bash $HERE/install.sh"; exit "$rc"; }
  is_always "$label" || mark_done "$key"   # only reached if the step succeeded (set -e)
}

# ── An update, maybe one that was interrupted ─────────────────────────────────
# Until everything was restarted, the old versions still run. This file says so to the next run.
UNFINISHED="$POCKET_STATE_DIR/update-unfinished"
UPDATE=0
if [ "$CHECK" -eq 0 ] && { [ "$FORCE" -eq 1 ] || [ -e "$UNFINISHED" ]; }; then UPDATE=1; fi

if say_in_use_but_off && [ "$UPDATE" -eq 1 ]; then
  die "nothing was done yet: an update restarts everything at its end, and that would stop them"
fi
refuse_half_system

if [ "$UPDATE" -eq 1 ] && [ "$FORCE" -eq 1 ]; then
  mkdir -p "$POCKET_STATE_DIR"
  : > "$UNFINISHED"
  rm -f "$POCKET_STATE_DIR"/step-*.done
elif [ "$UPDATE" -eq 1 ]; then
  say "the last update was interrupted — going on with the steps it did not finish"
fi

say "pocket-homeserver install plan for ${DOMAIN}  (check=$CHECK force=$FORCE)"
for entry in "${core_steps[@]}"; do
  run_step "${entry%%:*}" "${entry#*:}"
done
for app in "${app_order[@]}"; do
  flag="ENABLE_${app}"
  if [ "${!flag:-false}" = "true" ]; then
    run_step "app:${app,,}" "${app_step[$app]}"
  fi
done

# Start the stack LAST: by now every enabled app has installed its backend and
# written its vhost into /etc/caddy/apps, so Caddy loads them all on first start.
# start-stack.sh re-supervises core + every installed app, so this also restores
# the whole stack on a plain re-run (e.g. after a reboot).
# After an update it restarts everything: what runs would otherwise be the old versions and
# settings until the next reboot.
if [ "$UPDATE" -eq 1 ]; then
  say "=== restart ==="
  panic_clear          # like every deliberate start
  bash "$HERE/start-stack.sh" --restart
  rm -f "$UNFINISHED"
else
  run_step "start" "start-stack.sh"
fi

# Optional Matrix bootstrap — runs AFTER the stack is up, because it needs the
# homeserver reachable. Deliberately NOT a core_step: it self-gates on
# ENABLE_BOOTSTRAP, is idempotent, and is fail-soft here, so that a server that is
# still starting just warns instead of aborting the install. See docs/BOOTSTRAP.md.
if [ "$CHECK" -eq 0 ] && [ "${ENABLE_BOOTSTRAP:-false}" = "true" ] && [ -f "$HERE/steps/79-install-bootstrap.sh" ]; then
  say "=== bootstrap (optional) ==="
  bash "$HERE/steps/79-install-bootstrap.sh" \
    || warn "Matrix bootstrap did not complete — the rest of the stack is up. Try again with: bash scripts/steps/79-install-bootstrap.sh"
fi

ok "install plan complete (check=$CHECK force=$FORCE)"
if [ "$CHECK" -eq 0 ] && [ ! -s "${DATA_DIR}/secrets/admin-credentials.env" ]; then
  say "NEXT: your chat account, the administrator's: bash scripts/bootstrap/create-admin.sh"
  say "      (If you have one already, the same command connects it, for invites and the Users page.)"
fi
# A re-run leaves registration as you set it, so say so while it is open.
if [ "$CHECK" -eq 0 ] && [ "$(registration_state 2>/dev/null || true)" = "open" ]; then
  warn "Matrix registration is OPEN: anyone who has the token can create an account."
  warn "Close it when your accounts exist: bash scripts/ops/close-registration.sh"
fi
# Note: keep this as an `if` (not `cond && cmd`) so the script always exits 0 on a
# successful run — `--check` must return success for CI's smoke gate.
if [ "$CHECK" -eq 0 ]; then
  say "tip: 'scripts/install.sh --status' shows what's installed and running."
fi

# Advisory: a read-only health + preflight pass at the end of a real run. Never
# fatal — it only reports; address any FAIL items it prints. Skipped for --check.
if [ "$CHECK" -eq 0 ] && [ -f "$HERE/ops/doctor.sh" ]; then
  echo
  say "running doctor (read-only health check)…"
  bash "$HERE/ops/doctor.sh" || true
fi
