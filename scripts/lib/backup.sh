# lib/backup.sh — helpers shared by the backup, restore and update scripts.
# Sourced after lib/common.sh (uses say/ok/warn/die, supervise/unsupervise).
# shellcheck shell=bash

[ -n "${_POCKET_BACKUP_LIB_LOADED:-}" ] && return 0
_POCKET_BACKUP_LIB_LOADED=1

# ── Apps that keep their own data outside the Debian rootfs ──────────────────
# Each of these stores its database, keys and config in $HOME/.pocket/<app> on
# internal storage: not in the rootfs (backup-all.sh) and not under DATA_DIR.
# tests/test_backup_apps.py fails if an install script adds a directory there
# that is missing from this list.
# Two are in DATA_DIR: the webmail's settings and address books (snappymail), and the
# messages sent through forms on the sites (sites-forms), which is one SQLite file.
# Of the assistant only ASSISTANT_SAVED is saved: chats, jobs with their reports, and which
# model it uses. Not its keys, and not run.sh, which starts it.
POCKET_DATA_APPS=(adguard assistant audiobookshelf filebrowser forgejo freshrss kavita
  linkding maddy memos navidrome radicale sites-forms snappymail syncthing trilium
  vaultwarden vikunja wallabag)
ASSISTANT_SAVED=(chats runs jobs.json model.json)

is_data_app() {
  local a
  for a in "${POCKET_DATA_APPS[@]}"; do [ "$a" = "$1" ] && return 0; done
  return 1
}

app_data_dir() {
  case "$1" in
    syncthing) printf '%s\n' "${POCKET_SYNCTHING_HOME:-$HOME/.pocket/syncthing}" ;;
    snappymail)  printf '%s\n' "${DATA_DIR}/snappymail" ;;
    sites-forms) printf '%s\n' "${POCKET_STATE_DIR}/sites-forms.db" ;;
    assistant) printf '%s\n' "${ASSISTANT_HOME:-$HOME/.pocket/assistant}" ;;
    *)         printf '%s\n' "$HOME/.pocket/$1" ;;
  esac
}

# Which of ASSISTANT_SAVED are in this folder, one per line.
assistant_saved() {
  local f
  for f in "${ASSISTANT_SAVED[@]}"; do [ ! -e "$1/$f" ] || printf '%s\n' "$f"; done
}

# Empty folders are no data: an installer that broke off leaves them.
app_has_data() {
  local dir; dir="$(app_data_dir "$1")"
  if [ "$1" = sites-forms ]; then [ -s "$dir" ]; return; fi
  if [ "$1" = assistant ]; then [ -s "$dir/jobs.json" ]; return; fi       # its first file, once somebody uses it
  [ -d "$dir" ] && [ -n "$(find "$dir/" ! -type d -print -quit 2>/dev/null)" ]
}

# The assistant's chats hold lines of logs with names and addresses, and whoever has the card can
# read a backup that isn't encrypted. So they are only saved with a key, like the settings.
# rc 0: there is no key, so APP is in no backup, and that is no fault.
no_key_for() { [ "$1" = assistant ] && [ -z "${BACKUP_AGE_RECIPIENT:-}" ]; }
NO_KEY_FOR_CHATS="the assistant's chats and jobs are only saved encrypted, and there is no key for that yet. How to make one: bash scripts/ops/backup-settings.sh"

# The supervised services that write to an app's data directory, one per line.
app_services() {
  case "$1" in
    freshrss) printf '%s\n' freshrss freshrss-refresh ;;
    linkding) printf '%s\n' linkding linkding-tasks ;;
    maddy)    printf '%s\n' maddy mail-drain ;;
    snappymail)  printf '%s\n' snappymail-fpm ;;
    sites-forms) ;;                   # the panel writes it, see copy_sqlite
    *)        printf '%s\n' "$1" ;;
  esac
}

# ── Stop an app while its files are copied, then start it again ──────────────
# Only services that were running are stopped, and only those are started again.
_BACKUP_STOPPED=()

