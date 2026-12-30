# common.sh — shared library for pocket-homeserver scripts.
#
# Source it near the top of every script:
#     . "$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)/lib/common.sh"
#
# It loads `.env`, applies sane defaults, and provides logging, validation,
# idempotency markers, and a small process supervisor. Pure bash — no Termux or
# Android dependency at source time, so it can be exercised on any machine.

# This file is SOURCED, not executed, so it has no shebang; tell ShellCheck the
# dialect explicitly instead.
# shellcheck shell=bash

# Guard against double-sourcing.
[ -n "${_POCKET_COMMON_LOADED:-}" ] && return 0
_POCKET_COMMON_LOADED=1

set -o pipefail

# Repo root (this file lives in scripts/lib/, two levels below the root).
POCKET_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
export POCKET_ROOT

# ── Logging (color only when stderr is a terminal) ──────────────────────────
if [ -t 2 ]; then
  _c_red=$'\033[31m'; _c_grn=$'\033[32m'; _c_ylw=$'\033[33m'; _c_blu=$'\033[34m'; _c_rst=$'\033[0m'
else
  _c_red=; _c_grn=; _c_ylw=; _c_blu=; _c_rst=
fi
say()  { printf '%s[*]%s %s\n' "$_c_blu" "$_c_rst" "$*" >&2; }
ok()   { printf '%s[+]%s %s\n' "$_c_grn" "$_c_rst" "$*" >&2; }
warn() { printf '%s[!]%s %s\n' "$_c_ylw" "$_c_rst" "$*" >&2; }
die()  { printf '%s[x]%s %s\n' "$_c_red" "$_c_rst" "$*" >&2; exit 1; }

# ── Config (.env) ───────────────────────────────────────────────────────────
load_env() {
  local envf="${POCKET_ENV:-$POCKET_ROOT/.env}"
  [ -f "$envf" ] || die "no .env at $envf — run: cp .env.example .env  (see docs/SETUP.md)"
  set -a
  # shellcheck disable=SC1090
  . "$envf"
  set +a
  # Central version/checksum manifest (config/versions.env): sourced AFTER .env so
  # an explicit .env pin still wins, and BEFORE any install step runs so every
  # step/app reads its pin from one place. Absent is fine — each step keeps an
  # inline ${VAR:-default} fallback. See docs/UPDATING.md + scripts/ops/update.sh.
  # Not exported: a service keeps the environment it was started with, and an
  # installer started from it would put the old version back.
  if [ -f "$POCKET_ROOT/config/versions.env" ]; then
    # shellcheck disable=SC1091
    . "$POCKET_ROOT/config/versions.env"
  fi
  _apply_env_defaults
  # These write new passwords and keys there long before they start anything, or never take a lock.
  case "$(cd "$(dirname "$0")" 2>/dev/null && pwd)/${0##*/}" in
    "$POCKET_ROOT"/scripts/ops/rotate-backups.sh) ;;
    "$POCKET_ROOT"/scripts/steps/*|"$POCKET_ROOT"/scripts/apps/*|"$POCKET_ROOT"/scripts/bootstrap/*|"$POCKET_ROOT"/scripts/ops/rotate-*|\
    "$POCKET_ROOT"/scripts/ops/user-*|"$POCKET_ROOT"/scripts/sites/site-webhook-secret.sh)
      if data_dir_wrong; then die "nothing was done: ${DATA_DIR_WRONG}"; fi ;;
  esac
}

_apply_env_defaults() {
  : "${TZ:=Etc/UTC}"
  : "${CADDY_BIND:=127.0.0.1}"
  : "${CADDY_PORT:=8443}"
  : "${MATRIX_SERVER_NAME:=${DOMAIN:-}}"
  : "${ROOTFS_DIR:=$HOME/debian}"
  : "${BACKUP_DIR:=${DATA_DIR:-}/backups}"
  : "${BACKUP_KEEP_DB:=3}"
  : "${BACKUP_KEEP_ROOTFS:=4}"
  : "${BACKUP_KEEP_APPS:=7}"
  POCKET_STATE_DIR="${POCKET_STATE_DIR:-${DATA_DIR:-$POCKET_ROOT/.run}/state}"
  POCKET_LOG_DIR="${POCKET_LOG_DIR:-${DATA_DIR:-$POCKET_ROOT/.run}/logs}"
  export POCKET_STATE_DIR POCKET_LOG_DIR
}

# ── Debian userland location ────────────────────────────────────────────────
# debian_rootfs — print the host-side path of the proot-distro Debian rootfs.
# proot-distro 5 moved it from installed-rootfs/<name> to containers/<name>/rootfs
# and migrates an old install on its next login, so a phone can have either one.
# With neither present, print the path the installed proot-distro would use, so a
# restore onto a fresh phone extracts to the right place.
debian_rootfs() {
  local base="${PREFIX:-/data/data/com.termux/files/usr}/var/lib/proot-distro"
  if [ -d "${base}/containers/debian/rootfs" ]; then
    printf '%s\n' "${base}/containers/debian/rootfs"
  elif [ -d "${base}/installed-rootfs/debian" ] || [ ! -d "${base}/containers" ]; then
    printf '%s\n' "${base}/installed-rootfs/debian"
  else
    printf '%s\n' "${base}/containers/debian/rootfs"
  fi
}

# ── Validation ──────────────────────────────────────────────────────────────
# require_var NAME ["hint"] — fail if empty or still a placeholder value.
require_var() {
  local name="$1" hint="${2:-}" val="${!1:-}"
  [ -n "$val" ] || die "required config '$name' is empty in .env${hint:+ — $hint}"
  case "$val" in
    example.com|*XXXX-XXXX*|changeme|CHANGEME|"")
      die "config '$name' still holds a placeholder ('$val') — set a real value in .env" ;;
  esac
}
# The version of this folder: the newest release in CHANGELOG.md, so that no release can forget it.
# Between two releases, when something stands under Unreleased: "1.2.0 and newer changes".
pocket_version() {
  awk '/^## \[[0-9]/ { sub(/^## \[/, ""); sub(/\].*/, ""); print $0 (more ? " and newer changes" : ""); exit }
       /^## \[Unreleased\]/ { new = 1; next }
       new && /[^ \t]/ && !/^#/ { more = 1 }' "${POCKET_ROOT}/CHANGELOG.md" 2>/dev/null || true
}

require_cmd() { command -v "$1" >/dev/null 2>&1 || die "missing required command: $1"; }

# bearer TOKEN — the header with an access token, for curl:  curl -K <(bearer "$TOKEN") …
# With -H the token would be on curl's command line, which other programs can read in /proc.
bearer() { printf 'header = "Authorization: Bearer %s"\n' "$1"; }

