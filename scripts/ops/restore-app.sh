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
# archive set BACKUP_AGE_IDENTITY to your age private key file.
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
    -h|--help) sed -n '3,16p' "$0" | sed 's/^# \{0,1\}//'; exit 0 ;;
    -*)        die "unknown option: $arg" ;;
    *)         [ -z "$app" ] || die "one app at a time (got '$app' and '$arg')"; app="$arg" ;;
  esac
done
[ -n "$app" ] || die "usage: ops/restore-app.sh <app> [--from=<archive>] [--confirm=RESTORE-APP]"
is_data_app "$app" || die "unknown app '$app' — known: ${POCKET_DATA_APPS[*]}"

[ -n "$from" ] || from="$(latest_archive "${BACKUP_DIR}/apps" "${app}-")"
[ -n "$from" ] && [ -f "$from" ] || die "no backup of '$app' in ${BACKUP_DIR}/apps — pass --from=<archive>"
case "$(basename "$from")" in
  "${app}-"*) ;;
  *) die "$(basename "$from") is not a backup of '$app'" ;;
esac

# ── Check everything before touching the live data ───────────────────────────
verify_sidecar "$from"
plain="$(maybe_decrypt "$from")" || exit 1
new=""
cleanup() {
  [ "$plain" = "$from" ] || rm -f "$plain"
  [ -z "$new" ] || rm -rf "$new"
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

# ── Extract beside the live data, then swap ──────────────────────────────────
mkdir -p "$(dirname "$dir")"
new="${dir}.restoring-$$"
( umask 077; mkdir "$new" )
tar --zstd --no-same-owner -xf "$plain" -C "$new" || die "extract failed — the live data was not touched"
stop_app "$app"
if [ -e "$dir" ]; then mv "$dir" "$aside"; fi
if ! mv "$new" "$dir"; then
  if [ -e "$aside" ]; then mv "$aside" "$dir"; fi
  die "could not move the restored data into place — the previous data is back"
fi
new=""
start_stopped_apps || die "data restored, but the app did not start — see ${POCKET_LOG_DIR}"

ok "restored $app"
if [ -e "$aside" ]; then say "previous data kept at $aside — delete it once you have checked the app"; fi
