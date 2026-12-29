#!/usr/bin/env bash
#
# ops/update.sh — change one component's version, and go back if it breaks.
#
# Every fetched or built component is pinned in config/versions.env. This script
# writes a new pin there, re-runs the component's install step, checks that the
# new version is what is installed, restarts the service and waits until it has
# proven stable. If any of that fails, it puts the old pin and version back and
# exits non-zero. "updated" is only printed when all of it succeeded.
#
# Without --confirm it only prints the plan.
#
#   scripts/ops/update.sh --list                         # show every pin + tier
#   scripts/ops/update.sh <component>                     # show the plan (dry run)
#   scripts/ops/update.sh <component> --to <ver> [--sha256 <hash>]      # still dry run
#   scripts/ops/update.sh <component> --to <ver> --sha256 <hash> --confirm   # APPLY
#
# Tiers (how a rollback behaves):
#   binary / app      — the previous version is reinstalled. An app with its own
#                       data is snapshotted first (its migrations are one-way).
#   source            — built next to the running version; a rollback swaps the
#                       previous build back. Linkding is rebuilt in place instead.
#   static            — served by Caddy, no service to restart.
#   schema (Matrix)   — one-way. The new server converts the database on its first
#                       start, and the old one can't open it afterwards. The
#                       database is copied first. If the new server fails, the old
#                       one is reinstalled and tried; if it can't start, the command
#                       that puts the copy back is printed. That is not done
#                       automatically, because it drops the messages sent since.
#   by hand           — listed, but changed as its own document describes.
#
# Generalized from a working deployment; review before running on a fresh phone.

set -euo pipefail
. "$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)/lib/common.sh"
. "${POCKET_ROOT}/scripts/lib/backup.sh"
load_env

VERSIONS="${POCKET_ROOT}/config/versions.env"
[ -f "$VERSIONS" ] || die "no config/versions.env at $VERSIONS"