# userland_version CMD — run a program's version command in the userland and print the
# first line. Fails, with the program's own words on stderr, unless it ends with 0: a
# program that can't start prints a line too ("error while loading shared libraries").
userland_version() {
  local out rc=0
  out="$(proot-distro login debian -- bash -lc "$1" 2>&1 </dev/null)" || rc=$?
  out="$(grep -v 'proot warning' <<<"$out" || true)"
  if [ "$rc" -ne 0 ] || [ -z "$out" ]; then printf '%s\n' "${out:-(no output)}" | head -3 >&2; return 1; fi
  printf '%s\n' "${out%%$'\n'*}"
}

# ── Supply-chain: verified downloads ─────────────────────────────────────────
# Every binary we fetch is pinned to an exact sha256 and verified fail-closed, so
# a corrupt or tampered download is deleted and the install aborts rather than
# silently running an unknown binary.
#
# verify_sha256 FILE WANT — compare FILE's sha256 to WANT; on mismatch delete
# FILE and die.
verify_sha256() {
  local f="$1" want="$2" got
  [ -f "$f" ] || die "sha256 verify: file not found: $f"
  got="$(sha256sum "$f" 2>/dev/null | cut -d' ' -f1)"
  if [ "$got" != "$want" ]; then
    rm -f "$f"
    die "sha256 MISMATCH for $(basename "$f") — expected $want, got ${got:-<none>}; refusing to use it"
  fi
  ok "sha256 verified: $(basename "$f") ($want)"
}

# fetch_verified URL DEST WANT [URL2] — download URL to DEST (atomic via .tmp), verifying
# the sha256 fail-closed. If DEST already matches WANT it is reused (cache hit),
# so this is safe to re-run. URL2 is only asked if URL doesn't answer or has another file
# (a publisher's "back soon" page also says 200); WANT decides for both. Requires curl.
fetch_verified() {
  local url="$1" dest="$2" want="$3" second="${4:-}" src from code left rc show=-s why="If your internet connection works, the publisher's site is away: run it again later"
  if [ -f "$dest" ] && [ "$(sha256sum "$dest" 2>/dev/null | cut -d' ' -f1)" = "$want" ]; then
    ok "cached + sha256-verified: $(basename "$dest")"; return 0
  fi
  mkdir -p "$(dirname "$dest")"
  say "downloading $(basename "$dest")"
  left=${second:+1}
  [ ! -t 2 ] || show=-#         # somebody is watching, and on a slow day a large file takes half an hour
  for src in "$url" ${second:+"$second"}; do
    from="${src#*://}"; from="${from%%/*}"
    # A site can also accept the connection and then say nothing more: a minute without a byte ends it.
    rc=0; code="$(curl -fSL "$show" --retry 3 --connect-timeout 30 --speed-limit 1 --speed-time "${POCKET_FETCH_SILENCE:-60}" \
      -o "$dest.tmp" -w '%{http_code}' "$src")" || rc=$?
    if [ "$rc" -ne 0 ]; then
      rm -f "$dest.tmp" 2>/dev/null || true
      case "$rc:$code" in
        23:*) die "cannot write $dest.tmp: is the storage full, or the card gone?" ;;
        *:2??) code="the download broke off"; why="The download broke off: run it again, on a better connection if there is one" ;;
        *:000|*:) code="no answer" ;;
        *) code="HTTP $code" ;;
      esac
      warn "$(basename "$dest"): nothing from $from ($code)"
    elif [ -n "$left" ] && [ "$(sha256sum "$dest.tmp" | cut -d' ' -f1)" != "$want" ]; then
      rm -f "$dest.tmp"; warn "$(basename "$dest"): $from sent another file than the expected one"
    else
      verify_sha256 "$dest.tmp" "$want"
      mv -f "$dest.tmp" "$dest" || die "cannot write $dest"
      return 0
    fi
    [ -z "$left" ] || { left=""; say "trying the second source"; }
  done
  die "download failed: $url${second:+ and $second}. $why"
}

# ── Idempotency markers ─────────────────────────────────────────────────────
_state_file() { printf '%s/%s.done' "$POCKET_STATE_DIR" "$1"; }
mark_done() { mkdir -p "$POCKET_STATE_DIR"; : > "$(_state_file "$1")"; }
is_done()   { [ -f "$(_state_file "$1")" ]; }
# run_once NAME -- cmd ...   (skip if already marked done)
run_once() {
  local name="$1"; shift; [ "${1:-}" = "--" ] && shift
  if is_done "$name"; then ok "skip (already done): $name"; return 0; fi
  say "step: $name"
  "$@" && mark_done "$name"
}

# ── One script at a time ─────────────────────────────────────────────────────
# take_lock NAME — rc 0 if this script now holds the lock, 1 if a running script has it, 2
# if the card is full or read-only. The file names the script and its PID. Android can
# kill a script at any moment, and a lock that outlives its owner would stop every later
# backup, so such a lock is taken over. (No flock: it fails on an exFAT card.)
take_lock() {
  local lock="$POCKET_STATE_DIR/$1.lock" owner pid name
  state_writable || return 2
  if _new_lock "$lock"; then return 0; fi
  owner="$(cat "$lock" 2>/dev/null || true)"
  read -r pid name <<<"$owner" || true
  if [ -z "$pid" ]; then
    # From v1.1.0, which wrote no PID. A full backup can take hours.
    [ -n "$(find "$lock" -mmin +360 2>/dev/null)" ] || return 1
  elif [ "$pid" != "$$" ] && kill -0 "$pid" 2>/dev/null; then
    if [ ! -r "/proc/$pid/cmdline" ] || tr '\0' ' ' < "/proc/$pid/cmdline" | grep -qF -- "$name"; then return 1; fi
  fi
  # Only one script can move the file away. If that was already a new lock, give it back.
  mv "$lock" "$lock.$$" 2>/dev/null || return 1
  if [ "$(cat "$lock.$$" 2>/dev/null || true)" != "$owner" ]; then mv -n "$lock.$$" "$lock"; return 1; fi
  rm -f "$lock.$$"
  _new_lock "$lock"
}
_new_lock() { (set -o noclobber; printf '%s %s\n' "$$" "${0##*/}" > "$1") 2>/dev/null; }
drop_lock() { rm -f "$POCKET_STATE_DIR/$1.lock"; }
# lock_backups — for the scripts in ops/ that write backups. They share one lock.
lock_backups() {
  local rc=0
  refuse_half_system
  take_lock .backup || rc=$?
  case "$rc" in
    0) ;;
    1) die "another backup is running (${POCKET_STATE_DIR}/.backup.lock) — try again when it has finished" ;;
    *) die "no backup: ${STATE_UNWRITABLE}" ;;
  esac
}

