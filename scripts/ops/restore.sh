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
#   ONLY THE MATRIX DATABASE (the userland and every other service stay as they are;
#   the way back after a failed Matrix update). The current database is renamed aside:
#     bash scripts/ops/restore.sh --db-only [--db=<path>] --confirm=ERASE-AND-RESTORE
#
# Safety:
#   * The .sha256 sidecars are verified FAIL-CLOSED before extracting.
#   * Each archive is scanned for zip-slip (any member with a `..` component or an
#     absolute path is REJECTED) and extracted --no-same-owner.
#   * Encrypted archives (.age) are decrypted to a temp plaintext first — you must
#     supply the age PRIVATE key with --key=<file> or BACKUP_AGE_IDENTITY in .env (kept
#     OFF the backup volume); the temp plaintext is deleted after extraction.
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
DB_ONLY=0
for arg in "$@"; do
  case "$arg" in
    --confirm=ERASE-AND-RESTORE) DRY=0 ;;
    --rootfs=*) ROOTFS_BAK="${arg#--rootfs=}" ;;
    --db=*)     DB_BAK="${arg#--db=}" ;;
    --db-only)  DB_ONLY=1 ;;
    --key=*)    BACKUP_AGE_IDENTITY="${arg#--key=}" ;;
    --help|-h)  sed -n '2,38p' "$0"; exit 0 ;;
    *)          die "unknown arg: $arg" ;;
  esac
done

# ── Only the Matrix database ──────────────────────────────────────────────────
restore_db_only() {
  local dir="${OLD_ROOTFS}/var/lib/conduwuit" plain aside
  refuse_half_system
  aside="${dir}/db.before-restore-$(date -u +%FT%H-%M-%SZ)"
  [ -n "$DB_BAK" ] || DB_BAK="$(latest_archive "${BACKUP_DIR}/db")"
  [ -n "$DB_BAK" ] && [ -f "$DB_BAK" ] || die "no db backup (looked in ${BACKUP_DIR}/db/*.tar.zst[.age]) — pass --db=<path>"
  [ -d "$dir" ] || die "no Matrix server in the userland (${dir} is missing) — use the full restore"
  say "db backup : $DB_BAK"
  verify_sidecar "$DB_BAK"
  if [ "$DRY" = "1" ]; then
    say "DRY RUN — would stop Matrix, rename its database to $(basename "$aside"), extract the backup and start Matrix"
    say "re-run with --confirm=ERASE-AND-RESTORE to do it"
    return 0
  fi
  state_writable || die "nothing was changed: ${STATE_UNWRITABLE}"
  mark_done data-dir
  plain="$(maybe_decrypt "$DB_BAK")" || exit 1
  # shellcheck disable=SC2064
  [ "$plain" = "$DB_BAK" ] || trap "rm -f $(printf '%q' "$plain")" EXIT
  assert_tar_safe "$plain" || die "db tarball failed its safety scan — nothing was changed"
  hold_service matrix
  unsupervise matrix || die "the homeserver does not stop — nothing was changed"
  [ ! -d "${dir}/db" ] || mv "${dir}/db" "$aside" || die "could not rename the current database — nothing was changed"
  if ! ( cd "$dir" && tar --zstd --no-same-owner -xf "$plain" ) || [ ! -f "${dir}/db/CURRENT" ]; then
    rm -rf "${dir:?}/db"
    [ ! -d "$aside" ] || mv "$aside" "${dir}/db"
    release_service matrix
    bash "${POCKET_ROOT}/scripts/ops/restart.sh" matrix || true
    die "the backup could not be extracted — the database is as it was before"
  fi
  release_service matrix
  bash "${POCKET_ROOT}/scripts/ops/restart.sh" matrix || warn "Matrix was not started — run scripts/start-stack.sh"
  ok "database restored. The previous one is kept as ${aside} — delete it when Matrix works"
}
if [ "$DB_ONLY" = "1" ]; then restore_db_only; exit $?; fi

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
state_writable || die "nothing was changed: ${STATE_UNWRITABLE}"
mark_done data-dir      # on a new phone nothing else is in DATA_DIR yet, and with the chat from the archive it would look emptied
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

# give_up REASON — put the system from before back and start it.
give_up() {
  warn "$1"
  [ -n "$go_back" ] || die "the restore failed, and there was no system before it to go back to"
  [ ! -e "$OLD_ROOTFS" ] || mv "$OLD_ROOTFS" "${OLD_ROOTFS}.failed-${TS}"
  mv -T "$BROKEN_ROOTFS" "$OLD_ROOTFS" || die "the restore failed. Go back to the system from before by hand: $go_back"
  rm -f "$UNFINISHED"
  chmod -R u+rwX "${OLD_ROOTFS}.failed-${TS}" 2>/dev/null || true
  rm -rf "${OLD_ROOTFS}.failed-${TS}"
  release_service _everything
  bash "${POCKET_ROOT}/scripts/start-stack.sh" --auto || warn "stack start reported a problem"
  die "the restore failed (see above). The system from before is back"
}

