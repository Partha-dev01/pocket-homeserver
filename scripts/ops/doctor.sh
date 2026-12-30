#!/usr/bin/env bash
#
# doctor.sh — read-only preflight + self-test for pocket-homeserver.
#
# Surfaces the phone-specific gotchas the rest of the codebase already knows about
# (exFAT can't safely hold an app database, the Termux:Boot/API addons must be
# present, a wake-lock must be held, duplicate ports, a service stuck crash-looping)
# as one pass / warn / FAIL report with the exact fix. It NEVER changes anything,
# and it never prints secret values — only "set" / "MISSING" / "placeholder".
#
# Usage:
#   scripts/ops/doctor.sh            # run all checks, advisory (always exit 0)
#   scripts/ops/doctor.sh --strict   # exit non-zero if any check FAILED (CI/hooks)
#   scripts/ops/doctor.sh --json     # the same checks for a program to read
#                                    # {"ok":N,"warn":N,"fail":N,"checks":[{"section","level","text"}]}
#
# It runs advisory at the end of install.sh (fail-soft), from ./pocket.sh, or any
# time you want a health snapshot.

set -uo pipefail
. "$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)/lib/common.sh"

STRICT=0 JSON=0
for arg in "$@"; do
  case "$arg" in
    --strict)  STRICT=1 ;;
    --json)    JSON=1 ;;
    *) die "usage: doctor.sh [--strict] [--json]" ;;
  esac
done
# With --json only the document goes to stdout, whatever a check or .env prints.
if [ "$JSON" -eq 1 ]; then exec 3>&1 1>/dev/null; fi

pass_n=0 warn_n=0 fail_n=0 section="" checks=()
_json() { local s="${1//\\/\\\\}"; s="${s//\"/\\\"}"; printf '"%s"' "${s//[[:cntrl:]]/ }"; }
_note() { [ "$JSON" -eq 0 ] || checks+=("{\"section\":$(_json "$section"),\"level\":\"$1\",\"text\":$(_json "$2")}"); }
_p() { printf '  %s[ ok ]%s %s\n' "$_c_grn" "$_c_rst" "$*"; _note ok "$*"; pass_n=$((pass_n + 1)); }
_w() { printf '  %s[warn]%s %s\n' "$_c_ylw" "$_c_rst" "$*"; _note warn "$*"; warn_n=$((warn_n + 1)); }
_f() { printf '  %s[FAIL]%s %s\n' "$_c_red" "$_c_rst" "$*"; _note fail "$*"; fail_n=$((fail_n + 1)); }
_section() { section="$*"; printf '\n%s== %s ==%s\n' "$_c_blu" "$*" "$_c_rst"; }

on_termux() { [ -n "${TERMUX_VERSION:-}" ] || [ -d /data/data/com.termux ]; }

echo "pocket-homeserver doctor — read-only diagnostics"

# ── Configuration (.env) ─────────────────────────────────────────────────────
_section "Configuration"
version="$(pocket_version)"
[ -z "$version" ] || _p "pocket-homeserver $version"
envf="${POCKET_ENV:-$POCKET_ROOT/.env}"
if [ -f "$envf" ]; then
  _p ".env present ($envf)"
  set -a
  # shellcheck disable=SC1090
  . "$envf"
  [ -f "$POCKET_ROOT/config/versions.env" ] && . "$POCKET_ROOT/config/versions.env"
  set +a
  _apply_env_defaults
  # Required vars — report presence only, NEVER the value.
  for v in DOMAIN DATA_DIR CF_TUNNEL_TOKEN ADMIN_PASSWORD; do
    val="${!v:-}"
    case "$val" in
      "")                                  _f "$v is MISSING — set it in .env" ;;
      example.com|*XXXX-XXXX*|changeme|CHANGEME) _f "$v still holds a placeholder — set a real value" ;;
      *)                                   _p "$v is set" ;;
    esac
  done
else
  _f ".env not found at $envf — copy .env.example to .env and edit it (see docs/SETUP.md)"
