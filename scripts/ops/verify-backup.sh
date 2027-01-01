#!/usr/bin/env bash
#
# ops/verify-backup.sh: prove that the newest backups can be read back.
#
#   bash scripts/ops/verify-backup.sh                 # chat, every app that has data, the settings
#   bash scripts/ops/verify-backup.sh vaultwarden     # only the named ones ("chat" is the Matrix server)
#   bash scripts/ops/verify-backup.sh --archive=FILE  # this one instead of the newest
#   bash scripts/ops/verify-backup.sh --key=FILE      # with your private age key, for encrypted backups
#
# For each: compare the checksum, decrypt, unpack into a scratch folder on internal
# storage, check the databases in it, delete it again. The live data is not touched and
# nothing is stopped. It needs free space for one unpacked backup at a time.
#
# "proven" means: what the app can't do without is there, and the databases are without
# damage. For an app that keeps no database it says so: nobody looked into its files. An encrypted
# backup whose key is not on this phone can't be proven here; only its checksum is compared.
# "no data" means: not one backup has any, and it seems that the app has never run.
# What was found is noted beside the archive as well: the rotation keeps an older one instead of a damaged one.
# Exit code 0: nothing failed. The result is kept for ops/alerts.sh, which reports a backup
# that failed and shows when each one was last proven. See docs/ALERTS.md.

set -uo pipefail
_scripts="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
. "${_scripts}/lib/common.sh"
. "${_scripts}/lib/backup.sh"

load_env
require_var DATA_DIR "folder on your large volume / SD card"
require_cmd python3
export POCKET_HEALTH_FILE="${POCKET_HEALTH_FILE:-$HOME/.pocket/health/health.json}"
CHECK="${POCKET_ROOT}/scripts/ops/verify-backup.py"
KEEP_FREE_KB=$((300 * 1024))          # what the running server keeps while we unpack

names=() all="" archive=""
for arg in "$@"; do
  case "$arg" in
    -h|--help) sed -n '3,18p' "$0" | sed 's/^# \{0,1\}//'; exit 0 ;;
    --key=*) BACKUP_AGE_IDENTITY="${arg#--key=}" ;;
    --archive=*) archive="${arg#--archive=}" ;;
    chat|settings) names+=("$arg") ;;
    *) is_data_app "$arg" || die "unknown name '$arg'. Known: chat ${POCKET_DATA_APPS[*]} settings"; names+=("$arg") ;;
  esac
done
if [ -n "$archive" ]; then
  [ -f "$archive" ] || die "no such file: $archive"
  name="$(basename "$archive")" name="${name%-[0-9][0-9][0-9][0-9]-[0-9][0-9]-[0-9][0-9]T*.tar.zst*}"
  case "$name" in
    db) name=chat ;;
    settings) ;;
    *) is_data_app "$name" || die "the name of $archive doesn't say what is in it" ;;
  esac
  names=("$name")
elif [ "${#names[@]}" -eq 0 ]; then
  all=all names=(chat)
  for app in "${POCKET_DATA_APPS[@]}"; do
    case " ${BACKUP_APPS_SKIP:-} " in *" $app "*) continue ;; esac
    if app_has_data "$app"; then no_key_for "$app" || names+=("$app"); elif app_gone "$app"; then names+=("$app"); fi
  done
  # The settings and keys are only saved encrypted, so only with a key.
  if [ -n "${BACKUP_AGE_RECIPIENT:-}" ] && [ -f "${POCKET_ROOT}/scripts/ops/backup-settings.sh" ]; then
    case " ${BACKUP_APPS_SKIP:-} " in *" settings "*) ;; *) names+=(settings) ;; esac
  fi
fi

# Reading everything back is heavy, and nobody waits for it.
renice 19 "$$" >/dev/null 2>&1 || true
ionice -c3 -p "$$" >/dev/null 2>&1 || true

# ── Scratch folder ───────────────────────────────────────────────────────────
# It holds private data in clear, so it is on internal storage, and one that a killed run
# left behind is deleted here.
empty() { [ ! -e "$1" ] || { chmod -R u+rwX "$1" 2>/dev/null; rm -rf "$1"; }; }
mkdir -p "$HOME/.pocket"
shopt -s nullglob
for old in "$HOME"/.pocket/.verify-*; do _shows "${old##*-}" verify-backup || empty "$old"; done
shopt -u nullglob
SCRATCH="$HOME/.pocket/.verify-$$"
trap 'empty "$SCRATCH"' EXIT
trap 'exit 130' INT TERM HUP

