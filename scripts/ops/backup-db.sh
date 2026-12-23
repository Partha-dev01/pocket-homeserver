#!/usr/bin/env bash
#
# ops/backup-db.sh — snapshot the Matrix homeserver database (conduwuit RocksDB).
#
# The DB lives INSIDE the Debian userland at /var/lib/conduwuit/db. Files that people
# uploaded are in db/media, so they are included and the archive grows with them. For
# a consistent RocksDB snapshot we briefly STOP the homeserver (~tens of seconds
# of chat downtime), tar+zstd the db/ directory, then bring it back.
#
# Output:  ${BACKUP_DIR}/db/db-<UTC>.tar.zst  (+ a .sha256 sidecar).
# Optional at-rest encryption: if BACKUP_AGE_RECIPIENT is set AND `age` is on PATH,
# the archive is additionally encrypted to <archive>.age and the plaintext removed.
#
# Idempotent + lock-guarded (one backup at a time). Safe to run from the admin
# panel or by hand. Retention is applied at the end via ops/rotate-backups.sh.
#
# Generalized from a working deployment; review before running on a fresh phone.

set -euo pipefail
. "$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)/lib/common.sh"
. "${POCKET_ROOT}/scripts/lib/backup.sh"

load_env
require_var DATA_DIR "folder on your large volume / SD card"
require_cmd proot-distro

DEST_DIR="${BACKUP_DIR}/db"
INFLIGHT="db-inflight.tar.zst"          # fixed name inside the bind mount (no quoting)
mkdir -p "${DEST_DIR}" "${POCKET_STATE_DIR}"

# ── Single-backup lock ───────────────────────────────────────────────────────
lock_backups
trap 'release_service matrix; rm -f "${DEST_DIR}/${INFLIGHT}" "${DEST_DIR}/${INFLIGHT}.part"; drop_lock .backup' EXIT

TS="$(date -u +%FT%H-%MZ)"
DEST="${DEST_DIR}/db-${TS}.tar.zst"

# ── Stop the homeserver for a consistent snapshot ─────────────────────────────
say "stopping the homeserver for a consistent DB snapshot"
hold_service matrix
unsupervise matrix || die "the homeserver still runs, so its database can't be copied"

# ── tar + zstd the db/ directory from INSIDE the userland ─────────────────────
# The backup dir is bind-mounted in; tar writes to a fixed inflight name (so no
# timestamp crosses the proot-distro command line), then we rename on the host.
# The name without .part means that tar finished: on a full card it leaves the first half
# of an archive, and a rotation would then delete good copies in favour of it.
say "archiving /var/lib/conduwuit/db (tar + zstd)"
if ! proot-distro login debian \
      --bind "${DEST_DIR}:/pocket-backup" \
      -- bash -lc 'set -e; cd /var/lib/conduwuit && f="/pocket-backup/'"${INFLIGHT}"'"; rm -f "$f"; tar --zstd -cf "$f.part" db && mv "$f.part" "$f"' \
      2>&1 | grep -v 'proot warning' ; then
  : # grep -v returns 1 when there was no non-warning output — not an error here
fi

# ── Bring the homeserver back up (start-stack re-supervises only what's down) ─
rm -f "${DEST_DIR}/${INFLIGHT}.part"        # half a copy; on a full card the restart needs the room
say "restarting the homeserver"
release_service matrix
bash "${POCKET_ROOT}/scripts/start-stack.sh" --auto >/dev/null 2>&1 || warn "homeserver restart reported a problem — check ${POCKET_LOG_DIR}/matrix.log"

# Fail closed: the archive must exist and be non-empty.
[ -s "${DEST_DIR}/${INFLIGHT}" ] || die "the database was not copied (see above). Is there room on the card? Older copies were left alone"
archive_complete "${DEST_DIR}/${INFLIGHT}" db/CURRENT \
  || die "the copy of the database can't be read back, so it was thrown away. Is the card damaged? Older copies were left alone"
mv -f "${DEST_DIR}/${INFLIGHT}" "${DEST}"

# ── Integrity sidecar ─────────────────────────────────────────────────────────
sha256sum "${DEST}" | awk '{print $1}' > "${DEST}.sha256"
SIZE="$(wc -c < "${DEST}")"
HASH="$(cat "${DEST}.sha256")"
ok "DB backup: ${DEST} (${SIZE} bytes, sha256:${HASH:0:12}…)"

# ── Optional at-rest encryption (age) ─────────────────────────────────────────
if [ -n "${BACKUP_AGE_RECIPIENT:-}" ]; then
  if command -v age >/dev/null 2>&1; then
    say "encrypting the archive to ${DEST}.age (age recipient set)"
    if age -r "${BACKUP_AGE_RECIPIENT}" -o "${DEST}.age" "${DEST}"; then
      sha256sum "${DEST}.age" | awk '{print $1}' > "${DEST}.age.sha256"
      rm -f "${DEST}" "${DEST}.sha256"
      ok "encrypted backup: ${DEST}.age (plaintext removed)"
    else
      rm -f "${DEST}.age"        # half a file, and restore would prefer it
      warn "age encryption failed — keeping the plaintext archive"
    fi
  else
    warn "BACKUP_AGE_RECIPIENT is set but 'age' is not installed — leaving the archive unencrypted"
  fi
fi

# ── Retention ─────────────────────────────────────────────────────────────────
bash "${POCKET_ROOT}/scripts/ops/rotate-backups.sh" >/dev/null 2>&1 || true
ok "ops/backup-db done"
