#!/usr/bin/env bash
#
# setup.sh — interactive first-run wizard for pocket-homeserver.
#
# Asks a short series of questions and writes a complete, ready-to-use .env.
# It never prints your secrets back to the screen, refuses to silently clobber
# an existing .env (it backs it up first), and writes .env with 0600 perms.
#
# When it finishes:   ./scripts/install.sh
#
# Re-runnable any time. Prefer doing it by hand? Copy .env.example to .env and
# edit it instead (see docs/SETUP.md) — this wizard is just the friendly path.

set -euo pipefail
HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
. "$HERE/scripts/lib/common.sh"          # say/ok/warn/die + $POCKET_ROOT

ENV_OUT="$POCKET_ROOT/.env"
EXAMPLE="$POCKET_ROOT/.env.example"
[ -f "$EXAMPLE" ] || die "can't find .env.example — run setup.sh from the repo root"

[ -t 0 ] || warn "stdin is not a terminal — reading scripted answers; input won't be hidden"

# ── The present settings, when this is not the first run ─────────────────────
# They are the defaults of the questions. Otherwise Enter would mean "no" for an app
# that is on, and the next start stops an app that is off and removes its address.
declare -A OLD=() ASKED=()
if [ -f "$ENV_OUT" ]; then
  mapfile -d '' -t _kv < <(env -i HOME="$HOME" PATH="$PATH" bash -c 'set -a; . "$1" >/dev/null 2>&1; env -0' _ "$ENV_OUT")
  for _l in "${_kv[@]}"; do OLD["${_l%%=*}"]="${_l#*=}"; done
fi
# env_name VAR — sets _k to the .env name that an answer ends up in, and notes that it was asked.
env_name() {
  case "$1" in EN_*) _k="ENABLE_${1#EN_}" ;; AGE_RECIPIENT) _k=BACKUP_AGE_RECIPIENT ;; *) _k="$1" ;; esac
  ASKED["$_k"]=1
}

# ── tiny prompt helpers ──────────────────────────────────────────────────────
# ask VAR "Prompt" [default] — read a line; empty input takes the default.
ask() {
  local __v="$1" prompt="$2" def="${3:-}" ans="" _k
  env_name "$__v"; def="${OLD[$_k]:-$def}"
  if [ -n "$def" ]; then
    read -r -p "$prompt [$def]: " ans || ans=""
    ans="${ans:-$def}"
  else
    read -r -p "$prompt: " ans || ans=""
  fi
  printf -v "$__v" '%s' "$ans"
}
# ask_secret VAR "Prompt" — no echo; entered twice and must match. Empty keeps the present one.
ask_secret() {
  local __v="$1" prompt="$2" a="" b="" _k
  env_name "$__v"; [ -z "${OLD[$_k]:-}" ] || prompt="$prompt, empty = keep the present one"
  while true; do
    read -rs -p "$prompt: " a || a=""; printf '\n' >&2
    read -rs -p "  confirm: " b || b=""; printf '\n' >&2
    if [ "$a" != "$b" ]; then warn "entries didn't match — try again"; continue; fi
    printf -v "$__v" '%s' "${a:-${OLD[$_k]:-}}"; return 0
  done
}
# ask_yn VAR "Prompt" default(y|n) — sets VAR to the string "true" or "false".
ask_yn() {
  local __v="$1" prompt="$2" def="${3:-n}" ans="" hint _k
  env_name "$__v"; case "${OLD[$_k]:-}" in true) def=y ;; false) def=n ;; esac
  case "$def" in [yY]*) hint="[Y/n]";; *) hint="[y/N]";; esac
  read -r -p "$prompt $hint: " ans || ans=""
  ans="${ans:-$def}"
  case "$ans" in [yY]*|true) printf -v "$__v" 'true';; *) printf -v "$__v" 'false';; esac
}
# ask_lines VAR "Prompt" — collect zero or more entries (one per line) until a blank
# line; sets VAR to the entries joined by single spaces (the PROXY_ROUTES list shape).
ask_lines() {
  local __v="$1" prompt="$2" line="" acc="" _k
  env_name "$__v"
  [ -z "${OLD[$_k]:-}" ] || printf 'Now: %s\nA blank line at once keeps that.\n' "${OLD[$_k]}" >&2
  printf '%s (one per line; blank line to finish):\n' "$prompt" >&2
  while true; do
    read -r -p "  > " line || line=""
    [ -z "$line" ] && break
    acc="${acc:+$acc }$line"
  done
  printf -v "$__v" '%s' "${acc:-${OLD[$_k]:-}}"
}
# envq VALUE — single-quote a value so .env can be sourced verbatim, even if it
# contains spaces, $, ", backticks or single quotes.
envq() { local s=${1//\'/\'\\\'\'}; printf "'%s'" "$s"; }
# gen_token — a random hex token (openssl, else python3, else /dev/urandom).
gen_token() {
  if command -v openssl >/dev/null 2>&1; then openssl rand -hex 16
  elif command -v python3 >/dev/null 2>&1; then python3 -c 'import secrets;print(secrets.token_hex(16))'
  else head -c 16 /dev/urandom | od -An -tx1 | tr -d ' \n'; fi
}

printf '\n'
say "pocket-homeserver setup — this writes your .env (Ctrl-C to abort)"

# Never clobber an existing .env without asking; back it up first.
if [ -f "$ENV_OUT" ]; then
  warn "a .env already exists at $ENV_OUT"
  ask_yn _ow "overwrite it (your current one is backed up first)?" n
  [ "$_ow" = "true" ] || { say "left your existing .env untouched — nothing changed"; exit 0; }
  bak="$ENV_OUT.bak-$(date -u +%Y%m%dT%H%M%SZ)"
  cp -p "$ENV_OUT" "$bak"; ok "backed up existing .env -> $bak"
fi

# ── Core ─────────────────────────────────────────────────────────────────────
printf '\n'; say "── Core ───────────────────────────────────────────"
while :; do
  ask DOMAIN "Your apex domain, DNS managed by Cloudflare (e.g. my.org)"
  case "$DOMAIN" in
    ""|example.com) warn "enter your real domain (not the placeholder)";;
    *\ *)           warn "a domain has no spaces";;
    *.*)            break;;
    *)              warn "that doesn't look like a domain (it needs a dot)";;
  esac
done
ask TZ "Timezone (IANA name)" "Etc/UTC"

