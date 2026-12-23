#!/usr/bin/env bash
#
# apps/memos.sh — install Memos (lightweight self-hosted notes / quick-capture)
# into the Debian userland and wire it into the loopback edge.
#
# What it does:
#   - downloads the pinned Memos linux-arm64 release tarball (exact version +
#     sha256 as a fail-closed supply-chain check) into ${DATA_DIR}/binaries,
#   - extracts the single static Go binary into the userland at /opt/memos/memos
#     and verifies it runs,
#   - keeps Memos' data (SQLite db + uploads) on the large volume at
#     ${DATA_DIR}/memos and bind-mounts it into the userland at /opt/memos-data
#     so it survives a rootfs rebuild,
#   - writes a self-contained Caddy site block for notes.${DOMAIN} to
#     /etc/caddy/apps/memos.caddy in the userland (the core Caddyfile imports
#     /etc/caddy/apps/*.caddy) and validates it fail-closed,
#   - supervises the Memos binary on loopback 127.0.0.1:9110.
#
# Auth model: by DEFAULT, Memos is gated at the Cloudflare edge (Cloudflare
# Access — configured by you in the Cloudflare dashboard, NOT in this script)
# and Memos keeps its OWN native login. Memos ships with OPEN sign-up and makes the
# first account its admin, so on a new install this script creates the admin from
# ADMIN_USER / ADMIN_PASSWORD and turns sign-up off (step 6), before there is an address. The optional
# Matrix-SSO gateway is an advanced add-on: a commented `forward_auth` block in the
# vhost shows where it would hook in.
# See docs/APP_AUTH.md.
#
# Memos is configured entirely by flags + env — there is no auth section in any
# config file. SSO, if used, is stored in Memos' own SQLite DB via its admin UI.
#
# Idempotent + re-runnable. Generalized from a working deployment; review before
# running on a fresh phone.

set -euo pipefail
. "$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)/lib/common.sh"
. "${POCKET_ROOT}/scripts/lib/first-account.sh"

load_env
require_var DOMAIN   "your apex domain (DNS on Cloudflare)"
require_var DATA_DIR "folder on your large volume / SD card"
require_cmd proot-distro
require_cmd curl
require_cmd python3

in_debian() { proot-distro login debian -- bash -lc "$1"; }

# ── Pinned release ───────────────────────────────────────────────────────────
# Pin an EXACT Memos version + sha256 rather than tracking "latest", so the
# download fails closed on any corruption/tampering. Both are env-overridable
# without editing this file.
#
# To upgrade: bump MEMOS_VER and MEMOS_SHA256 *together* (get the new hash from
# the release checksums, or by hashing a tarball you already trust:
#   sha256sum memos_<ver>_linux_arm64.tar.gz
# ), then re-run this script. Memos' data (incl. any SSO config in its DB)
# persists across upgrades because it lives on ${DATA_DIR}/memos.
MEMOS_VER="${MEMOS_VER:-0.31.0}"
MEMOS_SHA256="${MEMOS_SHA256:-97489ad1dd669cf63cda411f670ad0c5669148562a27364cb9e54e7ee79e9d4b}"
MEMOS_ARCH="arm64"
MEMOS_TARBALL="memos_${MEMOS_VER}_linux_${MEMOS_ARCH}.tar.gz"
case "${MEMOS_VER}" in
  0.*) MEMOS_TAG="v${MEMOS_VER}" ;;
  *)   MEMOS_TAG="${MEMOS_VER}" ;;        # the 26.x tags have no "v"
esac
MEMOS_URL="${MEMOS_URL:-https://github.com/usememos/memos/releases/download/${MEMOS_TAG}/${MEMOS_TARBALL}}"

# ── Service coordinates ──────────────────────────────────────────────────────
MEMOS_PORT="${MEMOS_PORT:-9110}"         # loopback bind; only Caddy reaches it
MEMOS_HOST="notes.${DOMAIN}"             # public hostname (via the CF Tunnel)
INSTALL_DIR=/opt/memos                   # in userland — the binary
BIN="${INSTALL_DIR}/memos"               # in userland — /opt/memos/memos
DATA_MOUNT=/opt/memos-data               # in userland — bind-mount target (SQLite + uploads)
DATA_BACKING="${HOME}/.pocket/memos"     # on ext4 — SQLite (memos_prod.db) needs POSIX locks/fsync (NEVER exFAT)
DATA_OLD="${DATA_DIR}/memos"             # pre-v1.0 location on the exFAT SD (auto-migrated below)