# 1) stop supervised services (whatever is running on this host).
say "stopping supervised services"
hold_service _everything
running=()
shopt -s nullglob
for pidfile in "${POCKET_STATE_DIR}"/*.pid; do running+=("$(basename "$pidfile" .pid)"); done
shopt -u nullglob
POCKET_DRAIN_SECS=0 unsupervise "${running[@]}" || die "a service does not stop — nothing was changed. To start the others again: bash ${POCKET_ROOT}/scripts/start-stack.sh"

# A restore before this one was killed: what is there now is half a system. The one from
# before it is what we go back to, so put that in its place first.
if restore_unfinished; then
  before="$(sed -n 2p "${POCKET_STATE_DIR}/restore-unfinished")"
  half="${OLD_ROOTFS}.failed-${TS}"
  [ ! -e "$OLD_ROOTFS" ] || mv "$OLD_ROOTFS" "$half" || die "rename failed — nothing was changed"
  if [ -n "$before" ] && [ -d "$before" ]; then
    mv -T "$before" "$OLD_ROOTFS" || die "could not put ${before} back in its place"
  fi
  rm -f "${POCKET_STATE_DIR}/restore-unfinished"
  chmod -R u+rwX "$half" 2>/dev/null || true
  rm -rf "$half"
fi

# 2) rename the existing rootfs aside as a rollback point (never delete).
if [ -d "$OLD_ROOTFS" ]; then
  say "renaming ${OLD_ROOTFS}  →  ${BROKEN_ROOTFS}  (rollback point)"
  mv "$OLD_ROOTFS" "$BROKEN_ROOTFS" || die "rename failed (is something still holding the rootfs open?)"
  go_back="$(printf 'rm -rf %q && mv %q %q' "$OLD_ROOTFS" "$BROKEN_ROOTFS" "$OLD_ROOTFS")"
else
  warn "no existing rootfs at ${OLD_ROOTFS} — fresh-restore mode"
  go_back=""
fi

# While this file exists, start-stack.sh starts nothing: if Android kills this script, half
# a system is left, and the chat server would make an empty database in it. It holds the
# command that goes back.
UNFINISHED="${POCKET_STATE_DIR}/restore-unfinished"
printf '%s\n' "${go_back:+${go_back} && }rm $(printf '%q' "$UNFINISHED")" "${go_back:+${BROKEN_ROOTFS}}" > "$UNFINISHED" || give_up "${STATE_UNWRITABLE}"

# 3) extract the rootfs tarball.
say "extracting rootfs: $(basename "$ROOTFS_BAK")"
mkdir -p "$OLD_ROOTFS"
# The archive's single top-level 'debian/' is dropped, so one archive restores onto
# either proot-distro layout.
if ! tar --zstd --no-same-owner --strip-components=1 -C "$OLD_ROOTFS" -xf "$ROOTFS_PLAIN"; then
  give_up "rootfs extract failed"
fi

# Post-extract sanity: the conduwuit binary must be present + executable.
# (A half-extracted tarball leaves a rootfs dir that "exists" but cannot boot.)
say "verifying critical rootfs paths"
[ -x "${OLD_ROOTFS}/opt/conduwuit/conduwuit" ] \
  || give_up "post-extract check FAILED — ${OLD_ROOTFS}/opt/conduwuit/conduwuit missing or not executable"
ok "rootfs integrity OK (conduwuit binary present)"

# 4) extract the DB tarball into the restored rootfs.
say "extracting db: $(basename "$DB_BAK")"
mkdir -p "${OLD_ROOTFS}/var/lib/conduwuit"
if ! ( cd "${OLD_ROOTFS}/var/lib/conduwuit" && tar --zstd --no-same-owner -xf "$DB_PLAIN" ); then
  give_up "db extract failed"
fi
[ -d "${OLD_ROOTFS}/var/lib/conduwuit/db" ] || give_up "db dir missing after extract"

# Post-extract DB sanity: RocksDB always writes a tiny CURRENT pointer; a
# half-extracted DB will fail to open. Cheap to check without opening RocksDB.
[ -f "${OLD_ROOTFS}/var/lib/conduwuit/db/CURRENT" ] \
  || give_up "post-extract check FAILED — db/CURRENT missing (incomplete db tarball)"
ok "db integrity OK (CURRENT present)"

ok "extraction complete"

# 5) bring the stack back up (start-stack re-supervises core + every installed app).
say "starting the stack"
rm -f "$UNFINISHED"
release_service _everything
bash "${POCKET_ROOT}/scripts/start-stack.sh" || warn "stack start reported a problem — check ${POCKET_LOG_DIR}/matrix.log"

echo
ok "restore done"
say "app data (passwords, git, notes, …) is restored separately: scripts/ops/restore-app.sh <app>"
[ -z "$go_back" ] || say "rollback if needed:  $go_back"
