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
POCKET_DATA_APPS=(adguard audiobookshelf filebrowser forgejo freshrss kavita
  linkding maddy memos navidrome radicale syncthing trilium vaultwarden vikunja wallabag)

is_data_app() {
  local a
  for a in "${POCKET_DATA_APPS[@]}"; do [ "$a" = "$1" ] && return 0; done
  return 1
}

app_data_dir() {
  case "$1" in
    syncthing) printf '%s\n' "${POCKET_SYNCTHING_HOME:-$HOME/.pocket/syncthing}" ;;
    *)         printf '%s\n' "$HOME/.pocket/$1" ;;
  esac
}

app_has_data() {
  local dir; dir="$(app_data_dir "$1")"
  [ -d "$dir" ] && [ -n "$(ls -A "$dir" 2>/dev/null)" ]
}

# The supervised services that write to an app's data directory, one per line.
app_services() {
  case "$1" in
    freshrss) printf '%s\n' freshrss freshrss-refresh ;;
    linkding) printf '%s\n' linkding linkding-tasks ;;
    maddy)    printf '%s\n' maddy mail-drain ;;
    *)        printf '%s\n' "$1" ;;
  esac
}

# ── Stop an app while its files are copied, then start it again ──────────────
# Only services that were running are stopped, and only those are started again.
_BACKUP_STOPPED=()

stop_app() {
  local svc pid i
  while IFS= read -r svc; do
    _supervisor_alive "$POCKET_STATE_DIR/$svc.pid" "$svc" || continue
    pid="$(cat "$POCKET_STATE_DIR/$svc.pid")"
    _BACKUP_STOPPED+=("$svc")
    hold_service "$svc"
    unsupervise "$svc"
    # unsupervise only sends the signal. Wait for the process group to exit, so
    # nothing is still writing when the copy starts.
    for i in $(seq 1 30); do
      pgrep -g "$pid" >/dev/null 2>&1 || break
      [ "$i" -lt 30 ] || { warn "$svc did not stop in 15s — killing it"; kill -KILL "-$pid" 2>/dev/null || true; }
      sleep 0.5
    done
  done < <(app_services "$1")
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

# Verify <archive>.sha256. A mismatch is fatal; a missing sidecar is a warning,
# because older snapshots may predate sidecars.
verify_sidecar() {
  local arc="$1" stored computed
  if [ ! -f "$arc.sha256" ]; then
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
    || die "archive $in is encrypted — set BACKUP_AGE_IDENTITY in .env to your age PRIVATE key file (kept OFF the backup volume), then re-run"
  out="${POCKET_STATE_DIR}/.restore-decrypt-$(basename "$in" | tr -dc 'A-Za-z0-9._-').plain"
  mkdir -p "${POCKET_STATE_DIR}"
  say "decrypting $(basename "$in") (age, identity off-volume)"
  ( umask 077; age -d -i "$idf" -o "$out" "$in" 2>/dev/null ) \
    || { rm -f "$out"; die "age decrypt failed for $in — check BACKUP_AGE_IDENTITY"; }
  printf '%s\n' "$out"
}