fi
# The panel is a copy, and goes on running as it was started: after `git pull` it is the old one.
if [ "${ENABLE_ADMIN:-true}" = true ] && [ -f "$HOME/pocket-admin/app.py" ] && [ -f "$POCKET_ROOT/admin/app.py" ]; then
  sum_of() { sha256sum < "$1" 2>/dev/null | cut -d' ' -f1; }
  state="${POCKET_STATE_DIR:-/nonexistent}"
  want="$(sum_of "$POCKET_ROOT/admin/app.py")"
  if [ "$(sum_of "$HOME/pocket-admin/app.py")" != "$want" ]; then
    _w "the files in this folder are newer than the admin panel. What this version needs stands in CHANGELOG.md under Update. If you are not sure, bash scripts/install.sh --force is always enough, but takes longer"
  elif [ "$(cat "$state/adminweb.sum" 2>/dev/null || true)" != "$want" ] && _supervisor_alive "$state/adminweb.pid" adminweb; then
    _w "the new admin panel is in place, but the old one still runs: bash scripts/ops/restart.sh adminweb"
  fi
fi

if [ -f "$POCKET_ROOT/config/versions.env" ]; then
  _p "config/versions.env present (central pin manifest)"
else
  _w "config/versions.env missing — steps fall back to inline pins (see docs/UPDATING.md)"
fi

# ── Storage tiers ────────────────────────────────────────────────────────────
_section "Storage"
if [ -n "${DATA_DIR:-}" ]; then
  if [ -d "$DATA_DIR" ]; then
    if data_dir_wrong; then _f "$DATA_DIR_WRONG"; else _p "DATA_DIR exists ($DATA_DIR)"; fi
    [ -w "$DATA_DIR" ] && _p "DATA_DIR is writable" || _f "DATA_DIR is not writable"
    free="$(df -h "$DATA_DIR" 2>/dev/null | awk 'NR==2{print $4}')"
    [ -n "$free" ] && _p "DATA_DIR free space: $free"
    fstype="$(stat -f -c '%T' "$DATA_DIR" 2>/dev/null || true)"
    case "$fstype" in
      exfat|msdos|vfat|fuseblk)
        _w "DATA_DIR filesystem is '$fstype' — fine for bulk files + backups, but an app DATABASE (SQLite/WAL) must NOT live here. Keep DB-backed apps on ext4 inside the userland (storage-tier rule)." ;;
      "") _w "could not determine DATA_DIR filesystem type" ;;
      *)  _p "DATA_DIR filesystem: $fstype" ;;
    esac
  else
    _f "DATA_DIR does not exist: $DATA_DIR"
  fi
else
  _w "DATA_DIR not set — skipping storage checks"
fi

# ── Debian userland (proot) ──────────────────────────────────────────────────
_section "Debian userland (proot)"
if command -v proot-distro >/dev/null 2>&1; then
  _p "proot-distro installed"
  if proot-distro list 2>/dev/null | grep -qiE 'debian.*installed' || proot-distro login debian -- true 2>/dev/null; then
    _p "debian userland reachable"
  else
    _w "debian userland not installed yet — run scripts/install.sh (step: userland)"
  fi
elif on_termux; then
  _f "proot-distro not installed — pkg install proot-distro (see docs/SETUP.md)"
else
  _w "proot-distro absent (expected when not on the phone)"
fi

# ── Termux integration (only meaningful on the phone) ────────────────────────
_section "Termux integration"
if on_termux; then
  [ -d "$HOME/.termux/boot" ] \
    && _p "Termux:Boot dir present (~/.termux/boot)" \
    || _w "no ~/.termux/boot — install the Termux:Boot addon for reboot survival (docs/SETUP.md)"
  command -v termux-wake-lock >/dev/null 2>&1 \
    && _p "termux-wake-lock available" \
    || _w "termux-wake-lock missing — install Termux:API so the server holds a wake-lock"
  # The command alone proves nothing: without the Termux:API app it never returns.
  if grep -q 4242 <<<"$(timeout -k 5 "${TERMUX_API_WAIT_SECS:-15}" termux-job-scheduler --pending 2>/dev/null </dev/null || true)"; then
    _p "the 15-minute watchdog is registered"
  else
    _w "no watchdog: a service that Android stops stays down until a reboot. Install the Termux:API app (F-Droid), open it once, then: bash scripts/steps/75-install-boot.sh"
  fi