# Fails if a program could not be ended: its files must not be copied then.
stop_app() {
  local svc running=()
  while IFS= read -r svc; do
    _service_group "$svc" >/dev/null || continue
    hold_service "$svc"
    running+=("$svc")
  done < <(app_services "$1")
  _BACKUP_STOPPED+=("${running[@]}")
  unsupervise "${running[@]}"
}

start_stopped_apps() {
  local svc rc=0
  for svc in ${_BACKUP_STOPPED[@]+"${_BACKUP_STOPPED[@]}"}; do
    release_service "$svc"
    bash "${POCKET_ROOT}/scripts/ops/restart.sh" "$svc" || { warn "could not restart $svc"; rc=1; }
  done
  _BACKUP_STOPPED=()
  return "$rc"
}

# copy_sqlite FROM TO — copy a database while programs use it, into a new file or over
# one that is in use. The panel can be what started the backup, so it isn't stopped.
copy_sqlite() {
  python3 - "$1" "$2" <<'PY'
import sqlite3, sys
try:
    src, dst = (sqlite3.connect(name, timeout=30) for name in sys.argv[1:3])
    src.backup(dst)
    result = dst.execute("PRAGMA integrity_check").fetchone()[0]
    dst.close()
    src.close()
except sqlite3.Error as e:
    result = str(e)
sys.exit(None if result == "ok" else f"{sys.argv[1]}: {result}")
PY
}

