#!/usr/bin/env bash
#
# ops/backup-settings.sh — save the settings and keys of this server, encrypted.
#
# These are in no other backup, and without them a new phone can't take over:
#   .env                           every setting, with passwords
#   DATA_DIR/secrets               passwords and tokens of the panel, the bots and the apps
#   DATA_DIR/auth-gw               the keys of the sign-in gateway and the mailboxes
#   state/sites-webhook and two small lists the installers can't make again
#
# Whoever can read them owns the server, so they are only written encrypted, to the age
# public key in BACKUP_AGE_RECIPIENT. Without one this script says how to make it and
# saves nothing. The files go straight into age: no readable copy touches the card.
#
# Output:  ${BACKUP_DIR}/apps/settings-<UTC>.tar.zst.age  (+ a .sha256 sidecar), next to the
# app backups, so the offsite push and the retention (BACKUP_KEEP_APPS) include them.
# ops/backup-apps.sh runs this at its end. The way back is ops/restore-settings.sh.

set -euo pipefail
. "$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)/lib/common.sh"
. "${POCKET_ROOT}/scripts/lib/backup.sh"

load_env
require_var DATA_DIR "folder on your large volume / SD card"

ENVF="${POCKET_ENV:-$POCKET_ROOT/.env}"
case "${BACKUP_AGE_RECIPIENT:-}" in
  "") die "nothing was saved: your settings and keys are only saved encrypted, and there is no key for that yet. Make one, once:
    1. pkg install age
    2. age-keygen -o ~/pocket-backup-key.txt
       It prints a public key that starts with age1.
    3. Write that public key into ${ENVF}:  BACKUP_AGE_RECIPIENT=age1...
    4. Move the file pocket-backup-key.txt away from this phone, to a computer or into a
       password manager, and delete it here. Nobody can open the backups without it, you included.
    5. bash ${POCKET_ROOT}/scripts/ops/backup-settings.sh
    From then on all other backups are encrypted with it too." ;;
  AGE-SECRET-KEY-*) die "nothing was saved: BACKUP_AGE_RECIPIENT in ${ENVF} holds the private key. Put the public one there (it starts with age1), and the private one somewhere outside this phone" ;;
esac
command -v age >/dev/null 2>&1 || die "nothing was saved: your settings and keys are only saved encrypted, and age is not installed. Run: pkg install age"

DEST_DIR="${BACKUP_DIR}/apps"
DEST="${DEST_DIR}/settings-$(date -u +%FT%H-%MZ).tar.zst.age"
umask 077
# backup-apps.sh runs this under the lock of the backups, so this one has its own.
rc=0; take_lock .settings || rc=$?
[ "$rc" -ne 2 ] || die "nothing was saved: ${STATE_UNWRITABLE}"
[ "$rc" -eq 0 ] || die "another backup of the settings is running (${POCKET_STATE_DIR}/.settings.lock) — try again in a minute"
stage=""
trap 'rm -rf "${stage}"; rm -f "${DEST}.tmp"; drop_lock .settings' EXIT
trap 'exit 130' INT TERM
mkdir -p "${DEST_DIR}"
stage="$(mktemp -d)"
rm -f "${DEST_DIR}"/settings-*.age.tmp      # from a run that Android killed

# Only links are put together here. tar follows them.
saved=()
add() {   # add PATH NAME-IN-THE-ARCHIVE
  [ -e "$1" ] || return 0
  mkdir -p "$(dirname "${stage}/$2")"
  ln -s "$(realpath "$1")" "${stage}/$2"
  saved+=("$(basename "$1")")
}
add "${ENVF}" env
add "${DATA_DIR}/secrets" secrets
add "${DATA_DIR}/auth-gw" auth-gw
for item in sites-webhook mail-users.txt matrix-space-structure.json; do add "${POCKET_STATE_DIR}/${item}" "state/${item}"; done

# A service can renew a token at this moment; tar says so with 1, and we take it again.
for try in 1 2 3; do
  rc=(0 0)
  tar --zstd -chf - -C "${stage}" . | age -r "${BACKUP_AGE_RECIPIENT}" -o "${DEST}.tmp" || rc=("${PIPESTATUS[@]}")
  [ "${rc[0]}" -eq 1 ] && [ "${rc[1]}" -eq 0 ] && [ "${try}" -lt 3 ] || break
  rm -f "${DEST}.tmp"; sleep 1
done
[ "${rc[1]}" -eq 0 ] || die "nothing was saved: age failed, see above. Is BACKUP_AGE_RECIPIENT a complete public key, and is there room on the card?"
[ "${rc[0]}" -eq 0 ] || die "nothing was saved: a file could not be read, see above"
[ "$(head -c 21 "${DEST}.tmp" 2>/dev/null)" = "age-encryption.org/v1" ] || die "nothing was saved: the card did not keep the file"

mv -f "${DEST}.tmp" "${DEST}"
write_sidecar "${DEST}"
ok "settings and keys saved, encrypted: ${DEST} (${saved[*]})"
