#!/usr/bin/env bash
#
# ops/restore.sh — restore the Matrix homeserver from backups in ${BACKUP_DIR}.
#
# Recovers the Debian userland rootfs and the conduwuit DB from the snapshots that
# backup-all.sh / backup-db.sh produced:
#   1) stop the supervised services,
#   2) rename the EXISTING rootfs aside as debian.broken-<UTC> (never deleted — so a
#      bad restore is one `mv` away from rollback),
#   3) extract the latest (or chosen) rootfs tarball, then the DB tarball into it,
#   4) bring the stack back up with start-stack.sh.
#
# DRY RUN BY DEFAULT — running it with no flags only PRINTS the plan. To actually
# touch disk you must pass the explicit confirm phrase:
#
#   DRY RUN (default — prints the plan, changes nothing):
#     bash scripts/ops/restore.sh
#   ACTUAL RESTORE (destructive — renames the live rootfs aside, extracts over it):
#     bash scripts/ops/restore.sh --confirm=ERASE-AND-RESTORE
#   PICK SPECIFIC ARCHIVES:
#     bash scripts/ops/restore.sh --rootfs=<path> --db=<path> --confirm=ERASE-AND-RESTORE
#
# Safety:
#   * The .sha256 sidecars are verified FAIL-CLOSED before extracting.
#   * Each archive is scanned for zip-slip (any member with a `..` component or an
#     absolute path is REJECTED) and extracted --no-same-owner.
#   * Encrypted archives (.age) are decrypted to a temp plaintext first — you must
#     supply the age PRIVATE key via BACKUP_AGE_IDENTITY in .env (kept OFF the
#     backup volume); the temp plaintext is shredded after extraction.
#
# Generalized from a working deployment; review before running on a fresh phone.

set -uo pipefail
. "$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)/lib/common.sh"
. "${POCKET_ROOT}/scripts/lib/backup.sh"

load_env
require_var DATA_DIR "folder on your large volume / SD card"

# ── Locate the proot-distro rootfs (same logic as ops/backup-all.sh) ──────────
# proot-distro manages the install location; the ${ROOTFS_DIR} .env value is
# informational. We restore into the proot-distro-managed path.
[ -n "${PREFIX:-}" ] || die "PREFIX is unset — this restore expects Termux"
OLD_ROOTFS="$(debian_rootfs)"

# ── Parse args ────────────────────────────────────────────────────────────────
DRY=1
ROOTFS_BAK=""
DB_BAK=""
for arg in "$@"; do
  case "$arg" in
    --confirm=ERASE-AND-RESTORE) DRY=0 ;;
    --rootfs=*) ROOTFS_BAK="${arg#--rootfs=}" ;;
    --db=*)     DB_BAK="${arg#--db=}" ;;
    --help|-h)  sed -n '2,40p' "$0"; exit 0 ;;
    *)          warn "unknown arg: $arg" ;;
  esac
done

# ── Resolve the archives ──────────────────────────────────────────────────────
[ -n "$ROOTFS_BAK" ] || ROOTFS_BAK="$(latest_archive "${BACKUP_DIR}/rootfs")"
[ -n "$DB_BAK" ]     || DB_BAK="$(latest_archive "${BACKUP_DIR}/db")"

[ -n "$ROOTFS_BAK" ] && [ -f "$ROOTFS_BAK" ] \
  || die "no rootfs backup (looked in ${BACKUP_DIR}/rootfs/*.tar.zst[.age]) — pass --rootfs=<path>"
[ -n "$DB_BAK" ] && [ -f "$DB_BAK" ] \
  || die "no db backup (looked in ${BACKUP_DIR}/db/*.tar.zst[.age]) — pass --db=<path>"

say "rootfs backup : $ROOTFS_BAK ($(wc -c < "$ROOTFS_BAK") bytes)"
say "db backup     : $DB_BAK ($(wc -c < "$DB_BAK") bytes)"

# ── Verify the .sha256 sidecars (a mismatch is fatal) ─────────────────────────
verify_sidecar "$ROOTFS_BAK"
verify_sidecar "$DB_BAK"

TS="$(date -u +%FT%H-%MZ)"
BROKEN_ROOTFS="${OLD_ROOTFS}.broken-${TS}"

# ── Dry run: print the plan and stop ──────────────────────────────────────────
if [ "$DRY" = "1" ]; then
  echo
  say "DRY RUN — no changes will be made"
  echo "would do:"
  echo "  1) stop supervised services (cloudflared, caddy, matrix, backup-daemon, auth-gw, …)"
  echo "  2) mv ${OLD_ROOTFS}  →  ${BROKEN_ROOTFS}  (rollback stays on disk)"
  echo "  3) extract <rootfs archive> into ${OLD_ROOTFS}"
  echo "  4) cd ${OLD_ROOTFS}/var/lib/conduwuit && tar --zstd --no-same-owner -xf <db archive>"
  echo "  5) bash ${POCKET_ROOT}/scripts/start-stack.sh"
  echo
  say "re-run with --confirm=ERASE-AND-RESTORE to perform the restore"
  exit 0
