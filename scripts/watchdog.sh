#!/usr/bin/env bash
#
# watchdog.sh — self-healing stack watchdog.
#
# WHY: every service runs under a supervisor (a detached `while true` respawn
# loop) that only respawns its CHILD. If Android's low-memory killer reaps the
# SUPERVISOR itself — which can happen WITHOUT a reboot — nothing brings it back
# until the next boot. This watchdog closes that gap: it re-runs the IDEMPOTENT
# full-stack bring-up (start-stack.sh), which skips every live service and
# respawns only the dead ones (no running service is bounced, so no periodic
# downtime).
#
# HOW IT'S RUN: registered with Android's JobScheduler by
# scripts/steps/75-install-boot.sh (~15 min period, persisted). JobScheduler is
# owned by the OS, so this fires even if the whole Termux app was killed, and
# survives reboots. The Termux:Boot launcher remains the deterministic boot path;
# this is the belt-and-suspenders heal loop on top of it.
#
# After that it runs ops/alerts.sh, which can report what is wrong with the phone or the
# server and send a heartbeat.
#
# Output: the full start-stack run is OVERWRITTEN into watchdog-last.log (so it
# never grows); a one-line timestamped summary is appended to watchdog.log (kept
# bounded to the last 500 lines). If the card can't take them, they are in ~/.pocket/health.
#
# Usage: bash scripts/watchdog.sh   (normally JobScheduler-invoked)

set -uo pipefail
. "$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)/lib/common.sh"

load_env

# The logs are on the card, and bash doesn't start a command whose log it can't open. If the card is gone or
# read-only, the phone's own storage takes them: the message about it is what matters then.
can_write() { ( : >> "$1" ) 2>/dev/null; }
LOG_DIR="${POCKET_LOG_DIR}"
if [ -d "${DATA_DIR:-}" ]; then mkdir -p "${LOG_DIR}" 2>/dev/null || true; fi      # DATA_DIR itself is not made here
if ! can_write "${LOG_DIR}/watchdog.log"; then
  LOG_DIR="$HOME/.pocket/health"
  mkdir -p "${LOG_DIR}" 2>/dev/null || true
fi
LOG="${LOG_DIR}/watchdog.log" LAST="${LOG_DIR}/watchdog-last.log"
can_write "$LOG" || LOG=/dev/null
can_write "$LAST" || LAST=/dev/null

# Re-assert the wake lock every tick — if Android dropped it, this pulls Termux
# back out of the doze that lets it kill our supervisors (best effort).
command -v termux-wake-lock >/dev/null 2>&1 && { termux-wake-lock 2>/dev/null || true; }

echo "$(date -u +%FT%TZ) [watchdog] tick — running start-stack (idempotent)" >> "$LOG"
# Without DATA_DIR nothing is started: start-stack.sh would make an empty one where it can, and start
# everything a second time, because it finds no pidfiles there.
if [ -n "${DATA_DIR:-}" ] && [ ! -d "${DATA_DIR}" ] && [ ! -d "${POCKET_STATE_DIR}" ]; then
  echo "[x] nothing was started: DATA_DIR (${DATA_DIR}) is not there. Is the memory card loose, or was the folder moved?" > "$LAST"
  rc=1
else
  bash "${POCKET_ROOT}/scripts/start-stack.sh" --auto > "$LAST" 2>&1
  rc=$?
fi

# Compact summary: which services start-stack's status section reported DOWN
# (the ones the watchdog just tried to revive this tick).
downs="$(grep -E ': DOWN$' "$LAST" 2>/dev/null | sed 's/^[[:space:]]*//' | tr '\n' ';')"
echo "$(date -u +%FT%TZ) [watchdog] done rc=${rc} downs=[${downs}]" >> "$LOG"

# Alerts and heartbeat, after the attempt to repair: only what is still wrong is reported.
# It does nothing unless .env turns it on (docs/ALERTS.md).
timeout -k 10 300 bash "${POCKET_ROOT}/scripts/ops/alerts.sh" check >> "$LOG" 2>&1

# Keep watchdog.log bounded.
[ -f "$LOG" ] || exit 0
tail -n 500 "$LOG" > "$LOG.tmp" 2>/dev/null && mv -f "$LOG.tmp" "$LOG" || true