# ── Component registry ────────────────────────────────────────────────────────
# PROBE runs in the userland and prints the installed version somewhere in its
# output ("-" = the component can't tell). SERVICES is comma-separated.
declare -A U_VERVAR U_SHAVAR U_STEP U_SVC U_TIER U_FLAG U_PROBE
reg() { U_VERVAR[$1]="$2"; U_SHAVAR[$1]="$3"; U_STEP[$1]="$4"; U_SVC[$1]="$5"; U_TIER[$1]="$6"; U_FLAG[$1]="$7"; U_PROBE[$1]="$8"; }
#    name           ver-var            sha-var             step                            services                    tier   enabled by            probe
reg cloudflared     CF_VER             CF_SHA256           steps/20-install-cloudflared.sh cloudflared                 binary -                     "/usr/local/bin/cloudflared --version"
reg matrix          CW_VER             CW_SHA256           steps/40-install-matrix.sh      matrix                      schema -                     "/opt/conduwuit/conduwuit --version"
reg element         EL_VER             EL_SHA256           steps/50-install-element.sh     -                           static -                     "cat /var/www/element/version"
reg memos           MEMOS_VER          MEMOS_SHA256        apps/memos.sh                   memos                       app    ENABLE_MEMOS          "/opt/memos/memos version"
reg vikunja         VIKUNJA_VERSION    VIKUNJA_SHA256      apps/vikunja.sh                 vikunja                     app    ENABLE_VIKUNJA        "/opt/vikunja/vikunja version"
reg freshrss        FRESHRSS_VERSION   FRESHRSS_SHA256     apps/freshrss.sh                freshrss,freshrss-refresh   app    ENABLE_FRESHRSS       "grep FRESHRSS_VERSION /opt/freshrss/constants.php"
reg ittools         ITTOOLS_VERSION    ITTOOLS_ZIP_SHA256  apps/ittools.sh                 -                           static ENABLE_ITTOOLS        -
reg gatus           GATUS_VER          -                   apps/gatus.sh                   gatus                       source ENABLE_GATUS          "git -C /opt/gatus-src describe --tags"
reg pingvin         PINGVIN_TAG        -                   apps/pingvin.sh                 pingvin                     source ENABLE_PINGVIN        "cat /opt/pingvin/.pocket-ref"
reg linkding        LINKDING_VERSION   -                   apps/linkding.sh                linkding,linkding-tasks     source ENABLE_LINKDING       "cat /opt/linkding/version.txt"
reg searxng         SEARXNG_REF        -                   apps/searxng.sh                 searxng                     source ENABLE_SEARXNG        "cat /opt/searxng/.pocket-ref"
reg radicale        RADICALE_VERSION   -                   apps/radicale.sh                radicale                    app    ENABLE_RADICALE       "/opt/radicale/venv/bin/radicale --version"
reg dufs            DUFS_VER           DUFS_SHA256         apps/dufs.sh                    dufs                        binary ENABLE_DUFS           "/opt/dufs/dufs --version"
reg filebrowser     FILEBROWSER_VER    FILEBROWSER_SHA256  apps/filebrowser.sh             filebrowser                 app    ENABLE_FILEBROWSER    "/opt/filebrowser/filebrowser version"
reg wallabag        WALLABAG_VERSION   WALLABAG_SHA256     apps/wallabag.sh                wallabag                    app    ENABLE_WALLABAG       "cat /opt/wallabag/.pocket-installed-version"
reg trilium         TRILIUM_VERSION    TRILIUM_SHA256      apps/trilium.sh                 trilium                     app    ENABLE_TRILIUM        "cat /opt/trilium/.pocket-installed-version"
reg navidrome       NAVIDROME_VER      NAVIDROME_SHA256    apps/navidrome.sh               navidrome                   app    ENABLE_NAVIDROME      "/opt/navidrome/navidrome --version"
reg kavita          KAVITA_VER         KAVITA_SHA256       apps/kavita.sh                  kavita                      app    ENABLE_KAVITA         -
reg forgejo         FORGEJO_VER        FORGEJO_SHA256      apps/forgejo.sh                 forgejo                     app    ENABLE_FORGEJO        "/opt/forgejo/forgejo --version"
reg adguard         AGH_VER            AGH_SHA256          apps/adguard.sh                 adguard                     app    ENABLE_ADGUARD        "/opt/adguard/AdGuardHome --version"
reg hugo            HUGO_VERSION       HUGO_SHA256         sites/install-hugo.sh           -                           static ENABLE_SITES          "cat /opt/hugo/.version"
reg syncthing       SYNCTHING_VER      SYNCTHING_SHA256    steps/89-install-syncthing.sh   syncthing                   app    ENABLE_SYNCTHING      "/usr/local/bin/syncthing --version"
reg tailscale       TS_VER             TS_SHA256           steps/90-install-tailscale.sh   tailscaled                  binary ENABLE_TAILSCALE      "/opt/tailscale/tailscale version"
reg snappymail      SNAPPYMAIL_VERSION SNAPPYMAIL_SHA256   steps/86-install-webmail.sh     snappymail-fpm              app    ENABLE_EMAIL          "grep VERSION /opt/snappymail/index.php"
reg maddy           MADDY_VERSION      MADDY_SHA256        steps/85-install-email.sh       maddy                       binary ENABLE_EMAIL          "/opt/maddy/maddy version"

# One --to and one --sha256 are not enough for these: name -> ver-var, and what to do.
declare -A H_VERVAR=( [vaultwarden]=VAULTWARDEN_TAG [audiobookshelf]=ABS_TAG [stickers]=STICKERPICKER_REF [exobot-ui]=GRADIO_VERSION )
declare -A H_HOW=(
  [vaultwarden]="four pins must change together: edit config/versions.env as docs/VAULT.md describes, then run: bash scripts/apps/vaultwarden.sh"
  [audiobookshelf]="back it up (scripts/ops/backup-apps.sh audiobookshelf), set ABS_TAG in config/versions.env, remove the folder /opt/audiobookshelf inside the userland (its data is in ~/.pocket/audiobookshelf), then run: bash scripts/apps/audiobookshelf.sh"
  [stickers]="set STICKERPICKER_REF to a full commit ID in .env, or in config/versions.env if .env does not have it, then run: bash scripts/steps/82-install-stickers.sh"
  [exobot-ui]="set GRADIO_VERSION in config/versions.env, then run: bash scripts/steps/81-install-exobot.sh"
)

