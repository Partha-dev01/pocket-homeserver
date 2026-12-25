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
POCKET_DATA_APPS=(adguard audiobookshelf filebrowser forgejo freshrss kavita
  linkding maddy memos navidrome radicale sites-forms snappymail syncthing trilium
  vaultwarden vikunja wallabag)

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
    *)         printf '%s\n' "$HOME/.pocket/$1" ;;
  esac
}

# Empty folders are no data: an installer that broke off leaves them.
app_has_data() {
  local dir; dir="$(app_data_dir "$1")"
  if [ "$1" = sites-forms ]; then [ -s "$dir" ]; return; fi
  [ -d "$dir" ] && [ -n "$(find "$dir/" ! -type d -print -quit 2>/dev/null)" ]
}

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
  shopt -s nullglob
  for f in "$dir/$prefix"*.tar.zst "$dir/$prefix"*.tar.zst.age; do
    bases+=("${f%.age}")
  done
  shopt -u nullglob
  [ "${#bases[@]}" -gt 0 ] || return 0
  newest="$(printf '%s\n' "${bases[@]}" | sort -u | tail -n1)"
  if [ -f "${newest}.age" ]; then printf '%s\n' "${newest}.age"; else printf '%s\n' "${newest}"; fi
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
# because older snapshots may predate sidecars.
verify_sidecar() {
  local arc="$1" stored computed
  if [ ! -s "$arc.sha256" ]; then        # empty: up to v1.1.0, see write_sidecar
    warn "no .sha256 sidecar for $(basename "$arc") — integrity check skipped"
    return 0
  fi
  stored="$(awk '{print $1}' "$arc.sha256" 2>/dev/null)"
  computed="$(sha256sum "$arc" 2>/dev/null | awk '{print $1}')"
  [ -n "$stored" ] && [ "$stored" = "$computed" ] \
    || die "sha256 MISMATCH for $arc — stored=$stored computed=$computed (refusing to restore)"
  ok "sha256 match: $(basename "$arc")"
}

# Reject an archive with an absolute path or a `..` component. The backup volume
# can be written by whoever holds the SD card, and restore accepts any file, so a
# crafted tarball could otherwise write outside its target (for example over
# ~/.ssh/authorized_keys). An archive that cannot be listed is rejected too.
assert_tar_safe() {
  local arc="$1" members bad
  members="$(tar --zstd -tf "$arc" 2>/dev/null)" \
    || { warn "REFUSING to extract $arc — it is not a readable .tar.zst"; return 1; }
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
  mkdir -p "${POCKET_STATE_DIR}"
  drop_old_decrypted
  say "decrypting $(basename "$in") (age, identity off-volume)"
  ( umask 077; age -d -i "$idf" -o "$out" "$in" 2>/dev/null ) \
    || { rm -f "$out"; die "age decrypt failed for $in — is it the right key (--key or BACKUP_AGE_IDENTITY)?"; }
  printf '%s\n' "$out"
}