CACHE_DIR="${DATA_DIR}/binaries"
MEMOS_LOCAL="${CACHE_DIR}/${MEMOS_TARBALL}"
mkdir -p "${CACHE_DIR}"

# ── 1. Download the release tarball, sha256-verified fail-closed ─────────────
# fetch_verified (from common.sh) reuses a cached copy that already matches the
# pin, and deletes + aborts on any mismatch.
fetch_verified "${MEMOS_URL}" "${MEMOS_LOCAL}" "${MEMOS_SHA256}"
ok "Memos v${MEMOS_VER} tarball ready at ${MEMOS_LOCAL} ($(wc -c < "${MEMOS_LOCAL}") bytes)"

# ── 2. Extract the binary into the userland + verify it runs ─────────────────
# proot-distro manages the rootfs path, so go through `proot-distro login` and
# stream the tarball in over stdin (no hardcoded rootfs location). The release
# tarball contains a single `memos` binary at its top level.
say "extracting Memos into the userland (${BIN})"
in_debian "mkdir -p ${INSTALL_DIR}"
proot-distro login debian -- bash -lc "tar -xzf - -C ${INSTALL_DIR} && chmod +x ${BIN}" \
  < "${MEMOS_LOCAL}" || die "failed to extract the Memos binary into the userland"
in_debian "[ -x ${BIN} ]" || die "Memos binary missing after extract at ${BIN}"
ver="$(userland_version "${BIN} version")" || die "Memos does not run inside the userland — see the line above"
ok "Memos: ${ver}"

# ── 3. Data dir on ext4 (SQLite + uploads) ───────────────────────────────────
# Memos keeps its SQLite db (memos_prod.db, + -wal/-shm) AND uploaded blobs in its
# data dir. SQLite needs ext4 (POSIX locks + atomic rename + durable fsync — exFAT
# silently corrupts it), so the whole dir lives on ext4 and is bind-mounted into
# the userland at run time (step 4). Refuse a DATA_DIR (exFAT) location fail-closed,
# and one-time auto-migrate any pre-v1.0 data dir that still sits on the SD.
assert_ext4 "${DATA_BACKING}" "Memos data dir"
migrate_backing_to_ext4 "${DATA_OLD}" "${DATA_BACKING}" "Memos data"
say "creating Memos data dir on ext4 (${DATA_BACKING})"
mkdir -p "${DATA_BACKING}" || die "cannot create ${DATA_BACKING} on ext4"
chmod 700 "${DATA_BACKING}" 2>/dev/null || true
in_debian "mkdir -p ${DATA_MOUNT}" || die "failed to create the ${DATA_MOUNT} mountpoint in the userland"
ok "Memos data backing dir ready: ${DATA_BACKING} (bind-mounted at ${DATA_MOUNT} at start time)"
owners="$(app_owners memos "${DATA_BACKING}/memos_prod.db")"

# ── 4. Supervise Memos on loopback ───────────────────────────────────────────
# Memos is configured by flags + env (there is NO --mode flag in 0.29.0 — it was
# removed; passing it crash-loops. Mode is env-only now, hence MEMOS_MODE=prod).
# --addr 127.0.0.1 keeps it unreachable except through Caddy; --data points at
# the bind-mounted dir so the SQLite db + uploads land on the large volume. The
# lib's supervisor respawns it on crash with an identity-checked pidfile.
say "supervising Memos (Go binary in the userland, bind 127.0.0.1:${MEMOS_PORT})"
supervise memos -- \
  proot-distro login debian \
  --bind "${DATA_BACKING}:${DATA_MOUNT}" \
  -- env MEMOS_MODE=prod MEMOS_DRIVER=sqlite \
       "${BIN}" --addr 127.0.0.1 --port "${MEMOS_PORT}" --data "${DATA_MOUNT}"

# ── 5. Best-effort health check ──────────────────────────────────────────────
# The Go binary + proot cold start can take a few seconds; poll the loopback
# port. A non-200 here is a WARNING (the supervisor keeps retrying), not fatal, unless
# the owner's account is still to be made.
say "waiting for Memos to answer on 127.0.0.1:${MEMOS_PORT}"
healthy=0 tries=60
[ -n "${owners}" ] || tries=300
for _ in $(seq 1 "${tries}"); do
  if curl -fsS -m 3 "http://127.0.0.1:${MEMOS_PORT}/" >/dev/null 2>&1; then
    healthy=1; break
  fi
  sleep 1
