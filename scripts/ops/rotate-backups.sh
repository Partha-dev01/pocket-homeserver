#!/usr/bin/env bash
#
# ops/rotate-backups.sh — prune old snapshots to the configured retention.
#
# Keeps the newest ${BACKUP_KEEP_DB} DB snapshots and ${BACKUP_KEEP_ROOTFS} rootfs
# snapshots (defaults 3 / 4 from common.sh). Removes each pruned archive together
# with its integrity + encryption sidecars (.sha256 / .age / .age.sha256) so
# opt-in encryption never lingers past the retention window.
#
# An app's archive is only deleted if one of the newer ones that stay has the app's data in it, or
# as many older ones are left. One with a file called ARCHIVE.keep beside it always stays, and one
# that a version up to 1.3.0 called damaged is looked at once more before it goes. See
# "What an archive holds" in lib/backup.sh. Files with a name of your own are not touched.
#
# Called automatically at the end of backup-db.sh / backup-all.sh, and exposed as
# its own admin-panel action. Safe to run any time (a no-op when nothing is due).
#
# Generalized from a working deployment; review before running on a fresh phone.

set -euo pipefail
. "$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)/lib/common.sh"
. "${POCKET_ROOT}/scripts/lib/backup.sh"

load_env

# rotate DIR KEEP LABEL PREFIX [app] — keep the newest KEEP archives in DIR that are named
# PREFIX…; delete the rest together with their sidecars.
# Archive names embed an ISO-8601 UTC timestamp (db-YYYY-MM-DDThh-mmZ.tar.zst), so
# a plain lexical sort IS chronological — no reliance on mtime or on `ls` (whose
# colorized output can corrupt a pipeline). An encrypted archive (.age) and its
# plaintext counterpart count as ONE snapshot.
rotate() {
  local dir="$1" keep="$2" label="$3" prefix="$4" unknown="${5:-yes}" all i spare holds
  [ -d "$dir" ] || return 0
  if [ "$keep" -lt 1 ]; then warn "keeping 1 ${label} backup, not ${keep}"; keep=1; fi
  mapfile -t all < <(archives_of "$dir" "$prefix")
  # Does one of those that stay have the data? If not, as many older ones stay that may have it.
  spare="$keep"
  for (( i = ${#all[@]} - 1; i >= 0; i-- )); do
    holds="$(holds_of "${all[$i]}")"
    if [ "$i" -ge $(( ${#all[@]} - keep )) ]; then
      if [ "${holds:-$unknown}" = yes ]; then spare=0; fi
      continue
    fi
    if [ -f "${all[$i]}.keep" ]; then continue; fi
    # Such a note was made when the app had lost its data. If the data is in it after all, it can be the only one that has it.
    if [ "$unknown" = unknown ] && in_doubt "${all[$i]}"; then
      holds="$(look_once "${prefix%-}" "${all[$i]}")"
      case "$holds" in
        yes) note_beside "${all[$i]}" keep "an older version called it damaged when the app was without its data. That was wrong, the data is in it"; continue ;;
        "") continue ;;
      esac
    fi
    case "$holds" in
      no|none|broken) ;;
      *) if [ "$spare" -gt 0 ]; then spare=$((spare - 1)); continue; fi ;;
    esac
    say "pruning ${label}: $(basename "${all[$i]}")"
    rm -f "${all[$i]}" "${all[$i]}.sha256" "${all[$i]}.age" "${all[$i]}.age.sha256" "${all[$i]}.holds"
  done
  # Notes about archives that somebody deleted.
  shopt -s nullglob
  for i in "$dir/$prefix"*.tar.zst.holds "$dir/$prefix"*.tar.zst.keep; do
    if [ ! -e "${i%.*}" ] && [ ! -e "${i%.*}.age" ]; then rm -f "$i"; fi
  done
  shopt -u nullglob
}

drop_old_decrypted
rotate "${BACKUP_DIR}/db"     "${BACKUP_KEEP_DB:-3}"     "db"     db-
rotate "${BACKUP_DIR}/rootfs" "${BACKUP_KEEP_ROOTFS:-4}" "rootfs" rootfs-
for app in "${POCKET_DATA_APPS[@]}"; do             # each has its own history
  rotate "${BACKUP_DIR}/apps" "${BACKUP_KEEP_APPS:-7}" "${app}" "${app}-" unknown
done
rotate "${BACKUP_DIR}/apps" "${BACKUP_KEEP_APPS:-7}" settings settings-

ok "backup rotation complete (keep db=${BACKUP_KEEP_DB:-3}, rootfs=${BACKUP_KEEP_ROOTFS:-4}, apps=${BACKUP_KEEP_APPS:-7} each)"
