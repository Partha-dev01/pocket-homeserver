# edge.sh — put an app's new config live when its installer runs on a running stack.
#
# Source it after common.sh. `supervise` leaves a running service alone, so an installer
# that wrote new config stops the service first.

# shellcheck shell=bash

# Caddy runs with its admin API off, so a new vhost needs a restart. On a fresh
# install Caddy is not running yet; start-stack.sh starts it after the last app.
restart_caddy_if_running() {
  _supervisor_alive "${POCKET_STATE_DIR}/caddy.pid" caddy || return 0
  say "restarting Caddy so that it loads the new vhost"
  bash "${POCKET_ROOT}/scripts/ops/restart.sh" caddy \
    || warn "Caddy was not restarted — the new vhost goes live with: bash ${POCKET_ROOT}/scripts/ops/restart.sh caddy"
}

# Caddy's check of its whole configuration, for `bash -lc` in the userland. An exit code of
# 128 and more means that a signal ended Caddy: that says nothing about the configuration,
# so it is asked once more. The code is Caddy's own.
CADDY_CHECK='caddy_check() {
  local said rc try
  for try in 1 2; do
    rc=0; said="$(caddy validate --config "$1" --adapter caddyfile 2>&1)" || rc=$?
    [ "$rc" != 0 ] || return 0
    [ -z "$said" ] || printf "%s\n" "$said" >&2
    [ "$rc" -ge 128 ] || return "$rc"
    echo "Caddy crashed while it checked its configuration (exit code $rc, try $try of 2)" >&2
  done
  return "$rc"
}'
CADDY_CRASHED="Caddy could not check its configuration, which says nothing about the configuration itself"

# check_caddy FILE — the same from Termux. Fails if Caddy rejects the file; two crashes end
# the installer.
check_caddy() {
  local rc=0
  proot-distro login debian -- bash -lc "${CADDY_CHECK}"'; caddy_check "$1"' _ "$1" </dev/null || rc=$?
  [ "$rc" -lt 128 ] || die "${CADDY_CRASHED} (exit code ${rc}) — run this again"
  return "$rc"
}

# ── An app's address: /etc/caddy/apps/NAME.caddy ─────────────────────────────
# Installers pipe their site block to `install_vhost NAME`. The line
#     # @gate [/public/path ...]
# in it is where a sign-in with Matrix goes, if the owner wants one in front of the app
# (GATED_APPS in .env). An app without that line can't have one, because its clients
# can't sign in there.
#
# Owners edit these files. What we wrote ends with a checksum, so a change shows. The
# only changes that are understood are the ones the files of v1.1.0 and before told
# owners to make. With any other change the file stays as it is: a login may be in it.

GATEABLE_APPS="adguard audiobookshelf dufs exobot-ui filebrowser forgejo freshrss gatus ittools kavita landing linkding memos navidrome pingvin searxng trilium vikunja wallabag"

# gated_apps — GATED_APPS, one name per line. Fails for a name that is no such app:
# the one that was meant would be open.
gated_apps() {
  local a list="${GATED_APPS:-}"
  for a in ${list//,/ }; do
    case " ${GATEABLE_APPS} ${PROXY_ROUTES:-}" in
      *" ${a,,} "*) printf '%s\n' "${a,,}" ;;
      *[[:space:]]"${a#byo-}="*) printf '%s\n' "byo-${a#byo-}" ;;         # an address from PROXY_ROUTES
      *) die "GATED_APPS in .env names '$a'. It can hold: ${GATEABLE_APPS}, and names from PROXY_ROUTES" ;;
    esac
  done
}

# An address that means one page for Caddy and another one for the app, as it was sent: one with a part . or .. in it, also
# written as %2e, %252e, with %2f or a backslash, and one that doesn't begin with exactly one slash. Caddy follows the dots
# before it compares, but passes on what was sent: /page/../health was the free /health here and /page/.. there.
# Names with dots (/.well-known, /a..b, /..c) are none of these. No browser and no app sends one.
_DOTS='(?:[/\\]|%(?:25)*(?:2[Ff]|5[Cc]))(?:[.]|%(?:25)*2[Ee])(?:[.]|%(?:25)*2[Ee])?(?:[/\\;?#]|%(?:25)*(?:2[Ff]|5[Cc]|3[BbFf]|23)|$)'
_DOTS="^(?:[^/]|//|[^?]*${_DOTS})"

