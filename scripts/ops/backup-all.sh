#!/usr/bin/env bash
#
# ops/backup-all.sh — full snapshot of the Debian userland rootfs.
#
# This tars the ENTIRE proot-distro Debian rootfs (all installed binaries +
# configs + the conduwuit DB, which lives inside the rootfs). It is large
# (often ~1 GB) and slow, so the admin panel launches it DETACHED — watch
# progress in ${POCKET_LOG_DIR}/adminweb-async.log or on the panel's /backups page.
#
# App data is not in here: most apps keep it in ~/.pocket (scripts/ops/backup-apps.sh),
# their media on the large volume under ${DATA_DIR}. The homeserver is stopped during the
# tar for a consistent DB; other apps keep running (their on-rootfs SQLite, e.g.
# Pingvin's, is captured best-effort — stop those apps too if you need a fully quiescent
# snapshot). See docs/BACKUPS.md.
#
# Output:  ${BACKUP_DIR}/rootfs/rootfs-<UTC>.tar.zst  (+ a .sha256 sidecar).
# Optional at-rest encryption with BACKUP_AGE_RECIPIENT + `age` (as in backup-db).
#
# Generalized from a working deployment; review before running on a fresh phone.

set -euo pipefail
. "$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)/lib/common.sh"

load_env
require_var DATA_DIR "folder on your large volume / SD card"

# ── Locate the proot-distro rootfs ────────────────────────────────────────────
# proot-distro manages the install location, and version 5 moved it; debian_rootfs
# (lib/common.sh) finds either layout. (The ${ROOTFS_DIR} .env value is
# informational and need not match this.)
[ -n "${PREFIX:-}" ] || die "PREFIX is unset — this step expects Termux"
ROOTFS="$(debian_rootfs)"
[ -d "${ROOTFS}" ] || die "Debian rootfs not found at ${ROOTFS} — install the userland first (scripts/install.sh)"

DEST_DIR="${BACKUP_DIR}/rootfs"
REPORT="${POCKET_STATE_DIR}/.backup-all.report"
TS="$(date -u +%FT%H-%MZ)"
DEST="${DEST_DIR}/rootfs-${TS}.tar.zst"
mkdir -p "${DEST_DIR}" "${POCKET_STATE_DIR}"

# ── Single-backup lock (shared with backup-db) ───────────────────────────────
lock_backups
trap 'release_service matrix; rm -f "${REPORT}" "${DEST}.tmp"; drop_lock .backup' EXIT
rm -f "${DEST_DIR}"/rootfs-*.tmp      # from a backup that Android killed

# ── Stop the homeserver for a consistent DB inside the rootfs ─────────────────
say "stopping the homeserver for a consistent rootfs snapshot"
hold_service matrix
unsupervise matrix || die "the homeserver still runs, so its database can't be copied"

# ── tar + zstd the whole rootfs (from the Termux side) ────────────────────────
# proot puts an empty file or folder with mode 000 at each of its mount points while a
# session runs, and a killed session leaves them there. tar can't open those.
is_mount_point() {
  local content
  if [ ! -e "$1" ] && [ ! -L "$1" ]; then return 0; fi      # its session has ended since
  if [ -L "$1" ] || [ "$(stat -c %a "$1")" != 0 ]; then return 1; fi
  if [ ! -d "$1" ]; then [ ! -s "$1" ]; return; fi
  chmod 500 "$1" 2>/dev/null || return 1
  content="$(ls -A "$1")" || content="unknown"
  chmod 000 "$1"
  [ -z "${content}" ]
}

# Tar from the parent dir so the archive contains a single top-level 'debian/', on
# both proot-distro layouts (the v5 directory is called 'rootfs'). The transform
# renames members and hard-link targets but leaves symlink targets alone (flag S).
# With --ignore-failed-read tar goes on after a file it can't read and reports it as a
# warning. A list made before the copy would miss sessions that start during it.
say "archiving the Debian rootfs (${ROOTFS}) — this can take several minutes"
rootfs_name="$(basename "${ROOTFS}")"
rc=0
LC_ALL=C tar --zstd --ignore-failed-read --quoting-style=escape --transform "flags=rhS;s,^${rootfs_name},debian," \
  -cf "${DEST}.tmp" -C "$(dirname "${ROOTFS}")" "${rootfs_name}" 2>"${REPORT}" || rc=$?
unread=0 mounts=0
while IFS= read -r line; do
  if [[ "${line}" = *": Warning: "* ]]; then
    path="${line#"tar: ${rootfs_name}/"}"; path="${path%": Warning: Cannot open: Permission denied"}"
    # An escaped character: no mount point has one, and the name is not the real one.
    if [[ "${path}" != *\\* && "${path}" != *": Warning: "* ]] && is_mount_point "${ROOTFS}/${path}"; then
      mounts=$((mounts + 1)); continue
    fi
    unread=$((unread + 1))
  fi
  printf '%s\n' "${line}" >&2
done < "${REPORT}"
[ "${mounts}" -eq 0 ] || say "left out ${mounts} empty mount points of proot"

# ── Bring the homeserver back up, however the copy went ───────────────────────
if [ "${rc}" -gt 1 ]; then rm -f "${DEST}.tmp"; fi      # on a full card the restart needs the room
say "restarting the homeserver"
release_service matrix
bash "${POCKET_ROOT}/scripts/start-stack.sh" --auto >/dev/null 2>&1 || warn "homeserver restart reported a problem — check ${POCKET_LOG_DIR}/matrix.log"

# 1 means that a file changed or went away during the copy: normal, other apps are running.
[ "${rc}" -le 1 ] || die "rootfs tar failed (exit code ${rc})"
[ "${unread}" -eq 0 ] || die "${unread} file(s) or folder(s) can't be read (see above), so there is no backup"
mv -f "${DEST}.tmp" "${DEST}"

# ── Integrity sidecar ─────────────────────────────────────────────────────────
[ -s "${DEST}" ] || die "rootfs archive was not produced at ${DEST}"
sha256sum "${DEST}" | awk '{print $1}' > "${DEST}.sha256"
SIZE="$(wc -c < "${DEST}")"
HASH="$(cat "${DEST}.sha256")"
ok "rootfs backup: ${DEST} (${SIZE} bytes, sha256:${HASH:0:12}…)"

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
ok "ops/backup-all done"