# ── versions.env read/write helpers (comment-preserving, injection-safe) ──────
# get_default FILE VAR -> prints the current default inside VAR="${VAR:-DEFAULT}".
get_default() {
  awk -v var="$2" '
    index($0, var"=\"${"var":-")==1 {
      pre=var"=\"${"var":-"; rest=substr($0,length(pre)+1)
      cb=index(rest,"}\""); print substr(rest,1,cb-1); exit }' "$1"
}
# set_pin FILE VAR VAL -> rewrite VAR="${VAR:-OLD}"  (keeps any trailing comment).
set_pin() {
  local file="$1" var="$2" val="$3"
  awk -v var="$var" -v val="$val" '
    index($0, var"=\"${"var":-")==1 {
      pre=var"=\"${"var":-"; rest=substr($0,length(pre)+1)
      cb=index(rest,"}\""); tail=substr(rest,cb)
      print pre val tail; next }
    { print }' "$file" > "$file.tmp" && mv -f "$file.tmp" "$file"
}

known_names() { printf '%s\n' "${!U_VERVAR[@]}" | sort | tr '\n' ' '; }

# ── --list ───────────────────────────────────────────────────────────────────
if [ "${1:-}" = "--list" ]; then
  printf '%-14s %-8s %-22s %s\n' COMPONENT TIER VERSION SHA256
  for n in $(known_names); do
    ver="$(get_default "$VERSIONS" "${U_VERVAR[$n]}")"
    sha="-"; [ "${U_SHAVAR[$n]}" != "-" ] && sha="$(get_default "$VERSIONS" "${U_SHAVAR[$n]}")"
    printf '%-14s %-8s %-22s %s\n' "$n" "${U_TIER[$n]}" "$ver" "${sha:0:16}"
  done
  for n in $(printf '%s\n' "${!H_VERVAR[@]}" | sort); do
    printf '%-14s %-8s %-22s %s\n' "$n" "by hand" "$(get_default "$VERSIONS" "${H_VERVAR[$n]}")" "how: scripts/ops/update.sh $n"
  done
  exit 0
fi

# ── Parse: <component> [--to V] [--sha256 H] [--confirm] ─────────────────────
name="${1:-}"
[ -n "$name" ] || die "usage: update.sh --list | <component> [--to <ver>] [--sha256 <hash>] [--confirm]
known components: $(known_names)"
[ -z "${H_HOW[$name]:-}" ] || die "'$name' is updated by hand: ${H_HOW[$name]}"
[ -n "${U_VERVAR[$name]:-}" ] || die "unknown component '$name' — known: $(known_names)"
shift
TO="" SHA="" CONFIRM=0
while [ $# -gt 0 ]; do
  case "$1" in
    --to)      TO="${2:-}"; shift 2 ;;
    --sha256)  SHA="${2:-}"; shift 2 ;;
    --confirm) CONFIRM=1; shift ;;
    *) die "unexpected arg: $1" ;;
  esac
done

vervar="${U_VERVAR[$name]}"; shavar="${U_SHAVAR[$name]}"
step="${U_STEP[$name]}"; tier="${U_TIER[$name]}"; flag="${U_FLAG[$name]}"
IFS=, read -r -a svcs <<<"${U_SVC[$name]#-}"
cur_ver="$(get_default "$VERSIONS" "$vervar")"
cur_sha="-"; [ "$shavar" != "-" ] && cur_sha="$(get_default "$VERSIONS" "$shavar")"

