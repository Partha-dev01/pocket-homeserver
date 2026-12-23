#!/usr/bin/env bash
#
# mcp/update-app.sh COMPONENT — bring one app to the version that this copy of
# pocket-homeserver is made for, if an older one is installed. The MCP server starts it.
#
# After a `git pull`, config/versions.env has newer versions than the phone. This installs
# one of them with ops/update.sh, which copies the app's data first, watches the new version
# and puts the old one back if it doesn't run. For that it needs the old version's pin, which
# is looked up in the git history. Without a way back, or without a backup, nothing changes.
#
# The version and its checksum come only from config/versions.env, never from the caller.
# After a failure the same version is not tried again until
# ${POCKET_STATE_DIR}/update-failed-COMPONENT is removed.

set -euo pipefail
. "$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)/lib/common.sh"
. "${POCKET_ROOT}/scripts/lib/backup.sh"

load_env
require_var DATA_DIR "folder on your large volume / SD card"

UPDATE="${POCKET_ROOT}/scripts/ops/update.sh"
VERSIONS="${POCKET_ROOT}/config/versions.env"
name="${1:-}"
[[ "$name" =~ ^[a-z][a-z0-9-]*$ ]] || die "usage: mcp/update-app.sh COMPONENT   (see scripts/ops/update.sh --list)"

# The owner updates these: the ways into the phone, and a database that can't go back.
# pocket-mcp.py has the same list.
case "$name" in
  matrix|cloudflared|tailscale) die "'$name' is updated by the owner only: see docs/UPDATING.md" ;;
esac

# update.sh has the table of components and knows how to read and write a pin.
eval "$(sed -n '/^get_default() {/,/^}/p; /^set_pin() {/,/^}/p; /^mentions() {/,/^}/p' "$UPDATE")"
declare -F get_default set_pin mentions >/dev/null || die "scripts/ops/update.sh has changed: this script needs its functions"
row="$(grep -E "^reg ${name} " "$UPDATE" || true)"
[ -n "$row" ] || die "'$name' can't be updated this way: see scripts/ops/update.sh --list"
eval "set -- ${row#reg }"
vervar="$2" shavar="$3" tier="$6" probe="$8"

refuse_during_panic
if is_held _everything; then die "a restore is running"; fi

rc=0; take_lock .update || rc=$?
case "$rc" in
  0) ;;
  1) die "another update is running" ;;
  *) die "no update: ${STATE_UNWRITABLE}" ;;
esac
before="${POCKET_STATE_DIR}/versions.env.before-update" ours="${POCKET_STATE_DIR}/versions.env.during-update" old_file=""
# While update.sh runs, versions.env has the old pin, so that it can go back. Put it right
# again, unless somebody else has changed the file in the meantime.
put_pins_back() {
  if [ -f "$before" ] && cmp -s "$VERSIONS" "$ours"; then cp -f "$before" "$VERSIONS"; fi
  rm -f "$before" "$ours"
}
put_pins_back                         # from an update that Android ended half-way
trap 'put_pins_back; drop_lock .update; rm -f "$old_file"' EXIT
trap 'exit 130' INT TERM

new="$(get_default "$VERSIONS" "$vervar")" newsha="-"
[ "$shavar" = "-" ] || newsha="$(get_default "$VERSIONS" "$shavar")"
[[ "$new" =~ [0-9]\.[0-9] ]] || die "$name has no fixed version here ('$new')"
[ "$probe" != "-" ] || die "$name can't tell its version, so it is not clear whether there is an update"
installed="$(proot-distro login debian -- bash -lc "$probe 2>&1 | head -5" </dev/null 2>/dev/null || true)"
if mentions "$installed" "$new"; then ok "$name $new is already installed"; exit 0; fi

failed="${POCKET_STATE_DIR}/update-failed-${name}"
if [ -f "$failed" ] && [ "$(cut -d' ' -f1 "$failed")" = "${new#v}" ]; then
  die "the update of $name to $new failed before, on $(cut -d' ' -f2 "$failed"). To try it again, remove $failed"
fi

# ── The way back: the pin of the version that is installed ───────────────────
command -v git >/dev/null 2>&1 || die "git is missing, so the old version's checksum can't be found"
old="" oldsha="-"
old_file="$(mktemp "${POCKET_STATE_DIR}/versions.XXXXXX")"
while IFS= read -r rev; do
  git -C "$POCKET_ROOT" show "$rev:config/versions.env" >"$old_file" 2>/dev/null || continue
  pin="$(get_default "$old_file" "$vervar")"
  if [ -n "$pin" ] && [ "$pin" != "$new" ] && mentions "$installed" "$pin"; then
    old="$pin"
    [ "$shavar" = "-" ] || oldsha="$(get_default "$old_file" "$shavar")"
    break
  fi
done < <(git -C "$POCKET_ROOT" rev-list -n 300 HEAD -- config/versions.env 2>/dev/null)
[ -n "$old" ] && [ -n "$oldsha" ] \
  || die "no way back: the installed version of $name is not in the history of config/versions.env. The owner can update it with docs/UPDATING.md"
[ "$(printf '%s\n' "${old#v}" "${new#v}" | sort -V | tail -n1)" = "${new#v}" ] \
  || die "the installed $name ($old) is newer than $new: nothing to do"

# ── A backup of what update.sh doesn't copy itself ───────────────────────────
if [ "$name" = pingvin ]; then
  full="$(latest_archive "${BACKUP_DIR}/rootfs")"
  [ -n "$full" ] && [ -n "$(find "$full" -mmin -1440)" ] \
    || die "Pingvin's database is only in a backup of the system, and there is none from the last 24 hours. Make one first: scripts/ops/backup-all.sh"
fi

# ── Update ───────────────────────────────────────────────────────────────────
say "updating $name ($tier) from $old to $new"
cp -f "$VERSIONS" "$before"
cp -f "$VERSIONS" "$ours"
set_pin "$ours" "$vervar" "$old"
[ "$shavar" = "-" ] || set_pin "$ours" "$shavar" "$oldsha"
cp -f "$ours" "$VERSIONS"
args=("$name" --to "$new")
[ "$shavar" = "-" ] || args+=(--sha256 "$newsha")
copies() { compgen -G "$VERSIONS.bak-*" | wc -l; }
started="$(copies || true)"
if bash "$UPDATE" "${args[@]}" --confirm; then
  rm -f "$failed"
  ok "$name $new runs"
  exit 0
fi
# update.sh writes a copy of versions.env right before it installs anything.
if [ "$(copies || true)" -gt "$started" ]; then
  printf '%s %s\n' "${new#v}" "$(date -u +%F)" >"$failed"
fi
die "the update of $name to $new failed: see above for what runs now"
