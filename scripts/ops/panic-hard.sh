#!/usr/bin/env bash
#
# ops/panic-hard.sh — HARD kill switch: take the whole stack offline.
#
# Stops cloudflared FIRST (cut public access), then every other supervised
# service (Caddy, Matrix, the auth gateway, and all apps) — EXCEPT the admin panel
# itself, which is preserved so you can still reach the box on loopback / over an
# ssh -L tunnel and recover. Discovered generically from the supervisor pidfiles,
# so it stops whatever is actually running.
#
# Recover with:  bash scripts/start-stack.sh   (restores the whole stack — core
#                AND every installed app, re-supervised from their recorded
#                launch commands)
#
# Generalized from a working deployment; review before running on a fresh phone.

set -euo pipefail
. "$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)/lib/common.sh"

load_env

# Services we must NOT stop — the recovery surface.
PRESERVE="adminweb"

# The list of what runs is in DATA_DIR. Without it nothing can be stopped from here, and "done" would be wrong.
if data_dir_wrong; then die "NOTHING was stopped. To stop everything now, restart the phone: nothing starts without the data folder. ${DATA_DIR_WRONG}"; fi

warn "HARD PANIC: taking the whole stack offline (admin panel preserved for recovery)"

# 1) Record it, so a watchdog tick can't start things again, then cut public ingress.
panic_set hard || true
export POCKET_DRAIN_SECS=3      # open connections too, but let the page that asked for this arrive
unsupervise cloudflared || true

# 2) Stop everything else still supervised, except the preserved set + cloudflared.
names=()
shopt -s nullglob
for pidfile in "${POCKET_STATE_DIR}"/*.pid; do
  name="$(basename "${pidfile}" .pid)"
  case " ${PRESERVE} cloudflared " in
    *" ${name} "*) continue ;;
  esac
  names+=("${name}")
done
shopt -u nullglob
unsupervise "${names[@]}" || true
panic_set hard || warn "${PANIC_UNRECORDED}"

ok "HARD PANIC done — only the admin panel survives (loopback), and it stays that way across reboots."
say "Recover the whole stack (core + every installed app) with:"
say "  bash ${POCKET_ROOT}/scripts/start-stack.sh"
