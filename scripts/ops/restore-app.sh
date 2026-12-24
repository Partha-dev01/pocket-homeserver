#!/usr/bin/env bash
#
# ops/restore-app.sh <app> — restore one app's data from ops/backup-apps.sh.
#
#   bash scripts/ops/restore-app.sh vaultwarden                  # dry run: checks + plan
#   bash scripts/ops/restore-app.sh vaultwarden --confirm=RESTORE-APP
#   bash scripts/ops/restore-app.sh vaultwarden --from=<archive> --confirm=RESTORE-APP
#
# The dry run already verifies the checksum, decrypts the archive and lists it, so
# it also answers "could I restore this?" without changing anything. For an .age
# archive pass --key=<your age private key file>, or set BACKUP_AGE_IDENTITY to it.
#
# The current data is renamed to <dir>.before-restore-<UTC>, never deleted.
# Install the app first on a new phone (scripts/apps/<app>.sh), then restore.

set -euo pipefail
_scripts="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
. "${_scripts}/lib/common.sh"
. "${_scripts}/lib/backup.sh"

load_env
require_var DATA_DIR "folder on your large volume / SD card"

app="" from="" dry=1
for arg in "$@"; do
  case "$arg" in
    --confirm=RESTORE-APP) dry=0 ;;
    --from=*)  from="${arg#--from=}" ;;
    --key=*)   BACKUP_AGE_IDENTITY="${arg#--key=}" ;;
    -h|--help) sed -n '3,16p' "$0" | sed 's/^# \{0,1\}//'; exit 0 ;;
    -*)        die "unknown option: $arg" ;;
    *)         [ -z "$app" ] || die "one app at a time (got '$app' and '$arg')"; app="$arg" ;;
  esac
done
[ -n "$app" ] || die "usage: ops/restore-app.sh <app> [--from=<archive>] [--key=<file>] [--confirm=RESTORE-APP]"
is_data_app "$app" || die "unknown app '$app' — known: ${POCKET_DATA_APPS[*]}"

if [ -z "$from" ]; then
  to_restore "${BACKUP_DIR}/apps" "${app}-"
  from="$CHOSEN"
  [ -z "$CHOSEN_WHY" ] || warn "taking $(basename "$from"): ${CHOSEN_WHY}. For another one: --from=<archive>"
fi
[ -n "$from" ] && [ -f "$from" ] || die "no backup of '$app' in ${BACKUP_DIR}/apps — pass --from=<archive>"
case "$(basename "$from")" in
  "${app}-"*) ;;
  *) die "$(basename "$from") is not a backup of '$app'" ;;
esac

# ── Check everything before touching the live data ───────────────────────────
verify_sidecar "$from"
plain="$(maybe_decrypt "$from")" || exit 1
new="" inner=""
cleanup() {
  [ "$plain" = "$from" ] || rm -f "$plain"
  [ -z "$new" ] || rm -rf "$new"
  [ -z "$inner" ] || rm -rf "$inner"
  start_stopped_apps || true
}
trap cleanup EXIT
trap 'exit 130' INT TERM
assert_tar_safe "$plain" || die "the archive failed its safety check — nothing was changed"

dir="$(app_data_dir "$app")"
aside="${dir}.before-restore-$(date -u +%Y%m%dT%H%M%SZ)"
say "archive : $from"
say "target  : $dir"
if [ "$dry" -eq 1 ]; then
  ok "the archive is readable — nothing was changed"
  say "to restore it: bash scripts/ops/restore-app.sh $app --from=$from --confirm=RESTORE-APP"
  exit 0
fi

state_writable || die "nothing was changed: ${STATE_UNWRITABLE}"      # without it a running app isn't found, and not stopped

# These two are in DATA_DIR. A card has no permissions, and tar would fail when it sets
# them, so unpack on internal storage first.
case "$app" in snappymail|sites-forms)
  inner="$(mktemp -d)"
  tar --zstd --no-same-owner -xf "$plain" -C "$inner" || die "extract failed — the live data was not touched" ;;
esac
if [ "$app" = sites-forms ]; then
  [ -s "$inner/sites-forms.db" ] || die "there is no sites-forms.db in the archive — nothing was changed"
  mkdir -p "$(dirname "$dir")"
  if [ -s "$dir" ] && ! copy_sqlite "$dir" "$aside"; then
    warn "the present database is damaged — setting it aside as it is"
    for part in "" -wal -shm; do [ ! -e "$dir$part" ] || mv -f "$dir$part" "$aside$part"; done
  fi
  copy_sqlite "$inner/sites-forms.db" "$dir" || die "could not write $dir — what was there before is in $aside"
  ok "restored $app"
  if [ -e "$aside" ]; then say "previous data kept at $aside — delete it once you have checked it"; fi
  exit 0
fi

# ── Extract beside the live data, then swap ──────────────────────────────────
mkdir -p "$(dirname "$dir")"
new="${dir}.restoring-$$"
( umask 077; mkdir "$new" )
if [ -n "$inner" ]; then cp -R "$inner/." "$new/"
else tar --zstd --no-same-owner -xf "$plain" -C "$new"
fi || die "extract failed — the live data was not touched"
stop_app "$app"
if [ "$app" = assistant ]; then
  # Its launcher and keys are those of this phone, never from an archive: whoever has the card
  # can write one. A key belongs to the address it was given for, so it stays only with that.
  find "$new" ! -type f ! -type d -delete
  for f in "$new"/* "$new"/.[!.]*; do
    case " ${ASSISTANT_SAVED[*]} " in *" ${f##*/} "*) ;; *) rm -rf "$f" ;; esac
  done
  for f in run.sh panel.key; do [ ! -f "$dir/$f" ] || cp -p "$dir/$f" "$new/$f"; done
  if [ -s "$dir/model.key" ]; then
    if cmp -s "$dir/model.json" "$new/model.json"; then cp -p "$dir/model.key" "$new/model.key"
    else warn "the backup has another model, so the key of the present one was not kept: enter it again on the page Assistant, under Model"; fi
  fi
fi
if [ -e "$dir" ]; then mv "$dir" "$aside"; fi
if ! mv "$new" "$dir"; then
  if [ -e "$aside" ]; then mv "$aside" "$dir"; fi
  die "could not move the restored data into place — the previous data is back"
fi
new=""
start_stopped_apps || die "data restored, but the app did not start — see ${POCKET_LOG_DIR}"

ok "restored $app"
if [ -e "$aside" ]; then say "previous data kept at $aside — delete it once you have checked the app"; fi