done
if [ "${healthy}" -eq 1 ]; then
  ok "Memos healthy on 127.0.0.1:${MEMOS_PORT}"
else
  warn "Memos not yet answering on :${MEMOS_PORT} — check ${POCKET_LOG_DIR}/memos.log (the supervisor keeps retrying)"
fi

# ── 6. Create the admin and close sign-up ────────────────────────────────────
# Only on an install without any account, and before there is an address. An existing one
# is left as its owner set it, but reported. The password reaches python through the environment, which
# load_env has filled, and never through a command line.
signup="unknown"
if [ "${healthy}" -eq 1 ]; then
  signup="$(python3 - "http://127.0.0.1:${MEMOS_PORT}" <<'PY'
import json, os, sys
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen


def call(method, path, body=None, token=""):
    data = None if body is None else json.dumps(body).encode()
    req = Request(sys.argv[1] + path, data, {"Content-Type": "application/json"}, method=method)
    if token:
        req.add_header("Authorization", "Bearer " + token)
    with urlopen(req, timeout=20) as r:
        return json.load(r)


def find_api():
    for api in ("/api/v1", "/api"):             # 0.x, 26.x
        try:
            call("GET", api + "/instance/profile")
            return api
        except (HTTPError, ValueError):
            pass
    sys.exit("Memos has no API that this script knows")


def role_of_a_stranger():
    """What signing up would give: ADMIN = no account yet, USER = open, "" = closed."""
    try:
        return call("POST", api + "/users?validateOnly=true", {"username": "sign-up-check", "password": "x"})["role"]
    except HTTPError as e:
        if e.code == 403:
            return ""
        raise


try:
    api = find_api()
    role = role_of_a_stranger()
    if role == "ADMIN":
        user, password = os.environ.get("ADMIN_USER") or "admin", os.environ["ADMIN_PASSWORD"]
        call("POST", api + "/users", {"username": user, "password": password})
        login = {"passwordCredentials": {"username": user, "password": password}}
        call("PATCH", api + "/instance/settings/GENERAL?updateMask=generalSetting.disallowUserRegistration",
             {"name": "instance/settings/GENERAL", "generalSetting": {"disallowUserRegistration": True}},
             call("POST", api + "/auth/signin", login)["accessToken"])
        if role_of_a_stranger():
            sys.exit("Memos accepted the setting, but sign-up is still open")
        print("created")
    else:
        print("open" if role else "closed")
except HTTPError as e:
    text, secret = e.read(300).decode("utf-8", "replace"), os.environ.get("ADMIN_PASSWORD") or "x"
    if secret in text or json.dumps(secret)[1:-1] in text:
        text = "(its answer repeats the password)"
    sys.exit("Memos answered %d: %s" % (e.code, text))
except (URLError, OSError, KeyError, ValueError) as e:
    sys.exit("Memos: %r" % (e,))
PY
)" || signup="unknown"
fi

case "${signup}" in
  created) ok "Memos admin '${ADMIN_USER:-admin}' created (password from .env ADMIN_PASSWORD — change it after the first login); sign-up is closed"
           signup_note="Sign-up is closed. As the admin, add people in Memos under Settings." ;;
  closed)  ok "Memos sign-up is closed"
           signup_note="Sign-up is closed. As the admin, add people in Memos under Settings." ;;
  open)    warn "Memos sign-up is OPEN: anyone who reaches ${MEMOS_HOST} can create an account"
           signup_note="SIGN-UP IS OPEN: anyone who reaches ${MEMOS_HOST} can create an account.
    Unless you want that, sign in as the Memos admin and switch on
    \"Disallow user registration\" in the Settings." ;;
  *)       [ -n "${owners}" ] || no_address memos Memos "${MEMOS_HOST}" "$([ "${healthy}" -eq 1 ] && echo "The line above says why." || echo "It does not answer, see ${POCKET_LOG_DIR}/memos.log.")"
           warn "could not check whether Memos sign-up is open"
           signup_note="COULD NOT CHECK whether anybody can sign up: run scripts/apps/memos.sh again, or look
    into the Settings as the admin." ;;
esac

