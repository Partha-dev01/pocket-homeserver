#!/usr/bin/env bash
#
# ops/restore-settings.sh ARCHIVE --key=FILE [--data-dir=PATH] [--confirm=RESTORE-SETTINGS]
#
# Put the settings and keys from ops/backup-settings.sh back. This is the first step on a
# new phone, before the installer: it works without a .env.
#
#   ARCHIVE      a settings-<UTC>.tar.zst.age. Without it, the newest in BACKUP_DIR/apps,
#                if this phone has a .env already
#   --key        the file with your private age key (starts with AGE-SECRET-KEY-). Delete it
#                from the phone when everything is restored
#   --data-dir   the data folder on this phone, if it is not the same as on the old one:
#                another card has another name. The old path is replaced in all settings
#
# Without the confirm phrase it only opens the archive and says what it would do. Values are
# never printed. What is there already is renamed to NAME.before-restore-<UTC>, not deleted.

set -euo pipefail
. "$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)/lib/common.sh"
. "${POCKET_ROOT}/scripts/lib/backup.sh"

arc="" key="" data="" dry=1
for arg in "$@"; do
  case "$arg" in
    --key=*)      key="${arg#--key=}" ;;
    --data-dir=*) data="${arg#--data-dir=}"; data="${data%/}" ;;
    --confirm=RESTORE-SETTINGS) dry=0 ;;
    -h|--help)    sed -n '3,18p' "$0" | sed 's/^# \{0,1\}//'; exit 0 ;;
    -*)           die "unknown option: $arg" ;;
    *)            [ -z "$arc" ] || die "one archive at a time"; arc="$arg" ;;
  esac
done

ENVF="${POCKET_ENV:-$POCKET_ROOT/.env}"
if [ -f "$ENVF" ] && { [ -z "$arc" ] || [ -z "$key" ]; }; then
  load_env
  [ -n "$arc" ] || arc="$(latest_archive "${BACKUP_DIR}/apps" settings-)"
  [ -n "$key" ] || key="${BACKUP_AGE_IDENTITY:-}"
fi
[ -n "$arc" ] || die "which archive? It is called settings-<date>.tar.zst.age, in the folder backups/apps of your old card or of your copy"
[ -f "$arc" ] || die "no such file: $arc"
[ -n "$key" ] || die "which key? Pass --key=FILE: the file with your private age key, from the place where you keep it"
[ -s "$key" ] || die "no such key file: $key"
command -v age >/dev/null 2>&1 || die "age is not installed. Run: pkg install age"
command -v python3 >/dev/null 2>&1 || die "python3 is not installed. Run: pkg install python"

# ── Open it, on internal storage, for this user only ─────────────────────────
umask 077
rm -rf "$HOME"/.pocket-settings.*           # from a run that Android killed
work="$(mktemp -d "$HOME/.pocket-settings.XXXXXX")"
trap 'rm -rf "$work"' EXIT
trap 'exit 130' INT TERM
verify_sidecar "$arc"
age -d -i "$key" -o "$work/plain" "$arc" 2>/dev/null || die "that key does not open this archive"
assert_tar_safe "$work/plain" || die "the archive failed its safety check — nothing was changed"
mkdir "$work/new"
tar --zstd --no-same-owner -xf "$work/plain" -C "$work/new" || die "could not unpack the archive — nothing was changed"
rm -f "$work/plain"
[ -z "$(find "$work/new" ! -type f ! -type d)" ] && [ -s "$work/new/env" ] \
  && [ -z "$(find "$work/new" -mindepth 1 -maxdepth 1 ! -name env ! -name secrets ! -name auth-gw ! -name state)" ] \
  || die "this is not a settings backup of pocket-homeserver — nothing was changed"

# paths FILE — DATA_DIR and the state folder, as this .env says
paths() {
  env -i HOME="$HOME" PATH="$PATH" PREFIX="${PREFIX:-}" POCKET_ENV="$1" \
    bash -c '. "$1"; load_env; printf "%s\n%s\n" "${DATA_DIR%/}" "$POCKET_STATE_DIR"' _ "$POCKET_ROOT/scripts/lib/common.sh"
}
{ read -r old; read -r state; } < <(paths "$work/new/env") || true
[ -n "${old:-}" ] || die "the .env in this archive has no DATA_DIR — nothing was changed"

if [ -n "$data" ] && [ "$data" != "$old" ]; then
  # The path is also in other settings (music, books) and may be in the files with secrets.
  python3 - "$work/new" "$old" "$data" <<'PY'
import os, re, sys
root, old, new = (os.fsencode(a) for a in sys.argv[1:4])
quoted = lambda path: path.replace(b"'", b"'\\''")      # as setup.sh writes it
for folder, _, names in os.walk(root):
    for name in names:
        path = os.path.join(folder, name)
        with open(path, "rb") as f:
            text = f.read()
        changed = text
        for a, b in {quoted(old): quoted(new), old: new}.items():
            changed = re.sub(re.escape(a) + rb"(?=[/'\"\s:;]|$)", lambda _: b, changed)
        if changed != text:
            with open(path, "wb") as f:
                f.write(changed)
PY
  { read -r now; read -r state; } < <(paths "$work/new/env") || true
  [ "${now:-}" = "$data" ] || die "could not change DATA_DIR from ${old} to ${data} — nothing was changed"
fi
data="${data:-$old}"
there="$data"
while [ ! -e "$there" ]; do there="$(dirname "$there")"; done
if [ ! -w "$there" ]; then
  die "the data folder ${data} can't be written on this phone. Another card has another name; look with: ls /storage
    Then run this again with --data-dir=/storage/<name of the card>/<folder> — nothing was changed"
fi

# ── Say what goes where ──────────────────────────────────────────────────────
targets=()
for item in secrets auth-gw; do [ ! -d "$work/new/$item" ] || targets+=("$item|$data/$item"); done
if [ -d "$work/new/state" ]; then
  while IFS= read -r item; do targets+=("state/$item|$state/$item"); done < <(ls -A "$work/new/state")
fi
targets+=("env|$ENVF")       # last: with it the rest counts as restored
for t in "${targets[@]}"; do
  say "${t#*|}$([ ! -e "${t#*|}" ] || echo " (the present one is renamed)")"
done
if [ "$dry" -eq 1 ]; then
  ok "the archive opens and is complete — nothing was changed"
  say "to put these back, run the same command with --confirm=RESTORE-SETTINGS"
  exit 0
fi

# ── Put it in place ──────────────────────────────────────────────────────────
TS="$(date -u +%Y%m%dT%H%M%SZ)"
for t in "${targets[@]}"; do
  from="$work/new/${t%%|*}" to="${t#*|}"
  mkdir -p "$(dirname "$to")"
  rm -rf "$to.restoring"
  # cp, not mv or tar: a card has no permissions, and setting them would fail there.
  cp -R "$from" "$to.restoring" || { rm -rf "$to.restoring"; die "could not write $to — is the card full? Make room and run this again"; }
  [ ! -e "$to" ] || mv "$to" "$to.before-restore-$TS"
  mv "$to.restoring" "$to"
done

ok "settings and keys are back"
say "What was there before is next to it as *.before-restore-$TS. It holds passwords too: delete it when all is well"
say "next: bash scripts/install.sh   (with --force if this phone already runs the server)"
say "then the chat and the apps, see \"On a new phone\" in docs/BACKUPS.md"
