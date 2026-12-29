#!/usr/bin/env bash
#
# ops/panic-soft.sh — SOFT kill switch: cut public access, keep everything local.
#
# Stops ONLY the Cloudflare Tunnel (cloudflared), so nothing is reachable from the
# internet any more. Matrix, Caddy, the apps, and the admin panel all keep running
# on loopback, so you can still administer the box locally (or over an ssh -L
# tunnel) and investigate. Fully reversible.
#
# Recover with:  bash scripts/start-stack.sh     (re-starts the tunnel)
#
# Generalized from a working deployment; review before running on a fresh phone.

set -euo pipefail
. "$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)/lib/common.sh"

load_env

# The list of what runs is in DATA_DIR. Without it nothing can be stopped from here, and "done" would be wrong.
if data_dir_wrong; then die "NOTHING was stopped. To stop everything now, restart the phone: nothing starts without the data folder. ${DATA_DIR_WRONG}"; fi

warn "SOFT PANIC: stopping the Cloudflare Tunnel — public access goes OFF"
panic_set soft || true  # first, so a watchdog tick can't start it again
# cloudflared would go on with open requests for up to 30 s. The page that asked for the
# panic can be one of them, so it gets a moment.
POCKET_DRAIN_SECS=3 unsupervise cloudflared || true
panic_set soft || warn "${PANIC_UNRECORDED}"

ok "SOFT PANIC done — the box is no longer reachable from the internet."
say "It stays off, across reboots too, until you start the stack yourself:"
say "  bash ${POCKET_ROOT}/scripts/start-stack.sh"