fi

# ── Perform the restore ───────────────────────────────────────────────────────
say "== PERFORMING RESTORE =="

# 0) decrypt and scan both archives while the live stack is still untouched, so a
#    wrong age key or a damaged archive cannot take a working server down.
ROOTFS_PLAIN="" DB_PLAIN=""
cleanup_plain() {
  [ -z "$ROOTFS_PLAIN" ] || [ "$ROOTFS_PLAIN" = "$ROOTFS_BAK" ] || rm -f "$ROOTFS_PLAIN"
  [ -z "$DB_PLAIN" ] || [ "$DB_PLAIN" = "$DB_BAK" ] || rm -f "$DB_PLAIN"
}
trap cleanup_plain EXIT
ROOTFS_PLAIN="$(maybe_decrypt "$ROOTFS_BAK")" || exit 1
DB_PLAIN="$(maybe_decrypt "$DB_BAK")" || exit 1
assert_tar_safe "$ROOTFS_PLAIN" || die "rootfs tarball failed its safety scan — nothing was changed"
assert_tar_safe "$DB_PLAIN" || die "db tarball failed its safety scan — nothing was changed"

# 1) stop supervised services (whatever is running on this host).
say "stopping supervised services"
hold_service _everything
shopt -s nullglob
for pidfile in "${POCKET_STATE_DIR}"/*.pid; do
  unsupervise "$(basename "$pidfile" .pid)" || true
done
shopt -u nullglob
sleep 3

# 2) rename the existing rootfs aside as a rollback point (never delete).
if [ -d "$OLD_ROOTFS" ]; then
  say "renaming ${OLD_ROOTFS}  →  ${BROKEN_ROOTFS}  (rollback point)"
  mv "$OLD_ROOTFS" "$BROKEN_ROOTFS" || die "rename failed (is something still holding the rootfs open?)"
else
  warn "no existing rootfs at ${OLD_ROOTFS} — fresh-restore mode"
fi

# 3) extract the rootfs tarball.
say "extracting rootfs: $(basename "$ROOTFS_BAK")"
mkdir -p "$OLD_ROOTFS"
# The archive's single top-level 'debian/' is dropped, so one archive restores onto
# either proot-distro layout.
if ! tar --zstd --no-same-owner --strip-components=1 -C "$OLD_ROOTFS" -xf "$ROOTFS_PLAIN"; then
  die "rootfs extract failed — rollback via: rm -rf ${OLD_ROOTFS} && mv ${BROKEN_ROOTFS} ${OLD_ROOTFS}"
fi

# Post-extract sanity: the conduwuit binary must be present + executable.
# (A half-extracted tarball leaves a rootfs dir that "exists" but cannot boot.)
say "verifying critical rootfs paths"
[ -x "${OLD_ROOTFS}/opt/conduwuit/conduwuit" ] \
  || die "post-extract check FAILED — ${OLD_ROOTFS}/opt/conduwuit/conduwuit missing or not executable. Rollback: rm -rf ${OLD_ROOTFS} && mv ${BROKEN_ROOTFS} ${OLD_ROOTFS}"
ok "rootfs integrity OK (conduwuit binary present)"

# 4) extract the DB tarball into the restored rootfs.
say "extracting db: $(basename "$DB_BAK")"
mkdir -p "${OLD_ROOTFS}/var/lib/conduwuit"
if ! ( cd "${OLD_ROOTFS}/var/lib/conduwuit" && tar --zstd --no-same-owner -xf "$DB_PLAIN" ); then
  die "db extract failed — rollback via: rm -rf ${OLD_ROOTFS} && mv ${BROKEN_ROOTFS} ${OLD_ROOTFS}"
fi
[ -d "${OLD_ROOTFS}/var/lib/conduwuit/db" ] || die "db dir missing after extract"

# Post-extract DB sanity: RocksDB always writes a tiny CURRENT pointer; a
# half-extracted DB will fail to open. Cheap to check without opening RocksDB.
[ -f "${OLD_ROOTFS}/var/lib/conduwuit/db/CURRENT" ] \
  || die "post-extract check FAILED — db/CURRENT missing (incomplete db tarball). Rollback: rm -rf ${OLD_ROOTFS} && mv ${BROKEN_ROOTFS} ${OLD_ROOTFS}"
ok "db integrity OK (CURRENT present)"

ok "extraction complete"

# 5) bring the stack back up (start-stack re-supervises core + every installed app).
say "starting the stack"
release_service _everything
bash "${POCKET_ROOT}/scripts/start-stack.sh" || warn "stack start reported a problem — check ${POCKET_LOG_DIR}/matrix.log"

echo
ok "restore done"
say "app data (passwords, git, notes, …) is restored separately: scripts/ops/restore-app.sh <app>"
say "rollback if needed:  rm -rf ${OLD_ROOTFS} && mv ${BROKEN_ROOTFS} ${OLD_ROOTFS}"