# ── 7. Caddy vhost → /etc/caddy/apps/memos.caddy (validate fail-closed) ──────
# A self-contained site block so enabling Memos never requires hand-editing the
# core Caddyfile (it imports /etc/caddy/apps/*.caddy). The listener style MUST
# match the other vhosts: explicit `http://<host>:${CADDY_PORT}` + `bind
# ${CADDY_BIND}` (plain HTTP on the shared high loopback port; the Cloudflare
# Tunnel terminates public TLS). The explicit http:// scheme stops Caddy
# inferring HTTPS-on-:443, which an unprivileged proot Caddy cannot bind.
#
# This heredoc is UNQUOTED so the shell expands ${DOMAIN}, ${CADDY_BIND},
# ${CADDY_PORT}, and ${MEMOS_PORT}.
say "writing the Memos vhost to /etc/caddy/apps/memos.caddy in the userland"
in_debian "mkdir -p /etc/caddy/apps"
if ! proot-distro login debian -- bash -lc 'cat > /etc/caddy/apps/memos.caddy' <<EOF
# notes.${DOMAIN} — Memos (notes / quick-capture).
# Written by scripts/apps/memos.sh. Loopback-only; the Cloudflare Tunnel
# forwards public traffic here and (by default) Cloudflare Access gates the
# hostname at the edge — see docs/APP_AUTH.md.
http://notes.${DOMAIN}:${CADDY_PORT} {
	bind ${CADDY_BIND}

	header {
		Strict-Transport-Security "max-age=31536000; includeSubDomains"
		X-Content-Type-Options nosniff
		X-Frame-Options SAMEORIGIN
		Referrer-Policy no-referrer
		-Server
	}

	# OPTIONAL Matrix-SSO gateway add-on (advanced; see docs/APP_AUTH.md).
	# By default this stays COMMENTED OUT: the hostname is gated by Cloudflare
	# Access at the edge and Memos keeps its own native login. To front Memos
	# with the Matrix-SSO gateway instead, run that add-on and uncomment the three
	# parts below — they MUST precede the catch-all reverse_proxy. The /authgw/*
	# handler keeps the login form reachable (else the 302-to-login loops), the
	# request_header strips any client-forged Remote-User before the gate, and
	# forward_auth then gates everything else:
	#
	# handle /authgw/* {
	# 	reverse_proxy 127.0.0.1:9095 {
	# 		header_up X-Real-IP {client_ip}
	# 	}
	# }
	# request_header -Remote-User
	# forward_auth 127.0.0.1:9095 {
	# 	uri /authgw/verify
	# 	copy_headers Remote-User
	# }

	# Everything → the Memos backend on loopback.
	reverse_proxy 127.0.0.1:${MEMOS_PORT}
}
EOF
then
  die "failed to write /etc/caddy/apps/memos.caddy into the userland"
fi

# Validate the WHOLE Caddyfile (which imports our new app block) fail-closed, so
# we never leave a broken edge config in place.
say "validating the Caddyfile inside the userland"
in_debian 'caddy validate --config /etc/caddy/Caddyfile --adapter caddyfile' \
  || die "caddy validate FAILED — refusing to leave a broken vhost in /etc/caddy/apps/memos.caddy"
ok "Memos vhost written + Caddyfile validates"

# NOTE: we do NOT restart Caddy here. During a full install the stack is started
# afterward (scripts/start-stack.sh). If the stack is ALREADY running, the new
# vhost is not live until Caddy reloads — see the closing notes.

# ── 8. Closing notes (manual Cloudflare steps) ───────────────────────────────
cat >&2 <<EOF

$(ok "Memos installed + supervised on 127.0.0.1:${MEMOS_PORT}" 2>&1)

  ${signup_note}
  ADMINISTRATORS: ${owners:-${ADMIN_USER:-admin}}

  Manual steps to finish (in the Cloudflare dashboard), in this order:
    1. Cloudflare Access: add an Access application/policy covering
         ${MEMOS_HOST}
       so only people you allow can reach Memos.
    2. Public hostname: add a Public Hostname in your Cloudflare Tunnel:
         ${MEMOS_HOST}  ->  http://localhost:${CADDY_PORT}
       (the tunnel's local service is this phone's loopback Caddy edge; plain
        HTTP — the tunnel terminates public TLS).

  If the stack is ALREADY running, reload Caddy so the new vhost goes live:
         scripts/start-stack.sh --restart
    (a full install starts the stack afterward, so no reload is needed then).

  Optional Matrix-SSO gateway add-on: see the commented forward_auth block in
  /etc/caddy/apps/memos.caddy and docs/APP_AUTH.md.
EOF

ok "apps/memos.sh done (notes.${DOMAIN} once the Cloudflare Access policy + hostname are added)"