# ── Archives ─────────────────────────────────────────────────────────────────
# Newest archive in DIR whose name starts with PREFIX (default: any). Names embed
# an ISO-8601 UTC timestamp, so a lexical sort is chronological; no reliance on
# mtime or on `ls -t`, whose colorized output can corrupt a pipeline. An encrypted
# archive (.age) and its plaintext twin count as one snapshot.
latest_archive() {
  local dir="$1" prefix="${2:-}" f bases=() newest
  [ -d "$dir" ] || return 0
  if [ -n "$prefix" ]; then mapfile -t bases < <(archives_of "$dir" "$prefix"); else      # not a copy with a name of its own
    shopt -s nullglob
    for f in "$dir"/*.tar.zst "$dir"/*.tar.zst.age; do bases+=("${f%.age}"); done
    shopt -u nullglob
  fi
  [ "${#bases[@]}" -gt 0 ] || return 0
  newest="$(printf '%s\n' "${bases[@]}" | sort -u | tail -n1)"
  if [ -f "${newest}.age" ]; then printf '%s\n' "${newest}.age"; else printf '%s\n' "${newest}"; fi
}

# ── What an archive holds ────────────────────────────────────────────────────
# An app that has lost its database makes a good archive all the same, and the rotation would delete the older ones
# with the database in favour of it. So backup-apps.sh looks into each archive while it is readable, and notes beside
# it, in ARCHIVE.holds (without .age), what it saw:
#   yes     what the app can't do without is in it (scripts/ops/verify-backup.py has the list)
#   no      it isn't, and an older archive had it, or nobody can say
#   none    it isn't, and it never was: as far as anybody can see, the app has never run
#   broken  verify-backup.sh has read all of it, and it is damaged
# After a tab comes the reason. No file: from a version before this one, or a run that was killed; nobody knows.
# ARCHIVE.keep, with the reason in it, stands beside an archive that the rotation must leave alone.
note_beside() { printf '%s\n' "$3" > "${1%.age}.$2.part" && mv -f "${1%.age}.$2.part" "${1%.age}.$2"; }      # ARCHIVE KIND TEXT
# Up to v1.3.0 these words could stand beside a good archive, because Android had ended the program that read it. So they count as
# no note, and the archive is looked at once more. What is written now has other words. Also in admin/app.py and mcp/pocket-mcp.py.
IN_DOUBT="broken the archive can't be read to its end"
holds_of() {
  local said="" why=""
  [ -z "$1" ] || [ ! -f "${1%.age}.holds" ] || read -r said why < "${1%.age}.holds" || true
  [ "$said $why" != "$IN_DOUBT" ] || said=""
  printf '%s\n' "$said"
}
in_doubt() {
  local said="" why=""
  [ ! -f "${1%.age}.holds" ] || read -r said why < "${1%.age}.holds" || true
  [ "$said $why" = "$IN_DOUBT" ]
}

# look_into APP PATH: does this archive, or this folder, hold what APP needs? Prints what it saw. rc 0 yes, 1 no,
# 3 no, and there is no trace of a database, 2 the archive can't be read to its end, 4 nobody can say: it is encrypted,
# or a program is missing for it.
look_into() {
  local rc _
  case "$2" in *.age) echo "it is encrypted"; return 4 ;; esac
  for _ in 1 2; do             # twice if Android ended it: that says nothing about the archive
    rc=0
    python3 "${POCKET_ROOT}/scripts/ops/verify-backup.py" holds "$1" "$2" 2>/dev/null || rc=$?
    [ "$rc" -ge 128 ] || break
  done
  case "$rc" in 0|1|2|3) return "$rc" ;; *) return 4 ;; esac
}

# safe_and_whole ARCHIVE: assert_tar_safe, for somebody who notes what it says. tar can't tell an archive that is cut off from
# a zstd that Android has ended, so "can't be read" counts only if a second reader says so too. rc 0 fine, 1 not one of ours,
# 2 it can't be read to its end, 4 nobody can say.
safe_and_whole() {
  local rc _
  for _ in 1 2; do
    rc=0; assert_tar_safe "$1" || rc=$?
    [ "$rc" -eq 2 ] || return "$rc"
    rc=0; python3 "${POCKET_ROOT}/scripts/ops/verify-backup.py" whole "$1" >/dev/null 2>&1 || rc=$?
    [ "$rc" -ne 2 ] || return 2
  done
  return 4
}

# archives_of DIR PREFIX: the archives there with a name that the scripts give, oldest first, without .age. A file that
# somebody put there under a name of their own is not ours to count or to delete.
archives_of() {
  local f time='^[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}-[0-9]{2}Z\.tar\.zst$'
  shopt -s nullglob
  for f in "$1/$2"*.tar.zst "$1/$2"*.tar.zst.age; do
    f="${f%.age}"; if [[ "${f#"$1/$2"}" =~ $time ]]; then printf '%s\n' "$f"; fi
  done | sort -u
  shopt -u nullglob
}

# look_once APP ARCHIVE: like holds_of, but an archive without a note is looked into, and what is seen is noted. Prints
# nothing if nobody can say.
look_once() {
  local said file="${2%.age}" saw rc=0
  said="$(holds_of "$file")"
  if [ -z "$said" ] && [ -f "$file" ]; then           # not there: only its encrypted twin is
    say "looking into $(basename "$file"): does it have the data of $1?"
    saw="$(look_into "$1" "$file")" || rc=$?
    case "$rc" in 0) said=yes saw="" ;; 1|3) said=no ;; 2) said=broken ;; esac
    [ -z "$said" ] || note_beside "$file" holds "$said${saw:+$'\t'$saw}" 2>/dev/null || true
  fi
  printf '%s\n' "$said"
}

# keep_before NAME ARCHIVE WHY: the rotation must leave the newest archive alone that is older than ARCHIVE and has the
# data of NAME (an app, chat or settings). Those that nobody can look into are kept as well, back to one that surely
# has it. rc 1 if there is none.
keep_before() {
  local name="$1" new="${2%.age}" why="$3" old held rc kept=1 dir prefix="$1-"
  dir="$(dirname "$2")"
  [ "$name" != chat ] || prefix=db-
  while IFS= read -r old; do
    [[ "$old" < "$new" ]] || continue
    if is_data_app "$name"; then held="$(look_once "$name" "$old")"; else held="$(holds_of "$old")"; fi
    case "$held" in
      no|none|broken) continue ;;
      yes) rc=0 ;;
      *) rc=0; if is_data_app "$name"; then rc=4; fi ;;
    esac
    [ -f "$old.keep" ] || note_beside "$old" keep "$why"
    kept=0
    [ "$rc" -ne 0 ] || break
  done < <(archives_of "$dir" "$prefix" | sort -r)
  return "$kept"
}

# note_proven ARCHIVE: verify-backup.sh has read all of it, without a fault. The second line of ARCHIVE.holds says so.
note_proven() {
  local first=yes$'\t'
  if [ "$(holds_of "$1")" = yes ]; then
    if is_proven "$1"; then return 0; fi
    IFS= read -r first < "${1%.age}.holds" || true
    [[ "$first" = *$'\t'* ]] || first+=$'\t'
  fi
  note_beside "$1" holds "$first"$'\n'"proven $(date -u +%F)"
}
is_proven() { sed -n 2p "${1%.age}.holds" 2>/dev/null | grep '^proven ' >/dev/null; }

# to_restore DIR PREFIX: the archive that a restore takes if nobody names one, in CHOSEN, and in CHOSEN_WHY the reason if it
# isn't simply the newest. The short look at a new archive doesn't see damage in the middle of a database. So if one failed
# its test and no newer one has passed it, those after it may be damaged as well: then it is the newest one that has.
to_restore() {
  local f newest damaged=""
  newest="$(latest_archive "$1" "$2")" CHOSEN="" CHOSEN_WHY=""
  while IFS= read -r f; do
    if [ "$(holds_of "$f")" = broken ]; then damaged="${damaged:-$f}"
    elif is_proven "$f"; then
      [ -n "$damaged" ] || break
      CHOSEN="$f"; [ -f "$f" ] || CHOSEN="$f.age"
      CHOSEN_WHY="$(basename "$damaged") failed its test, and no newer one has passed it since. So this is the newest one that was read to its end without a fault. If the newest one passes the test (bash scripts/ops/verify-backup.sh ${2%-}), that one is taken"
      return 0
    fi
  done < <(archives_of "$1" "$2" | sort -r)
  case "$(holds_of "$newest")" in no|none|broken) CHOSEN="$(newest_with_data "$1" "$2")" ;; *) CHOSEN="$newest" ;; esac
  if [ -z "$CHOSEN" ]; then CHOSEN="$newest"
  elif [ -n "$damaged" ]; then CHOSEN_WHY="$(basename "$damaged") failed its test, and none has passed it. So nobody knows whether this one is whole"
  elif [ "$CHOSEN" != "$newest" ]; then CHOSEN_WHY="the newest backup, $(basename "$newest"), is without the app's data, so this is the newest one that has it"; fi
}

# kept_by_size APP: the archives that are kept because the next one was much smaller, one per line, the one with the largest
# database last. That is most likely the one with the owner's data, if it was a loss.
noted_bytes() { sed -n '1s/.*(\([0-9][0-9]*\) bytes)$/\1/p' "${1%.age}.holds" 2>/dev/null || true; }
kept_by_size() {
  local f size
  while IFS= read -r f; do
    f="${f%.keep}"
    size="$(noted_bytes "$f")"
    printf '%s %s\n' "${size:-0}" "$f"
  done < <(grep -l ' is much smaller: ' "${BACKUP_DIR}/apps/$1-"*.tar.zst.keep 2>/dev/null) | sort -s -n -k 1,1 | cut -d ' ' -f 2-
}

# newest_with_data DIR PREFIX: like latest_archive, but not one that is known to lack the data.
newest_with_data() {
  local f found=""
  while IFS= read -r f; do
    case "$(holds_of "$f")" in no|none|broken) ;; *) found="$f" ;; esac
  done < <(archives_of "$1" "$2")
  [ -n "$found" ] || return 0
  if [ -f "$found.age" ]; then printf '%s\n' "$found.age"; else printf '%s\n' "$found"; fi
}

# app_gone APP: it had data once, for there are backups with it, and now its folder is empty or not there. Not if .env switches
# the app off: then somebody has removed it. The backups of v1.1.1 have no notes, and there may be some of an app whose
# installation broke off, with nothing but its empty folders. So they are looked into, the newest first, each one once.
app_switch() { case "$1" in snappymail) echo ENABLE_EMAIL ;; sites-forms) echo ENABLE_SITES_FORMS ;; *) module_switches "$1" ;; esac; }
app_gone() {
  local f switch; switch="$(app_switch "$1")"
  if app_has_data "$1"; then return 1; fi
  case "${!switch:-}" in [Ff]alse|FALSE|[Nn]o|NO|[Oo]ff|OFF|0) return 1 ;; esac
  while IFS= read -r f; do case "$(look_once "$1" "$f")" in no|none) ;; *) return 0 ;; esac; done < <(archives_of "${BACKUP_DIR}/apps" "$1-" | sort -r)
  return 1
}
# Its backups must outlive what the app makes at its next start: an empty database, saved every night.
# (With the ~ also one from this very minute is an older one.)
keep_for_gone() { keep_before "$1" "${BACKUP_DIR}/apps/$1-$(date -u +%FT%H-%MZ).tar.zst~" "on $(date -u +%F) the folder of the app was empty or gone" || true; }

# shrunk APP ARCHIVE BYTES: prints the newest older archive with a noted size, if its needed files were more than twice
# as large as BYTES. One without a note, from a run that was killed, is passed over.
# The database was lost and the app has made a new one before anybody saw the gap; or the owner has tidied up.
shrunk() {
  local old last="" bytes=0 noted
  while IFS= read -r old; do
    [[ "$old" < "${2%.age}" ]] && [ "$(holds_of "$old")" = yes ] || continue
    noted="$(sed -n '1s/.*(\([0-9][0-9]*\) bytes)$/\1/p' "$old.holds")"
    if [ -n "$noted" ]; then last="$old" bytes="$noted"; fi
  done < <(archives_of "$(dirname "$2")" "$1-")
  if [ "$bytes" -gt 65536 ] && [ "$bytes" -gt $(( 2 * $3 )) ]; then printf '%s\n' "$last"; fi
}

# never_ran APP: its folder has no trace of a database, and no installer got as far as starting it.
never_ran() {
  local svc rc=0
  while IFS= read -r svc; do if [ -f "${POCKET_STATE_DIR}/${svc}.cmd" ]; then return 1; fi; done < <(app_services "$1")
  look_into "$1" "$(app_data_dir "$1")" >/dev/null || rc=$?
  [ "$rc" -eq 3 ]
}

# encrypt_archive FILE [OUT] — encrypt FILE for BACKUP_AGE_RECIPIENT, into FILE.age or OUT. It
# gets that name when it is complete. Android can end all of this at any moment, and half an
# archive called .age would be the newest backup: for the restore, the rotation and the
# off-device copy.
encrypt_archive() {
  local out="${2:-$1.age}"
  if age -r "${BACKUP_AGE_RECIPIENT}" -o "${out}.part" "$1" && mv -f "${out}.part" "${out}"; then return 0; fi
  rm -f "${out}.part"
  return 1
}

# archive_complete FILE MEMBER — can the whole archive be read, and does it have MEMBER?
# Also finds a card that lost what was written to it.
archive_complete() {
  local members
  members="$(tar --zstd -tf "$1" 2>/dev/null)" && grep -qxF "$2" <<<"${members}"
}

# write_sidecar ARCHIVE — its checksum, in ARCHIVE.sha256. Reading a large archive takes minutes on
# a card, and a backup that was killed meanwhile left an empty file there: the restore then
# called a good archive damaged.
write_sidecar() { sha256sum "$1" | awk '{print $1}' > "$1.sha256.part" && mv -f "$1.sha256.part" "$1.sha256"; }

# Verify <archive>.sha256. A mismatch is fatal; a missing sidecar is a warning,
# because older snapshots may predate sidecars. Exit code 4: Android ended the program that was
# reading, so nobody can say.
verify_sidecar() {
  local arc="$1" stored computed rc=0
  if [ ! -s "$arc.sha256" ]; then        # empty: up to v1.1.0, see write_sidecar
    warn "no .sha256 sidecar for $(basename "$arc") — integrity check skipped"
    return 0
  fi
  stored="$(awk '{print $1}' "$arc.sha256" 2>/dev/null)"
  computed="$(sha256sum "$arc" 2>/dev/null)" || rc=$?
  if [ "$rc" -ge 128 ]; then warn "the program that reads $(basename "$arc") was ended in the middle. Try again"; exit 4; fi
  computed="${computed%% *}"
  [ -n "$stored" ] && [ "$stored" = "$computed" ] \
    || die "sha256 MISMATCH for $arc — stored=$stored computed=$computed (refusing to restore)"
  ok "sha256 match: $(basename "$arc")"
}

# Reject an archive with an absolute path or a `..` component. The backup volume
# can be written by whoever holds the SD card, and restore accepts any file, so a
# crafted tarball could otherwise write outside its target (for example over
# ~/.ssh/authorized_keys). An archive that cannot be listed is rejected too, with rc 2.
assert_tar_safe() {
  local arc="$1" members bad
  members="$(tar --zstd -tf "$arc" 2>/dev/null)" \
    || { warn "REFUSING to extract $arc — it is not a readable .tar.zst"; return 2; }
  bad="$(printf '%s\n' "$members" | grep -E '(^|/)\.\.(/|$)|^/|^[A-Za-z]:' | head -5 || true)"
  if [ -n "$bad" ]; then
    warn "REFUSING to extract $arc — unsafe member(s) detected (zip-slip):"
    printf '%s\n' "$bad" | sed 's/^/    /' >&2
    return 1
  fi
  return 0
}

# drop_old_decrypted — remove the readable copies of restores that Android killed. The name
# has the PID of the restore, so that one that is still running keeps its copy.
drop_old_decrypted() {
  local f pid
  for f in "${POCKET_STATE_DIR}"/.restore-decrypt-*; do
    [ -f "$f" ] || continue
    pid="${f##*.pid}"; pid="${pid%.plain}"
    case "$pid" in ''|*[!0-9]*) ;; *) ! _shows "$pid" restore || continue ;; esac
    rm -f "$f" && say "removed the readable copy that an interrupted restore left"
  done
}

# Print a path to the plaintext of an archive: the input itself, or for .age a
# temporary decrypted copy under POCKET_STATE_DIR that the caller must remove.
# The age PRIVATE key comes from BACKUP_AGE_IDENTITY and is kept off the backup
# volume. Call it as  x="$(maybe_decrypt "$f")" || exit 1  — a `die` in here only
# leaves the subshell.
maybe_decrypt() {
  local in="$1" idf="${BACKUP_AGE_IDENTITY:-}" out
  case "$in" in
    *.age) ;;
    *) printf '%s\n' "$in"; return 0 ;;
  esac
  command -v age >/dev/null 2>&1 || die "archive $in is age-encrypted but 'age' is not installed"
  [ -n "$idf" ] && [ -s "$idf" ] \
    || die "archive $in is encrypted — pass --key=<your age PRIVATE key file>, or set BACKUP_AGE_IDENTITY in .env to it (kept OFF the backup volume), then re-run"
  out="${POCKET_STATE_DIR}/.restore-decrypt-$(basename "$in" | tr -dc 'A-Za-z0-9._-').pid$$.plain"
  state_writable || die "the archive was not opened: ${STATE_UNWRITABLE}"
  drop_old_decrypted
  say "decrypting $(basename "$in") (age, identity off-volume)"
  ( umask 077; age -d -i "$idf" -o "$out" "$in" 2>/dev/null ) \
    || { rm -f "$out"; die "age decrypt failed for $in — is it the right key (--key or BACKUP_AGE_IDENTITY)?"; }
  printf '%s\n' "$out"
}
