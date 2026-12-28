#!/usr/bin/env bash
#
# ops/backup-apps.sh — snapshot the optional apps' own data.
#
#   bash scripts/ops/backup-apps.sh                 # every app that has data
#   bash scripts/ops/backup-apps.sh vaultwarden     # just the named app(s)
#
# Vaultwarden, Forgejo, Linkding and the other apps in lib/backup.sh keep their
# databases, keys and config in $HOME/.pocket/<app> on internal storage; the webmail
# (snappymail) and the messages from site forms (sites-forms) are in DATA_DIR. Neither
# backup-db.sh nor backup-all.sh contains any of that. Bulk content (music, books,
# shared files) stays on the large volume and is not included here.
#
# A run for every app ends with ops/backup-settings.sh: .env and the keys, encrypted. Without
# a key for that they are not saved, and a warning says so. The same goes for the assistant's
# chats and jobs.
#
# Each app is stopped while its files are copied, then started again, one app at a
# time. An app that was not running stays stopped. One app failing does not stop
# the rest, but the script then exits non-zero.
#
# Output:  ${BACKUP_DIR}/apps/<app>-<UTC>.tar.zst  (+ a .sha256 sidecar), or
# .tar.zst.age when BACKUP_AGE_RECIPIENT is set. Beside it, in .holds, whether the app's
# database is in it: if an app has lost its database, the script says so and ends with an error, and
# the newest archive that still has it is never deleted by itself (docs/BACKUPS.md). BACKUP_APPS_SKIP (space-separated)
# leaves apps out of an unnamed run. Restore with ops/restore-app.sh.

set -euo pipefail
_scripts="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
. "${_scripts}/lib/common.sh"
. "${_scripts}/lib/backup.sh"

load_env
require_var DATA_DIR "folder on your large volume / SD card"

# ── Which apps? ──────────────────────────────────────────────────────────────
apps=() gone=()
if [ "$#" -gt 0 ]; then
  for app in "$@"; do
    is_data_app "$app" || die "unknown app '$app' — known: ${POCKET_DATA_APPS[*]}"
    if app_gone "$app"; then gone+=("$app"); continue; fi
    app_has_data "$app" || die "no data for '$app' at $(app_data_dir "$app")"
    ! no_key_for "$app" || die "nothing was saved: ${NO_KEY_FOR_CHATS}"
    apps+=("$app")
  done
else
  for app in "${POCKET_DATA_APPS[@]}"; do
    case " ${BACKUP_APPS_SKIP:-} " in *" $app "*) say "skipping $app (BACKUP_APPS_SKIP)"; continue ;; esac
    if app_has_data "$app"; then
      if no_key_for "$app"; then warn "NOT in any backup: the assistant's chats and jobs. They are only saved encrypted, and there is no key yet."
      else apps+=("$app"); fi
    elif app_gone "$app"; then gone+=("$app"); fi
  done
fi
every=1; [ "$#" -eq 0 ] || every=0

# The settings and keys. Not having made a key is no failure, but it must not go unnoticed.
settings() {
  [ "$every" -eq 1 ] || return 0
  case " ${BACKUP_APPS_SKIP:-} " in *" settings "*) say "skipping settings (BACKUP_APPS_SKIP)"; return 0 ;; esac
  if [ -z "${BACKUP_AGE_RECIPIENT:-}" ]; then
    warn "NOT in any backup: your settings and keys (.env, secrets, sign-in keys). They are only saved encrypted."
    warn "How to switch that on: bash ${POCKET_ROOT}/scripts/ops/backup-settings.sh"
    return 0
  fi
  bash "${POCKET_ROOT}/scripts/ops/backup-settings.sh"
}
if [ "${#apps[@]}" -eq 0 ] && [ "${#gone[@]}" -eq 0 ]; then
  ok "no app data to back up"
  settings || die "the settings and keys were not saved"
  bash "${POCKET_ROOT}/scripts/ops/rotate-backups.sh" >/dev/null 2>&1 || true
  exit 0
fi

encrypt=0
if [ -n "${BACKUP_AGE_RECIPIENT:-}" ] && command -v age >/dev/null 2>&1; then
  encrypt=1
elif [ -n "${BACKUP_AGE_RECIPIENT:-}" ]; then
  warn "BACKUP_AGE_RECIPIENT is set but 'age' is not installed — archives will NOT be encrypted"
else
  warn "archives will not be encrypted, and they contain app secrets — see BACKUP_AGE_RECIPIENT in docs/BACKUPS.md"
fi

DEST_DIR="${BACKUP_DIR}/apps"
TMP=""