# ── Show the plan (always) ───────────────────────────────────────────────────
say "component : $name   (tier: $tier)"
say "pin var   : $vervar = $cur_ver${shavar:+   $( [ "$shavar" != "-" ] && echo "$shavar = ${cur_sha:0:16}…" )}"
say "step      : scripts/$step"
say "service   : ${svcs[*]:--}"
[ -n "$TO" ] && say "target    : $vervar -> $TO${SHA:+   $shavar -> ${SHA:0:16}…}"

# ── Validate target (only when applying / a target was given) ────────────────
if [ -n "$TO" ]; then
  case "$TO" in *'|'*|"") die "invalid --to value" ;; esac
  printf '%s' "$TO" | grep -qE '^[A-Za-z0-9][A-Za-z0-9._/-]*$' || die "invalid --to '$TO' (allowed: letters, digits, . _ - /)"
  if [ "$shavar" = "-" ]; then
    [ -z "$SHA" ] || die "$name is a source/static-pin component — it has no sha256; drop --sha256"
  else
    [ -n "$SHA" ] || die "$name is sha256-pinned — you must pass --sha256 <hash> for the new version (fetch_verified fails closed)"
    printf '%s' "$SHA" | grep -qE '^[0-9a-f]{64}$' || die "invalid --sha256 (need 64 lowercase hex chars)"
  fi
fi

# ── Dry run unless --confirm ─────────────────────────────────────────────────
if [ "$CONFIRM" -ne 1 ] || [ -z "$TO" ]; then
  [ -z "$TO" ] && warn "no --to given — nothing to change."
  echo
  say "DRY RUN. To apply:"
  say "  scripts/ops/update.sh $name --to <ver>${shavar:+ $( [ "$shavar" != "-" ] && echo "--sha256 <hash>" )} --confirm"
  [ "$tier" = "schema" ] && warn "ONE-WAY: the new server converts the database on its first start, and the old one can't open it afterwards. The database is copied first (scripts/ops/backup-db.sh). Going back means putting that copy back, without the messages sent since."
  if is_data_app "$name"; then
    warn "$name keeps its own data: it is snapshotted first (scripts/ops/backup-apps.sh $name)."
  elif [ "$tier" = "app" ]; then
    warn "tier=app: this component has on-disk data — back it up (scripts/ops/backup-all.sh) before a major bump."
  fi
  exit 0
fi

# ── Refuse what could not work, before anything changes ──────────────────────
refuse_during_panic
if [ "$flag" != "-" ] && [ "${!flag:-false}" != "true" ]; then
  die "$name is off ($flag is not true in .env), so there is nothing to update"