# Android's own df prints nothing for storage it has no line for. Then the kernel is asked directly.
free_kb() {
  local kb; kb="$(df -Pk "$HOME/.pocket" 2>/dev/null | awk 'NR==2 {print $4}')"
  [ -n "$kb" ] || kb="$(python3 -c 'import os, sys; s = os.statvfs(sys.argv[1]); print(s.f_bavail * s.f_frsize // 1024)' "$HOME/.pocket")"
  printf '%s\n' "$kb"
}
mb() { printf '%s MB' "$(( ($1 + 1023) / 1024 ))"; }
# room_for KB — rc 1, with DETAIL, if that much doesn't fit.
room_for() {
  local free; free="$(free_kb)"
  [ "${free:-0}" -lt $(( $1 + KEEP_FREE_KB )) ] || return 0
  DETAIL="unpacking needs $(mb $(( $1 + KEEP_FREE_KB ))) free on internal storage, there are $(mb "${free:-0}")"
  return 1
}

# prove NAME ARCHIVE — sets RESULT and DETAIL, and SAW: what the check of the unpacked files ended with. Without SAW nothing is
# noted beside the archive, for example if Android ended a program that was reading it: that says nothing about the backup.
CUT_SHORT="reading it was cut short, so nobody can say whether it is good. Android may have ended the program. Run the test again"
prove() {
  local name="$1" arc="$2" plain need err look rc=0
  RESULT=failed DETAIL="" SAW=""
  if [ -z "$arc" ] && no_key_for "$name"; then RESULT="no key" DETAIL="${NO_KEY_FOR_CHATS}"; return; fi
  if [ -z "$arc" ]; then RESULT=missing DETAIL="there is no backup"; return; fi
  if [ -f "$arc.sha256" ]; then
    ( verify_sidecar "$arc" ) || rc=$?
    [ "$rc" -ne 4 ] || { RESULT="not checked" DETAIL="$CUT_SHORT"; return; }
    [ "$rc" -eq 0 ] || { DETAIL="the checksum is wrong: the file changed after the backup" SAW=2; return; }
  fi
  mkdir -m 700 "$SCRATCH" || { DETAIL="can't create $SCRATCH"; return; }

  plain="$arc"
  if [[ "$arc" = *.age ]]; then
    if [ ! -s "${BACKUP_AGE_IDENTITY:-}" ] || ! command -v age >/dev/null 2>&1; then
      RESULT="checksum only" DETAIL="it is encrypted and the key is not on this phone, so nobody can look inside here. With the key: --key=FILE"
      [ -f "$arc.sha256" ] || { RESULT="not checked"; DETAIL="$DETAIL; there is no checksum either"; }
      return
    fi
    room_for "$(du -k "$arc" | cut -f1)" || { RESULT="no space"; return; }
    plain="$(POCKET_STATE_DIR="$SCRATCH"; maybe_decrypt "$arc")" || { DETAIL="can't be decrypted. Is it the right key?"; return; }
  fi

  safe_and_whole "$plain" || rc=$?
  case "$rc" in
    0) ;;
    4) RESULT="not checked" DETAIL="$CUT_SHORT"; return ;;
    *) DETAIL="it can't be read to its end, or is not one of ours" SAW=2; return ;;
  esac
  need="$(tar --zstd --numeric-owner -tvf "$plain" 2>/dev/null | awk '{s += $3 + 2048} END {printf "%.0f", s / 1024}')"
  room_for "$need" || { RESULT="no space"; return; }
  mkdir "$SCRATCH/files"
  if ! err="$(tar --zstd --no-same-owner -xf "$plain" -C "$SCRATCH/files" 2>&1)"; then
    DETAIL="unpacking failed: $(tail -n 1 <<<"$err" | tr '\t' ' ')"; return
  fi
  [ "$plain" = "$arc" ] || rm -f "$plain"
  chmod -R u+rwX "$SCRATCH/files"
  look=(app "$SCRATCH/files" "$name")
  [ "$name" != chat ] || look=(chat "$SCRATCH/files")
  SAW=0; DETAIL="$(python3 "$CHECK" "${look[@]}" 2>&1)" || SAW=$?
  [ "$SAW" -lt 128 ] || { RESULT="not checked" DETAIL="$CUT_SHORT" SAW=""; return; }
  [ "$SAW" -ne 0 ] || RESULT=proven
  DETAIL="$(tail -n 1 <<<"$DETAIL" | tr '\t' ' ')"
  [ -f "$arc.sha256" ] || DETAIL="$DETAIL (there is no checksum file)"
}