while :; do
  ask DATA_DIR "Absolute path to your large data store, e.g. /storage/XXXX-XXXX/pocket-homeserver"
  case "$DATA_DIR" in
    *XXXX-XXXX*) warn "replace XXXX-XXXX with your card's real volume id";;
    /*)          break;;
    *)           warn "use an absolute path (it must start with /)";;
  esac
done

# ── Cloudflare Tunnel ────────────────────────────────────────────────────────
printf '\n'; say "── Cloudflare Tunnel ──────────────────────────────"
say "In the Zero Trust dashboard, create a tunnel and copy its token (a long eyJ… string)."
while :; do
  ask_secret CF_TUNNEL_TOKEN "Cloudflare Tunnel token (hidden)"
  [ -n "$CF_TUNNEL_TOKEN" ] && break
  warn "the tunnel token can't be empty"
done
case "$CF_TUNNEL_TOKEN" in
  eyJ*) ;;
  *) warn "that didn't start with 'eyJ' — double-check you pasted the tunnel token, not something else";;
esac

# ── Admin panel login ────────────────────────────────────────────────────────
# ADMIN_PASSWORD is also the initial superuser password for the apps, so it is
# required regardless of whether the panel itself is enabled.
printf '\n'; say "── Admin login ────────────────────────────────────"
ask ADMIN_USER "Admin username" "admin"
while :; do
  ask_secret ADMIN_PASSWORD "Admin password (min 12 chars, hidden)"
  [ "${#ADMIN_PASSWORD}" -ge 12 ] && break
  warn "please use at least 12 characters"
done
ask_yn ENABLE_ADMIN "Enable the web admin panel?" y

# ── Reboot survival ──────────────────────────────────────────────────────────
printf '\n'; say "── Reboot survival ────────────────────────────────"
say "Auto-start the stack on boot + a watchdog that revives killed services."
say "(Needs the Termux:Boot and Termux:API addon apps; setup is fail-soft if absent.)"
ask_yn ENABLE_BOOT "Install reboot survival + the self-heal watchdog?" y

# ── Matrix homeserver ────────────────────────────────────────────────────────
printf '\n'; say "── Matrix homeserver ──────────────────────────────"
say "Registration is closed by default. To make your first account, the administrator's,"
say "run scripts/bootstrap/create-admin.sh AFTER the stack is up. See docs/SETUP.md step 8."

# ── Optional single sign-on ──────────────────────────────────────────────────
printf '\n'; say "── Optional single sign-on (advanced) ─────────────"
say "The Matrix-SSO gateway lets users sign into the apps with their Matrix login."
ask_yn ENABLE_AUTH_GATEWAY "Enable the Matrix-SSO auth gateway?" n
AUTHGW_ADMINS=""; GATED_APPS=""
if [ "$ENABLE_AUTH_GATEWAY" = "true" ]; then
  ask GATED_APPS "Apps that ask for this sign-in before they open, e.g. searxng gatus ittools (blank = none)"
  ask AUTHGW_ADMINS "Admin usernames for SSO (comma-separated localparts; blank = none)"
fi

# ── Optional Matrix bootstrap ────────────────────────────────────────────────
printf '\n'; say "── Matrix bootstrap (optional) ────────────────────"
say "Seed an admin account + a hub Space/rooms + an announcements room after the stack is up."
say "Idempotent. Registration stays closed. See docs/BOOTSTRAP.md."
ask_yn ENABLE_BOOTSTRAP "Seed a Matrix admin + default Space/rooms?" n
ADMIN_MATRIX_USER="admin"; BOOTSTRAP_AVATARS="false"
if [ "$ENABLE_BOOTSTRAP" = "true" ]; then
  while :; do
    ask ADMIN_MATRIX_USER "Matrix admin username (localpart)" "admin"
    case "$ADMIN_MATRIX_USER" in
      *[!a-z0-9._=/+-]*) warn "use only lowercase letters, digits and . _ = - / +" ;;
      *) break ;;
    esac
  done
  ask_yn BOOTSTRAP_AVATARS "Also generate + upload avatars (needs Pillow)?" n
fi

# ── Matrix user management in the admin panel (optional) ──────────────────────
printf '\n'; say "── Matrix user management (admin panel) ───────────"
say "Adds a Users page to the admin panel — list / create / reset-password /"
say "suspend / deactivate + mint invite tokens — driven through the homeserver's"
say "admin command room. Needs an admin account (the bootstrap admin). See docs/USERS.md."
ask_yn ENABLE_USER_ADMIN "Enable Matrix user management in the panel?" n

# ── Optional apps ────────────────────────────────────────────────────────────
printf '\n'; say "── Optional apps (each on its own subdomain) ──────"
say "  (Element — the Matrix web client — is part of the core stack on chat.$DOMAIN; always installed.)"
ask_yn EN_LINKDING "Bookmarks (links.$DOMAIN)?"                n
ask_yn EN_PINGVIN  "File sharing (share.$DOMAIN)?"             n
ask_yn EN_FRESHRSS "RSS reader (rss.$DOMAIN)?"                 n
ask_yn EN_MEMOS    "Notes (notes.$DOMAIN)?"                    n
ask_yn EN_VIKUNJA  "Tasks (tasks.$DOMAIN)?"                    n
ask_yn EN_SEARXNG  "Metasearch (search.$DOMAIN)?"             n
ask_yn EN_ITTOOLS  "Developer tools (tools.$DOMAIN)?"          n
ask_yn EN_GATUS    "Status page (status.$DOMAIN)?"            n
if [ "$EN_SEARXNG" = "true" ] || [ "$EN_ITTOOLS" = "true" ] || [ "$EN_GATUS" = "true" ]; then
  warn "SearXNG, IT-Tools and Gatus have NO built-in login — Cloudflare Access (or"
  warn "another auth layer) is the ONLY thing protecting them. Without it you publish"
  warn "an open metasearch proxy / open tools site / open status page. See docs/APP_AUTH.md."
fi

# ── Files & sync ──────────────────────────────────────────────────────────────
printf '\n'; say "── Files & sync (optional) ────────────────────────"
say "Serve + sync your own files. Dufs and FileBrowser BOTH serve files.$DOMAIN, so"
say "pick at most ONE (Dufs is the lighter default: browser UI + mountable WebDAV;"
say "FileBrowser adds multi-user accounts + share links but has no WebDAV). See docs/FILES.md."
ask_yn EN_DUFS        "Files: browse + WebDAV mount, Dufs (files.$DOMAIN)?"              n
ask_yn EN_FILEBROWSER "Files: multi-user accounts + shares, FileBrowser (alt to Dufs)?" n
if [ "$EN_DUFS" = "true" ] && [ "$EN_FILEBROWSER" = "true" ]; then
  warn "Dufs and FileBrowser share files.$DOMAIN — keeping Dufs, disabling FileBrowser."
  warn "Re-run setup and pick only FileBrowser if you want it instead."
  EN_FILEBROWSER=false
fi
say "Syncthing syncs files peer-to-peer (it sidesteps the tunnel, so the ~100MB"
say "upload cap does not apply); its web GUI stays loopback-only — reach it with"
say "  ssh -L 8384:127.0.0.1:8384 <phone>"
ask_yn ENABLE_SYNCTHING "Enable Syncthing P2P file sync (no public hostname)?" n

# ── Productivity & security apps ───────────────────────────────────────────────
printf '\n'; say "── Productivity & security (optional) ─────────────"
say "NOTE: Vaultwarden + Radicale use NATIVE/token auth (Bitwarden apps, CalDAV/"
say "CardDAV clients) and CANNOT complete the interactive Cloudflare Access login —"
say "give those hostnames a CF Access SERVICE-TOKEN exemption (set in the Cloudflare"
say "dashboard; this installer wires nothing for it). Wallabag + Trilium browser UIs"
say "work behind normal Access. See docs/APP_AUTH.md."
ask_yn EN_WALLABAG    "Read-later / article saver, Wallabag (read.$DOMAIN)?"          n
ask_yn EN_RADICALE    "Calendar + contacts (CalDAV/CardDAV), Radicale (dav.$DOMAIN)?" n
ask_yn EN_TRILIUM     "Notes / wiki, Trilium (wiki.$DOMAIN)?"                          n
ask_yn EN_VAULTWARDEN "Password manager, Vaultwarden (vault.$DOMAIN)?"                n
if [ "$EN_VAULTWARDEN" = "true" ]; then
  warn "Vaultwarden ships NO official binary — it is extracted from the OFFICIAL Docker"
  warn "image @ a pinned digest, with a self-derived sha256 (a documented supply-chain"
  warn "trade-off). Each upgrade must re-derive those pins. See docs/VAULT.md."
fi

# ── Media apps ─────────────────────────────────────────────────────────────────
printf '\n'; say "── Media (optional) ───────────────────────────────"
say "Stream your own music, read comics/ebooks, play audiobooks. Each app's DB + cache"
say "stays on ext4 (\$HOME/.pocket); the bulk LIBRARY may live on the SD card. Direct-play"
say "by default (no transcoding); the first library scan is heavy on a phone. Subsonic"
say "(Navidrome) + OPDS (Kavita) + the Audiobookshelf apps use token auth — gate their UI"
say "but EXEMPT the API paths in Cloudflare Access. Audiobookshelf is built from source"
say "(first build 15-40+ min). See docs/MEDIA.md + docs/APP_AUTH.md."
# Pre-initialize the library-path vars (set -u; always present in the .env heredoc).
NAVIDROME_MUSIC_DIR="$DATA_DIR/music"; KAVITA_LIBRARY_DIR="$DATA_DIR/books"
ABS_LIBRARY_DIR="$DATA_DIR/audiobooks"
ask_yn EN_NAVIDROME     "Music streaming (Subsonic-compatible), Navidrome (music.$DOMAIN)?"  n
[ "$EN_NAVIDROME" = "true" ]   && ask NAVIDROME_MUSIC_DIR  "Path to your music library (SD card ok)"     "$DATA_DIR/music"
ask_yn EN_KAVITA        "Manga / comics / ebooks reader, Kavita (books.$DOMAIN)?"            n
[ "$EN_KAVITA" = "true" ]      && ask KAVITA_LIBRARY_DIR   "Path to your books/comics library (SD card ok)" "$DATA_DIR/books"
ask_yn EN_AUDIOBOOKSHELF "Audiobooks + podcasts, Audiobookshelf (audiobooks.$DOMAIN)?"       n
if [ "$EN_AUDIOBOOKSHELF" = "true" ]; then
  warn "Audiobookshelf is BUILT FROM SOURCE on-device (first build 15-40+ min, like Pingvin)."
  ask ABS_LIBRARY_DIR "Path to your audiobook library (SD card ok)" "$DATA_DIR/audiobooks"
fi

# ── Platform & networking ───────────────────────────────────────────────────────
printf '\n'; say "── Platform & networking (optional) ───────────────"
say "Self-host git (Forgejo), a private mesh VPN that sidesteps CGNAT (Tailscale), a"
say "DoH filtering resolver (AdGuard), a bring-your-own reverse-proxy for your own"
say "loopback services, a brute-force jailer, and an in-panel app catalog. All off by"
say "default. See docs/FORGEJO.md, TAILSCALE.md, ADGUARD.md, PROXY_ROUTES.md, ADMIN.md."
PROXY_ROUTES=""
ask_yn EN_FORGEJO      "Self-hosted git forge, Forgejo (git.$DOMAIN; HTTPS-only, SSH off)?"        n
ask_yn EN_ADGUARD      "DoH filtering resolver, AdGuard (dns.$DOMAIN; DoH-over-tunnel, NO LAN :53)?" n
ask_yn EN_PROXY_ROUTES "Bring-your-own reverse-proxy (publish your own 127.0.0.1 services)?"        n
if [ "$EN_PROXY_ROUTES" = "true" ]; then
  say "Routes are 'sub=127.0.0.1:PORT' — the target MUST be loopback (non-loopback is REFUSED)."
  ask_lines PROXY_ROUTES "BYO routes, e.g. grafana=127.0.0.1:3000"
fi
ask_yn EN_TAILSCALE    "Private mesh VPN, Tailscale (userspace; sidesteps CGNAT; no public hostname)?" n
if [ "$EN_TAILSCALE" = "true" ]; then
  warn "Tailscale needs an auth key you mint in the Tailscale admin console, dropped in a 0600"
  warn "file: $DATA_DIR/secrets/tailscale.env  (line:  TS_AUTHKEY=tskey-auth-...). Anything"
  warn "reached over the tailnet BYPASSES Cloudflare Access — lock your tailnet ACL down."
fi
_jail=n; case "${OLD[RATE_JAIL_MODE]:-off}" in off|"") ;; *) _jail=y ;; esac
ask_yn EN_JAIL         "Rate/brute-force jailer extending the honeypot (ALERT-only by default)?"    "$_jail"
ask_yn EN_APP_CATALOG  "In-panel app catalog: enable/install modules from the admin UI?"           n
[ "$EN_APP_CATALOG" = "true" ] && warn "The catalog runs ALLOWLISTED install scripts from the web panel (danger-confirmed, secret-redacted logs). Keep the panel behind Cloudflare Access + a strong admin password."

# ── Privacy & media filters ───────────────────────────────────────────────────
printf '\n'; say "── Privacy & media filters (optional) ─────────────"
say "Two small loopback proxies in front of Matrix (both off by default)."
ask_yn ENABLE_USER_FILTER  "Hide chosen accounts from member search (user-filter)?"                n
ask_yn ENABLE_MEDIA_FILTER "Fix untyped media so mobile clients show thumbnails (media-filter)?"   n

# ── Optional cloud-LLM chat bots ──────────────────────────────────────────────
printf '\n'; say "── Cloud-LLM Matrix chat bots (optional) ──────────"
say "Matrix bots that answer @-mentions via an OpenAI-compatible API (e.g. Groq's free tier)."
say "Configure each bot later in a 0600 file under \${DATA_DIR}/secrets/ — see docs/CHATBOTS.md."
ask_yn ENABLE_CLOUD_BOTS "Enable cloud-LLM Matrix chat bots?" n

# ── Optional on-phone LLM bot (exobot — advanced / BYO) ───────────────────────
printf '\n'; say "── On-phone LLM bot (exobot) — advanced / BYO ─────"
say "Runs an LLM ON the phone (no cloud, no API key). You supply your OWN llama.cpp"
say "build + a GGUF model. The bot's Matrix token goes in a 0600 secrets file (NOT"
say ".env), off-argv — see docs/CHATBOTS.md."
ask_yn ENABLE_EXOBOT "Enable the on-phone LLM bot (advanced)?" n
EXOBOT_LOCALPART="exobot"; LLAMA_SERVER_BIN=""; MODEL_PATH=""
EXOBOT_ALLOWED_ROOMS=""; EXOBOT_UI="false"; EXOBOT_UI_HOST_PUBLIC="ai.$DOMAIN"
if [ "$ENABLE_EXOBOT" = "true" ]; then
  ask EXOBOT_LOCALPART     "Bot account localpart"                                  "exobot"
  ask LLAMA_SERVER_BIN     "Path to your llama-server binary (inside the userland)"
  ask MODEL_PATH           "Path to your GGUF model (inside the userland)"
  ask EXOBOT_ALLOWED_ROOMS "Allowed Matrix room IDs (comma-separated; blank = none)"
  ask_yn EXOBOT_UI         "Also enable the optional Gradio web UI?" n
  [ "$EXOBOT_UI" = "true" ] && ask EXOBOT_UI_HOST_PUBLIC "Public hostname for the UI" "ai.$DOMAIN"
fi

# ── Optional sticker picker ───────────────────────────────────────────────────
printf '\n'; say "── Sticker picker (optional) ──────────────────────"
say "Maunium stickerpicker widget + backend + DM-import bot, on stickers.$DOMAIN."
say "Needs a Matrix service-account token (created AFTER the stack is up) — you fill"
say "STICKER_SERVICE_TOKEN (+ optional GIPHY_API_KEY / bot tokens) into .env then. See docs/STICKERS.md."
ask_yn ENABLE_STICKERS "Enable the sticker picker?" n

# ── Optional operator admin bot ───────────────────────────────────────────────
printf '\n'; say "── Operator admin bot (optional) ──────────────────"
say "A Matrix bot that lets ONLY you drive the stack from a private admin-ops room"
say "(!status, !users, !invite-token, !restart-stack…). Its token + room go in a 0600"
say "secrets file (created AFTER the stack is up) — not .env. See docs/ADMINBOT.md."
ask_yn ENABLE_ADMINBOT "Enable the operator admin bot?" n

# ── Optional landing portal ───────────────────────────────────────────────────
printf '\n'; say "── Landing portal (optional) ──────────────────────"
say "A clean service directory at your apex domain (http://$DOMAIN); cards are built"
say "from the apps you enabled. No bait/decoys. Needs an apex CF Tunnel hostname."
ask_yn ENABLE_LANDING "Install the landing portal?" n
LANDING_BRAND="$DOMAIN"
[ "$ENABLE_LANDING" = "true" ] && ask LANDING_BRAND "Portal brand (shown on the page)" "$DOMAIN"

# ── Optional email + webmail (advanced) ───────────────────────────────────────
printf '\n'; say "── Email + webmail (optional, advanced) ───────────"
say "A self-hosted mailbox (Maddy) + SnappyMail webmail at webmail.$DOMAIN. You must"
say "provision Cloudflare Email Routing + an R2 bucket + Resend on YOUR accounts and"
say "drop their secrets into 0600 files under \$DATA_DIR/secrets AFTER setup (the"
say "install step + docs/EMAIL.md walk you through it). Matrix-SSO webmail also needs"
say "the auth gateway. Leave off unless you want to run mail."
ask_yn ENABLE_EMAIL "Enable the email subsystem (mail server + webmail)?" n
MAIL_DOMAIN="mail.$DOMAIN"; ENABLE_WEBMAIL_ADMIN=false
if [ "$ENABLE_EMAIL" = "true" ]; then
  ask MAIL_DOMAIN "Mail domain (Cloudflare Email Routing target)" "mail.$DOMAIN"
  ask_yn ENABLE_WEBMAIL_ADMIN "Enable SnappyMail's native admin panel (behind CF Access)?" n
fi

# ── Optional MCP server (advanced) ────────────────────────────────────────────
printf '\n'; say "── MCP server (optional, advanced) ────────────────"
say "An optional Model Context Protocol server so an MCP client (Claude Desktop /"
say "Claude Code / the claude.ai connector) can observe + operate the stack through"
say "an audited tool set. 'stdio' runs over your SSH session (nothing published);"
say "'http'/'both' also serve a remote transport behind Cloudflare Access. The"
say "bearer credential is generated at install, not here. See docs/MCP.md."
ask_yn ENABLE_MCP "Enable the MCP server?" n
MCP_TRANSPORT="stdio"; MCP_ALLOW_OPERATE="false"; MCP_ALLOW_DANGER="false"
if [ "$ENABLE_MCP" = "true" ]; then
  while :; do
    ask MCP_TRANSPORT "Transport (stdio | http | both)" "stdio"
    case "$MCP_TRANSPORT" in stdio|http|both) break;; *) warn "choose stdio, http, or both";; esac
  done
  ask_yn MCP_ALLOW_OPERATE "Allow the operate tier (restart/backup/rotate-reg-token)?" n
  ask_yn MCP_ALLOW_DANGER  "Allow the danger tier (panic; still needs a per-call confirm)?" n
fi

# ── Optional assistant ────────────────────────────────────────────────────────
printf '\n'; say "── Assistant in the admin panel (optional) ────────"
ENABLE_ASSISTANT=false
if [ "$ENABLE_ADMIN" = "true" ]; then
  say "Ask your server questions on a page of the panel. It looks by itself, and asks you"
  say "before it changes something. It works at once without a language model. On that page"
  say "you can choose one, later and with everything explained:"
  say "  - no model: short questions in English, clear orders, ready-made jobs. Nothing leaves the phone"
  say "  - on this phone: needs about 12 GB of memory, is slow and often wrong. Nothing leaves the phone"
  say "  - on a computer at home (Ollama, LM Studio, llama.cpp): stays in your home network"
  say "  - at a provider, with your own key: costs money, and your questions and lines of your"
  say "    logs go to that company"
  say "A key is entered on that page only, never here. See docs/ASSISTANT.md."
  ask_yn ENABLE_ASSISTANT "Enable the assistant?" n
else
  ASKED[ENABLE_ASSISTANT]=1
  say "The assistant needs the admin panel, which you left out."
fi

# ── Optional honeypot watcher ─────────────────────────────────────────────────
printf '\n'; say "── Honeypot watcher (optional) ────────────────────"
say "A native watcher that tails the Caddy access log and flags scanner probes into"
say "a ledger the admin panel's Security console reads. No inbound listener, no Caddy"
say "change; alert-only by default. See docs/HONEYPOT.md."
ask_yn ENABLE_HONEYPOT "Enable the honeypot watcher?" n
HONEYPOT_DECOY_HOSTS=""
if [ "$ENABLE_HONEYPOT" = "true" ]; then
  ask HONEYPOT_DECOY_HOSTS "Decoy subdomains (comma-separated, e.g. nas.$DOMAIN,vpn.$DOMAIN; blank = none)"
fi

# ── Optional scheduled-backup daemon ──────────────────────────────────────────
printf '\n'; say "── Scheduled backups (optional daemon) ────────────"
say "A small supervised loop that wakes once a day and snapshots automatically: the"
say "Matrix DB every day + the full userland on the 1st of the month (UTC),"
say "then applies retention. On-demand backups still work regardless. See docs/BACKUPS.md."
ask_yn ENABLE_BACKUP_DAEMON "Enable the scheduled-backup daemon?" n
BACKUP_DAEMON_HOUR="4"; BACKUP_DAEMON_HC_URL=""
if [ "$ENABLE_BACKUP_DAEMON" = "true" ]; then
  ask BACKUP_DAEMON_HOUR   "Hour of day to run (UTC, 0-23)" "4"
  ask BACKUP_DAEMON_HC_URL "Optional heartbeat URL (e.g. a healthchecks.io ping URL; blank = none)"
fi

# ── Off-device encrypted backup (optional) ────────────────────────────────────
printf '\n'; say "── Off-device encrypted backup (optional) ─────────"
say "Push age-ENCRYPTED backups to an S3-compatible bucket (R2 / B2 / S3 / Wasabi /"
say "MinIO) so a lost or dead phone is not a lost backup. Requires an age recipient"
say "(backups are encrypted before they leave the device)."
ask_yn ENABLE_OFFSITE_BACKUP "Enable off-device encrypted backup?" n
AGE_RECIPIENT=""
if [ "$ENABLE_OFFSITE_BACKUP" = "true" ]; then
  say "Generate a keypair with 'age-keygen' and keep the PRIVATE key OFF the phone."
  while :; do
    ask AGE_RECIPIENT "age recipient (PUBLIC key, starts with age1…)"
    case "$AGE_RECIPIENT" in
      age1*) break ;;
      "")    warn "offsite needs an age recipient so backups can be encrypted" ;;
      *)     warn "an age recipient starts with 'age1'" ;;
    esac
  done
  say "After setup, create ${DATA_DIR}/secrets/offsite.env (0600) with your S3"
  say "endpoint / bucket / region / keys. See docs/BACKUPS.md."
fi

# ── Observability + alerts (optional) ──────────────────────────────
printf '\n'; say "── Observability + alerts (optional) ──────────────"
say "A tiny sampler records CPU/RAM/disk/temp once a minute so the admin panel can"
say "draw sparklines + a 24h health strip at /metrics. Cheap, and handy — but OFF by"
say "default like every other optional module (answer y to turn it on)."
ask_yn ENABLE_METRICS "Enable the metrics sampler?" n

say ""
say "Get a message when something breaks. Pick a channel:"
say "  1) none   2) ntfy.sh push   3) healthchecks.io ping   4) Matrix message"
POCKET_ALERT_CMD=""; _alert_kind=""; _want_matrix_alert=false; _keep=1
if [ -n "${OLD[POCKET_ALERT_CMD]:-}" ]; then _keep=5; say "  5) keep the present one"; fi
ask _alert_kind "Alert channel [1-$((_keep > 4 ? 5 : 4))]" "$_keep"
[ "$_alert_kind" = 5 ] || ASKED[POCKET_ALERT_CMD]=1
case "$_alert_kind" in
  2) ask _ntfy "ntfy topic URL (e.g. https://ntfy.sh/your-topic)"
     # Single-quote the part with $POCKET_ALERT_* so those stay LITERAL in .env and
     # expand at alert time; append the (setup-time) topic URL, quoted for sh -c.
     [ -n "$_ntfy" ] && POCKET_ALERT_CMD='curl -fsS -m10 -H "Title: pocket-homeserver" -d "${POCKET_ALERT_TEXT:-$POCKET_ALERT_SERVICE crashes again and again}" '"$(envq "$_ntfy")" ;;
  3) ask _hc "healthchecks.io ping URL (e.g. https://hc-ping.com/<uuid>)"
     [ -n "$_hc" ] && POCKET_ALERT_CMD="curl -fsS -m10 $(envq "${_hc%/}/fail")" ;;
  4) POCKET_ALERT_CMD="bash $(envq "$POCKET_ROOT/scripts/ops/alert-matrix.sh")"
     _want_matrix_alert=true ;;
  *) POCKET_ALERT_CMD="" ;;
esac
# Without a channel there is nothing to switch on, and nobody to tell about the old one.
ENABLE_ALERTS=false; HEARTBEAT_URL=""
if [ -n "$POCKET_ALERT_CMD" ] || [ "$_alert_kind" = 5 ]; then
  say "A service that crashes again and again is reported in any case. There is more, checked"
  say "every 15 minutes: power, battery, storage, services, the tunnel, old backups, open apps."
  if [ "$_alert_kind" = 5 ]; then _def=n; else _def=y; fi
  ask_yn ENABLE_ALERTS "Tell me about these too?" "$_def"
elif [ -n "${OLD[POCKET_ALERT_CMD]:-}" ]; then
  ASKED[ENABLE_ALERTS]=1
fi
say "A dead phone can't send a message. A monitor on the internet can, if it expects a call"
say "every 15 minutes (for example a healthchecks.io check; not the one from above)."
ask HEARTBEAT_URL "Heartbeat address (blank = none)"

# ── Write .env ───────────────────────────────────────────────────────────────
# Quote free-form / secret values so the file sources cleanly; leave derived
# values (${DOMAIN}, ${DATA_DIR}, $HOME) as references, exactly like the template.
Q_DOMAIN=$(envq "$DOMAIN");        Q_TZ=$(envq "$TZ");            Q_DATA=$(envq "$DATA_DIR")
Q_TUN=$(envq "$CF_TUNNEL_TOKEN");  Q_AUSER=$(envq "$ADMIN_USER"); Q_APASS=$(envq "$ADMIN_PASSWORD")
Q_GWADM=$(envq "$AUTHGW_ADMINS"); Q_GATED=$(envq "$GATED_APPS"); Q_MXADM=$(envq "$ADMIN_MATRIX_USER")
Q_XLOCAL=$(envq "$EXOBOT_LOCALPART"); Q_XBIN=$(envq "$LLAMA_SERVER_BIN"); Q_XMODEL=$(envq "$MODEL_PATH")
Q_XROOMS=$(envq "$EXOBOT_ALLOWED_ROOMS"); Q_XUIHOST=$(envq "$EXOBOT_UI_HOST_PUBLIC")
Q_LANDBRAND=$(envq "$LANDING_BRAND")
Q_MAILDOMAIN=$(envq "$MAIL_DOMAIN")
Q_MCPTRANS=$(envq "$MCP_TRANSPORT")
Q_HPDECOY=$(envq "$HONEYPOT_DECOY_HOSTS"); Q_BDHOUR=$(envq "$BACKUP_DAEMON_HOUR"); Q_BDHC=$(envq "$BACKUP_DAEMON_HC_URL")
Q_ALERTCMD=$(envq "$POCKET_ALERT_CMD"); Q_HEARTBEAT=$(envq "$HEARTBEAT_URL"); Q_AGE_RCPT=$(envq "$AGE_RECIPIENT")
Q_NDMUSIC=$(envq "$NAVIDROME_MUSIC_DIR"); Q_KAVLIB=$(envq "$KAVITA_LIBRARY_DIR")
Q_ABSLIB=$(envq "$ABS_LIBRARY_DIR")
# BYO routes contain '=' + spaces → must be envq-quoted. Jailer mode derives from EN_JAIL
# (ALERT-only when enabled; never auto-blocks until the operator promotes to 'enforce').
Q_PROXY_ROUTES=$(envq "$PROXY_ROUTES")
JAILMODE=off
if [ "${EN_JAIL:-false}" = "true" ]; then
  JAILMODE=alert; [ "${OLD[RATE_JAIL_MODE]:-}" != "enforce" ] || JAILMODE=enforce
fi
ASKED[RATE_JAIL_MODE]=1

umask 077
tmp="$ENV_OUT.tmp.$$"
cat > "$tmp" <<EOF
# pocket-homeserver — configuration  (generated by ./setup.sh)
#
# Holds real values, including secrets. It is gitignored and must NEVER be
# committed. Re-run ./setup.sh to regenerate, or edit by hand. The scripts
# source this file with bash, so \${DOMAIN}-style references expand as expected.

# ─── Core ─────────────────────────────────────────────────────────────────
DOMAIN=${Q_DOMAIN}
TZ=${Q_TZ}
MATRIX_SERVER_NAME=\${DOMAIN}

# ─── Storage ────────────────────────────────────────────────────────────────
DATA_DIR=${Q_DATA}
ROOTFS_DIR=\$HOME/debian

# ─── Cloudflare Tunnel (ingress) — KEEP SECRET, never commit this file ───────
CF_TUNNEL_TOKEN=${Q_TUN}
CADDY_BIND=127.0.0.1
CADDY_PORT=8443

# ─── Web admin panel ────────────────────────────────────────────────────────
ENABLE_ADMIN=${ENABLE_ADMIN}
ADMIN_HOST=admin.\${DOMAIN}
ADMIN_USER=${Q_AUSER}
ADMIN_PASSWORD=${Q_APASS}
ADMINWEB_PORT=9000
ADMIN_BRAND=\${DOMAIN}
ADMIN_IDLE_MINUTES=30
CF_ACCESS_MODE=log
CF_ACCESS_TEAM_DOMAIN=
CF_ACCESS_AUD=

# ─── Reboot survival ────────────────────────────────────────────────────────
ENABLE_BOOT=${ENABLE_BOOT}

# ─── Optional Matrix-SSO auth gateway (advanced) ────────────────────────────
ENABLE_AUTH_GATEWAY=${ENABLE_AUTH_GATEWAY}
GATED_APPS=${Q_GATED}
AUTHGW_PORT=9095
AUTHGW_ADMINS=${Q_GWADM}
AUTHGW_COOKIE_DOMAIN=\${DOMAIN}
AUTHGW_TTL=2592000
AUTHGW_BRAND=\${DOMAIN}

# ─── Optional Matrix admin bot ──────────────────────────────────────────────
# The base install ships no bot; leave false unless you have added one. Only the
# rotate-adminbot-token.sh / rotate-all.sh ops scripts read this.
ENABLE_ADMINBOT=${ENABLE_ADMINBOT}

# ─── Matrix bootstrap (optional, idempotent; off by default) ────────────────
# Runs AFTER the stack is up. See docs/BOOTSTRAP.md.
ENABLE_BOOTSTRAP=${ENABLE_BOOTSTRAP}
ADMIN_MATRIX_USER=${Q_MXADM}
BOOTSTRAP_AVATARS=${BOOTSTRAP_AVATARS}
# Matrix user management in the admin panel (drives the admin command room).
ENABLE_USER_ADMIN=${ENABLE_USER_ADMIN}
MATRIX_SPACE_ALIAS=hub
MATRIX_SPACE_NAME="Community Hub"
MATRIX_SPACE_TOPIC="The landing space for community chat."
MATRIX_PRIVATE_ROOM_ALIAS=private
MATRIX_ANNOUNCE_ALIAS=announcements

# ─── Optional apps ──────────────────────────────────────────────────────────
ENABLE_LINKDING=${EN_LINKDING}
ENABLE_PINGVIN=${EN_PINGVIN}
ENABLE_FRESHRSS=${EN_FRESHRSS}
ENABLE_MEMOS=${EN_MEMOS}
ENABLE_VIKUNJA=${EN_VIKUNJA}
ENABLE_SEARXNG=${EN_SEARXNG}
ENABLE_ITTOOLS=${EN_ITTOOLS}
ENABLE_GATUS=${EN_GATUS}

# ─── Files & sync (optional) ────────────────────────────────────────────────
# Dufs and FileBrowser both serve files.\${DOMAIN} and are MUTUALLY EXCLUSIVE
# (each install script dies fail-closed if the other is also enabled). Dufs is
# read-only by default; its Basic-auth credential + FileBrowser's admin seed +
# Syncthing's GUI password are generated into 0600 files, never here. Syncthing
# has no public hostname (GUI is loopback-only). See docs/FILES.md.
ENABLE_DUFS=${EN_DUFS}
ENABLE_FILEBROWSER=${EN_FILEBROWSER}
ENABLE_SYNCTHING=${ENABLE_SYNCTHING}

# ─── Productivity & security apps (optional) ────────────────────────────────
# Wallabag/Trilium browser UIs sit behind normal Cloudflare Access. Vaultwarden +
# Radicale use native/token auth and need a CF Access SERVICE-TOKEN exemption on
# their hostname (not wired here). Radicale's bcrypt htpasswd and Wallabag's admin
# are seeded from ADMIN_USER/ADMIN_PASSWORD — no extra secrets here. Vaultwarden's
# first account is not seeded; docs/VAULT.md says how to create it. See also
# docs/DAV.md, docs/NOTES.md, docs/READLATER.md.
ENABLE_WALLABAG=${EN_WALLABAG}
ENABLE_RADICALE=${EN_RADICALE}
ENABLE_TRILIUM=${EN_TRILIUM}
ENABLE_VAULTWARDEN=${EN_VAULTWARDEN}

# ─── Media (optional) ───────────────────────────────────────────────────────
# Each app's DB/index/cache stays on ext4 (\$HOME/.pocket/<app> — the install
# scripts REFUSE DATA_DIR/exFAT fail-closed); only the bulk LIBRARY path below may
# live on the SD card (read-mostly media). Direct-play by default (no transcode).
# Navidrome (Subsonic /rest), Kavita (OPDS /api/opds) + the Audiobookshelf apps use
# token auth — gate the UI but EXEMPT those API paths in Cloudflare Access.
# Audiobookshelf builds from source on first run (15-40+ min).
# See docs/MEDIA.md + docs/APP_AUTH.md.
ENABLE_NAVIDROME=${EN_NAVIDROME}
NAVIDROME_PORT=9123
NAVIDROME_MUSIC_DIR=${Q_NDMUSIC}
ENABLE_KAVITA=${EN_KAVITA}
KAVITA_PORT=9124
KAVITA_LIBRARY_DIR=${Q_KAVLIB}
ENABLE_AUDIOBOOKSHELF=${EN_AUDIOBOOKSHELF}
AUDIOBOOKSHELF_PORT=9127
ABS_LIBRARY_DIR=${Q_ABSLIB}

# ─── Platform & networking (optional) ────────────────────────────────────────
# Forgejo git forge → git.\${DOMAIN}:9128 (HTTPS-only git; SSH off; INSTALL_LOCK;
# registration off). Data on ext4 (\$HOME/.pocket/forgejo). The first-admin login +
# SECRET_KEY/INTERNAL_TOKEN live in 0600 \${DATA_DIR}/secrets/forgejo.env, NEVER here.
# git-over-HTTP + /api/v1 + LFS need a CF Access service-token exemption. docs/FORGEJO.md.
ENABLE_FORGEJO=${EN_FORGEJO}
FORGEJO_PORT=9128
# AdGuard Home → dns.\${DOMAIN}. DoH-over-tunnel ONLY (NOT a LAN :53 sinkhole: :53 is
# privileged for non-root + UDP can't cross the CF tunnel). Web UI + /dns-query DoH on
# 9129; the resolver listener on 9130 (high loopback, NOT :53/5353). You MUST EXEMPT
# /dns-query in Cloudflare Access or DoH clients silently fail. docs/ADGUARD.md.
ENABLE_ADGUARD=${EN_ADGUARD}
ADGUARD_PORT=9129
ADGUARD_DNS_PORT=9130
# BYO reverse-proxy: publish your own LOOPBACK services to new hostnames. Each route is
# 'sub=127.0.0.1:PORT' (non-loopback targets are REFUSED fail-closed); whitespace/
# newline separated. The generator is authoritative (a removed route is unpublished).
# docs/PROXY_ROUTES.md.
ENABLE_PROXY_ROUTES=${EN_PROXY_ROUTES}
PROXY_ROUTES=${Q_PROXY_ROUTES}
# Tailscale userspace mesh VPN (sidesteps CGNAT; no public hostname). The auth key lives
# in 0600 \${DATA_DIR}/secrets/tailscale.env (TS_AUTHKEY=tskey-...), NEVER here. ⚠ anything
# reached over the tailnet BYPASSES Cloudflare Access — lock your tailnet ACL. docs/TAILSCALE.md.
ENABLE_TAILSCALE=${EN_TAILSCALE}
# Rate/brute-force jailer (extends the honeypot watcher; feeds Cloudflare managed-
# challenge). Modes: off | alert | enforce. 'alert' = detect + record, NEVER auto-block;
# promote to 'enforce' only after a clean --scan-history --dry-run. docs/HONEYPOT.md.
RATE_JAIL_MODE=${JAILMODE}
# In-panel app catalog: enable/install modules from the admin UI (ALLOWLISTED scripts,
# danger-confirmed, secret-redacted logs). Keep the panel behind CF Access. docs/ADMIN.md.
ENABLE_APP_CATALOG=${EN_APP_CATALOG}

# ─── Privacy & media filters (optional) ─────────────────────────────────────
ENABLE_USER_FILTER=${ENABLE_USER_FILTER}
USER_FILTER_PORT=8449
ENABLE_MEDIA_FILTER=${ENABLE_MEDIA_FILTER}
MEDIA_FILTER_PORT=8450
MATRIX_LOOPBACK=http://127.0.0.1:8448

# ─── Cloud-LLM Matrix chat bots (optional) ──────────────────────────────────
# Per-bot secrets live in 0600 files under \${DATA_DIR}/secrets, never here.
ENABLE_CLOUD_BOTS=${ENABLE_CLOUD_BOTS}

# ─── Sticker picker (optional) ──────────────────────────────────────────────
# Fill STICKER_SERVICE_TOKEN (+ optional GIPHY_API_KEY / bot tokens) AFTER the
# stack is up and you have created the accounts. See docs/STICKERS.md.
ENABLE_STICKERS=${ENABLE_STICKERS}
STICKERPICKER_REPO=https://github.com/maunium/stickerpicker.git
STICKERPICKER_REF=c4ac072dd33ae5c89144d0222103786c8d8c1ba4
STICKER_BACKEND_PORT=8451
STICKER_IDENTITY_MODE=enforce
STICKER_SERVICE_TOKEN=
GIPHY_API_KEY=
STICKER_BOT_TOKEN=
STICKER_BOT_MXID=
STICKER_ADMIN_TOKEN=
STICKER_ADMIN_MXID=

# ─── On-phone LLM bot (exobot) — advanced / BYO ─────────────────────────────
# The bot's Matrix token goes in \${DATA_DIR}/secrets/exobot.env (0600), not here.
ENABLE_EXOBOT=${ENABLE_EXOBOT}
EXOBOT_LOCALPART=${Q_XLOCAL}
LLAMA_SERVER_BIN=${Q_XBIN}
MODEL_PATH=${Q_XMODEL}
EXOBOT_PROOT_DISTRO=debian
LLAMA_SERVER_PORT=8081
LLAMA_KEEP_WARM=true
EXOBOT_IDLE_TIMEOUT_S=600
EXOBOT_ALLOWED_ROOMS=${Q_XROOMS}
INTERJECT_ENABLED=false
SEED_ENABLED=false
REVIVE_ENABLED=false
CROSSBOT_ENABLED=false
EXOBOT_UI=${EXOBOT_UI}
EXOBOT_UI_PORT=9114
EXOBOT_WAKER_PORT=9116
EXOBOT_UI_TITLE="Self-hosted AI"
EXOBOT_UI_HOST_PUBLIC=${Q_XUIHOST}

# ─── Landing portal (optional) ──────────────────────────────────────────────
# A service directory at your apex domain; cards built from the ENABLE_* flags.
# LANDING_BRAND is HTML-escaped at render — keep it plain text. See docs/LANDING.md.
ENABLE_LANDING=${ENABLE_LANDING}
LANDING_BRAND=${Q_LANDBRAND}

# ─── Email + webmail (optional, advanced) ───────────────────────────────────
# Secrets (R2 + Resend) are NOT here — create 0600 files under \${DATA_DIR}/secrets
# after setup; the installer generates the inject + mailbox passwords. Matrix-SSO
# webmail also needs ENABLE_AUTH_GATEWAY=true. See docs/EMAIL.md + docs/WEBMAIL.md.
ENABLE_EMAIL=${ENABLE_EMAIL}
MAIL_DOMAIN=${Q_MAILDOMAIN}
MAIL_HOSTNAME=mx.\${MAIL_DOMAIN}
MAIL_IMAP_PORT=9143
MAIL_INJECT_PORT=9125
MAIL_SUBMISSION_PORT=9587
MAIL_POLL=180
MAIL_ADMIN_LOCALPART=admin
ENABLE_WEBMAIL_ADMIN=${ENABLE_WEBMAIL_ADMIN}
# Pinned Maddy release — set MADDY_SHA256 to the real checksum before enabling email
# (the step fails closed until you do). MADDY_ARCH is arm64 on a phone, amd64 on PC.
# MADDY_VERSION=0.9.5
# MADDY_ARCH=arm64
# MADDY_SHA256=

# ─── MCP server (optional, advanced) ────────────────────────────────────────
# An audited Model Context Protocol adapter for MCP clients. 'stdio' runs over
# SSH (nothing published); 'http'/'both' add a remote transport behind CF Access.
# The bearer credential is GENERATED at install into the 0600 file below (it is a
# path, not a secret). Read tools are on when enabled; mutating tiers default off.
# See docs/MCP.md + docs/MCP_SERVER_SPEC.md.
ENABLE_MCP=${ENABLE_MCP}
MCP_TRANSPORT=${Q_MCPTRANS}
MCP_HTTP_HOST=mcp
MCP_HTTP_PORT=9120
MCP_ALLOW_OPERATE=${MCP_ALLOW_OPERATE}
MCP_ALLOW_DANGER=${MCP_ALLOW_DANGER}
MCP_BEARER_TOKEN_FILE=\${DATA_DIR}/secrets/mcp-bearer.cred
MCP_LOG_REDACT=true
MCP_ALLOWED_LOGS=caddy.log,caddy-access.log,cloudflared.log,matrix.log,adminweb.log,auth-gw.log,honeypot.log,backup-daemon.log
MCP_RATE_LIMIT=60/min

# ─── Assistant (optional, off by default) ───────────────────────────────────
# A page in the admin panel: ask your server questions, and jobs such as a morning
# report. The model is chosen on that page. Changed something here? Run:
# bash scripts/steps/91-install-assistant.sh. See docs/ASSISTANT.md.
ENABLE_ASSISTANT=${ENABLE_ASSISTANT}
ASSISTANT_PORT=9140
ASSISTANT_CTX=8192

# ─── Honeypot (optional, alert-only by default) ─────────────────────────────
# Tails the Caddy access log and flags scanner probes into a ledger the admin
# panel's Security console reads. No inbound listener / no Caddy change. Matrix
# alerts, CF blocking and geo enrichment are opt-in via 0600 files / datasets,
# never .env. See docs/HONEYPOT.md.
ENABLE_HONEYPOT=${ENABLE_HONEYPOT}
HONEYPOT_DECOY_HOSTS=${Q_HPDECOY}

# ─── Backups ────────────────────────────────────────────────────────────────
BACKUP_DIR=\${DATA_DIR}/backups
BACKUP_KEEP_DB=3
BACKUP_KEEP_ROOTFS=4
# age recipient (PUBLIC key) — when set, backups are encrypted; required for offsite.
BACKUP_AGE_RECIPIENT=${Q_AGE_RCPT}
# age PRIVATE-key file path, needed only to RESTORE an encrypted backup (kept OFF
# the backup volume). It is a path, not a secret value. Empty by default.
BACKUP_AGE_IDENTITY=

# ─── Off-device encrypted backup (optional) ─────────────────────────────────
# Push the age-encrypted archives to an S3-compatible bucket. Needs a 0600
# \${DATA_DIR}/secrets/offsite.env (S3 endpoint/bucket/region/keys). Refuses to run
# unless BACKUP_AGE_RECIPIENT is set. See docs/BACKUPS.md.
ENABLE_OFFSITE_BACKUP=${ENABLE_OFFSITE_BACKUP}

# ─── Scheduled backups (optional daemon) ────────────────────────────────────
# When true, start-stack.sh supervises a loop that wakes once a day and snapshots
# automatically (DB daily / DB+rootfs on the 1st, UTC), then applies retention.
ENABLE_BACKUP_DAEMON=${ENABLE_BACKUP_DAEMON}
# Hour of day (UTC, 0-23) the daemon wakes to run any due snapshot.
BACKUP_DAEMON_HOUR=${Q_BDHOUR}
# Optional heartbeat URL (e.g. a healthchecks.io ping URL); empty = no heartbeat.
BACKUP_DAEMON_HC_URL=${Q_BDHC}

# ─── Observability / metrics sampler (optional) ─────────────────────────────
# Records CPU/mem/disk/temp once a minute into a tiny capped ring on ext4; the
# admin panel charts it at /metrics. See docs/OBSERVABILITY.md.
ENABLE_METRICS=${ENABLE_METRICS}
POCKET_METRICS_POLL_S=60
POCKET_METRICS_RING=5760
POCKET_METRICS_BATTERY=true

# ─── Alerts and heartbeat (optional) ────────────────────────────────────────
# The command that sends a message, run with 'sh -c'. The text is in \$POCKET_ALERT_TEXT.
# For a service that crashes again and again it is run at once, with
# \$POCKET_ALERT_SERVICE, \$POCKET_ALERT_RC and \$POCKET_ALERT_FAILS. Empty = no messages.
POCKET_ALERT_CMD=${Q_ALERTCMD}
# Also check power, battery, storage, services, tunnel, backups and open apps every 15
# minutes. Try it: bash scripts/ops/alerts.sh test. The limits and the names for
# ALERT_SKIP are explained in docs/ALERTS.md.
ENABLE_ALERTS=${ENABLE_ALERTS}
ALERT_BATTERY_LOW=20
ALERT_BATTERY_HOT=45
ALERT_DISK_FULL=90
ALERT_BACKUP_DAYS=
ALERT_SKIP=
# Called every 15 minutes while everything runs. Tell nobody the address.
HEARTBEAT_URL=${Q_HEARTBEAT}
EOF
# ── Take over what was not asked ─────────────────────────────────────────────
# A line of the previous .env stays as it was written, so that a ${DOMAIN} in it still
# follows the domain. A value over several lines is written anew.
if [ "${#OLD[@]}" -gt 0 ]; then
  declare -A LINE=()
  while IFS= builtin read -r _l; do
    [[ "$_l" =~ ^(export[[:space:]]+)?([A-Za-z_][A-Za-z0-9_]*)= ]] || continue
    _k="${BASH_REMATCH[2]}"
    [ -n "${OLD[$_k]+x}" ] || continue                    # inside a value over several lines
    case "$_l" in STICKERPICKER_REF=master|STICKER_IDENTITY_MODE=log) continue ;; esac   # the old wizard's, not a choice
    bash -n <<<"$_l" 2>/dev/null || _l="$_k=$(envq "${OLD[$_k]}")"
    [ -n "${ASKED[$_k]:-}" ] || LINE["$_k"]="$_l"
  done < "$ENV_OUT"
  while IFS= builtin read -r _l; do
    _k="${_l%%=*}"
    if [[ "$_l" == *=* && "$_k" != *[!A-Za-z0-9_]* && -n "${LINE[$_k]:-}" ]]; then _l="${LINE[$_k]}"; unset "LINE[$_k]"; fi
    printf '%s\n' "$_l"
  done < "$tmp" > "$tmp.2"
  [ "${#LINE[@]}" -eq 0 ] || { printf '\n# ─── Kept from your previous .env ───\n'; printf '%s\n' "${LINE[@]}" | sort; } >> "$tmp.2"
  mv -f "$tmp.2" "$tmp"
fi
mv -f "$tmp" "$ENV_OUT"
chmod 600 "$ENV_OUT"
ok "wrote $ENV_OUT (0600)"

if [ "${_want_matrix_alert:-false}" = "true" ]; then
  printf '\n'; warn "Matrix alerts need a 0600 secrets file (token NOT in .env):"
  say "  mkdir -p \"\$DATA_DIR/secrets\""
  say "  printf 'ALERT_MATRIX_HS=http://127.0.0.1:8448\\nALERT_MATRIX_TOKEN=<bot token>\\nALERT_MATRIX_ROOM=!roomid:$DOMAIN\\n' > \"\$DATA_DIR/secrets/alert-matrix.env\""
  say "  chmod 600 \"\$DATA_DIR/secrets/alert-matrix.env\""
  say "Create the bot account + room AFTER the stack is up. See docs/OBSERVABILITY.md."
fi

# ── Summary (no secrets) + hand-off ──────────────────────────────────────────
apps=""
for kv in linkding:$EN_LINKDING pingvin:$EN_PINGVIN \
          freshrss:$EN_FRESHRSS memos:$EN_MEMOS vikunja:$EN_VIKUNJA \
          searxng:$EN_SEARXNG ittools:$EN_ITTOOLS gatus:$EN_GATUS \
          dufs:$EN_DUFS filebrowser:$EN_FILEBROWSER \
          wallabag:$EN_WALLABAG radicale:$EN_RADICALE trilium:$EN_TRILIUM vaultwarden:$EN_VAULTWARDEN \
          navidrome:$EN_NAVIDROME kavita:$EN_KAVITA audiobookshelf:$EN_AUDIOBOOKSHELF \
          forgejo:$EN_FORGEJO adguard:$EN_ADGUARD proxy-routes:$EN_PROXY_ROUTES \
          tailscale:$EN_TAILSCALE jailer:$EN_JAIL app-catalog:$EN_APP_CATALOG; do
  [ "${kv#*:}" = "true" ] && apps="$apps ${kv%%:*}"
done
printf '\n'; ok "configuration summary (no secrets shown):"
{
  printf '  domain        : %s\n'    "$DOMAIN"
  printf '  timezone      : %s\n'    "$TZ"
  printf '  data dir      : %s\n'    "$DATA_DIR"
  printf '  admin panel   : %s (user: %s)\n' "$ENABLE_ADMIN" "$ADMIN_USER"
  printf '  reboot survive: %s\n'    "$ENABLE_BOOT"
  printf '  sso gateway   : %s\n'    "$ENABLE_AUTH_GATEWAY"
  printf '  bootstrap     : %s%s\n'  "$ENABLE_BOOTSTRAP" "$([ "$ENABLE_BOOTSTRAP" = "true" ] && echo " (admin=$ADMIN_MATRIX_USER)")"
  printf '  user mgmt     : %s\n'    "$ENABLE_USER_ADMIN"
  printf '  filters       : user=%s media=%s\n' "$ENABLE_USER_FILTER" "$ENABLE_MEDIA_FILTER"
  printf '  cloud bots    : %s\n'    "$ENABLE_CLOUD_BOTS"
  printf '  on-phone bot  : %s%s\n'  "$ENABLE_EXOBOT" "$([ "$ENABLE_EXOBOT" = "true" ] && echo " (ui=$EXOBOT_UI)")"
  printf '  stickers      : %s\n'    "$ENABLE_STICKERS"
  printf '  admin bot     : %s\n'    "$ENABLE_ADMINBOT"
  printf '  landing       : %s\n'    "$ENABLE_LANDING"
  printf '  email+webmail : %s%s\n'  "$ENABLE_EMAIL" "$([ "$ENABLE_EMAIL" = "true" ] && echo " (domain=$MAIL_DOMAIN, admin=$ENABLE_WEBMAIL_ADMIN)")"
  printf '  mcp server    : %s%s\n'  "$ENABLE_MCP" "$([ "$ENABLE_MCP" = "true" ] && echo " (transport=$MCP_TRANSPORT, operate=$MCP_ALLOW_OPERATE, danger=$MCP_ALLOW_DANGER)")"
  printf '  assistant     : %s\n'    "$ENABLE_ASSISTANT"
  printf '  honeypot      : %s\n'    "$ENABLE_HONEYPOT"
  printf '  backup daemon : %s%s\n'  "$ENABLE_BACKUP_DAEMON" "$([ "$ENABLE_BACKUP_DAEMON" = "true" ] && echo " (hour=$BACKUP_DAEMON_HOUR)")"
  printf '  metrics       : %s\n'    "$ENABLE_METRICS"
  if [ -n "$POCKET_ALERT_CMD" ] || [ "$_alert_kind" = 5 ]; then
    printf '  alerts        : %s\n'  "$([ "$ENABLE_ALERTS" = "true" ] && echo "on" || echo "only for crashing services")"
  else printf '  alerts        : none\n'; fi
  printf '  heartbeat     : %s\n'    "$([ -n "$HEARTBEAT_URL" ] && echo "on" || echo "none")"
  printf '  offsite backup: %s\n'    "$ENABLE_OFFSITE_BACKUP"
  printf '  syncthing     : %s\n'    "$ENABLE_SYNCTHING"
  printf '  apps enabled  :%s\n'     "${apps:- (none)}"
} >&2

printf '\n'; say "next: review .env if you wish, then run the installer:"
say "    ./scripts/install.sh"
say "to make your first chat account, the administrator's, AFTER the stack is up run"
say "    bash scripts/bootstrap/create-admin.sh"
say "then sign in at chat.$DOMAIN. Invite other people one at a time:"
say "    bash scripts/ops/user-invite.sh"
say "See docs/SETUP.md step 8 / docs/ADMIN.md."
if [ -n "$POCKET_ALERT_CMD$HEARTBEAT_URL" ] || [ "$_alert_kind" = 5 ]; then
  say "Try your alerts when the stack is up:  bash scripts/ops/alerts.sh test"
fi
if [ "$ENABLE_ASSISTANT" = "true" ]; then
  say "The assistant is on the page Assistant of the admin panel, when the stack is up. It answers without a"
  say "language model. On that page you can choose one."
fi

printf '\n'
ask_yn _runnow "Run ./scripts/install.sh now?" n
if [ "$_runnow" = "true" ]; then
  exec bash "$POCKET_ROOT/scripts/install.sh"
fi
ok "setup complete."