# _vhost_gate on|off — fill the @gate line, or replace what is there, on stdin. With a gate, the addresses above need the
# sign-in on the whole site: also where it leaves a page open, and where a `handle` for programs stands in front of the gate.
# The gateway's own pages are not behind the gate, or signing in would ask for a
# sign-in; its /oidc/ pages for programs on the phone are not for the outside.
#
# An app may trust Remote-User, so what a visitor sends in it must never arrive. On gated
# pages forward_auth replaces it. Caddy runs request_header after forward_auth, wherever
# they stand, so there it may only remove the others, by name: gateways like Authelia send
# groups, a name and an address too. Everywhere else it removes them all.
# (PHP and Python programs read Remote_User as the same name.) A gate inside a `handle`
# doesn't cover the rest of the site: such a site block has a request_header of its own.
_vhost_gate() {
  dots="${_DOTS}" awk -v on="$1" -v port="${AUTHGW_PORT:-9095}" '
    /^[ \t]*(# @authgw_dots |@authgw_dots vars_regexp \{http\.request\.orig_uri\} )/ { next }        # what is there from the last time
    /^[ \t]*forward_auth @authgw_dots / { old = 1 }
    old { if ($0 ~ /^[ \t]*\}/) old = 0; next }
    { all[++n] = $0; if ($0 ~ /^[ \t]*# @end$/) filled = 1 }
    /^[ \t]*# @gate( |$)/ { first[top ? top : n] = 1 }
    /^[ \t]*#/ { next }
    /\{[ \t\r]*(#.*)?$/ { if (!d++) top = n; next }        # the line that opens the site block
    /^[ \t]*\}/ { d-- }
    END {
      for (i = 1; i <= n; i++) {
        print all[i]
        if (first[i] && on == "on") {
          print "\t# @authgw_dots Addresses like /page/../health, which mean one page here and another one for the app"
          print "\t@authgw_dots vars_regexp {http.request.orig_uri} `" ENVIRON["dots"] "`"
          print "\tforward_auth @authgw_dots 127.0.0.1:" port " {"
          print "\t\turi /authgw/verify"
          print "\t}"
        }
        if (all[i] !~ /^[ \t]*# @gate( |$)/) continue
        t = all[i]; sub(/#.*/, "", t); open = all[i]; sub(/^[ \t]*# @gate */, "", open)
        if (on == "on") {
          print t "# Matrix sign-in: GATED_APPS in .env, docs/APP_AUTH.md"
          print t "@gated not path /authgw/*" (open == "" ? "" : " " open)
          print t "@open path /authgw/*" (open == "" ? "" : " " open)
          print t "forward_auth @gated 127.0.0.1:" port " {"
          print t "\turi /authgw/verify"
          print t "\tcopy_headers Remote-User"
          print t "}"
          print t "request_header @gated -Remote_*"
          split("Admin Groups Name Email", other, " ")
          for (k = 1; k in other; k++) print t "request_header @gated -Remote-" other[k]
          print t "request_header @open -Remote*"
          print t "handle /authgw/* {"
          print t "\t@authgw_private path /authgw/oidc/token /authgw/oidc/userinfo /authgw/oidc/jwks /authgw/oidc-rs/jwks"
          print t "\trespond @authgw_private 404"
          print t "\treverse_proxy 127.0.0.1:" port " {"
          print t "\t\theader_up X-Real-IP {client_ip}"
          print t "\t}"
          print t "}"
        } else {
          print t "# No Matrix sign-in here. To ask for one: GATED_APPS in .env, docs/APP_AUTH.md"
          print t "request_header -Remote*"
        }
        print t "# @end"
        if (filled) while (i < n && all[i] !~ /^[ \t]*# @end$/) i++
      }
    }'
}

# _vhost_core — what a file does, without the gate, for comparing two of them. Left out
# is also what the installers have changed since v1.1.0; a new entry belongs here when an
# installer changes its site block and must still know the files from before.
_vhost_core() {
  awk -v gw="${AUTHGW_PORT:-9095}" '
    function known(l) {
      return l == "}" || l == "header_up X-Real-IP {client_ip}" || l == "reverse_proxy 127.0.0.1:9095 {" ||
        l == "reverse_proxy 127.0.0.1:" gw " {" || l == "uri /authgw/verify" || l == "copy_headers Remote-User" ||
        l == "header_up X-Forwarded-For {client_ip}" || l == "header_up X-Forwarded-Uri {uri}" ||
        l ~ /^@authgw_private path [\/a-z -]+$/ || l == "respond @authgw_private 404"
    }
    # The last line of the block that starts at i, or 0 if a line in it is not ours.
    function ours(i,   d) {
      for (d = 1; d > 0 && ++i <= n; ) { if (!known(line[i])) return 0; if (line[i] ~ /\{$/) d++; else if (line[i] == "}") d-- }
      return d ? 0 : i
    }
    { gsub(/[ \t\r]+/, " "); sub(/^ /, ""); sub(/ $/, "") }
    $0 != "" && !/^#/ { line[++n] = $0 }
    END {
      for (i = 1; i <= n; i++) {
        l = line[i]
        # `handle {` around everything else changes nothing by itself
        if (l == "handle {") { d = 1; for (j = i; d > 0 && ++j <= n; ) { if (line[j] ~ /\{$/) d++; else if (line[j] == "}") d-- } if (!d) line[j] = "}#"; continue }
        if (l == "}#") continue
        if (l ~ /^http:\/\/[^ ]+ \{$/ || l ~ /^request_header (@gated |@open )?-Remote[-_a-zA-Z]*\*?$/ ||
            l ~ /^@(gated not|open) path \/authgw\/\*/ || l ~ /^@authgw_dots vars_regexp \{http\.request\.orig_uri\} /) continue
        if (l == "handle /authgw/* {" || l == "forward_auth 127.0.0.1:9095 {" || l == "forward_auth 127.0.0.1:" gw " {" ||
            l == "forward_auth @gated 127.0.0.1:" gw " {" || l == "forward_auth @authgw_dots 127.0.0.1:" gw " {") { j = ours(i); if (j) { i = j; continue } }
        if (l == "@dot path /.*") l = "@dot path /.* */.*"       # since v1.0.0, the start page
        # since v1.1.0: PHP on a socket, Wallabag and IT-Tools addresses, the visitor in front of the vault
        if (l == "try_files {path} /app.php?{query}" || l == "index app.php" || l == "try_files {path} /index.html") continue
        if (l ~ /^php_fastcgi (unix\/\/run\/pocket\/[a-z]+\.sock|127\.0\.0\.1:[0-9]+)( \{)?$/) sub(/ (unix|127)[^ ]*/, "", l)
        if (l ~ /^reverse_proxy 127\.0\.0\.1:[0-9]+ \{$/ && line[i+1] == "header_up X-Real-IP {client_ip}" && line[i+2] == "}") { sub(/ \{$/, "", l); i += 2 }
        print l
      }
    }'
}

# _vhost_added OLD < NEW, both from _vhost_core — NEW without the lines that later versions put
# into our files and OLD does not have yet. A line that only OLD has is never left out: the
# owner added it, and it may be what keeps strangers away.
_vhost_added() {
  old="$1" awk '
    BEGIN { n = split(ENVIRON["old"], line, "\n"); for (i = 1; i <= n; i++) had[line[i]] = 1 }
    ($0 in had) || !($0 == "header_up X-Forwarded-For {client_ip}" || /^header_up -X-Pocket-(Site|Forms-Gate)$/ ||
                     /^(@no_cf_jwt not header|respond @no_cf_jwt) /)'
}

_vhost_sum() { sha256sum | cut -c1-16; }

# _vhost_ours FILE-TEXT — is it exactly what an installer wrote? The last line tells. "changed"
# there means that apply_gates has set the gate in a file that the owner had changed.
_vhost_ours() {
  local re='^# pocket-homeserver: gate=(off|setting|hand) sum=([0-9a-f]+)$'
  [[ "${1##*$'\n'}" =~ $re ]] && [ "$(_vhost_sum <<<"${1%$'\n'*}")" = "${BASH_REMATCH[2]}" ]
}

# _vhost_state OLD NEW — off, or on by "setting" or by "hand"; "edited" if we can't tell.
_vhost_state() {
  local a b last="${1##*$'\n'}"
  if _vhost_ours "$1"; then
    last="${last#*gate=}"; echo "${last%% *}"
  elif ! a="$(_vhost_core <<<"$1")" || ! b="$(_vhost_core <<<"$2")" || ! b="$(_vhost_added "$a" <<<"$b")" ||
    [ -z "$a" ] || [ "$a" != "$b" ]; then echo edited
  elif [ "$last" = "# pocket-homeserver: gate=setting sum=changed" ]; then echo setting
  elif grep -Eq '^[[:space:]]*forward_auth[[:space:]]' <<<"$1"; then echo hand
  else echo off
  fi
}

# _dots_missing FILE TEXT — a file that an owner has changed stays as it is: say what it lacks.
_dots_missing() {
  grep -Eq '^[[:space:]]*forward_auth[[:space:]]' <<<"$2" && ! grep -q '^[[:space:]]*@authgw_dots vars_regexp' <<<"$2" || return 0
  warn "One thing is missing in it: if its sign-in leaves a page open, a stranger can get past it with an address like /page/../health."
  warn "The lines for that begin with @authgw_dots in docs/MATRIX_AUTH_GW.md. Put them at the top of the site block in ${1##*/}, then restart Caddy: bash scripts/ops/restart.sh caddy"
}

# install_vhost NAME [changed] < SITE-BLOCK — write the file, check the whole Caddy
# configuration, and let a running Caddy load it. The app is reachable from here on.
# "changed": the block has lines of the owner in it, so later installers must keep the file.
install_vhost() {
  local name="$1" changed="${2:-}" new text old kind="" list was="" gate=off rc=0 windows="" f="/etc/caddy/apps/$1.caddy"
  new="$(cat)"
  list="$(gated_apps)" || exit 1
  # The file in use, or the one put aside: by unpublish_vhost, or with the module off.
  old="$(proot-distro login debian -- bash -lc '
    for kind in "" .held .off; do [ ! -f "$1$kind" ] || { echo "file$kind"; cat "$1$kind"; exit; }; done' _ "$f" </dev/null)" \
    || die "could not read ${f} in the userland"
  case "$old" in *$'\r'*) windows=1; old="${old//$'\r'/}" ;; esac         # its line ends, from an editor on a PC
  if [ -n "$old" ]; then kind="${old%%$'\n'*}"; old="${old#*$'\n'}"; was="$(_vhost_state "$old" "$new")"; fi

  if grep -qx "$name" <<<"$list"; then gate=setting; elif [ "$was" = hand ]; then gate=hand; fi
  if [ "$gate" != off ] && ! grep -q '^[[:space:]]*# @gate' <<<"$new"; then
    [ "$gate" = hand ] || die "${name} can't have a Matrix sign-in in front of it — take it out of GATED_APPS in .env"
    was=edited
  fi
  text="$(_vhost_gate "$([ "$gate" = off ] && echo off || echo on)" <<<"$new")"
  text+=$'\n'"# pocket-homeserver: gate=${gate} sum=${changed:-$(_vhost_sum <<<"$text")}"

  if [ "$was" = edited ]; then
    if [ "$gate" = setting ] && ! grep -Eq '^[[:space:]]*forward_auth[[:space:]]' <<<"$old"; then
      die "GATED_APPS in .env names ${name}, but ${f} was changed by hand and has no sign-in in it. Move that file away and run this again"
    fi
    proot-distro login debian -- bash -lc 'cat > "$1.new" && { [ -f "$1" ] || mv "$1$2" "$1"; }' _ "$f" "${kind#file}" <<<"$text" \
      || die "could not write ${f}.new"
    warn "${f} was changed by hand, so it stays as it is: a login may be part of it."
    warn "What this version would have written is in ${f##*/}.new. If ${name} does not answer, compare the two."
    _dots_missing "$f" "$old"
    [ "$kind" = file ] || restart_caddy_if_running
    return 0
  fi

  case "$gate" in
    setting) ok "${name} asks for a Matrix sign-in first (GATED_APPS in .env)" ;;
    hand)    ok "${name} still asks for a Matrix sign-in first, as you set it up"
             say "Put ${name} into GATED_APPS in .env: then it stays that way on a new phone too, and taking it out there switches it off." ;;
    *)       [ "$was" != setting ] || warn "${name} no longer asks for a Matrix sign-in: it is not in GATED_APPS any more" ;;
  esac
  if [ "$gate" != off ] && [ "${ENABLE_AUTH_GATEWAY:-false}" != true ]; then
    warn "The sign-in gateway is off (ENABLE_AUTH_GATEWAY in .env), so nobody can open ${name}."
  fi
  if [ "$kind" = file ] && [ "$old" = "$text" ] && [ -z "$windows" ]; then ok "${f} is up to date"; return 0; fi
  proot-distro login debian -- bash -lc "${CADDY_CHECK}"'
    set -e
    mkdir -p "${1%/*}"; cat > "$1.tmp"
    [ ! -f "$1" ] || cp -p "$1" "$1.before"
    had="$(ls "$1" 2>/dev/null || true)"; mv -f "$1.tmp" "$1"
    rc=0; caddy_check /etc/caddy/Caddyfile || rc=$?
    if [ "$rc" = 0 ]; then rm -f "$1.held"; exit 0; fi
    if [ -n "$had" ]; then mv -f "$1.before" "$1"; else rm -f "$1"; fi
    exit "$rc"' _ "$f" <<<"$text" || rc=$?
  [ "$rc" -lt 128 ] || die "${CADDY_CRASHED} (exit code ${rc}). ${name} did not get its new address — run this again"
  [ "$rc" = 0 ] || die "Caddy rejects its configuration with the new address of ${name} — ${f} is as it was before"
  ok "wrote ${f}"
  restart_caddy_if_running
}

# unpublish_vhost NAME — take an app's address away until install_vhost gives it back. A
# sign-in in front of it is not forgotten.
unpublish_vhost() {
  local moved
  moved="$(proot-distro login debian -- bash -lc '[ ! -f "$1" ] || { mv -f "$1" "$1.held" && echo moved; }' _ "/etc/caddy/apps/$1.caddy" </dev/null)" \
    || die "could not take the address of $1 away"
  [ "$moved" != moved ] || restart_caddy_if_running
}

# _gate_aside NAME .held|.off GATED-APPS < FILE-TEXT — the gate for an address file that was put aside, because its module is off
# (start-stack.sh) or its installation wasn't finished (unpublish_vhost). It is written back under the same name, so nothing is
# published by it. Fails if GATED_APPS names the app and the file can't get the sign-in.
_gate_aside() {
  local name="$1" f="/etc/caddy/apps/$1.caddy$2" list="$3" old new text was gate=off changed=""
  old="$(cat)"; new="${old%$'\n'*}"
  _vhost_ours "$old" || changed=changed
  was="$(_vhost_state "$old" "$new")"
  if grep -qx "$name" <<<"$list"; then gate=setting; elif [ "$was" = hand ]; then gate=hand; fi
  if [ "$was" = edited ] || { [ "$gate" != off ] && ! grep -q '^[[:space:]]*# @gate' <<<"$new"; }; then
    grep -Eq '^[[:space:]]*forward_auth[[:space:]]' <<<"$old" || { [ "$gate" = off ]; return; }
    warn "${f} was changed by hand, so it stays as it is: a login may be part of it."
    _dots_missing "$f" "$old"
    return 0
  fi
  text="$(_vhost_gate "$([ "$gate" = off ] && echo off || echo on)" <<<"$new")" || return 1       # nobody stops here by himself: the caller asks how it went
  text+=$'\n'"# pocket-homeserver: gate=${gate} sum=${changed:-$(_vhost_sum <<<"$text")}"
  [ "$old" != "$text" ] || return 0
  # Not if it was published in this moment: then it would lie there a second time.
  proot-distro login debian -- bash -lc 'cat > "$1.tmp" && [ -f "$1" ] && mv -f "$1.tmp" "$1" || { rm -f "$1.tmp"; exit 1; }' _ "$f" <<<"$text" \
    || die "could not write ${f}. Was ${name} switched on in this moment? Run this again"
  if [ "$gate" != off ]; then ok "${name} is not published now. When it is, it asks for a Matrix sign-in first"
  elif [ "$was" != off ]; then warn "${name} is not published now. When it is, it no longer asks for a Matrix sign-in: it is not in GATED_APPS any more"
  fi
}

# apply_gates — after a change of GATED_APPS: every installed app gets the gate it should
# have, without its installer. Also one that is not published at the moment.
apply_gates() {
  local list there name kinds kind text changed missing="" cannot="" routes="" route
  list="$(gated_apps)" || exit 1
  there="$(proot-distro login debian -- bash -lc 'cd /etc/caddy/apps 2>/dev/null && ls -1 || true' </dev/null)" || die "could not read /etc/caddy/apps in the userland"
  for route in ${PROXY_ROUTES:-}; do route="${route%%=*}"; routes+=" byo-${route,,}"; done
  for name in ${GATEABLE_APPS}${routes}; do
    kinds=".held .off"
    if grep -qxF "${name}.caddy" <<<"$there"; then
      # It is in use. An older one beside it must not come back one day (start-stack.sh does the same).
      kinds="-"; ! grep -qxF "${name}.caddy.off" <<<"$there" ||
        proot-distro login debian -- bash -lc 'mv -f "$1.off" "$1.old"' _ "/etc/caddy/apps/${name}.caddy" </dev/null || die "could not move ${name}.caddy.off away"
    fi
    for kind in $kinds; do
      kind="${kind#-}"
      grep -qxF "${name}.caddy${kind}" <<<"$there" || continue
      text="$(proot-distro login debian -- bash -lc '[ ! -f "$1" ] || cat "$1"' _ "/etc/caddy/apps/${name}.caddy${kind}" </dev/null)" \
        || die "could not read the address file of ${name}"
      text="${text//$'\r'/}"
      [ -n "$text" ] || continue
      if [[ "${text##*$'\n'}" != "# pocket-homeserver: gate="* ]]; then
        grep -qx "$name" <<<"$list" || continue
        case "$name" in byo-*) missing+=" scripts/apps/proxy-routes.sh" ;; landing) missing+=" scripts/steps/84-install-landing.sh" ;;
          exobot-ui) missing+=" scripts/steps/81-install-exobot.sh" ;; *) missing+=" scripts/apps/${name}.sh" ;; esac
      elif [ -n "$kind" ]; then
        _gate_aside "$name" "$kind" "$list" <<<"$text" || cannot+=" /etc/caddy/apps/${name}.caddy${kind}"
      else
        if _vhost_ours "$text"; then changed=""; else changed=changed; fi
        install_vhost "$name" "$changed" <<<"${text%$'\n'*}"
      fi
    done
  done
  [ -z "$cannot" ] || warn "GATED_APPS names these apps, but their files were changed by hand and have no sign-in in them:${cannot}. They are not published now. Move the files away and run the installers of these apps before you switch them on"
  [ -z "$missing" ] || die "these have files from an older version, run their installers:${missing}"
  [ -z "$cannot" ] || exit 1
}

# ── Where the visits are written ─────────────────────────────────────────────
# Only the chat, the start page, MCP and the sites have a log of their visits. Up to v1.1.1 those to every other app were
# written down as well, with what stands behind the question mark, where some apps put a sign-in: Caddy looks up a
# visitor's address without the port in a list of addresses without a log that it made with the port. They went into
# Caddy's own log, caddy.log, or, with ENABLE_SITES_ANALYTICS, into sites-access.log.
# Now Caddy's own log takes no visits, and the log of the sites has a name that only the sites' address asks for.
# These two change one block each and leave the lines of an owner alone. What they don't understand they print as it is.
_quiet_caddy_log() {
  awk '
    { l[++n] = $0; if ($0 ~ /^[ \t]*exclude[ \t].*http\.log\.access([ \t\r]|$)/) had = 1 }
    END {
      for (i = 1; i <= n && l[i] ~ /^[ \t\r]*(#.*)?$/; i++);
      if (l[i] !~ /^\{[ \t\r]*$/) had = 1                    # no global options
      for (j = i + 1; j <= n && l[j] !~ /^\}/; j++) if (l[j] ~ /^[ \t]*log([ \t]+default)?[ \t]*(\{.*)?$/) had = 1      # the owner has settled it
      for (j = 1; j <= n; j++) {
        print l[j]
        if (l[j] ~ /^\t\t\trequest>uri regexp \\\?\.\* \?\r?$/ && l[j + 1] !~ /request>headers/) print "\t\t\trequest>headers delete"     # from before there was that line
        if (j == i && !had) print "\t# Caddy'"'"'s own log takes no visits: docs/ADMIN.md, \"Where visits are written\"\n\tlog default {\n\t\texclude http.log.access\n\t\tformat filter {\n\t\t\trequest>uri regexp \\?.* ?\n\t\t\trequest>headers delete\n\t\t}\n\t}\n"
      }
    }'
}
# An owner can have more logs for the sites. Without no_hostname they would get the visits to all apps, and with it only
# what log_name sends them, so it names them all.
_name_sites_log() {
  awk '
    function brace(line) { return (line ~ /\{[ \t\r]*$/) ? 1 : (line ~ /^[ \t]*\}/) ? -1 : 0 }
    { l[++n] = $0 }
    END {
      # The block of the sites: the one with our log in it.
      for (i = 1; i <= n && !ours; i++) {
        t = l[i]; sub(/[ \t]#.*/, "", t)          # a comment may stand behind the brace
        if (t ~ /^[^ \t#}].*\{[ \t\r]*$/) top = i
        if (l[i] !~ /^[ \t]*log[ \t]*\{[ \t\r]*$/) continue
        j = i
        for (d = 1; d > 0 && ++j <= n; d += brace(l[j])) if (l[j] ~ /^[ \t]*output[ \t]+file[ \t]+[^ \t]*\/sites-access\.log([ \t\r]|$)/) ours = i
      }
      for (i = top + 1; ours && i <= n && l[i] !~ /^\}/; i++) {
        if (l[i] ~ /^[ \t]*log_name([ \t]|$)/) bad = 1
        if (l[i] !~ /^[ \t]*log([ \t\r]|$)/) continue
        if (l[i] !~ /^[ \t]*log([ \t]+[A-Za-z0-9_-]+)?[ \t]*\{[ \t\r]*$/) { bad = 1; continue }
        name = l[i]; sub(/^[ \t]*log[ \t]*/, "", name); sub(/[ \t]*\{[ \t\r]*$/, "", name)
        if (i == ours) name = "sites"; else if (name == "sites") bad = 1; else if (name == "") name = "sites-" (++more + 1)
        if (i != ours) names = names " " name
        start = i; called[start] = name
        for (d = 1; d > 0 && ++i <= n; d += brace(l[i])) if (l[i] ~ /^[ \t]*(no_hostname|hostnames)/) bad = 1
        if (d) bad = 1
        if (start == ours) last = i
      }
      if (!last) bad = 1
      for (i = 1; i <= n; i++) {
        if (!ours || bad || !((i in called) || i == last)) { print l[i]; continue }
        t = l[i]; sub(/[^ \t].*/, "", t)
        if (i in called) { print t "log " called[i] " {"; print t "\tno_hostname" }
        else { print l[i]; print t "log_name sites" names }
      }
    }'
}

# mend_visit_logs — the same in the files that are in use. rc 1 if one of them still has the old log afterwards.
mend_visit_logs() {
  local f old new rc bad=0 done=0
  for f in /etc/caddy/Caddyfile /etc/caddy/apps/sites.caddy /etc/caddy/apps/sites.caddy.off; do       # .off: the module is switched off now
    old="$(proot-distro login debian -- bash -lc '[ ! -f "$1" ] || cat "$1"' _ "$f" </dev/null)" || { warn "could not read ${f}"; bad=1; continue; }
    [ -n "$old" ] || continue
    if [ "$f" = /etc/caddy/Caddyfile ]; then new="$(_quiet_caddy_log <<<"$old")"; else new="$(_name_sites_log <<<"$old")"; fi
    [ -n "$new" ] || new="$old"               # awk failed: never put an empty file in place
    if [ "$new" = "$old" ]; then
      if [ "$f" = /etc/caddy/Caddyfile ]; then ! grep -Eq '^[[:space:]]*exclude[[:space:]].*http\.log\.access' <<<"$old" || continue
      else [[ "$old" = *sites-access.log* && "$old" != *"log_name sites"* ]] || continue; fi
      warn "${f} was changed by hand, so its log was left alone. Visits to your apps are written into a log: docs/ADMIN.md, \"Where visits are written\""
      bad=1; continue
    fi
    if [ -n "$(panic_mode)" ]; then
      warn "visits to your apps are written into a log. That is not changed during an emergency stop. Afterwards: bash ${POCKET_ROOT}/scripts/steps/70-install-admin.sh"
      return 1
    fi
    rc=0
    proot-distro login debian -- bash -lc "${CADDY_CHECK}"'
      set -e
      cp -p "$1" "$1.before"; cat > "$1.tmp"; mv -f "$1.tmp" "$1"
      rc=0; caddy_check /etc/caddy/Caddyfile || rc=$?
      [ "$rc" = 0 ] || mv -f "$1.before" "$1"
      exit "$rc"' _ "$f" <<<"$new" || rc=$?
    if [ "$rc" != 0 ]; then warn "Caddy did not accept the change of ${f}, so it is as it was before (exit code ${rc})"; bad=1; continue; fi
    done=1
  done
  if [ "$done" = 1 ]; then
    ok "visits to your apps are no longer written into Caddy's own log or into that of your sites"
    warn "Older visits are still in ${POCKET_LOG_DIR}: caddy.log and sites-access*.log, some with a sign-in in the address. How to delete them: docs/ADMIN.md, \"Where visits are written\""
    say "Caddy starts again for this, once: the chat and all apps are away for a few seconds"
    restart_caddy_if_running
  fi
  return "$bad"
}

# ── php-fpm pools ────────────────────────────────────────────────────────────
# FastCGI has no login, and any Android app can connect to a loopback port, so each
# pool listens on a Unix socket that only the Termux user can open. Caddy and php-fpm
# both run in the Debian userland and see the same path.
#
# Keep the path under 30 characters: proot puts the rootfs path (77) in front of it,
# and a socket address holds 107. It cannot live in an app's data dir, which may be on
# an exFAT card.
FPM_SOCK_DIR=/run/pocket
fpm_socket() { printf '%s/%s.sock' "${FPM_SOCK_DIR}" "$1"; }

# fpm_launch BIN CONF — the last lines of a pool's launcher. php-fpm moves itself to a
# new session, so the signal that stops a service does not reach it, and proot ignores
# that signal. The launcher stays in between and passes it on.
fpm_launch() {
  cat <<LINES
mkdir -p -m 700 ${FPM_SOCK_DIR}
$1 -R -F -y '$2' &
trap 'kill -TERM \$!' TERM INT
wait \$!; rc=\$?
wait \$! 2>/dev/null
exit \$rc
LINES
}

# stop_fpm SERVICE CONF — stop a pool and wait until it is gone. Up to v1.1.0 the
# launcher did not pass the signal on: an old pool survives, and keeps its port open.
stop_fpm() {
  local title="php-fpm: master process \\($2\\)" i
  unsupervise "$1"
  for i in $(seq 1 20); do
    pgrep -f "${title}" >/dev/null 2>&1 || return 0
    [ "$i" -lt 20 ] || { pkill -KILL -f "${title}" || true; return 0; }
    pkill -TERM -f "${title}" 2>/dev/null || true
    sleep 0.5
  done
}

# wait_for_fpm NAME — rc 0 once the pool accepts connections. php-fpm leaves its socket
# behind when it is killed, so the file alone proves nothing.
wait_for_fpm() {
  local i
  for i in $(seq 1 20); do
    proot-distro login debian -- php -r \
      'exit(@stream_socket_client("unix://" . $argv[1], $e, $m, 2) ? 0 : 1);' "$(fpm_socket "$1")" \
      >/dev/null 2>&1 && return 0
    sleep 1
  done
  return 1
}