results="" bad=0 section=restore_test
for name in "${names[@]}"; do
  if [ "$name" = chat ]; then arc="$(latest_archive "${BACKUP_DIR}/db" db-)"; else arc="$(latest_archive "${BACKUP_DIR}/apps" "$name-")"; fi
  if [ -n "$archive" ]; then
    # An older one that is fine must not take away the alarm about the newest one, so it has a place of its own.
    # A copy from somewhere else says nothing about the file here, although it has the same name.
    [ "$archive" -ef "${arc:-/}" ] || section=archive_test
    dir=apps; [ "$name" != chat ] || dir=db
    [ "$archive" -ef "${BACKUP_DIR}/$dir/$(basename "$archive")" ] || section=""
    arc="$archive"
  fi
  say "$name: ${arc:-no backup}"
  prove "$name" "$arc"
  empty "$SCRATCH"
  # The rotation has to know, and later nobody can look into an encrypted one.
  why="the backup $(basename "$arc") can't be used: $DETAIL"
  case "${section:+$SAW}" in
    0) note_proven "$arc" || true ;;
    1|3) if [ "$section" = restore_test ] && ! keep_before "$name" "$arc" "$why" && [ "$SAW" -eq 3 ] && never_ran "$name"; then
           RESULT="no data" DETAIL="$DETAIL, and no older backup had it. That is fine if the app has never run. If you use it, its data is missing"
           note_beside "$arc" holds none$'\t'"$DETAIL" || true
         elif [ "$(holds_of "$arc")" != no ]; then note_beside "$arc" holds "$([ "$SAW" -eq 3 ] && echo no || echo broken)"$'\t'"$DETAIL" || true; fi ;;
    2) note_beside "$arc" holds broken$'\t'"$DETAIL" || true ;;
  esac
  # The short look at the beginning can't see such damage, so the older ones may have it too. Go back to one that is proven.
  if [ "$RESULT" = failed ] && [ "$section" = restore_test ] && [ -z "$archive" ]; then
    said="$DETAIL"
    prefix="$name-"; [ "$name" != chat ] || prefix=db-
    while IFS= read -r old; do
      [[ "$old" < "${arc%.age}" ]] || continue
      case "$(holds_of "$old")" in no|none|broken) continue ;; esac
      [ -f "$old" ] || old="$old.age"
      say "$name: the newest one failed. Reading an older one: $(basename "$old")"
      prove "$name" "$old"
      empty "$SCRATCH"
      case "$RESULT" in
        proven) note_proven "$old" || true
                [ -f "${old%.age}.keep" ] || note_beside "$old" keep "$why" || true
                ok "$name: this one is proven, and is kept: $(basename "$old")"
                break ;;
        failed) [ -z "$SAW" ] || note_beside "$old" holds broken$'\t'"$DETAIL" ;;      # a .keep stays: it can be the owner's
        *) break ;;                       # no space or no key: nobody can say, so keep_before had the last word
      esac
    done < <(archives_of "$(dirname "$arc")" "$prefix" | sort -r)
    RESULT=failed DETAIL="$said"
  fi
  case "$RESULT" in
    proven) ok "$name: proven: $DETAIL" ;;
    "no data") warn "$name: nothing to prove: $DETAIL" ;;
    "checksum only") warn "$name: checksum is right, but NOT proven: $DETAIL" ;;
    *) warn "$name: NOT proven ($RESULT): $DETAIL"; bad=1 ;;
  esac
  if [ -z "$archive" ] && is_data_app "$name" && app_gone "$name"; then
    warn "$name: the app on this phone HAS NO DATA any more: $(app_data_dir "$name") is empty or not there. Its backups are kept. If you removed the app yourself, write $(app_switch "$name")=false into .env"
    keep_for_gone "$name"
    bad=1
  fi
  [ "$section" = restore_test ] || name="$(basename "$arc")"
  results+="$name"$'\t'"$RESULT"$'\t'"$DETAIL"$'\t'"$(basename "$arc")"$'\n'
done

if [ -z "$section" ]; then say "this file is not in ${BACKUP_DIR}, so the result is only shown here"
else printf '%s' "$results" | python3 "$CHECK" json | python3 "${POCKET_ROOT}/scripts/ops/alerts.py" record "$section" $all \
  || warn "the result could not be saved for ops/alerts.sh"
fi
[ "$bad" -eq 0 ] || die "not every backup could be proven, see above"
ok "nothing failed"