else
  _w "not running under Termux — skipping phone-integration checks"
fi

# ── Services & ports ─────────────────────────────────────────────────────────
_section "Services & ports"
if [ -f "$envf" ]; then
  dups="$(grep -oE '^[A-Z0-9_]*PORT=[0-9]+' "$envf" 2>/dev/null | sed 's/.*=//' | sort | uniq -d)"
  if [ -n "$dups" ]; then
    _f "duplicate port(s) configured in .env: $(echo "$dups" | tr '\n' ' ')"
  else
    _p "no duplicate *_PORT values in .env"
  fi
fi
for proc in cloudflared caddy conduwuit; do
  if pgrep -f "$proc" >/dev/null 2>&1; then
    _p "$proc process running"
  else
    _w "$proc not running (fine if it isn't installed/started yet)"
  fi
done
if [ -n "${CADDY_PORT:-}" ] && command -v curl >/dev/null 2>&1; then
  if curl -fsS -m 4 -o /dev/null "http://${CADDY_BIND:-127.0.0.1}:${CADDY_PORT}/" 2>/dev/null; then
    _p "Caddy edge reachable on ${CADDY_BIND:-127.0.0.1}:${CADDY_PORT}"
  else
    _w "Caddy edge not reachable on ${CADDY_BIND:-127.0.0.1}:${CADDY_PORT} (fine if the stack isn't up)"
  fi
fi

# Up to v1.1.1, see mend_visit_logs in lib/edge.sh.
caddy_dir="$(debian_rootfs)/etc/caddy" loud=""
if [ -f "$caddy_dir/Caddyfile" ] && ! grep -Eqs '^[[:space:]]*exclude[[:space:]].*http\.log\.access' "$caddy_dir/Caddyfile"; then loud="Caddy's own log"
elif grep -qs 'sites-access\.log' "$caddy_dir/apps/sites.caddy" && ! grep -qs 'no_hostname' "$caddy_dir/apps/sites.caddy"; then loud="the log of your sites"; fi
[ -z "$loud" ] || _w "visits to your apps are written into $loud, with the whole address. To change that: bash scripts/steps/70-install-admin.sh"
# Since v1.2.1, _vhost_gate in lib/edge.sh: from an older backup, or in a file that was changed by hand, it can be missing.
# Files of apps that are switched off count too, they are published again as they are.
open=""
for f in "$caddy_dir"/apps/*.caddy "$caddy_dir"/apps/*.caddy.off "$caddy_dir"/apps/*.caddy.held; do
  if grep -Eqs '^[[:space:]]*forward_auth[[:space:]]+@gated' "$f" && ! grep -Eq '^[[:space:]]*forward_auth[[:space:]]+@authgw_dots' "$f"; then open+=" ${f##*/}"; fi
done
[ -z "$open" ] || _f "strangers can get past the Matrix sign-in with an address like /page/../health:${open}. To change that: bash scripts/steps/60-install-auth-gw.sh"

# ── Alerts and backups: what the last checks of ops/alerts.sh found ──────────
_section "Alerts and backups"
if command -v python3 >/dev/null 2>&1; then
  while IFS=$'\t' read -r level text; do
    case "$level" in ok) _p "$text" ;; warn) _w "$text" ;; fail) _f "$text" ;; esac
  done < <(python3 "$POCKET_ROOT/scripts/ops/alerts.py" doctor 2>/dev/null)
fi

# ── Assistant ────────────────────────────────────────────────────────────────
_section "Assistant"
as_home="${ASSISTANT_HOME:-$HOME/.pocket/assistant}"; as_pid="${POCKET_STATE_DIR:-/nonexistent}/assistant.pid"
if [ "${ENABLE_ASSISTANT:-false}" != "true" ]; then
  _p "the assistant is off (optional: docs/ASSISTANT.md)"