fi
[ -n "$cur_ver" ] || die "config/versions.env has no $vervar line to change"
# A pin in .env wins over versions.env, so the new one would never be used.
for v in "$vervar" ${shavar#-}; do
  own="$(unset "$v"; . "${POCKET_ENV:-$POCKET_ROOT/.env}" >/dev/null 2>&1; printf '%s' "${!v:-}")"
  [ -z "$own" ] || die "$v is also set in your .env, which wins over config/versions.env — remove that line first"
done

# An exported pin wins over versions.env too, and a shell or service that v1.1.0
# started still exports the old ones: the step would install the old version again.
unpin=()
while IFS= read -r v; do unpin+=(-u "$v"); done < <(grep -oE '^[A-Z][A-Z0-9_]*' "$VERSIONS" | sort -u)
run_step() { env "${unpin[@]}" "$@" bash "${POCKET_ROOT}/scripts/$step"; }

# ── Checks used by the update and by the rollback ────────────────────────────
# mentions TEXT VERSION — is VERSION in TEXT as a whole (1.2.3 is not in 1.2.30)?
mentions() {
  local v="${2#v}"
  printf '%s\n' "$1" | grep -qE "(^|[^0-9.])${v//./\\.}(\$|[^0-9.]|\\.(\$|[^0-9]))"
}
# not_installed WANT OTHER — succeeds if the userland still has OTHER, not WANT.
not_installed() {
  local out
  [ "${U_PROBE[$name]}" != "-" ] && [ "$1" != "$2" ] || return 1
  out="$(proot-distro login debian -- bash -lc "${U_PROBE[$name]} 2>&1 | head -5" </dev/null 2>/dev/null || true)"
  if mentions "$out" "$1"; then ok "$name $1 is installed"; return 1; fi
  if mentions "$out" "$2"; then return 0; fi
  warn "could not confirm the installed version of $name — check it in the app"
  return 1
}

svc_pid() { cat "${POCKET_STATE_DIR}/$1.pid" 2>/dev/null || true; }
log_size() { stat -c %s "${POCKET_LOG_DIR}/$1.log" 2>/dev/null || echo 0; }

# install_and_watch [VAR=VALUE] — run the install step, restart the services it
# left running, and wait until they are stable. Sets `why` on failure.
install_and_watch() {
  local svc now; local -A pid mark
  for svc in "${svcs[@]}"; do pid[$svc]="$(svc_pid "$svc")"; mark[$svc]="$(log_size "$svc")"; done
  run_step "$@" || { why="the install step failed"; return 1; }
  if not_installed "$WANT" "$OTHER"; then why="the installed version is still $OTHER"; return 1; fi
  for svc in "${svcs[@]}"; do
    # Many steps start the new version themselves. Restarting that one could
    # interrupt a database migration, and Forgejo's server can outlive its supervisor
    # and keep the port. The pidfile appears a moment after `supervise` returns.
    for _ in 1 2 3 4 5; do now="$(svc_pid "$svc")"; [ -z "$now" ] || break; sleep 0.4; done
    if [ -n "$now" ] && [ "$now" != "${pid[$svc]}" ]; then continue; fi
    mark[$svc]="$(log_size "$svc")"
    bash "${POCKET_ROOT}/scripts/ops/restart.sh" "$svc" || { why="'$svc' could not be restarted"; return 1; }
  done
  for svc in "${svcs[@]}"; do wait_stable "$svc" "${mark[$svc]}" || return 1; done
}

# wait_stable SVC LOG-OFFSET — supervise calls a run healthy after
# POCKET_HEALTHY_SECS and gives up (DEGRADED) after five shorter ones. With the
# growing pauses in between that can take minutes, so wait for whichever comes
# first instead of a fixed time.
wait_stable() {
  local svc="$1" from="$2" need="${POCKET_HEALTHY_SECS:-60}" pid exits seen=0 pause since
  since="$(date +%s)"
  say "watching '$svc' until it has run for ${need}s without a crash…"
  while :; do
    sleep "${UPDATE_POLL_SECS:-5}"
    if is_degraded "$svc"; then why="'$svc' keeps crashing (DEGRADED) — see ${POCKET_LOG_DIR}/$svc.log"; return 1; fi
    pid="$(svc_pid "$svc")"
    if [ -z "$pid" ] || ! kill -0 "$pid" 2>/dev/null; then why="the supervisor of '$svc' is not running"; return 1; fi
    exits="$(tail -c "+$((from + 1))" "${POCKET_LOG_DIR}/$svc.log" 2>/dev/null | grep -a "supervise:$svc exited" || true)"
    if [ "$(grep -c . <<<"$exits")" -gt "$seen" ]; then
      seen="$(grep -c . <<<"$exits")"
      pause="$(tail -n1 <<<"$exits" | sed -n 's/.*retry in \([0-9]*\)s.*/\1/p')"
      since=$(( $(date +%s) + ${pause:-0} ))
      warn "'$svc' exited ($seen so far) — still watching"
    fi
    [ $(( $(date +%s) - since )) -le "$need" ] || return 0
  done
}

# ── APPLY ────────────────────────────────────────────────────────────────────
ts="$(date -u +%Y%m%dT%H%M%SZ)"
backup="${VERSIONS}.bak-${ts}"

rollback() {  # rollback "reason"
  local failed="$1"
  warn "FAILED: $failed"
  say "going back to $name $cur_ver"
  cp -f "$backup" "$VERSIONS"
  WANT="$cur_ver" OTHER="$TO"
  if install_and_watch POCKET_ROLLBACK=1; then
    die "update of '$name' failed ($failed). $cur_ver is back and running."
  fi
  warn "$cur_ver is not running either: $why"
  if [ -n "$copy" ]; then
    warn "The new version has probably converted the data, and $cur_ver can't read that. This puts"
    warn "the copy from before the update back; what was written since then is set aside:"
    warn "  $copy"
  fi
  die "update of '$name' failed ($failed), and $cur_ver is not running."
}
copy=""     # the command that puts the data from before the update back

# schema tier: snapshot the DB before touching anything.
# Step 40 sees this copy and makes no second one.
if [ "$tier" = "schema" ]; then
  say "copying the Matrix database first: this update is one-way"
  bash "${POCKET_ROOT}/scripts/ops/backup-db.sh" || die "DB snapshot failed — refusing to update without a restore point"
  POCKET_DB_COPY="$(latest_archive "${BACKUP_DIR}/db")"
  export POCKET_DB_COPY
  copy="bash scripts/ops/restore.sh --db-only --db=$(printf '%q' "${POCKET_DB_COPY}") --confirm=ERASE-AND-RESTORE"
fi

# Same for an app with its own database: its migrations are one-way.
if is_data_app "$name" && app_has_data "$name"; then
  say "snapshotting $name's data first"
  bash "${POCKET_ROOT}/scripts/ops/backup-apps.sh" "$name" || die "app snapshot failed — refusing to update without a restore point"
  # By its name: after a failed test a restore without one takes an older backup.
  copy="bash scripts/ops/restore-app.sh $name --from=$(printf '%q' "$(latest_archive "${BACKUP_DIR}/apps" "${name}-")") --confirm=RESTORE-APP"
elif is_data_app "$name" && app_gone "$name"; then
  # The new version would make an empty database, and nobody would notice that the old one was gone.
  keep_for_gone "$name"
  kept="$(newest_with_data "${BACKUP_DIR}/apps" "${name}-")"
  svc="$(app_services "$name" | head -n 1)"
  die "$name was not updated: its data is gone. $(app_data_dir "$name") is empty or not there, and the new version would begin anew.
    ${kept:+To bring it back from the newest backup that has it: bash scripts/ops/restore-app.sh $name --from=$(printf '%q' "$kept") --confirm=RESTORE-APP
    }To begin anew on purpose: start the app and open it once${svc:+ (bash scripts/ops/restart.sh $svc)}, then update it.
    If you removed the app: $(app_switch "$name")=false in .env"
fi

cp -f "$VERSIONS" "$backup"
ok "backed up versions.env -> $(basename "$backup")"
set_pin "$VERSIONS" "$vervar" "$TO"
[ "$shavar" != "-" ] && set_pin "$VERSIONS" "$shavar" "$SHA"
[ "$(get_default "$VERSIONS" "$vervar")" = "$TO" ] || { cp -f "$backup" "$VERSIONS"; die "could not write the new pin to config/versions.env"; }
ok "pin updated: $vervar -> $TO"

say "re-running scripts/$step"
why="" WANT="$TO" OTHER="$cur_ver"
# POCKET_REBUILD: a branch such as `master` keeps its name when it moves.
install_and_watch POCKET_REBUILD=1 || rollback "$why"

# The previous build of a source app is only needed for a rollback.
if [ "$tier" = "source" ]; then
  proot-distro login debian -- bash -lc 'rm -rf /opt/*.pocket-prev' </dev/null || true
fi

ok "updated '$name' to $TO: installed, and stable. (previous pins kept at $(basename "$backup"))"