# data_dir_wrong — rc 0, and the reason in DATA_DIR_WRONG, if DATA_DIR is missing, or if it is not the folder of this
# server: the card is out, or the folder was renamed or emptied. The pidfiles were in it, so everything would be started
# a second time beside what still runs, a panic would be forgotten, and a backup would save the emptiness.
# In doubt the answer is no, because a phone that works must not be refused. It is yes only if the chat has a database
# already (before that there is nothing to lose) and DATA_DIR has nothing that an installer, a start or a backup leaves
# there. Every version has left state/*.done, state/*.cmd and binaries/. Logs and secrets/ prove nothing: the panel, the
# user filter and the honeypot, still running, make files there anew by themselves.
DATA_DIR_WRONG=""
_state_in_data_dir() { [ -n "${DATA_DIR:-}" ] && [[ "$POCKET_STATE_DIR/" = "${DATA_DIR%/}"/* ]]; }
data_dir_wrong() {
  local f chat=0
  DATA_DIR_WRONG=""
  _state_in_data_dir || return 1      # the pidfiles are somewhere else, so they are safe
  for f in "$POCKET_STATE_DIR"/*.done "$POCKET_STATE_DIR"/*.cmd "$POCKET_STATE_DIR"/*.pid \
           "$DATA_DIR"/binaries/* "$DATA_DIR"/backups/*/*; do
    [ ! -e "$f" ] || return 1
  done
  for f in "$(debian_rootfs)"/var/lib/conduwuit/db/*; do
    if [ -e "$f" ]; then chat=1; break; fi
  done
  [ "$chat" = 1 ] || return 1
  if [ ! -d "$DATA_DIR" ]; then
    DATA_DIR_WRONG="DATA_DIR ($DATA_DIR) is not there. Is the memory card loose, or was the folder moved or renamed? Put it back, or write its new path into .env and run: bash ${POCKET_ROOT}/scripts/install.sh --force. If this is a new path on purpose, to begin with an empty folder: bash ${POCKET_ROOT}/scripts/install.sh --new-data-dir"
    return 0
  fi
  # A folder that can't be read shows nothing either. Then the card is the problem.
  ls -A "$DATA_DIR" >/dev/null 2>&1 || return 1
  [ ! -d "$POCKET_STATE_DIR" ] || ls -A "$POCKET_STATE_DIR" >/dev/null 2>&1 || return 1
  DATA_DIR_WRONG="DATA_DIR ($DATA_DIR) is not the folder of this server: everything that was in it is missing. Was it emptied or renamed, or is it another card? Put the old folder back, all of it, or write its path into .env and run: bash ${POCKET_ROOT}/scripts/install.sh --force. To begin with an empty one: bash ${POCKET_ROOT}/scripts/install.sh --new-data-dir"
}
# state_writable — can a pidfile be written? A service without one can't be stopped, also
# not by a panic, and every run of the watchdog would start it once more. If not, STATE_UNWRITABLE says why.
_CARD_UNWRITABLE="the state folder can't be written — the card is full, read-only or missing"
STATE_UNWRITABLE="$_CARD_UNWRITABLE"
state_writable() {
  local probe="$POCKET_STATE_DIR/.write-test.$$" rc=0
  if data_dir_wrong; then STATE_UNWRITABLE="$DATA_DIR_WRONG"; return 1; fi
  STATE_UNWRITABLE="$_CARD_UNWRITABLE"
  { mkdir -p "$POCKET_STATE_DIR" && printf 'x\n' > "$probe"; } 2>/dev/null || rc=1
  rm -f "$probe" 2>/dev/null || true
  return "$rc"
}

# ── Process supervision ─────────────────────────────────────────────────────
# supervise NAME -- cmd ...
# Detached respawn loop with a pidfile. On restart it identity-checks the live
# PID's cmdline, so a reused PID (common after an Android reboot) is never
# mistaken for our service.
#
# Crash-loop safety: a child that stays up >= POCKET_HEALTHY_SECS (default 60s)
# is "healthy" — any DEGRADED marker clears at that moment, and the next respawn
# starts with the shortest delay again. A child that keeps exiting fast is backed
# off exponentially (POCKET_RESPAWN_MIN .. POCKET_RESPAWN_MAX, default 5s..300s)
# and, after POCKET_CRASHLOOP_FAILS (default 5) rapid failures, the supervisor
# writes a machine-readable "$name.degraded" marker (surfaced by the admin panel + status page) and fires
# the OPTIONAL one-shot POCKET_ALERT_CMD. This stops a corrupt-DB crash loop
# from silently hammering storage for hours unnoticed — the failure mode behind
# the RocksDB-corruption post-mortem (see docs/RESILIENCE.md).
#
# The boot launcher, the watchdog, the panel and a backup can all start services at the
# same moment. Two of them must not start the same one: a stop, also a panic stop, knows
# only the PID in the pidfile, and the other one would go on running.
supervise() {
  local _ rc
  for _ in {1..600}; do
    rc=0; take_lock "$1.start" || rc=$?
    case "$rc" in
      0) mkdir -p "$POCKET_LOG_DIR"
         _supervise "$@" || rc=$?
         drop_lock "$1.start"
         return "$rc" ;;
      2) warn "$1 was not started: ${STATE_UNWRITABLE}"; return 1 ;;
    esac
    sleep 0.1
  done
  warn "$1 was not started: another script has been starting it for a minute"
  return 1
}
_supervise() {
  local name="$1"; shift; [ "${1:-}" = "--" ] && shift
  local pidfile="$POCKET_STATE_DIR/$name.pid"
  local log="$POCKET_LOG_DIR/$name.log"
  # Record the launch argv (one element per line), so that ops/restart.sh and
  # start-stack.sh can start this exact command again. Also for a running service: an
  # upgrade may have changed the command. Written only if it changed, and in one step,
  # because the watchdog comes by every 15 minutes. Best-effort; never fatal.
  local cmd="$POCKET_STATE_DIR/$name.cmd" changed=0
  if [ "$(cat "$cmd" 2>/dev/null)" != "$(printf '%s\n' "$@")" ]; then
    changed=1
    { printf '%s\n' "$@" > "$cmd.tmp" && mv -f "$cmd.tmp" "$cmd"; } 2>/dev/null || true
  fi
  if _supervisor_alive "$pidfile" "$name"; then
    if [ "$changed" = 1 ]; then ok "already running: $name (its new launch command is used from the next restart on)"
    else ok "already running: $name"; fi
    return 0
  fi
  if _service_group "$name" >/dev/null; then
    say "$name still runs, but its supervisor is gone — replacing it"
    unsupervise "$name" || true
  fi
  rm -f "$pidfile"
  # A fresh (re)start clears any stale DEGRADED marker — give the service a clean
  # slate; the loop below re-raises it if it crash-loops again.
  rm -f "$POCKET_STATE_DIR/$name.degraded" 2>/dev/null
  # Prefer setsid so the supervisor leads its own process group; stopping it can
  # then take down the child too. Fall back to nohup where setsid is absent.
  local launcher=nohup
  command -v setsid >/dev/null 2>&1 && launcher=setsid
  # Inner respawn loop: exponential backoff + crash-loop circuit breaker.
  # Args: _sv NAME PIDFILE STATEDIR ALERTCMD -- service argv...
  "$launcher" bash -c '
    name="$1"; pidfile="$2"; sdir="$3"; alert="$4"; shift 4
    echo $$ > "$pidfile"
    degraded="$sdir/$name.degraded"
    healthy="${POCKET_HEALTHY_SECS:-60}"
    dmin="${POCKET_RESPAWN_MIN:-5}"; dmax="${POCKET_RESPAWN_MAX:-300}"
    loopn="${POCKET_CRASHLOOP_FAILS:-5}"
    delay="$dmin"; fails=0; degr=0
    # While crash-looping, time each run beside the child: a recovered service may
    # not exit for months, so its marker must clear while it runs. One sleep, no
    # polling. Exits 0 only if it removed the marker.
    clear_when_healthy() {
      sleep "$healthy" & trap "kill $! 2>/dev/null; exit 1" TERM
      wait $!; trap "" TERM
      rm -f "$degraded" 2>/dev/null
      echo "[$(date -u +%FT%TZ)] supervise:$name RECOVERED (was crash-looping)" >&2
      exit 0
    }
    while true; do
      timer=""
      if [ "$degr" = 1 ]; then clear_when_healthy & timer=$!; fi
      t0=$(date -u +%s)
      "$@"; rc=$?
      ran=$(( $(date -u +%s) - t0 ))
      if [ -n "$timer" ]; then
        kill "$timer" 2>/dev/null
        # The timer decides: the marker is gone if and only if it finished.
        if wait "$timer" 2>/dev/null; then degr=0 ran="$healthy"
        elif [ "$ran" -ge "$healthy" ]; then ran=$(( healthy - 1 )); fi
      fi
      if [ "$ran" -ge "$healthy" ]; then
        # Healthy run — reset the backoff.
        delay="$dmin"; fails=0
      else
        fails=$(( fails + 1 ))
        echo "[$(date -u +%FT%TZ)] supervise:$name exited rc=$rc after ${ran}s (rapid fail #$fails) — retry in ${delay}s" >&2
        if [ "$fails" -ge "$loopn" ] && [ "$degr" = 0 ]; then
          # Crash loop confirmed: raise a loud, machine-readable DEGRADED marker
          # and fire the optional one-shot alert (cmd from .env; context off-argv).
          mkdir -p "$sdir" 2>/dev/null
          printf "service=%s\trc=%s\tfails=%s\tsince=%s\n" "$name" "$rc" "$fails" "$(date -u +%FT%TZ)" > "$degraded" 2>/dev/null
          echo "[$(date -u +%FT%TZ)] supervise:$name DEGRADED — crash-looping ($fails rapid failures, last rc=$rc); see this log + docs/RESILIENCE.md" >&2
          if [ -n "$alert" ]; then
            POCKET_ALERT_SERVICE="$name" POCKET_ALERT_RC="$rc" POCKET_ALERT_FAILS="$fails" \
              sh -c "$alert" >/dev/null 2>&1 &
          fi
          degr=1
        fi
      fi
      sleep "$delay"
      # Grow backoff only while unhealthy (reset happens on a healthy run above).
      [ "$fails" -gt 0 ] && { delay=$(( delay * 2 )); [ "$delay" -gt "$dmax" ] && delay="$dmax"; }
    done
  ' _sv "$name" "$pidfile" "$POCKET_STATE_DIR" "${POCKET_ALERT_CMD:-}" "$@" >>"$log" 2>&1 </dev/null &
  disown 2>/dev/null || true
  # The supervisor writes its pidfile itself. A stop or a panic before that would miss it.
  local _
  for _ in {1..100}; do [ ! -s "$pidfile" ] || break; sleep 0.05; done
  ok "started: $name (log: $log)"
}
# _shows PID TEXT — is TEXT in the command line of that process? Without `| grep -q`: that
# ends at the first match, and with pipefail a broken pipe reads as "no".
_shows() { [[ "$(tr '\0' ' ' 2>/dev/null < "/proc/$1/cmdline")" = *"$2"* ]]; }
_supervisor_alive() {
  local pidfile="$1" name="$2" pid
  [ -f "$pidfile" ] || return 1
  pid="$(cat "$pidfile" 2>/dev/null || true)"
  [ -n "$pid" ] && kill -0 "$pid" 2>/dev/null || return 1
  if [ -r "/proc/$pid/cmdline" ]; then
    _shows "$pid" "$name" || return 1
  fi
  return 0
}
# _service_group NAME — print the process group of a running service, or fail.
# Android kills single processes, and the supervisor can be the one. Its program goes on,
# and still has the supervisor's number as its group. A number from before a reboot can
# belong to something else by now, so one process must show the end of the launch command.
_service_group() {
  local pid p what
  pid="$(cat "$POCKET_STATE_DIR/$1.pid" 2>/dev/null)" && [ -n "$pid" ] || return 1
  if ! _supervisor_alive "$POCKET_STATE_DIR/$1.pid" "$1"; then
    what="$(tail -n 1 "$POCKET_STATE_DIR/$1.cmd" 2>/dev/null)" && [ -n "$what" ] || return 1
    for p in $(pgrep -g "$pid"); do
      if _shows "$p" "$what"; then what=""; break; fi
    done
    [ -z "$what" ] || return 1
  fi
  printf '%s\n' "$pid"
}
# own_group — the process group of this script. The panel, the bot and the MCP server run
# scripts as their child, so for those it is the group of that service.
# shellcheck disable=SC2086
own_group() {
  local s
  s="$(cat "/proc/$$/stat" 2>/dev/null)" || return 0
  set -- ${s##*) }
  printf '%s\n' "${3:-}"
}
# started_by NAME — is this script a child of that service? Stopping it would stop the script.
started_by() {
  local own; own="$(own_group)"
  [ -n "$own" ] && [ "$own" = "$(cat "$POCKET_STATE_DIR/$1.pid" 2>/dev/null)" ]
}

# unsupervise NAME... — stop services, and return when their programs have ended. All get
# the signal at once, then there is one wait for all. Whatever is still there at its limit
# is killed: a server that hangs in its shutdown keeps its database locked, and the next
# one can't start. Fails if a program survives even that.
#
# Limits: 15 s. The Matrix server gets 30: it gives open client requests 10 s and
# federation 5 s before it closes its database. POCKET_STOP_SECS replaces both.
#
# Caddy and cloudflared hold no data, but finish the open requests first, Caddy without
# any limit. One of those can be the page that asked for this stop, so waiting for them
# would wait for ourselves. They get the signal, and a timer kills what is left after
# POCKET_DRAIN_SECS (30). With 0 they are killed at once.
# shellcheck disable=SC2086     # a target can be several PIDs
unsupervise() {
  local name pid target own own_target="" rc=0 began=$SECONDS drain="${POCKET_DRAIN_SECS:-30}" waiting=() still
  local -A targets=() limit=() killed=()
  own="$(own_group)"
  for name in "$@"; do
    pid="$(_service_group "$name")" || true
    rm -f "$POCKET_STATE_DIR/$name.pid" "$POCKET_STATE_DIR/$name.degraded"   # stopped on purpose is not crash-looping
    if [ -z "$pid" ]; then ok "not running: $name"; continue; fi
    # The whole process group; without setsid the supervisor and its child.
    target="-$pid"
    kill -0 -- "$target" 2>/dev/null || target="$pid $(pgrep -P "$pid" | tr '\n' ' ')"
    if [ "$pid" = "$own" ]; then own_target="$target"; continue; fi
    kill -TERM -- $target 2>/dev/null || true
    limit[$name]="${POCKET_STOP_SECS:-15}"
    case "$name" in
      matrix) limit[$name]="${POCKET_STOP_SECS:-30}" ;;
      caddy|cloudflared)
        if [ "$drain" -gt 0 ]; then _kill_later "$drain" "$target"; ok "stopped: $name"; continue; fi
        limit[$name]=0 ;;
    esac
    targets[$name]="$target"; waiting+=("$name")
  done
  while [ "${#waiting[@]}" -gt 0 ]; do
    still=()
    for name in "${waiting[@]}"; do
      if ! kill -0 -- ${targets[$name]} 2>/dev/null; then ok "stopped: $name"; continue; fi
      if [ -n "${killed[$name]:-}" ]; then
        if [ $((SECONDS - killed[$name])) -ge 10 ]; then warn "$name is still running and can't be killed"; rc=1; continue; fi
      elif [ $((SECONDS - began)) -ge "${limit[$name]}" ]; then
        [ "${limit[$name]}" -eq 0 ] || warn "$name did not end within ${limit[$name]} s — killing it"
        kill -KILL -- ${targets[$name]} 2>/dev/null || true
        killed[$name]=$SECONDS
      fi
      still+=("$name")
    done
    waiting=("${still[@]}")
    [ "${#waiting[@]}" -eq 0 ] || sleep 0.2
  done
  # Last, because it ends this script too.
  [ -z "$own_target" ] || kill -TERM -- $own_target 2>/dev/null || true
  return "$rc"
}
# _kill_later SECS TARGET — in a session of its own, because it outlives the caller.
_kill_later() {
  local launcher=nohup
  command -v setsid >/dev/null 2>&1 && launcher=setsid
  "$launcher" bash -c 'for ((i = 0; i < $1; i++)); do sleep 1; kill -0 -- $2 2>/dev/null || exit 0; done; kill -KILL -- $2' \
    _ "$1" "$2" </dev/null >/dev/null 2>&1 &
  disown 2>/dev/null || true
}

# ── Reasons to leave a service stopped ───────────────────────────────────────
# The watchdog and the boot launcher run `start-stack.sh --auto` with nobody
# watching, so they need to know what was stopped on purpose.
#
# A panic stop records itself as "soft" (tunnel off) or "hard" (everything off).
# It holds until somebody starts the stack deliberately.
# One that was made without DATA_DIR is recorded in PANIC_ASIDE and stays there. Moving it to its place, once the folder
# was back, could write it down again in the very moment in which a start ended it. The harder of the two holds.
panic_mode() {
  local f mode=""
  for f in "$POCKET_STATE_DIR/panic" "$PANIC_ASIDE/panic"; do
    if [ "$mode" = hard ] || [ ! -e "$f" ]; then continue; fi
    mode="$(cat "$f" 2>/dev/null || true)"
    mode="${mode:-soft}"             # empty: the card was full. The tunnel at least stays off
  done
  [ -z "$mode" ] || printf '%s\n' "$mode"
}
panic_clear() { rm -f "$POCKET_STATE_DIR/panic" "$PANIC_ASIDE/panic"; }
# panic_stops NAME — does the active panic keep this service stopped?
panic_stops() {
  case "$(panic_mode)" in
    soft) [ "$1" = "cloudflared" ] ;;
    hard) [ "$1" != "adminweb" ] ;;
    *)    return 1 ;;
  esac
}
refuse_during_panic() {
  [ -z "$(panic_mode)" ] || die "a $(panic_mode) panic is active, so nothing was restarted — end it first: bash ${POCKET_ROOT}/scripts/start-stack.sh"
}
# panic_set soft|hard — fails if the card is full. Stopping services frees a little room,
# so the panic scripts call it once more afterwards.
panic_set() {
  if [ "$1" = "soft" ] && [ "$(panic_mode)" = "hard" ]; then return 0; fi
  # The boot launcher that v1.1.0 wrote starts everything without --auto, which ends a
  # panic. An update does not run its installer again.
  local boot="$HOME/.termux/boot/00-pocket-homeserver.sh"
  [ ! -f "$boot" ] || sed -i 's|scripts/start-stack\.sh" >>|scripts/start-stack.sh" --auto >>|' "$boot" \
    || warn "could not change $boot — a reboot may end the panic"
  { mkdir -p "$POCKET_STATE_DIR" && printf '%s\n' "$1" > "$POCKET_STATE_DIR/panic"; } 2>/dev/null
}
# A panic without DATA_DIR. The list of what runs was in there, so it is made again from the processes, on the phone's own
# storage, and the panic is recorded beside it, where panic_mode and the panel look too.
PANIC_ASIDE="$HOME/.pocket/panic-without-data-dir"
# running_supervisors — "PID NAME" of each one that this folder has started.
running_supervisors() {
  local p root words
  for p in $(pgrep -f ' _sv '); do
    root="$(tr '\0' '\n' 2>/dev/null < "/proc/$p/environ" | sed -n 's/^POCKET_ROOT=//p')" || true
    [ -n "$root" ] && [ "$root" -ef "$POCKET_ROOT" ] || continue            # the same folder, also through a link
    words=(); mapfile -d '' -t words 2>/dev/null < "/proc/$p/cmdline" || continue
    # It leads its process group. A copy of it that only waits (clear_when_healthy) doesn't.
    if [ "${words[3]:-}" = _sv ] && [[ "${words[4]:-}" =~ ^[A-Za-z0-9._-]+$ ]] && kill -0 -- "-$p" 2>/dev/null; then printf '%s %s\n' "$p" "${words[4]}"; fi
  done
}
# panic_without_data_dir soft|hard
panic_without_data_dir() {
  local pid name found=""
  warn "${DATA_DIR_WRONG}"
  warn "The list of what runs was in there, so this stops what the process list shows. A program that has lost its supervisor is not found that way: to be sure, restart the phone. Nothing starts without that folder"
  POCKET_STATE_DIR="$PANIC_ASIDE"
  { mkdir -p "$POCKET_STATE_DIR" && rm -f "$POCKET_STATE_DIR"/*.pid; } || die "NOTHING was stopped. Restart the phone"
  while read -r pid name; do
    printf '%s\n' "$pid" > "$POCKET_STATE_DIR/$name.pid" || die "NOTHING was stopped. Restart the phone"
    case "$1:$name" in soft:cloudflared) found=1 ;; soft:*|hard:adminweb) ;; *) found=1 ;; esac
  done < <(running_supervisors)
  [ -z "$found" ] || return 0
  panic_set "$1" || true
  die "NOTHING was stopped, because nothing to stop was found in the process list. To be sure, restart the phone"
}
PANIC_UNRECORDED="could not record the panic: ${STATE_UNWRITABLE}. The watchdog or a reboot may start services again"

# A backup or restore holds each service it stops, so that nothing starts it while
# its files are being copied. "_everything" holds the whole stack. The hold names
# the script's PID and ends with it, even if Android kills the script.
hold_service()    { mkdir -p "$POCKET_STATE_DIR"; printf '%s %s\n' "$$" "$(_began "$$")" > "$POCKET_STATE_DIR/$1.held"; }
release_service() { rm -f "$POCKET_STATE_DIR/$1.held"; }
is_held() {
  local pid began
  read -r pid began 2>/dev/null < "$POCKET_STATE_DIR/$1.held" || true
  [ -n "${pid:-}" ] && kill -0 "$pid" 2>/dev/null || return 1
  # The PID may have been reused since, by a process that began later. The command line
  # says less: a backup started from inside scripts/ops is only "bash backup-db.sh".
  if [ -n "$began" ]; then [ "$began" = "$(_began "$pid")" ]; return; fi
  [ ! -r "/proc/$pid/cmdline" ] || _shows "$pid" scripts/ops/
}
# _began PID — when that process started, in clock ticks since the phone did.
# shellcheck disable=SC2086
_began() {
  local s
  s="$(cat "/proc/$1/stat" 2>/dev/null)" || return 0
  set -- ${s##*) }
  printf '%s\n' "${20:-}"
}

# ── Modules that are switched off ────────────────────────────────────────────
# module_switches NAME — the .env switches that a service (POCKET_STATE_DIR/NAME.cmd)
# or a Caddy vhost (apps/NAME.caddy) depends on. Prints nothing for the core and for
# names it doesn't know. A wrong switch here would silently stop somebody's app;
# tests/test_modules_off.py compares this list with the installers.
module_switches() {
  case "$1" in
    admin|adminweb)            echo ENABLE_ADMIN ;;
    auth-gw)                   echo ENABLE_AUTH_GATEWAY ;;
    backup-daemon)             echo ENABLE_BACKUP_DAEMON ;;
    byo-*)                     echo ENABLE_PROXY_ROUTES ;;
    cloud-bot-*)               echo ENABLE_CLOUD_BOTS ;;
    exobot-ui|exobot-waker)    echo ENABLE_EXOBOT EXOBOT_UI ;;
    freshrss-refresh)          echo ENABLE_FRESHRSS ;;
    honeypot-watcher)          echo ENABLE_HONEYPOT ;;
    linkding-tasks)            echo ENABLE_LINKDING ;;
    maddy|mail-drain|snappymail-fpm|webmail) echo ENABLE_EMAIL ;;
    mcp)                       echo ENABLE_MCP MCP_TRANSPORT ;;
    media-filter)              echo ENABLE_MEDIA_FILTER ;;
    metrics-sampler)           echo ENABLE_METRICS ;;
    sticker-backend|sticker-importer|stickers) echo ENABLE_STICKERS ;;
    tailscaled)                echo ENABLE_TAILSCALE ;;
    user-filter)               echo ENABLE_USER_FILTER ;;
    webmail-admin)             echo ENABLE_EMAIL ENABLE_WEBMAIL_ADMIN ;;
    adguard|adminbot|assistant|audiobookshelf|dufs|exobot|filebrowser|forgejo|freshrss|gatus|ittools|kavita|\
    landing|linkding|memos|navidrome|pingvin|radicale|searxng|sites|syncthing|trilium|vaultwarden|\
    vikunja|wallabag)          echo "ENABLE_${1^^}" ;;
  esac
}
# module_off NAME — rc 0, and the reason on stdout, if .env switches it off in so many
# words. Unset, empty or misspelt is not "off": when in doubt a service runs.
module_off() {
  local var val
  for var in $(module_switches "$1"); do
    val="${!var:-}"
    case "${val,,}" in
      false|no|off|0|stdio) printf '%s=%s\n' "$var" "$val"; return 0 ;;   # stdio: MCP without a server
    esac
  done
  return 1
}

# still_used NAME — rc 0 if Caddy sends traffic of something else through NAME: chat
# through a filter, an app's sign-in through the gateway, site forms to the panel.
# Without NAME that would answer with an error. Also rc 0 if the config can't be read.
still_used() {
  local target f dir files
  dir="$(debian_rootfs)/etc/caddy"
  files=("${dir}/Caddyfile")
  case "$1" in
    auth-gw)      target="forward_auth 127.0.0.1:${AUTHGW_PORT:-9095}" ;;
    user-filter)  target="reverse_proxy 127.0.0.1:${USER_FILTER_PORT:-8449}" ;;
    media-filter) target="reverse_proxy 127.0.0.1:${MEDIA_FILTER_PORT:-8450}" ;;
    adminweb)     target="reverse_proxy 127.0.0.1:${ADMINWEB_PORT:-9000}" ;;
    *) return 1 ;;
  esac
  [ -r "${files[0]}" ] || return 0
  for f in "${dir}"/apps/*.caddy; do
    [ ! -f "$f" ] || [ "$f" = "${dir}/apps/admin.caddy" ] || files+=("$f")
  done
  target="${target/#forward_auth /forward_auth (@[a-z]+ )?}"      # with a matcher since 1.1.1
  grep -Eqs "^[^#]*${target//./\\.}([^0-9]|\$)" "${files[@]}"
}

# in_use_but_off — one line per module that runs or has an address although .env switches
# it off, for example "ENABLE_MEMOS=false memos". The next restart takes it away. That
# happens to apps that were installed by running their script by hand: up to v1.1.0 the
# switch didn't matter for those.
# shellcheck disable=SC2086
in_use_but_off() (
  unset ${!ENABLE_@} EXOBOT_UI MCP_TRANSPORT
  load_env
  shopt -s nullglob
  {
    for f in "$POCKET_STATE_DIR"/*.cmd; do
      name="$(basename "$f" .cmd)"
      reason="$(module_off "$name")" && _service_group "$name" >/dev/null && ! still_used "$name" || continue
      printf '%s %s\n' "$reason" "$name"
    done
    for f in "$(debian_rootfs)"/etc/caddy/apps/*.caddy; do
      name="$(basename "$f" .caddy)"
      reason="$(module_off "$name")" && our_vhost "$f" && ! still_used "$name" || continue
      printf '%s %s\n' "$reason" "$name"
    done
  } | sort -u
)
# our_vhost FILE — was this Caddy file written by an installer, not by the owner?
our_vhost() { grep -Eq 'scripts/(apps|steps)/|docs/[A-Z_]+\.md|pocket-homeserver' "$1"; }
# say_in_use_but_off — tell the owner what to do about each; rc 1 if there is none.
say_in_use_but_off() {
  local list line
  list="$(in_use_but_off)"
  [ -n "$list" ] || return 1
  while IFS= read -r line; do
    warn "in use, but switched off in .env: ${line#* } (${line%% *})"
  done <<<"$list"
  say "To keep one, change its line in .env to =true (MCP_TRANSPORT to http)."
  say "To switch them off now: bash ${POCKET_ROOT}/scripts/start-stack.sh --restart"
}

# ── A full restore that was interrupted ──────────────────────────────────────
# restore.sh leaves this file if Android kills it half-way. Line 1 is the command that goes
# back, line 2 the folder with the system from before. Until then nothing may use the
# half-restored Debian system: the chat server would make an empty database in it, and a
# backup of it would replace good ones. The panel doesn't need that system.
restore_unfinished() { [ -s "$POCKET_STATE_DIR/restore-unfinished" ]; }
unfinished_help() {
  local file="$POCKET_STATE_DIR/restore-unfinished"
  printf '%s' "a restore was interrupted, so the system is not complete. Run the restore again: bash ${POCKET_ROOT}/scripts/ops/restore.sh"
  [ -z "$(sed -n 2p "$file")" ] \
    || printf '\n    Or go back to the system from before: %s && bash %q' "$(head -n 1 "$file")" "${POCKET_ROOT}/scripts/start-stack.sh"
}
refuse_half_system() { if restore_unfinished; then die "$(unfinished_help)"; fi; }

# ── Crash-loop / DEGRADED state (raised by supervise's circuit breaker) ──────
# is_degraded NAME    — rc 0 if the service is currently flagged crash-looping.
# degraded_info NAME  — print the marker (service/rc/fails/since) if present.
is_degraded()   { [ -f "$POCKET_STATE_DIR/$1.degraded" ]; }
degraded_info() { cat "$POCKET_STATE_DIR/$1.degraded" 2>/dev/null; }

# ── Tunnel state ─────────────────────────────────────────────────────────────
# tunnel_connections LOG_OFFSET — print how many live connections to Cloudflare the
# cloudflared has that started after byte LOG_OFFSET of its log; rc 1 if none answers.
# It logs the port of its /ready page when it starts. Its log can't tell whether a
# connection is still there. admin/app.py asks the same page. Needs curl.
tunnel_connections() {
  local port
  port="$(tail -c "+$(( $1 + 1 ))" "$POCKET_LOG_DIR/cloudflared.log" 2>/dev/null \
    | sed -n 's|.*Starting metrics server on [^ ]*:\([0-9][0-9]*\)/metrics.*|\1|p' | tail -n 1)"
  [ -n "$port" ] || return 1
  curl -s -m 2 "http://127.0.0.1:$port/ready" | sed -n 's/.*"readyConnections":[ ]*\([0-9][0-9]*\).*/\1/p' | grep .
}

# ── Storage tier: ext4-vs-exFAT enforcement + one-time migration ─────────────
# Any embedded SQLite DB / WAL / lock / index MUST live on ext4 (the userland),
# NEVER on the exFAT SD card (DATA_DIR): exFAT cannot do POSIX locks, atomic
# rename-over-existing, or durable fsync, so a DB placed there WILL corrupt (a
# verified failure class). The bulk read-mostly content MAY stay on the SD.

# assert_ext4 <path> <human-label>  — die fail-closed if <path> resolves under
# DATA_DIR. Resolves the FULL real path (readlink -f follows a symlinked leaf, so
# a symlink into the SD cannot smuggle the dir onto exFAT); falls back to parent
# pwd -P resolution when readlink is unavailable / the leaf does not exist yet.
assert_ext4() {
  local p="$1" label="${2:-data}" rp rd
  mkdir -p "$(dirname "$p")" 2>/dev/null || true
  rp="$(readlink -f "$p" 2>/dev/null)"
  [ -n "$rp" ] || rp="$(cd "$(dirname "$p")" 2>/dev/null && pwd -P)/$(basename "$p")" || rp="$p"
  if [ -n "${DATA_DIR:-}" ] && [ -d "${DATA_DIR}" ]; then
    rd="$(readlink -f "${DATA_DIR}" 2>/dev/null)"
    [ -n "$rd" ] || rd="$(cd "${DATA_DIR}" 2>/dev/null && pwd -P)" || rd="$DATA_DIR"
    case "${rp}/" in
      "${rd}/"*)
        die "refusing to place ${label} under DATA_DIR (${rd}, the exFAT SD): embedded SQLite/WAL/locks corrupt there. Keep it on ext4 (e.g. \$HOME/.pocket/...)." ;;
    esac
  fi
}

# migrate_backing_to_ext4 <old-dir-on-DATA_DIR> <new-ext4-dir> <human-label>
# ONE-TIME, NON-DESTRUCTIVE relocation for installs that predate the ext4 move:
# if <old> exists + is non-empty AND <new> is absent/empty, back up <old> (plain
# tar alongside, best-effort) then COPY its contents to <new> (the original is
# left in place — the operator deletes it after verifying). If <new> already holds
# data it is never clobbered (idempotent: a warning, then it uses <new>).
migrate_backing_to_ext4() {
  local old="$1" new="$2" label="${3:-data}"
  [ -n "$old" ] && [ -n "$new" ] || return 0
  [ "$old" = "$new" ] && return 0
  [ -d "$old" ] || return 0
  [ -n "$(ls -A "$old" 2>/dev/null)" ] || return 0
  if [ -d "$new" ] && [ -n "$(ls -A "$new" 2>/dev/null)" ]; then
    warn "${label}: both ${old} (old, exFAT) and ${new} (ext4) hold data — leaving ${old} in place; using ${new}. Remove ${old} by hand once ${new} is confirmed good."
    return 0
  fi
  say "migrating ${label} from ${old} (exFAT) -> ${new} (ext4) — one-time relocation"
  mkdir -p "$new" || die "cannot create ${new} on ext4"
  local bk="${old%/}.pre-ext4-migration.$$.tar"
  if tar -cf "$bk" -C "$(dirname "$old")" "$(basename "$old")" 2>/dev/null; then
    ok "backed up ${old} -> ${bk} (delete once ${new} is confirmed good)"
  else
    warn "could not back up ${old} before migration — proceeding (the copy is non-destructive)"
  fi
  # cp -a may exit non-zero merely failing to preserve exFAT perms, yet still copy
  # the bytes — so judge success by the result, not cp's exit code.
  cp -a "$old"/. "$new"/ 2>/dev/null
  if [ -n "$(ls -A "$new" 2>/dev/null)" ]; then
    ok "migrated ${label} to ${new}. Original left at ${old} (exFAT) — remove it by hand after verifying."
  else
    die "migration produced an empty ${new} — fix permissions/space and re-run (nothing was deleted)"
  fi
}

# ── Loopback bind backstop (post-start `ss` socket audit) ────────────────────
# A second, EMPIRICAL layer beyond an app's own config/env loopback assert: once a
# supervised service is up, confirm via `ss` that NOTHING is listening on a
# WILDCARD address (0.0.0.0 / * / [::] / ::) for the given TCP port(s). If a
# wildcard listener is found we unsupervise + die rather than leave a LAN-exposed
# service running. This is the backstop for the "app ignores its own bind config"
# class — e.g. a Go server that issues a raw SYS_BIND, bypassing both an
# LD_PRELOAD shim and (in principle) its config (the Photoview lesson). proot
# shares the phone's network namespace, so a wildcard here = the real interfaces.
#
# `ss` is taken from the Termux host's iproute2 if present, else from the Debian
# userland (proot shares the net ns, so either side sees the socket). If `ss` is
# in NEITHER we WARN and return 0 — we fail OPEN only when we genuinely cannot
# observe, NEVER on an observed wildcard. We poll briefly for a slow cold start;
# the ABSENCE of a wildcard is the gate (a not-yet-listening port is a warn, not a
# death — the supervisor keeps retrying it).
#
# NOTE: this covers single-or-multi TCP port apps. AdGuard keeps its own inline
# audit (it also checks the UDP resolver + two ports with a scoped rule).
_pocket_ss_mode() {
  if command -v ss >/dev/null 2>&1; then
    printf 'host'
  elif proot-distro login debian -- bash -lc 'command -v ss >/dev/null 2>&1' >/dev/null 2>&1; then
    printf 'userland'
  fi
}
_pocket_ss_dump() {  # $1 = mode (host|userland) — print TCP listening sockets
  case "$1" in
    host)     ss -ltnH 2>/dev/null ;;
    userland) proot-distro login debian -- bash -lc 'ss -ltnH 2>/dev/null' 2>/dev/null ;;
  esac
}
# _pocket_port_wildcard DUMP PORT — rc 0 if DUMP has a wildcard listener for PORT.
_pocket_port_wildcard() {
  grep -Eq "(^|[[:space:]])(0\.0\.0\.0|\*|\[::\]|::):$2([[:space:]]|\$)" <<<"$1"
}
# _pocket_port_loopback DUMP PORT — rc 0 if DUMP has a loopback listener for PORT.
_pocket_port_loopback() {
  grep -Eq "(^|[[:space:]])(127\.0\.0\.1|\[::1\]):$2([[:space:]]|\$)" <<<"$1"
}
# assert_loopback_listener <supervised-name> <port> [<port> ...]
assert_loopback_listener() {
  local name="$1"; shift
  local ports="$*" mode p dump i up_all
  [ -n "$ports" ] || return 0
  mode="$(_pocket_ss_mode)"
  if [ -z "$mode" ]; then
    warn "ss unavailable (Termux host + userland) — could NOT positively assert ${name} is loopback-only on port(s): ${ports}. Verify by hand: ss -ltn | grep -E ':(${ports// /|})'"
    return 0
  fi
  say "post-start: asserting nothing listens on a wildcard for ${name} port(s): ${ports} (ss check)"
  up_all=0
  for i in $(seq 1 30); do
    dump="$(_pocket_ss_dump "$mode" || true)"
    for p in $ports; do
      if _pocket_port_wildcard "$dump" "$p"; then
        unsupervise "$name" || true
        die "${name} is listening on a WILDCARD address for :${p} — refusing to leave a LAN-exposed service running. Stopped it (check the app's bind config)."
      fi
    done
    up_all=1
    for p in $ports; do
      _pocket_port_loopback "$dump" "$p" || { up_all=0; break; }
    done
    [ "$up_all" = 1 ] && break
    sleep 1
  done
  if [ "$up_all" = 1 ]; then
    ok "${name} listening on loopback only (no wildcard) for port(s): ${ports} — confirmed"
    return 0
  fi
  # A port hasn't shown a loopback listener yet (slow cold start). Re-check once
  # for a wildcard before warning — we must never leave an observed wildcard up.
  dump="$(_pocket_ss_dump "$mode" || true)"
  for p in $ports; do
    if _pocket_port_wildcard "$dump" "$p"; then
      unsupervise "$name" || true
      die "${name} is listening on a WILDCARD address for :${p} — refusing to leave it running. Stopped it."
    fi
  done
  warn "could not yet observe a loopback listener for ${name} port(s): ${ports} via ss (slow cold start) — no wildcard seen. Re-check: ss -ltn | grep -E ':(${ports// /|})'"
}