else
  [ "${ENABLE_ADMIN:-true}" != "false" ] || _w "the assistant is on, but the admin panel with its page is off (ENABLE_ADMIN in .env)"
  if [ ! -s "$as_home/panel.key" ] || [ ! -f "${as_pid%.pid}.cmd" ]; then
    _w "the assistant is switched on, but not installed: bash scripts/steps/91-install-assistant.sh"
  else
    if panic_stops assistant; then _p "the assistant is stopped by the panic"
    elif _supervisor_alive "$as_pid" assistant; then _p "the assistant runs"
    else _f "the assistant does not run: bash scripts/ops/restart.sh assistant"; fi
    if grep -q '"where": *"none"' "$as_home/model.json" 2>/dev/null; then _p "the assistant answers without a language model, as you chose"
    elif ! grep -q '"where": *"' "$as_home/model.json" 2>/dev/null; then _w "nobody has chosen yet how the assistant answers, with or without a language model: admin panel, page Assistant, Model"; fi
  fi
fi

# ── Health (crash-loop / DEGRADED markers) ───────────────────────────────────
_section "Health"
deg=0
if [ -n "${POCKET_STATE_DIR:-}" ] && [ -d "$POCKET_STATE_DIR" ]; then
  shopt -s nullglob
  for m in "$POCKET_STATE_DIR"/*.degraded; do
    deg=1
    _f "DEGRADED: $(basename "$m" .degraded) is crash-looping — $(tr '\t' ' ' < "$m" 2>/dev/null) (see docs/RESILIENCE.md)"
  done
  shopt -u nullglob
fi
[ "$deg" -eq 0 ] && _p "no DEGRADED / crash-loop markers"
if [ -n "${POCKET_STATE_DIR:-}" ]; then
  [ -z "$(panic_mode)" ] \
    || _w "a $(panic_mode) panic is active, so services are stopped on purpose. End it with: bash ${POCKET_ROOT}/scripts/start-stack.sh"
fi

# ── Things that go unnoticed ─────────────────────────────────────────────────
_section "Switches, restores and backups"
if [ -f "$envf" ] && [ -n "${DATA_DIR:-}" ]; then
  while read -r reason name; do
    [ -n "$name" ] || continue
    _w "$name is in use, but .env says $reason, so the next restart takes it away. To keep it, change that line to ${reason%%=*}=$([ "${reason%%=*}" = MCP_TRANSPORT ] && echo http || echo true)"
  done <<<"$(in_use_but_off)"
  shopt -s nullglob
  for f in "$POCKET_STATE_DIR"/*.cmd; do
    name="$(basename "$f" .cmd)"
    if reason="$(module_off "$name")" && ! _service_group "$name" >/dev/null; then _p "$name is installed and switched off in .env ($reason)"; fi
  done
  settings=("$BACKUP_DIR"/apps/settings-*.tar.zst.age)
  shopt -u nullglob
  if restore_unfinished; then _f "$(unfinished_help)"; fi
  if [ -e "$POCKET_STATE_DIR/update-unfinished" ]; then _w "an update was interrupted, so some programs are still the old ones. To go on with it: bash scripts/install.sh"; fi
  if [ "${#settings[@]}" -gt 0 ]; then _p "settings and keys: last saved in $(basename "${settings[-1]}")"
  else _w "your settings and keys (.env, secrets) are in no backup. To change that: bash scripts/ops/backup-settings.sh"; fi
fi

# ── Summary ──────────────────────────────────────────────────────────────────
if [ "$JSON" -eq 1 ]; then
  printf '{"ok":%d,"warn":%d,"fail":%d,"checks":[\n%s\n]}\n' "$pass_n" "$warn_n" "$fail_n" \
    "$(IFS=$'\n'; printf '%s' "${checks[*]}" | sed '$!s/$/,/')" >&3
fi
_section "Summary"
printf '  %d ok, %s%d warn%s, %s%d FAIL%s\n' \
  "$pass_n" "$_c_ylw" "$warn_n" "$_c_rst" "$_c_red" "$fail_n" "$_c_rst"
if [ "$fail_n" -gt 0 ]; then
  printf '  %s-> address the FAIL item(s) above.%s\n' "$_c_red" "$_c_rst"
  [ "$STRICT" -eq 1 ] && exit 1
fi
exit 0