# ── One backup at a time (lock shared with backup-db / backup-all) ───────────
lock_backups
# However this ends, start what we stopped and leave no partial archive behind.
cleanup() {
  start_stopped_apps || true
  [ -z "${TMP}" ] || rm -f "${TMP}"
  drop_lock .backup
}
trap cleanup EXIT
mkdir -p "${DEST_DIR}"
trap 'exit 130' INT TERM
rm -f "${DEST_DIR}"/*.tar.zst.tmp "${DEST_DIR}"/*.part      # from a backup that Android killed

TS="$(date -u +%FT%H-%MZ)"
failed=() lost=()

backup_one() {
  local app="$1" dir dest stage rc=0 saw look=0 holds="" old marks largest i
  dir="$(app_data_dir "$app")" stage=""
  dest="${DEST_DIR}/${app}-${TS}.tar.zst"
  TMP="${dest}.tmp"

  say "backing up ${app} (${dir})"
  if [ "$app" = sites-forms ]; then
    stage="$(mktemp -d)" && copy_sqlite "${dir}" "${stage}/sites-forms.db" && tar --zstd -cf "${TMP}" -C "${stage}" . || rc=1
    [ -z "${stage}" ] || rm -rf "${stage}"
  elif [ "$app" = assistant ]; then
    # Not stopped: it can be what the owner asked for this backup. It replaces each file in one
    # step; if that happens while tar reads it, tar says so with 1, and we take it again.
    [ "$encrypt" -eq 1 ] || { warn "the assistant's chats and jobs are only saved encrypted, and age is not installed. Run: pkg install age"; TMP=""; return 1; }
    local parts try; mapfile -t parts < <(assistant_saved "${dir}")
    for try in 1 2 3; do
      rc=0; tar --zstd --exclude='*.tmp' -cf "${TMP}" -C "${dir}" "${parts[@]}" || rc=$?
      [ "$rc" -eq 1 ] && [ "$try" -lt 3 ] || break
      sleep 1
    done
  else
    stop_app "$app" && tar --zstd -cf "${TMP}" -C "${dir}" . || rc=1
    start_stopped_apps || true        # it already warned; the copy is still good
  fi
  if [ "$rc" -ne 0 ] || [ ! -s "${TMP}" ]; then
    rm -f "${TMP}"; TMP=""
    return 1
  fi

  # Later nobody can look into an encrypted one.
  saw="$(look_into "$app" "${TMP}")" || look=$?
  if [ "$look" -eq 2 ]; then
    rm -f "${TMP}"; TMP=""
    warn "${app}: the copy can't be read back, so it was thrown away. Is the card full or damaged?"
    return 1
  fi
  rm -f "${dest}.holds"                 # of an archive from the same minute

  if [ "$encrypt" -eq 1 ]; then
    # Never fall back to plaintext once the operator has asked for encryption.
    if ! encrypt_archive "${TMP}" "${dest}.age"; then
      rm -f "${TMP}"; TMP=""
      warn "age encryption failed for ${app}"
      return 1
    fi
    rm -f "${TMP}"
    dest="${dest}.age"
  else
    mv -f "${TMP}" "${dest}"
  fi
  TMP=""
  case "$look" in
    0) holds=yes
       old="$(shrunk "$app" "${dest}" "$(sed -n 's/.*(\([0-9][0-9]*\) bytes)$/\1/p' <<<"${saw}")")"
       if [ -n "$old" ]; then
         keep_before "$app" "${dest}" "the backup of ${TS} is much smaller: ${saw}" || true
         # It is only a guess, so the newest two and the largest are enough. The mark of an owner or of a real loss has other words.
         mapfile -t marks < <(kept_by_size "$app")
         if [ "${#marks[@]}" -gt 2 ]; then
           largest="${marks[-1]}"
           mapfile -t marks < <(printf '%s\n' "${marks[@]}" | sort)
           for (( i = 0; i < ${#marks[@]} - 2; i++ )); do [ "${marks[$i]}" = "$largest" ] || rm -f "${marks[$i]}.keep"; done
         fi
         warn "${app}: its database is less than half as large as in the backup before. If you have tidied up, all is well. If not, the app may have begun anew: $(basename "$old") is kept until you delete it. See 'When an app has lost its data' in docs/BACKUPS.md"
       fi ;;
    1|3) if keep_before "$app" "${dest}" "the backup of ${TS} is without the data: ${saw}" || [ "$look" -eq 1 ] || ! never_ran "$app"; then holds=no; else holds=none; fi ;;
    *) warn "${app}: nobody could look into the archive (are python3 and zstd there?), so older ones are kept as well" ;;
  esac
  [ -z "$holds" ] || note_beside "${dest}" holds "${holds}"$'\t'"${saw}"
  write_sidecar "${dest}"
  ok "${app}: ${dest} ($(wc -c < "${dest}") bytes)"
  case "$holds" in
    no) lost+=("$app")
        warn "${app}: SAVED, BUT WITHOUT ITS DATA: ${saw}. Older backups that have it, if there are any, are kept. See 'When an app has lost its data' in docs/BACKUPS.md" ;;
    none) warn "${app}: ${saw}. No older backup had it either. If the app has never run, there is nothing to lose. If you use it, its data is missing" ;;
  esac
}

for app in "${apps[@]}"; do
  backup_one "$app" || { warn "backup of ${app} FAILED"; failed+=("$app"); }
done

for app in "${gone[@]}"; do
  keep_for_gone "$app"
  lost+=("$app")
  warn "${app}: ITS DATA IS GONE: $(app_data_dir "$app") is empty or not there. Its backups are kept. If you removed the app yourself, write $(app_switch "$app")=false into .env. If not, see 'When an app has lost its data' in docs/BACKUPS.md"
done

settings || failed+=(settings)
bash "${POCKET_ROOT}/scripts/ops/rotate-backups.sh" >/dev/null 2>&1 || true

[ "${#lost[@]}" -eq 0 ] || warn "these apps have lost their data: ${lost[*]} (see above)"
[ "${#failed[@]}" -eq 0 ] || die "app backup finished with failures: ${failed[*]}"
[ "${#lost[@]}" -eq 0 ] || exit 1
ok "ops/backup-apps done — ${#apps[@]} app(s): ${apps[*]}"
