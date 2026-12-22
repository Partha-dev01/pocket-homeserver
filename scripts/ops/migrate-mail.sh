#!/usr/bin/env bash
#
# ops/migrate-mail.sh — move the mail store from the large volume to internal storage.
#
# Up to v1.1.0 Maddy's databases and messages were in ${DATA_DIR}/mail/maddy-state.
# The drain and webmail now open them next to the server, and SQLite needs file locks
# for that, which an exFAT card does not have.
#
# steps/85-install-email.sh runs this; it does nothing once the store has moved. It may
# be interrupted at any point and run again. The store in use is the one that Maddy's
# recorded launch command names, and that switches last, in one step. Nothing is
# deleted: the old store stays where it was.

set -euo pipefail
. "$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)/lib/common.sh"
. "${POCKET_ROOT}/scripts/lib/backup.sh"

load_env
require_var DATA_DIR "folder on your large volume / SD card"

OLD="${DATA_DIR}/mail/maddy-state"
NEW="${HOME}/.pocket/maddy"
PART="${NEW}.partial"
TARGET=/opt/maddy/state
CMD="${POCKET_STATE_DIR}/maddy.cmd"

has_files() { [ -n "$(ls -A "$1" 2>/dev/null)" ]; }
listing()   { (cd "$1" && find . -type f -printf '%s %p\n' | LC_ALL=C sort); }

assert_ext4 "${NEW}" "the mail store"
in_use="$(sed -n "s|:${TARGET}\$||p" "${CMD}" 2>/dev/null | head -n1 || true)"

if [ "${in_use}" = "${NEW}" ]; then exit 0; fi
if [ -z "${in_use}" ] && { has_files "${NEW}" || ! has_files "${OLD}"; }; then exit 0; fi
has_files "${OLD}" || die "the mail store is not at ${OLD} — is the card mounted? Nothing was changed"

need="$(du -sk "${OLD}" | awk '{print $1}')"
free="$(df -Pk "$(dirname "${NEW}")" | awk 'NR==2 {print $4}')"
[ "${free}" -gt "$((need + 200000))" ] \
  || die "the mail needs $((need / 1024)) MB on internal storage and only $((free / 1024)) MB are free — free some space and run this again"

# Maddy and the drain stay stopped while the files are copied, and start again when this
# script ends, whichever store is in use by then.
trap 'start_stopped_apps || true' EXIT
stop_app maddy
if pgrep -f '\./maddy run' >/dev/null 2>&1; then die "Maddy is still running — stop it and run this again"; fi

say "moving the mail store to ${NEW} ($((need / 1024)) MB)"
umask 077
rm -rf "${PART}"
cp -R --preserve=timestamps "${OLD}" "${PART}" || die "copying the mail failed — the store at ${OLD} stays in use"
[ "$(listing "${OLD}")" = "$(listing "${PART}")" ] || die "the copy is incomplete — the store at ${OLD} stays in use"
chmod -R go= "${PART}"
sync

# A store that is already there is older than the one in use: somebody went back to
# v1.1.0 for a while.
if [ -e "${NEW}" ]; then
  if has_files "${NEW}"; then mv "${NEW}" "${NEW}.replaced-$(date -u +%Y%m%dT%H%M%SZ)"; else rmdir "${NEW}"; fi
fi
if [ -f "${CMD}" ]; then
  while IFS= read -r line; do
    [ "${line}" != "${in_use}:${TARGET}" ] || line="${NEW}:${TARGET}"
    printf '%s\n' "${line}"
  done < "${CMD}" > "${CMD}.new"
fi
mv "${PART}" "${NEW}"
[ ! -f "${CMD}" ] || mv -f "${CMD}.new" "${CMD}"
ok "mail store moved to ${NEW}. The old one is still at ${OLD} — delete it once you have seen your mail"
