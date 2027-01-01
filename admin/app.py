#!/usr/bin/env python3
"""pocket-homeserver — web admin panel.

A small, single-file Flask app that gives you a phone-friendly control panel for
the stack: live health + device stats, a log viewer, service restarts, backups,
the registration token, and a guarded "danger zone" for break-glass actions
(rotations + panic kill-switches). It runs Termux-native (NOT inside the proot
userland) because its whole job is to orchestrate the host — it shells out to the
service scripts, reads the supervisor pidfiles, and pgrep's the host processes.

SECURITY INVARIANTS:
  - Binds 127.0.0.1 ONLY; reached via Caddy (public, behind Cloudflare Access) or
    a loopback `ssh -L` tunnel.
  - Auth: scrypt password + signed session cookie + idle timeout.
  - CSRF on every POST (double-submit token).
  - Per-IP brute-force lockout (in-memory + persisted) — REQUIRES a single worker.
  - Optional Cloudflare Access JWT validation (RS256, pure stdlib) on every request
    that carries the header.
  - Scripts: allowlist only, no shell=True, no user input reaches a shell.
  - Filesystem delete: strict basename + bucket validation + realpath containment.
  - Audit log: every action.

Generalized from a working deployment; review before running on a fresh phone.
"""
import base64
import calendar
import filecmp
import hashlib
import hmac
import html
import http.client
import io
import ipaddress
import json
import math
import os
import queue
import re
import secrets
import shlex
import shutil
import socket
import subprocess
import sys
import threading
import time
import urllib.parse
import urllib.request
import zipfile
from collections import deque
from concurrent.futures import ThreadPoolExecutor, as_completed
from contextlib import contextmanager
from functools import lru_cache, wraps

# Force this process (incl. Werkzeug's request logger) to stamp times in UTC,
# regardless of the device timezone, so logs/audits are consistent and comparable.
os.environ["TZ"] = "UTC"
try:
    time.tzset()
except Exception:
    pass

from flask import Flask, request, session, redirect, url_for, abort, make_response
from itsdangerous import BadData, URLSafeTimedSerializer
from werkzeug.exceptions import RequestEntityTooLarge
from werkzeug.formparser import parse_form_data
from werkzeug.middleware.proxy_fix import ProxyFix


# ---------- config (all from the environment; set by steps/70-install-admin.sh) ----------
def _env(name, default=""):
    return os.environ.get(name, default)

DATA_DIR    = _env("DATA_DIR")                       # large volume (required)
POCKET_ROOT = _env("POCKET_ROOT")                    # repo root — where scripts/ lives (required)
SCRIPTS     = os.path.join(POCKET_ROOT, "scripts")
SECRETS     = os.path.join(DATA_DIR, "secrets")
STATE       = _env("POCKET_STATE_DIR") or os.path.join(DATA_DIR, "state")
LOGS        = _env("POCKET_LOG_DIR")   or os.path.join(DATA_DIR, "logs")
BACKUP_DIR  = _env("BACKUP_DIR")       or os.path.join(DATA_DIR, "backups")
# Metrics ring written by scripts/ops/metrics-sampler.py. It lives on ext4 (Termux
# $HOME), NOT under DATA_DIR (often exFAT); the sampler's launcher pins the SAME
# default, so the panel finds it without threading the path through .env.
METRICS_LOG = _env("POCKET_METRICS_LOG") or os.path.join(
    os.path.expanduser("~"), ".pocket", "metrics", "metrics.jsonl")

def _debian_rootfs():
    """Host-side path of the proot-distro Debian rootfs. proot-distro 5 moved it
    from installed-rootfs/debian to containers/debian/rootfs; same lookup as
    debian_rootfs in scripts/lib/common.sh."""
    base = os.path.join(_env("PREFIX", "/data/data/com.termux/files/usr"), "var/lib/proot-distro")
    v5 = os.path.join(base, "containers/debian/rootfs")
    legacy = os.path.join(base, "installed-rootfs/debian")
    if os.path.isdir(v5) or (os.path.isdir(os.path.dirname(os.path.dirname(v5)))
                             and not os.path.isdir(legacy)):
        return v5
    return legacy


# Pocket Pages (Sites) — Termux-native host-side view of SITES_ROOT inside the
# proot userland (SPEC-SITES-PANEL AD-1). POCKET_SITES_ROOT is the same
# test-fixture override seam scripts/sites/lib-sites.sh's own SITES_ROOT supports
# (unset in production, so this falls back to the real userland path) — keeps the
# panel's registry/staging reads from ever drifting from what the pipeline sees.
DEBIAN_ROOTFS  = _debian_rootfs()
SITES_ROOT     = _env("POCKET_SITES_ROOT") or os.path.join(DEBIAN_ROOTFS, "var/www/sites")
SITES_STAGING  = os.path.join(SITES_ROOT, ".staging")
SITES_REGISTRY = os.path.join(SITES_ROOT, ".registry.json")
SITES_MAX_UPLOAD_MB = int(_env("SITES_MAX_UPLOAD_MB", "200") or "200")
# Git-push-to-deploy (Forgejo webhooks, SPEC-DIFFERENTIATORS §6). Per-site
# secrets live on ext4 under POCKET_STATE_DIR (AD-4), never DATA_DIR.
SITES_WEBHOOK_SECRET_DIR    = os.path.join(STATE, "sites-webhook")
SITES_WEBHOOK_BRANCH        = _env("SITES_WEBHOOK_BRANCH", "main") or "main"
SITES_WEBHOOK_COOLDOWN_S    = int(_env("SITES_WEBHOOK_COOLDOWN_S", "10") or "10")
SITES_WEBHOOK_STAGE_TIMEOUT = int(_env("SITES_WEBHOOK_STAGE_TIMEOUT", "60") or "60")
# Forms (Netlify-Forms clone, SPEC-DIFFERENTIATORS §8 + corrections C-2/C-3).
# All derived state on ext4 under POCKET_STATE_DIR (AD-4). The gate file is
# written by apps/sites.sh at render time (C-2) — the panel only READS it.
SITES_FORMS_DB        = os.path.join(STATE, "sites-forms.db")
SITES_FORMS_GATE_FILE = os.path.join(STATE, "sites-forms.gate")
SITES_FORMS_GC_STAMP  = os.path.join(STATE, "sites-forms.gc-stamp")
SITES_FORMS_MAX_BODY_KB   = int(_env("SITES_FORMS_MAX_BODY_KB", "64") or "64")
SITES_FORMS_MAX_FIELDS    = int(_env("SITES_FORMS_MAX_FIELDS", "50") or "50")
SITES_FORMS_MAX_FIELD_LEN = int(_env("SITES_FORMS_MAX_FIELD_LEN", "4000") or "4000")
SITES_FORMS_RATE_LIMIT_PER_HOUR = int(_env("SITES_FORMS_RATE_LIMIT_PER_HOUR", "20") or "20")
SITES_FORMS_SITE_LIMIT_PER_HOUR = int(_env("SITES_FORMS_SITE_LIMIT_PER_HOUR", "200") or "200")
SITES_FORMS_MAX_DB_MB = int(_env("SITES_FORMS_MAX_DB_MB", "100") or "100")
SITES_FORMS_RETENTION_DAYS = int(_env("SITES_FORMS_RETENTION_DAYS", "180") or "180")
SITES_FORMS_EMAIL_TO  = _env("SITES_FORMS_EMAIL_TO", "") or ""
MAIL_SUBMISSION_PORT  = int(_env("MAIL_SUBMISSION_PORT", "9587") or "9587")
# Analytics-lite (SPEC-DIFFERENTIATORS §9, AD-10/11/12): on-demand parse of
# the shared sites-access.log, TTL-cached like gather_stats_cached() — no
# daemon, no derived store, nothing IP-shaped persisted.
SITES_ANALYTICS_RETENTION_DAYS = int(_env("SITES_ANALYTICS_RETENTION_DAYS", "30") or "30")
SITES_ANALYTICS_MAX_LINES      = int(_env("SITES_ANALYTICS_MAX_LINES", "200000") or "200000")
SITES_ANALYTICS_CACHE_TTL_S    = int(_env("SITES_ANALYTICS_CACHE_TTL_S", "300") or "300")

PASSWORD_FILE       = os.path.join(SECRETS, "adminweb-password.hash")
SESSION_SECRET_FILE = os.path.join(SECRETS, "adminweb-session.bin")
AUDIT_LOG           = os.path.join(LOGS, "admin-audit.log")
# Optional admin-bot quick-command widget (the /bot/send route). admin-credentials.env
# holds the operator's ADMIN_TOKEN (written by bootstrap/create-admin.sh); adminbot.env
# holds the bot's ADMIN_ROOM (the private admin-ops room).
ADMIN_CRED_FILE     = os.path.join(SECRETS, "admin-credentials.env")
ADMINBOT_CRED_FILE  = os.path.join(SECRETS, "adminbot.env")
MATRIX_HS_API       = "http://127.0.0.1:8448"   # same loopback homeserver as gather_health()

BIND_HOST   = "127.0.0.1"
BIND_PORT   = int(_env("ADMINWEB_PORT", "9000") or "9000")

DOMAIN      = _env("DOMAIN", "localhost")
ADMIN_HOST  = _env("ADMIN_HOST") or f"admin.{DOMAIN}"
ADMIN_USER  = _env("ADMIN_USER", "admin")
BRAND       = _env("ADMIN_BRAND") or "pocket-homeserver"
CADDY_BIND  = _env("CADDY_BIND", "127.0.0.1")
CADDY_PORT  = _env("CADDY_PORT", "8443")
AUTHGW_PORT = _env("AUTHGW_PORT", "9095")
# The canonical .env (same path load_env uses: $POCKET_ENV or $POCKET_ROOT/.env). The
# app-catalog writes ENABLE_* flags here (atomic, 0600) via env_set(); nothing else
# the panel does mutates it.
ENV_FILE    = _env("POCKET_ENV") or os.path.join(POCKET_ROOT, ".env")
IDLE_SECONDS = int(_env("ADMIN_IDLE_MINUTES", "30") or "30") * 60

# Which optional apps are on (drives the health checks and restart buttons, so that an
# app that is off is never shown as DOWN). Read from .env itself, because an exported
# copy would be as old as the last start of the panel. .env can also hold secrets; only
# the switches are kept.
_FLAGS = {
    "auth-gw": "ENABLE_AUTH_GATEWAY",
    "linkding": "ENABLE_LINKDING",
    "pingvin": "ENABLE_PINGVIN",
    "freshrss": "ENABLE_FRESHRSS",
    "memos": "ENABLE_MEMOS",
    "vikunja": "ENABLE_VIKUNJA",
    "searxng": "ENABLE_SEARXNG",
    "ittools": "ENABLE_ITTOOLS",
    "gatus": "ENABLE_GATUS",
    "sites": "ENABLE_SITES",
    "sites-webhooks": "ENABLE_SITES_WEBHOOKS",
    "sites-forms": "ENABLE_SITES_FORMS",
    "sites-forms-email": "ENABLE_SITES_FORMS_EMAIL",
    "sites-analytics": "ENABLE_SITES_ANALYTICS",
    "wallabag": "ENABLE_WALLABAG",
    "radicale": "ENABLE_RADICALE",
    "trilium": "ENABLE_TRILIUM",
    "vaultwarden": "ENABLE_VAULTWARDEN",
    "dufs": "ENABLE_DUFS",
    "filebrowser": "ENABLE_FILEBROWSER",
    "syncthing": "ENABLE_SYNCTHING",
    "navidrome": "ENABLE_NAVIDROME",
    "kavita": "ENABLE_KAVITA",
    "audiobookshelf": "ENABLE_AUDIOBOOKSHELF",
    "forgejo": "ENABLE_FORGEJO",
    "adguard": "ENABLE_ADGUARD",
    "tailscale": "ENABLE_TAILSCALE",
    "proxy-routes": "ENABLE_PROXY_ROUTES",
    "app-catalog": "ENABLE_APP_CATALOG",
    "backup-daemon": "ENABLE_BACKUP_DAEMON",
    "honeypot": "ENABLE_HONEYPOT",
    "user-filter": "ENABLE_USER_FILTER",
    "media-filter": "ENABLE_MEDIA_FILTER",
    "cloud-bots": "ENABLE_CLOUD_BOTS",
    "exobot": "ENABLE_EXOBOT",
    "exobot-ui": "EXOBOT_UI",
    "stickers": "ENABLE_STICKERS",
    "adminbot": "ENABLE_ADMINBOT",
    "email": "ENABLE_EMAIL",
    "mcp": "ENABLE_MCP",
    "metrics": "ENABLE_METRICS",
    "user-admin": "ENABLE_USER_ADMIN",
    "offsite": "ENABLE_OFFSITE_BACKUP",
    "alerts": "ENABLE_ALERTS",
    "assistant": "ENABLE_ASSISTANT",
}
_SWITCH_RE = re.compile(r"""^\s*(?:export\s+)?(ENABLE_[A-Z0-9_]+|EXOBOT_UI|MCP_TRANSPORT)="""
                        r"""(?:"([^"]*)"|'([^']*)'|([^\s#]*))""")
_ENV_AT_START = dict(os.environ)      # for a switch that .env doesn't mention
_SWITCHES = {}
_ENV_STAMP = None
ENABLE = {}


def _switch(name, default="false"):
    return (_SWITCHES.get(name) or _ENV_AT_START.get(name) or default).strip().lower()


def refresh_switches():
    """Read the switches again if .env has changed. Cheap: one stat() per request."""
    global _ENV_STAMP, HEALTH_HTTP_PROBES, HEALTH_PROCS
    try:
        st = os.stat(ENV_FILE)
        stamp = (st.st_mtime_ns, st.st_size, st.st_ino)
    except OSError:
        stamp = ()
    if stamp == _ENV_STAMP:
        return
    found = {}
    for line in read_file(ENV_FILE).splitlines():
        m = _SWITCH_RE.match(line)
        if m:
            found[m[1]] = m[2] or m[3] or m[4] or ""
    _SWITCHES.clear()
    _SWITCHES.update(found)
    ENABLE.update({key: _switch(var) == "true" for key, var in _FLAGS.items()})
    HEALTH_HTTP_PROBES = _build_http_probes()
    HEALTH_PROCS = _build_health_procs()
    _ENV_STAMP = stamp

# Script allowlist — the ONLY scripts a click can run, relative to scripts/. No
# shell=True; no user input ever reaches a shell (run_script joins fixed argv).
SCRIPTS_OK = {
    "status":            {"argv": ["ops/status.sh"],                   "kind": "info"},
    "run-doctor":        {"argv": ["ops/doctor.sh"],                   "kind": "info"},
    "backup-now":        {"argv": ["ops/backup-db.sh"],                "kind": "async"},
    "full-backup":       {"argv": ["ops/backup-all.sh"],              "kind": "async"},
    "backup-apps":       {"argv": ["ops/backup-apps.sh"],              "kind": "async"},
    "rotate-backups":    {"argv": ["ops/rotate-backups.sh"],          "kind": "mutate"},
    "offsite-push":      {"argv": ["ops/offsite-push.sh"],            "kind": "async"},
    "verify-backups":    {"argv": ["ops/verify-backup.sh"],           "kind": "async"},
    "alerts-check":      {"argv": ["ops/alerts.sh", "check"],         "kind": "info"},
    "alerts-test":       {"argv": ["ops/alerts.sh", "test"],          "kind": "info"},
    "restart-stack":     {"argv": ["start-stack.sh", "--restart"],    "kind": "restart"},
    # per-service restarts → ops/restart.sh <name> (re-supervises from the recorded cmd)
    "restart-matrix":      {"argv": ["ops/restart.sh", "matrix"],          "kind": "restart"},
    "restart-caddy":       {"argv": ["ops/restart.sh", "caddy"],           "kind": "restart"},
    "restart-cloudflared": {"argv": ["ops/restart.sh", "cloudflared"],     "kind": "restart"},
    "restart-auth-gw":     {"argv": ["ops/restart.sh", "auth-gw"],         "kind": "restart"},
    # restarting the panel kills the worker handling THIS request → run detached.
    "restart-adminweb":    {"argv": ["ops/restart.sh", "adminweb"],        "kind": "async"},
    "restart-linkding":      {"argv": ["ops/restart.sh", "linkding"],       "kind": "restart"},
    "restart-linkding-tasks":{"argv": ["ops/restart.sh", "linkding-tasks"], "kind": "restart"},
    "restart-pingvin":     {"argv": ["ops/restart.sh", "pingvin"],         "kind": "restart"},
    "restart-freshrss":    {"argv": ["ops/restart.sh", "freshrss"],        "kind": "restart"},
    "restart-freshrss-refresh":{"argv": ["ops/restart.sh", "freshrss-refresh"], "kind": "restart"},
    "restart-searxng":     {"argv": ["ops/restart.sh", "searxng"],         "kind": "restart"},
    "restart-memos":       {"argv": ["ops/restart.sh", "memos"],           "kind": "restart"},
    "restart-vikunja":     {"argv": ["ops/restart.sh", "vikunja"],         "kind": "restart"},
    "restart-gatus":       {"argv": ["ops/restart.sh", "gatus"],           "kind": "restart"},
    "restart-wallabag":    {"argv": ["ops/restart.sh", "wallabag"],        "kind": "restart"},
    "restart-radicale":    {"argv": ["ops/restart.sh", "radicale"],        "kind": "restart"},
    "restart-trilium":     {"argv": ["ops/restart.sh", "trilium"],         "kind": "restart"},
    "restart-vaultwarden": {"argv": ["ops/restart.sh", "vaultwarden"],     "kind": "restart"},
    "restart-dufs":        {"argv": ["ops/restart.sh", "dufs"],            "kind": "restart"},
    "restart-filebrowser": {"argv": ["ops/restart.sh", "filebrowser"],    "kind": "restart"},
    "restart-syncthing":   {"argv": ["ops/restart.sh", "syncthing"],      "kind": "restart"},
    "restart-navidrome":     {"argv": ["ops/restart.sh", "navidrome"],      "kind": "restart"},
    "restart-kavita":        {"argv": ["ops/restart.sh", "kavita"],         "kind": "restart"},
    "restart-audiobookshelf":{"argv": ["ops/restart.sh", "audiobookshelf"], "kind": "restart"},
    "restart-forgejo":       {"argv": ["ops/restart.sh", "forgejo"],        "kind": "restart"},
    "restart-adguard":       {"argv": ["ops/restart.sh", "adguard"],        "kind": "restart"},
    # key matches the supervised name "tailscaled" so _restart_for("tailscaled")
    # (built as f"restart-{procname}") resolves to this action.
    "restart-tailscaled":    {"argv": ["ops/restart.sh", "tailscaled"],     "kind": "restart"},
    "apply-proxy-routes":    {"argv": ["apps/proxy-routes.sh"],             "kind": "async"},
    # Sites (Pocket Pages) — dispatched from dedicated /sites/rebuild-registry
    # and /sites/apply-vhost routes (SPEC-SITES-PANEL §5), not the generic
    # /action endpoint, so each can carry its own ENABLE.get("sites") gate.
    "sites-rebuild-registry": {"argv": ["sites/site-list.sh", "--rebuild"], "kind": "mutate"},
    "sites-apply-vhost":      {"argv": ["apps/sites.sh"],                   "kind": "async"},
    "restart-backup-daemon": {"argv": ["ops/restart.sh", "backup-daemon"], "kind": "restart"},
    "restart-honeypot-watcher": {"argv": ["ops/restart.sh", "honeypot-watcher"], "kind": "restart"},
    "restart-metrics-sampler": {"argv": ["ops/restart.sh", "metrics-sampler"], "kind": "restart"},
    "restart-user-filter":  {"argv": ["ops/restart.sh", "user-filter"],  "kind": "restart"},
    "restart-media-filter": {"argv": ["ops/restart.sh", "media-filter"], "kind": "restart"},
    "restart-assistant":   {"argv": ["ops/restart.sh", "assistant"],    "kind": "restart"},
    "install-assistant":   {"argv": ["steps/91-install-assistant.sh"],  "kind": "install"},
    # danger-tier (go through the two-page typed confirmation)
    "rotate-reg-token":  {"argv": ["ops/rotate-registration-token.sh"], "kind": "danger"},
    "close-registration": {"argv": ["ops/close-registration.sh"],       "kind": "danger"},
    "rotate-admin-pass": {"argv": ["ops/rotate-admin-password.sh"],      "kind": "danger"},
    "panic-soft":        {"argv": ["ops/panic-soft.sh"],                "kind": "danger"},
    "panic-hard":        {"argv": ["ops/panic-hard.sh"],                "kind": "danger"},
    "end-panic":         {"argv": ["start-stack.sh"],                   "kind": "danger"},
}

# ── App catalog (in-panel module manager) ────────────────────────────────────
# The FIXED set of optional modules the catalog page can enable + install. This dict
# is the allowlist: a module key from a request is only ever VALIDATED against it (it
# never flows into argv). Each value = (label, ENABLE_ var, installer script relative
# to scripts/). Below, a derived "install-<key>" SCRIPTS_OK entry is registered for
# each, so the install action runs ONLY through run_script_detached(allowlisted key) —
# there is no path from request input to a command line. Install/Enable only; disable
# + data-deletion stay CLI-only (out of the web blast radius).
APP_CATALOG = {
    "dufs":          ("Dufs — files + WebDAV",          "ENABLE_DUFS",          "apps/dufs.sh"),
    "filebrowser":   ("FileBrowser — files + shares",   "ENABLE_FILEBROWSER",   "apps/filebrowser.sh"),
    "syncthing":     ("Syncthing — P2P file sync",      "ENABLE_SYNCTHING",     "steps/89-install-syncthing.sh"),
    "wallabag":      ("Wallabag — read-later",          "ENABLE_WALLABAG",      "apps/wallabag.sh"),
    "radicale":      ("Radicale — CalDAV/CardDAV",      "ENABLE_RADICALE",      "apps/radicale.sh"),
    "trilium":       ("Trilium — notes / wiki",         "ENABLE_TRILIUM",       "apps/trilium.sh"),
    "vaultwarden":   ("Vaultwarden — passwords",        "ENABLE_VAULTWARDEN",   "apps/vaultwarden.sh"),
    "navidrome":     ("Navidrome — music",              "ENABLE_NAVIDROME",     "apps/navidrome.sh"),
    "kavita":        ("Kavita — comics / ebooks",       "ENABLE_KAVITA",        "apps/kavita.sh"),
    "audiobookshelf":("Audiobookshelf — audiobooks",    "ENABLE_AUDIOBOOKSHELF","apps/audiobookshelf.sh"),
    "forgejo":       ("Forgejo — git forge",            "ENABLE_FORGEJO",       "apps/forgejo.sh"),
    "adguard":       ("AdGuard Home — DoH resolver",    "ENABLE_ADGUARD",       "apps/adguard.sh"),
    "proxy-routes":  ("BYO reverse-proxy",              "ENABLE_PROXY_ROUTES",  "apps/proxy-routes.sh"),
    "tailscale":     ("Tailscale — mesh VPN",           "ENABLE_TAILSCALE",     "steps/90-install-tailscale.sh"),
    "sites":         ("Pocket Pages — static sites",    "ENABLE_SITES",         "apps/sites.sh"),
}
for _ck, _cv in APP_CATALOG.items():
    # async = run detached + logged (a source build can take 15–40 min); the panel
    # worker is never blocked and the install survives the worker timeout.
    SCRIPTS_OK[f"install-{_ck}"] = {"argv": [_cv[2]], "kind": "install"}

# Actions that belong to an optional feature: /action refuses them while it is off.
ACTION_NEEDS = {
    "offsite-push": "offsite",
    "apply-proxy-routes": "proxy-routes",
    "sites-apply-vhost": "sites",
}

# Danger metadata: impact + reversibility + a per-action confirmation phrase
# (deliberately varied to defeat muscle-memory).
DANGER_META = {
    "rotate-reg-token": {
        "title": "Rotate registration token",
        "phrase": "rotate token",
        "impact": [
            "The homeserver restarts → a brief (tens of seconds) chat interruption.",
            "The current shared invite token becomes INVALID immediately.",
            "Token-gated registration is (re)enabled with the new token.",
            "Anyone still mid-signup must be given the new token; already-registered users are unaffected.",
        ],
        "reversible": False,
    },
    "close-registration": {
        "title": "Close registration",
        "phrase": "close registration",
        "impact": [
            "No new accounts can be made on your chat server. Existing accounts are not affected.",
            "The registration token and every open invite stop working.",
            "The homeserver restarts → a brief (tens of seconds) chat interruption.",
            "To open registration again, rotate the registration token.",
        ],
        "reversible": True,
    },
    "rotate-admin-pass": {
        "title": "Rotate admin password",
        "phrase": "change admin password",
        "impact": [
            "The web admin panel login password is replaced with a fresh random one.",
            "No server downtime; your CURRENT session stays signed in, every other one is signed out.",
            "The new password is shown ONCE on the result page — save it then.",
            "New logins require the new password.",
        ],
        "reversible": False,
    },
    "panic-soft": {
        "title": "Soft panic (cut public access)",
        "phrase": "soft panic",
        "impact": [
            "Stops the Cloudflare Tunnel — the box is no longer reachable from the internet.",
            "All local/loopback services keep running; you can still administer locally.",
            "It stays off, across reboots too, until you end the panic here or run start-stack.sh.",
        ],
        "reversible": True,
    },
    "panic-hard": {
        "title": "Hard panic (whole stack offline)",
        "phrase": "hard panic",
        "impact": [
            "Stops cloudflared, Caddy, the homeserver, the auth gateway, and all apps.",
            "The admin panel itself is preserved so you can recover from loopback.",
            "It stays that way, across reboots too, until you end the panic here or run start-stack.sh.",
        ],
        "reversible": True,
    },
    "end-panic": {
        "title": "End the panic",
        "phrase": "end panic",
        "impact": [
            "Starts everything the panic stopped, the public tunnel included.",
            "Your public addresses work again once the tunnel has connected.",
        ],
        "reversible": True,
    },
    "restart-stack": {
        "title": "Restart the whole stack",
        "phrase": "restart stack",
        "impact": [
            "Restarts matrix + Caddy + cloudflared in order, then every installed app.",
            "Everything is unreachable while it runs; this panel keeps running.",
            "Refused while a panic is active.",
        ],
        "reversible": True,
    },
    "delete-backup": {
        "title": "Delete backup",
        "phrase": "delete backup",
        "impact": [
            "Permanently removes the selected backup archive and its checksum sidecar.",
            "If this is your only copy of that snapshot, it cannot be recovered.",
        ],
        "reversible": False,
    },
    # Pocket Pages (Sites) — parameterized danger action; mirrors delete-backup's
    # shape (SPEC-SITES-PANEL AD-6). Impact text is generic boilerplate shared by
    # every site (same convention as every other DANGER_META entry here) — the
    # specific site name/URL is shown separately on the confirm page itself.
    "site-delete": {
        "title": "Delete site",
        "phrase": "delete site",
        "impact": [
            "Every version of the site is removed, not only the one that is online.",
            "Its address answers with \"not found\" at once.",
            "Without a copy of your own it is lost. The daily backups don't hold sites, only the backup of the whole system does.",
        ],
        "reversible": False,
    },
}


# ---------- flask ----------
def _folder(path):
    """Make a folder in DATA_DIR, but never DATA_DIR itself: if it is away, an empty one would take the place of the old one."""
    if DATA_DIR and path.startswith(DATA_DIR) and not os.path.isdir(DATA_DIR):
        raise FileNotFoundError(DATA_DIR)
    os.makedirs(path, exist_ok=True)


def _load_session_secret():
    _folder(SECRETS)
    if not os.path.exists(SESSION_SECRET_FILE):
        with open(SESSION_SECRET_FILE, "wb") as f:
            f.write(secrets.token_bytes(32))
        try: os.chmod(SESSION_SECRET_FILE, 0o600)
        except Exception: pass
    with open(SESSION_SECRET_FILE, "rb") as f:
        return f.read()


app = Flask(__name__)
app.secret_key = _load_session_secret()
# SESSION_COOKIE_SECURE defaults OFF so the panel also works as a phone-local PWA
# on http://127.0.0.1 (Secure cookies never travel over plain-HTTP loopback). The
# public path is protected by: the Cloudflare Tunnel (TLS to the edge), Cloudflare
# Access in front of origin, HSTS from Caddy, and HttpOnly + SameSite=Lax + idle
# timeout. Set ADMINWEB_SECURE_COOKIE=1 to forbid loopback (HTTP) access.
#
# SameSite=Lax (not Strict): when the panel sits behind a Cloudflare Access gate
# the operator arrives via a cross-site redirect, and Strict would withhold the
# session cookie on that first navigation (breaking the first CSRF check). Lax
# sends it on top-level navigations while still withholding it on cross-site
# POSTs — and CSRF is independently enforced by the double-submit token.
_SECURE_COOKIE = _env("ADMINWEB_SECURE_COOKIE", "0") in ("1", "true", "yes")
app.config.update(
    SESSION_COOKIE_HTTPONLY=True,
    SESSION_COOKIE_SAMESITE="Lax",
    SESSION_COOKIE_SECURE=_SECURE_COOKIE,
    PERMANENT_SESSION_LIFETIME=IDLE_SECONDS,
)
# DoS bugfix independent of Sites (SPEC-SITES-PANEL §9): no route had ANY
# body-size ceiling before this — Werkzeug buffers a form-encoded body into
# memory before a view function ever runs, so an unauthenticated multi-gigabyte
# POST to /login used to force a full buffer before credential checking even
# ran. Sized off SITES_MAX_UPLOAD_MB (the largest legitimate body any route
# expects) with headroom; POST /sites/upload's own `length > cap` check is the
# PRECISE enforcement point for that route — this is the blanket backstop for
# every other POST (login, catalog/install, confirm/<key>, backups/delete, ...).
app.config["MAX_CONTENT_LENGTH"] = (SITES_MAX_UPLOAD_MB + 16) * 1024 * 1024
# Trust X-Forwarded-* from Caddy (one hop only) so rate-limit + audit see the real
# client IP, not 127.0.0.1.
app.wsgi_app = ProxyFix(app.wsgi_app, x_for=1, x_proto=1, x_host=1)


# App-level CSP + security headers (defense in depth; Caddy also sets a CSP, but
# the loopback ssh -L path bypasses Caddy). 'unsafe-inline' covers the inline
# style attrs + the SSE <script>; connect-src 'self' allows the /events stream.
_CSP = ("default-src 'none'; script-src 'self' 'unsafe-inline'; "
        "style-src 'self' 'unsafe-inline'; img-src 'self' data:; "
        "connect-src 'self'; manifest-src 'self'; base-uri 'none'; "
        "form-action 'self'; frame-ancestors 'none'")


@app.after_request
def _security_headers(resp):
    resp.headers.setdefault("Content-Security-Policy", _CSP)
    resp.headers.setdefault("X-Content-Type-Options", "nosniff")
    resp.headers.setdefault("X-Frame-Options", "DENY")
    resp.headers.setdefault("Referrer-Policy", "no-referrer")
    return resp


def _load_env(path):
    d = {}
    try:
        with open(path) as f:
            for line in f:
                if "=" in line and not line.startswith("#"):
                    k, v = line.strip().split("=", 1)
                    d[k] = v
    except Exception:
        pass
    return d


# ---------- helpers ----------
def e(s):
    return html.escape(str(s), quote=True)


def log_audit(action, **extra):
    ua = ""
    try:
        ua = request.user_agent.string[:200] if request else ""
    except Exception:
        pass
    line = {
        "ts": time.strftime("%FT%TZ", time.gmtime()),
        "user": session.get("user", "<anon>"),
        "ip": request.remote_addr if request else None,
        "ua": ua,
        "action": action,
        **extra,
    }
    try:
        _folder(LOGS)
        with open(AUDIT_LOG, "a") as f:
            f.write(json.dumps(line) + "\n")
    except Exception:
        pass


def scrypt_hash(pw, salt):
    return hashlib.scrypt(pw.encode(), salt=salt, n=2 ** 14, r=8, p=1, dklen=32)


_KNOWN_HASH = {}


def _password_hash():
    """The stored password. If DATA_DIR is away, the one that was read last: the right password stays the right one."""
    try:
        with open(PASSWORD_FILE, "rb") as f:
            _KNOWN_HASH[PASSWORD_FILE] = f.read()
    except OSError:
        pass
    return _KNOWN_HASH.get(PASSWORD_FILE, b"")


def verify_password(pw):
    try:
        stored = _password_hash().decode().strip()
        salt_hex, hash_hex = stored.split(":", 1)
        salt = bytes.fromhex(salt_hex)
        return hmac.compare_digest(scrypt_hash(pw, salt).hex(), hash_hex)
    except Exception:
        return False


def new_csrf():
    if "csrf" not in session:
        session["csrf"] = secrets.token_urlsafe(32)
    return session["csrf"]


def csrf_ok():
    return (request.form.get("_csrf") and
            request.form.get("_csrf") == session.get("csrf"))


_FAILS = {}            # visitor or browser -> (count, last_ts); thread-safe via _FAILS_LOCK
_FAILS_LIFETIME = {}   # the same -> lifetime fail count (exponential backoff)
_FAILS_LOCK = threading.Lock()

# Persist _FAILS to disk so an adminweb restart doesn't reset the brute-force
# counter. Rewritten on every record_fail / clear_fail; trivially small.
_FAILS_FILE = os.path.join(STATE, "adminweb-fails.json")

def _save_fails_unlocked():
    """Persist current _FAILS / _FAILS_LIFETIME state. Caller holds _FAILS_LOCK.
    Best-effort: failures are logged, never raised."""
    try:
        _folder(os.path.dirname(_FAILS_FILE))
        tmp = _FAILS_FILE + ".tmp"
        with open(tmp, "w") as f:
            json.dump({
                "fails":    {k: list(v) for k, v in _FAILS.items()},
                "lifetime": _FAILS_LIFETIME,
            }, f)
        os.replace(tmp, _FAILS_FILE)
    except Exception as ex:
        print(f"[adminweb] _FAILS persist failed: {ex}", file=sys.stderr)

def _load_fails():
    """Restore _FAILS / _FAILS_LIFETIME from disk on boot. Best-effort."""
    try:
        if not os.path.exists(_FAILS_FILE):
            return
        with open(_FAILS_FILE) as f:
            d = json.load(f)
        with _FAILS_LOCK:
            _FAILS.update({k: tuple(v) for k, v in (d.get("fails") or {}).items()})
            _FAILS_LIFETIME.update(d.get("lifetime") or {})
    except Exception as ex:
        print(f"[adminweb] _FAILS load failed: {ex}", file=sys.stderr)

# Regenerate this nonce on every adminweb boot so any session minted by a prior
# process is invalidated immediately (the cookie still decrypts with the same
# SECRET_KEY, but won't carry the current BOOT_NONCE → redirect to /login).
BOOT_NONCE = secrets.token_hex(16)

# The session lives in the cookie, so a copy of the cookie would outlive a sign-out.
# The CSRF value names the session. A restart forgets this list, and ends every session.
_SIGNED_OUT = set()

# Up to 5 fails / 15 min, then exponential backoff per-IP on lifetime fails:
# 6th fail = 30 min lockout, 7th = 60 min, ... capped at 24h.
_BASE_LOCKOUT_S = 15 * 60
_MAX_LOCKOUT_S = 24 * 3600

# The only legitimate path to the panel is Caddy on loopback, or a header-less
# `ssh -L` tunnel which is ALSO loopback. ProxyFix(x_for=1) trusts the FIRST
# X-Forwarded-For hop by COUNT, not by proxy address, so anything that could reach
# the bind port WITHOUT traversing Caddy could supply a forged XFF to evade the
# per-IP lockout or frame a victim IP. ProxyFix stashes the real pre-rewrite socket
# peer in environ['werkzeug.proxy_fix.orig']; if that is not loopback,
# the request did NOT come through Caddy and its XFF is untrustworthy.
def _socket_peer():
    """The address that really connected, before ProxyFix replaced it."""
    env = request.environ
    orig = env.get("werkzeug.proxy_fix.orig") or {}
    return orig.get("REMOTE_ADDR") or env.get("REMOTE_ADDR") or "?"


def _socket_peer_trusted():
    return _socket_peer() in ("127.0.0.1", "::1")


def _lockout_ip():
    """The IP to key the brute-force lockout on. When the socket peer is loopback
    (the legit Caddy path) use the ProxyFix-resolved client IP. When it is NOT
    loopback (a direct-to-origin request with an attacker-controlled XFF), ignore
    the spoofable XFF and key on the real socket peer instead."""
    if _socket_peer_trusted():
        return _one_visitor(request.remote_addr or "?")
    return f"untrusted:{_one_visitor(_socket_peer())}"


def _visitor():
    """The same person for the audit log, with the whole address."""
    return (request.remote_addr or "?") if _socket_peer_trusted() else f"untrusted:{_socket_peer()}"


def _one_visitor(address):
    """An IPv4 address, or the /64 of an IPv6 address: a line never has less than that,
    and each of its devices picks new addresses in it as often as it likes."""
    try:
        a = ipaddress.ip_address(address)
    except ValueError:
        return address
    if a.version == 4 or a.ipv4_mapped:
        return str(a if a.version == 4 else a.ipv4_mapped)
    return a.exploded[:19] + "::/64"            # written out, so that a /48 is the same first 14 characters


# Many customers get a /56 or a whole /48, and could change the /64 after every five guesses. So the
# /48 has a limit as well. It is higher, one /64 can't fill it alone, and the wait doesn't grow,
# because other customers of the same provider can be in it.
_NET_MAX_FAILS = 20

def _fails_around(ip):
    """Wrong passwords from the /48 around this /64, and the time of the last one. Caller holds _FAILS_LOCK."""
    if not ip.endswith("::/64"):
        return 0, 0
    near = [f for k, f in _FAILS.items() if k.endswith("::/64") and k[:-9] == ip[:-9]]
    return sum(min(c, 5) for c, _ in near), max((t for _, t in near), default=0)


# A neighbour who goes on guessing would keep the owner out as well. A browser in which the right
# password was given once has a signed cookie, and the limit of the /48 doesn't count for it. Its own
# five wrong passwords do, so a stolen cookie helps nobody.
_KNOWN_COOKIE, _KNOWN_S = "known_browser", 365 * 24 * 3600
_KNOWN = URLSafeTimedSerializer(app.secret_key, salt="known-browser")

def _browser_key():
    """The name of this browser in _FAILS, or None if nobody has signed in with it since the password changed."""
    try:
        name, pw_id = _KNOWN.loads(request.cookies.get(_KNOWN_COOKIE, ""), max_age=_KNOWN_S)
    except (BadData, TypeError, ValueError):
        return None
    return f"browser:{name}" if pw_id == _password_id() else None

def _remember_browser(resp):
    resp.set_cookie(_KNOWN_COOKIE, _KNOWN.dumps([secrets.token_hex(8), _password_id()]), max_age=_KNOWN_S,
                    httponly=True, samesite="Lax", secure=_SECURE_COOKIE)
    return resp


def _lockout_s(count, lifetime):
    """Seconds to wait after the last failure: none for the first four, then
    15 minutes, doubling with each further failure up to 24 hours."""
    if count < 5:
        return 0
    return min(_MAX_LOCKOUT_S, _BASE_LOCKOUT_S * 2 ** min(max(0, lifetime - 5), 10))


def _may_try(key):
    with _FAILS_LOCK:
        c, t = _FAILS.get(key, (0, 0))
        lifetime = _FAILS_LIFETIME.get(key, 0)
    return time.time() - t >= _lockout_s(c, lifetime)

def _net_is_full(ip):
    with _FAILS_LOCK:
        around, last = _fails_around(ip)
    return around >= _NET_MAX_FAILS and time.time() - last < _BASE_LOCKOUT_S

def rate_limit_login(ip):
    if not _may_try(ip):
        return False
    if not _net_is_full(ip):
        return True
    browser = _browser_key()
    return bool(browser) and _may_try(browser)

def record_fail(ip):
    now = time.time()
    browser = _browser_key()
    with _FAILS_LOCK:
        # Forget addresses that have been quiet for longer than any lockout lasts.
        for old in [k for k, (_, t) in _FAILS.items() if now - t > _MAX_LOCKOUT_S]:
            _FAILS.pop(old, None)
            _FAILS_LIFETIME.pop(old, None)
        for key in filter(None, (ip, browser)):
            c, _ = _FAILS.get(key, (0, 0))
            _FAILS[key] = (c + 1, now)
            _FAILS_LIFETIME[key] = _FAILS_LIFETIME.get(key, 0) + 1
        _save_fails_unlocked()

def clear_fail(ip):
    browser = _browser_key()
    with _FAILS_LOCK:
        for key in (ip, browser):
            _FAILS.pop(key, None)
            _FAILS_LIFETIME.pop(key, None)
        _save_fails_unlocked()


_TRY_LOCK = threading.Lock()

def try_password(ip, pw):
    """Is it the right password? None: this visitor has to wait. It counts as a wrong one before it is looked at,
    otherwise guesses sent at the same moment would all be let in at the same count."""
    with _TRY_LOCK:
        if not rate_limit_login(ip):
            return None
        record_fail(ip)
    if not verify_password(pw):
        return False
    clear_fail(ip)
    return True


def confirm_password(pw):
    """For the password questions of a signed-in page, with the lockout of /login:
    whoever got hold of a session could otherwise guess without a limit."""
    right = try_password(_lockout_ip(), pw)
    if right is None:
        log_audit("password-question", ok=False, reason="ratelimit")
        abort(make_response(_err_page(429, "too many wrong passwords", "Nothing was done. Try again later: "
                                      "the wait is 15 minutes and doubles with each further wrong password.")))
    return right


def _password_id():
    """Changes whenever the admin password does. Kept in each session, so rotating
    the password signs out every other session."""
    stored = _password_hash()
    return hashlib.sha256(stored).hexdigest()[:16] if stored else ""


def _signed_in():
    """Not only a cookie that once was good: it ends with a sign-out, a new password and a restart."""
    return bool(session.get("auth") and session.get("boot_nonce") == BOOT_NONCE
                and session.get("pw_id") == _password_id() and session.get("csrf") not in _SIGNED_OUT)


def login_required(f):
    @wraps(f)
    def inner(*a, **kw):
        if not _signed_in():
            if session.get("auth"):
                session.clear()
            return redirect(url_for("login"))
        return f(*a, **kw)
    return inner


def run_script(key, timeout=600):
    spec = SCRIPTS_OK.get(key)
    if not spec: return -1, "not allowed"
    cmd = ["bash", os.path.join(SCRIPTS, spec["argv"][0])] + spec["argv"][1:]
    try:
        p = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
        return p.returncode, p.stdout + p.stderr
    except subprocess.TimeoutExpired:
        return -1, f"timed out after {timeout}s"
    except Exception as ex:
        return -2, str(ex)


def _script_present(key):
    """False after a partial update; such an action is not offered."""
    return key in SCRIPTS_OK and os.path.isfile(os.path.join(SCRIPTS, SCRIPTS_OK[key]["argv"][0]))


def _async_log(script):
    """The log of everything that is started from here. The scripts write no times, so the line before each one says when."""
    try:
        _folder(LOGS)
    except FileNotFoundError:                               # then the script itself refuses
        return open(os.devnull, "ab", buffering=0)
    f = open(os.path.join(LOGS, "adminweb-async.log"), "ab", buffering=0)
    f.write(f"[{time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime())}] started: {script}\n".encode())
    return f


def run_script_detached(key):
    """Launch a long-running ("async") script detached from this gunicorn worker,
    so it survives the worker timeout (and, for restart-adminweb, the worker being
    killed). Output goes to logs/adminweb-async.log. Returns (ok, logname)."""
    spec = SCRIPTS_OK.get(key)
    if not spec:
        return False, ""
    argv0 = spec["argv"][0]
    logname = os.path.basename(argv0)
    logname = logname[:-3] + ".log" if logname.endswith(".sh") else logname + ".log"
    cmd = ["bash", os.path.join(SCRIPTS, argv0)] + spec["argv"][1:]
    try:
        with _async_log(argv0) as lf:
            subprocess.Popen(
                cmd, stdin=subprocess.DEVNULL, stdout=lf, stderr=lf,
                start_new_session=True, close_fds=True,
            )
        return True, logname
    except Exception:
        return False, logname


def read_file(path, default=""):
    try:
        with open(path) as f: return f.read()
    except Exception: return default


# ---------- secret redaction (served-log defense-in-depth) ----------
# The app-catalog runs install scripts detached; their combined stdout/stderr lands in
# the SHARED logs/adminweb-async.log, and those scripts load_env the FULL .env — so a
# script that echoes a secret (or errors with one in the message) could otherwise leak
# it through /logs. redact_secrets() is applied to EVERY served log (single chokepoint):
# it exact-matches the secret VALUES the panel can see (its own env + the .env file),
# then pattern-redacts common token shapes. Over-redaction is preferred to a leak.
_SECRET_NAME_RE = re.compile(
    r"(?i)(token|secret|password|passwd|api[_-]?key|access[_-]?key|authkey|"
    r"priv(?:ate)?[_-]?key|credential|tunnel)")
# What stands next to the secrets in their files and is none: masked, it would take the owner's domain out of every log.
_NO_SECRET_RE = re.compile(r"(?:^|_)(?:SERVER_NAME|ADMIN_USER|ADMIN_MXID|MATRIX_HS)$")
# Begins with the word itself, not with what may stand before it (ADMIN_TOKEN): looking for that
# at each letter took 19 s for one address of 16,000 letters in a log, and the panel stood still.
_REDACT_ASSIGN_RE = re.compile(
    r"(?i)((?:TOKEN|SECRET|PASSWORD|PASSWD|API[_-]?KEY|ACCESS[_-]?KEY|"
    r"AUTHKEY|PRIVATE[_-]?KEY|CREDENTIAL))"
    r"(\s*[=:]\s*)(\S+)")
_REDACT_LITERAL_RES = [
    re.compile(r"tskey-[A-Za-z0-9_-]{6,}"),                 # Tailscale auth keys
    re.compile(r"(?i)\bBearer\s+[A-Za-z0-9._~+/=-]{8,}"),   # bearer tokens
]
# https://name:password@host. Up to the last @ before the path, for a password that has one itself.
_REDACT_ADDRESS_RE = re.compile(r'(://)[^/\s:@"]*:[^/\s"]*@')


def _scan_env_file(path, vals, name_filtered):
    """Add secret-looking values from a KEY=VALUE file to `vals`. When name_filtered is
    True only values whose KEY matches _SECRET_NAME_RE are added (the file mixes secret
    and non-secret config); when False EVERY value len>=6 is added (a dedicated 0600
    secrets file holds nothing but secrets, so over-redact)."""
    try:
        with open(path, errors="replace") as f:
            for ln in f:
                ln = ln.strip()
                if not ln or ln.startswith("#") or "=" not in ln:
                    continue
                k, v = ln.split("=", 1)
                v = v.strip().strip('"').strip("'")
                if v and len(v) >= 6 and (_SECRET_NAME_RE.search(k) if name_filtered else not _NO_SECRET_RE.search(k.strip())):
                    vals.add(v)
    except OSError:
        pass


def _secret_values():
    """Literal secret VALUES the panel can see, returned longest-first for clean
    substring replacement. Sources, in order:
      1. the panel's own environment + the main .env (the detached install scripts
         load_env it, so its values are exactly what could leak into the shared async
         log) — filtered by secret-ish KEY name, as both hold non-secret config too;
      2. the 0600 sibling secret files under SECRETS/ (offsite.env, mail-relay.env,
         mail-r2.env, alert-matrix.env, admin-credentials.env, dufs.env, …). These hold
         the S3/R2/SMTP/Matrix creds the backup + install scripts source but that never
         reach the panel's env NOR the main .env, so a value match was previously
         impossible — every value in them is a secret, so redact unconditionally."""
    vals = set()
    for k, v in os.environ.items():
        if v and len(v) >= 6 and _SECRET_NAME_RE.search(k):
            vals.add(v)
    _scan_env_file(ENV_FILE, vals, name_filtered=True)
    try:
        for fn in sorted(os.listdir(SECRETS)):
            if fn.endswith(".env"):
                _scan_env_file(os.path.join(SECRETS, fn), vals, name_filtered=False)
    except OSError:
        pass
    vals |= {json.dumps(v, ensure_ascii=a)[1:-1] for v in vals for a in (True, False)}         # as they stand in a line of JSON
    return sorted(vals, key=len, reverse=True)


def redact_secrets(text, vals=None):
    """Scrub secret values from `text` before it is served. Never raises. Somebody with many texts looks up the values once."""
    if not text:
        return text
    try:
        for v in _secret_values() if vals is None else vals:
            if v in text:
                text = text.replace(v, "***REDACTED***")
        text = _REDACT_ASSIGN_RE.sub(lambda m: m.group(1) + m.group(2) + "***REDACTED***", text)
        for rx in _REDACT_LITERAL_RES:
            text = rx.sub("***REDACTED***", text)
        text = _REDACT_ADDRESS_RE.sub(r"\1***REDACTED***@", text)
    except Exception:
        return "[redaction error — log withheld]"
    return text


def env_set(key, value):
    """Set KEY=value in the canonical .env, atomically, 0600. KEY is restricted to the
    ENABLE_* flag namespace (defense: the only thing the catalog ever writes) and VALUE
    is forced to a literal true/false — so nothing operator/request-derived reaches the
    file as a key or an arbitrary value. Returns True on success."""
    if not re.fullmatch(r"ENABLE_[A-Z0-9_]+", key or ""):
        return False
    value = "true" if str(value).lower() in ("1", "true", "yes", "on") else "false"
    try:
        try:
            with open(ENV_FILE, errors="replace") as f:
                lines = f.readlines()
        except FileNotFoundError:
            lines = []
        out, found = [], False
        for ln in lines:
            stripped = ln.lstrip()
            if stripped.split("=", 1)[0].strip() == key and "=" in stripped:
                out.append(f"{key}={value}\n")
                found = True
            else:
                out.append(ln if ln.endswith("\n") else ln + "\n")
        if not found:
            out.append(f"{key}={value}\n")
        fd = os.open(ENV_FILE + ".tmp", os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w") as f:
            f.writelines(out)
        os.replace(ENV_FILE + ".tmp", ENV_FILE)
        try: os.chmod(ENV_FILE, 0o600)
        except OSError: pass
        return True
    except Exception as ex:
        app.logger.warning("env_set failed: %s", ex)
        return False


def human_bytes(n):
    for u in ("B", "KB", "MB", "GB", "TB"):
        if n < 1024: return f"{n:.1f} {u}"
        n /= 1024
    return f"{n:.1f} PB"


def human_seconds(s):
    s = int(s)
    d, s = divmod(s, 86400)
    h, s = divmod(s, 3600)
    m, _ = divmod(s, 60)
    parts = []
    if d: parts.append(f"{d}d")
    if h: parts.append(f"{h}h")
    parts.append(f"{m}m")
    return " ".join(parts)


# ---------- sysinfo ----------
# Android (SELinux) denies the app domain several /proc & /sys files. The
# sysinfo(2) syscall gives uptime + load without /proc; everything else here
# degrades gracefully to "?" / None when a file is unreadable.
def _sysinfo():
    """(uptime_seconds, (load1, load5, load15)) via the sysinfo(2) syscall. None on
    failure."""
    try:
        import ctypes, struct
        buf = ctypes.create_string_buffer(128)
        libc = ctypes.CDLL(None, use_errno=True)
        if libc.sysinfo(buf) != 0:
            return None
        up, l1, l2, l3 = struct.unpack_from("=q3Q", buf.raw, 0)
        return up, (l1 / 65536.0, l2 / 65536.0, l3 / 65536.0)
    except Exception:
        return None

# ---------- optional privileged shell via Shizuku (rish) ----------
# Android (SELinux) denies the app domain (Termux) some /proc & /sys files —
# notably /proc/net/dev. If you run Shizuku and install its `rish` shell-uid
# bridge at ~/.shizuku/rish, the panel can read those files as shell uid (2000).
# This is OPTIONAL and entirely best-effort: without Shizuku (the default) every
# call here returns None and the panel falls back / shows an honest note. The
# Shizuku service also stops on reboot, so callers MUST handle None. See docs/ADMIN.md.
RISH = os.path.expanduser("~/.shizuku/rish")
_RISH_PRESENT = os.path.exists(RISH)

def rish(cmd, timeout=8):
    """Run cmd as shell uid (2000) via the Shizuku rish bridge. Returns stdout, or
    None when rish is missing / the Shizuku service is down / on any error."""
    if not _RISH_PRESENT:
        return None
    try:
        p = subprocess.run(["sh", RISH], input=cmd + "\n",
                            capture_output=True, text=True, timeout=timeout)
        if "Server is not running" in (p.stdout + p.stderr):
            return None
        return p.stdout or None
    except Exception:
        return None

_NET_PREV = {}      # iface -> (rx_bytes, tx_bytes, monotonic_ts) — for throughput rate
_NET_SOURCE = None  # "proc" | "rish" | None — how the last _gather_net() read net/dev

def _read_net_dev():
    """Return (raw /proc/net/dev text, source) where source is 'proc' or 'rish', or
    (None, None). Tries a direct read first (works where the OS allows it), then
    falls back to the OPTIONAL Shizuku rish bridge (shell uid) when the app domain
    is denied. Without Shizuku the fallback is a no-op and this returns (None, None)."""
    try:
        with open("/proc/net/dev") as f:
            raw = f.read()
        if raw:
            return raw, "proc"
    except Exception:
        pass
    raw = rish("cat /proc/net/dev", timeout=5)   # optional; None without Shizuku
    if raw:
        return raw, "rish"
    return None, None

def _gather_net():
    """Per-iface RX/TX bytes + live throughput from /proc/net/dev — read directly, or
    via the optional Shizuku (rish) bridge when the OS blocks it for the app domain.
    Returns None when neither works (the UI then shows an honest 'restricted' note);
    the source ('proc'/'rish'/None) is recorded in _NET_SOURCE for a status pill."""
    global _NET_SOURCE
    raw, _NET_SOURCE = _read_net_dev()
    if not raw:
        return None
    now = time.monotonic()
    out = []
    for line in raw.splitlines()[2:]:
        if ":" not in line:
            continue
        iface, rest = line.split(":", 1)
        iface = iface.strip()
        parts = rest.split()
        if iface == "lo" or len(parts) < 9:
            continue
        try:
            rx, tx = int(parts[0]), int(parts[8])
        except ValueError:
            continue
        if rx == 0 and tx == 0:
            continue
        rrx = rtx = None
        prev = _NET_PREV.get(iface)
        if prev and now - prev[2] > 0.5:
            dt = now - prev[2]
            rrx = max(0.0, (rx - prev[0]) / dt)
            rtx = max(0.0, (tx - prev[1]) / dt)
        _NET_PREV[iface] = (rx, tx, now)
        out.append({"iface": iface, "rx": rx, "tx": tx, "rate_rx": rrx, "rate_tx": rtx})
    out.sort(key=lambda n: -(n["rx"] + n["tx"]))
    return out[:5]


# ---------- health probing ----------
# Loopback HTTP probes hit Caddy on ${CADDY_BIND}:${CADDY_PORT} (plain HTTP — TLS
# terminates at the Cloudflare edge) with an explicit Host header. This exercises
# Caddy + the upstream while bypassing the public edge. Built from the enabled
# apps so a disabled app is never a false failure.
def _build_http_probes():
    probes = [
        {"name": "conduwuit (local)", "service": "matrix", "host": "127.0.0.1:8448",
         "path": "/_matrix/client/versions", "expect": 200, "scheme": "http"},
        {"name": "matrix via caddy", "service": "caddy", "host": f"chat.{DOMAIN}",
         "path": "/_matrix/client/versions", "expect": 200, "scheme": "loopback"},
        {"name": "admin panel", "service": "adminweb", "host": f"127.0.0.1:{BIND_PORT}",
         "path": "/login", "expect": 200, "scheme": "http"},
    ]
    if ENABLE["auth-gw"]:
        probes.append({"name": "auth-gw", "service": "auth-gw", "host": f"127.0.0.1:{AUTHGW_PORT}",
                       "path": "/authgw/health", "expect": 200, "scheme": "http"})
    if ENABLE["linkding"]:
        probes.append({"name": "linkding /health", "service": "linkding", "host": f"links.{DOMAIN}",
                       "path": "/health", "expect": 200, "scheme": "loopback"})
    if ENABLE["pingvin"]:
        probes.append({"name": "pingvin /api/health", "service": "pingvin", "host": f"share.{DOMAIN}",
                       "path": "/api/health", "expect": 200, "scheme": "loopback"})
    if ENABLE["vaultwarden"]:
        # /alive is an unauthenticated liveness endpoint (returns a timestamp).
        probes.append({"name": "vaultwarden /alive", "service": "vaultwarden", "host": f"vault.{DOMAIN}",
                       "path": "/alive", "expect": 200, "scheme": "loopback"})
    if ENABLE["navidrome"]:
        # /ping is an unauthenticated heartbeat (chi middleware.Heartbeat) → 200.
        probes.append({"name": "navidrome /ping", "service": "navidrome", "host": f"music.{DOMAIN}",
                       "path": "/ping", "expect": 200, "scheme": "loopback"})
    if ENABLE["kavita"]:
        # /api/health is [AllowAnonymous] → 200 "Ok".
        probes.append({"name": "kavita /api/health", "service": "kavita", "host": f"books.{DOMAIN}",
                       "path": "/api/health", "expect": 200, "scheme": "loopback"})
    if ENABLE["audiobookshelf"]:
        # /healthcheck is an unauthenticated 200 liveness endpoint.
        probes.append({"name": "audiobookshelf /healthcheck", "service": "audiobookshelf", "host": f"audiobooks.{DOMAIN}",
                       "path": "/healthcheck", "expect": 200, "scheme": "loopback"})
    if ENABLE["forgejo"]:
        # /api/healthz is an unauthenticated 200 liveness endpoint (Forgejo 15.x).
        probes.append({"name": "forgejo /api/healthz", "service": "forgejo", "host": f"git.{DOMAIN}",
                       "path": "/api/healthz", "expect": 200, "scheme": "loopback"})
    if ENABLE["adguard"]:
        # The sign-in page; /control/status answers 401 without a sign-in.
        probes.append({"name": "adguard /login.html", "service": "adguard", "host": f"dns.{DOMAIN}",
                       "path": "/login.html", "expect": 200, "scheme": "loopback"})
    # NB: Tailscale + proxy-routes are intentionally NOT HTTP-probed — Tailscale has no
    # public hostname (tailnet only; its liveness is the tailscaled process-check), and
    # proxy-routes runs no process at all (it only generates Caddy vhosts).
    # NB: Radicale is intentionally NOT HTTP-probed here — GET / returns a 302
    # (root → /.well-known/caldav) and the probe opener follows redirects, so there
    # is no single stable status to assert. Its liveness is covered by the process
    # check in _build_health_procs (same approach as memos/vikunja).
    return probes

# Process aliveness — pgrep -f patterns. Built from the enabled apps. Patterns
# match each service's real process argv (cross-checked against the install
# scripts' supervise/exec lines).
def _build_health_procs():
    procs = [
        {"name": "matrix",      "pattern": "/opt/conduwuit/conduwuit"},
        {"name": "caddy",       "pattern": "caddy run"},
        {"name": "cloudflared", "pattern": "cloudflared.*tunnel"},
        {"name": "adminweb",    "pattern": "gunicorn.*app:app"},
    ]
    if ENABLE["auth-gw"]:
        procs.append({"name": "auth-gw", "pattern": "matrix-auth-gw\\.py"})
    if ENABLE["linkding"]:
        procs.append({"name": "linkding",       "pattern": "gunicorn.*bookmarks\\.wsgi"})
        procs.append({"name": "linkding-tasks", "pattern": "run_huey"})
    if ENABLE["pingvin"]:
        procs.append({"name": "pingvin", "pattern": "dist/src/main"})
    if ENABLE["freshrss"]:
        procs.append({"name": "freshrss", "pattern": "freshrss/php-fpm.conf"})
        procs.append({"name": "freshrss-refresh", "pattern": "run-refresh\\.sh"})
    if ENABLE["searxng"]:
        procs.append({"name": "searxng", "pattern": "searxng/uwsgi.ini"})
    if ENABLE["memos"]:
        procs.append({"name": "memos", "pattern": "/opt/memos/memos"})
    if ENABLE["vikunja"]:
        procs.append({"name": "vikunja", "pattern": "/opt/vikunja/run.sh"})
    if ENABLE["gatus"]:
        procs.append({"name": "gatus", "pattern": "/opt/gatus"})
    if ENABLE["wallabag"]:
        procs.append({"name": "wallabag", "pattern": "wallabag/php-fpm.conf"})
    if ENABLE["radicale"]:
        procs.append({"name": "radicale", "pattern": "/opt/radicale/venv/bin/radicale"})
    if ENABLE["trilium"]:
        procs.append({"name": "trilium", "pattern": "/opt/trilium/main\\.mjs"})
    if ENABLE["vaultwarden"]:
        procs.append({"name": "vaultwarden", "pattern": "vaultwarden/run.sh"})
    if ENABLE["dufs"]:
        procs.append({"name": "dufs", "pattern": "/opt/dufs/dufs"})
    if ENABLE["filebrowser"]:
        procs.append({"name": "filebrowser", "pattern": "/opt/filebrowser/filebrowser"})
    if ENABLE["syncthing"]:
        # supervised as `proot-distro … -- /usr/local/bin/syncthing serve …`; pgrep -f
        # matches the in-userland binary path (GUI is loopback-only, so no HTTP probe).
        procs.append({"name": "syncthing", "pattern": "/usr/local/bin/syncthing serve"})
    if ENABLE["navidrome"]:
        procs.append({"name": "navidrome", "pattern": "/opt/navidrome/navidrome"})
    if ENABLE["kavita"]:
        procs.append({"name": "kavita", "pattern": "/opt/Kavita/run.sh"})
    if ENABLE["audiobookshelf"]:
        # matches the proot-distro launcher argv (`bash …/run.sh`), as pgrep -f sees it
        procs.append({"name": "audiobookshelf", "pattern": "audiobookshelf/run.sh"})
    if ENABLE["forgejo"]:
        procs.append({"name": "forgejo", "pattern": "/opt/forgejo/run.sh"})
    if ENABLE["adguard"]:
        procs.append({"name": "adguard", "pattern": "/opt/adguard/AdGuardHome"})
    if ENABLE["tailscale"]:
        procs.append({"name": "tailscaled", "pattern": "/opt/tailscale/tailscaled"})
    if ENABLE["backup-daemon"]:
        procs.append({"name": "backup-daemon", "pattern": "ops/backup-daemon.sh"})
    if ENABLE["honeypot"]:
        procs.append({"name": "honeypot-watcher", "pattern": "honeypot-watcher\\.py"})
    if ENABLE["user-filter"]:
        procs.append({"name": "user-filter", "pattern": "user-filter\\.py"})
    if ENABLE["media-filter"]:
        procs.append({"name": "media-filter", "pattern": "media-filter\\.py"})
    if ENABLE["cloud-bots"]:
        # One collective row for all cloud bots: per-bot identity lives only in the
        # sourced 0600 env (off-argv), so the python child cmdline carries only the
        # module path. Restart individual bots from the shell (ops/restart.sh
        # cloud-bot-<name>) — their names are dynamic, so there is no static button.
        procs.append({"name": "cloud-bots", "pattern": "cloud_chatbot\\.py"})
    if ENABLE["exobot"]:
        # The bot launcher exec's `python3 .../exobot.py` (host-native). The
        # optional UI is supervised as `proot-distro ... bash .../run-ui.sh` and
        # its lazy-start waker as `python3 .../exobot-waker.py`. Restart from the
        # shell (ops/restart.sh exobot|exobot-ui|exobot-waker).
        procs.append({"name": "exobot", "pattern": "exobot\\.py"})
        if ENABLE["exobot-ui"]:
            procs.append({"name": "exobot-ui", "pattern": "run-ui\\.sh"})
            procs.append({"name": "exobot-waker", "pattern": "exobot-waker\\.py"})
    if ENABLE["stickers"]:
        procs.append({"name": "sticker-backend", "pattern": "sticker-backend\\.py"})
        # The DM-import bot only runs when its creds are set, so only health-check
        # it then (else it would always read DOWN).
        if os.environ.get("STICKER_BOT_TOKEN", "").strip():
            procs.append({"name": "sticker-importer", "pattern": "importer-bot\\.py"})
    if ENABLE["adminbot"]:
        procs.append({"name": "adminbot", "pattern": "adminbot/bot\\.py"})
    if ENABLE["email"]:
        # Maddy (run-maddy.sh exec's `./maddy run` in proot), the native R2 drain
        # (run-drain.sh exec's python3 mail-drain.py), and the SnappyMail php-fpm
        # pool. Restart from the shell (ops/restart.sh maddy|mail-drain|snappymail-fpm).
        procs.append({"name": "maddy", "pattern": "maddy run"})
        procs.append({"name": "mail-drain", "pattern": "mail-drain\\.py"})
        procs.append({"name": "snappymail-fpm", "pattern": "snappymail/php-fpm.conf"})
    if ENABLE["metrics"]:
        procs.append({"name": "metrics-sampler", "pattern": "metrics-sampler\\.py"})
    if ENABLE["mcp"] and _switch("MCP_TRANSPORT", "stdio") in ("http", "both"):
        # Only the HTTP transport is a supervised long-running service; stdio mode
        # is spawned on demand by the client over SSH (nothing to supervise). The
        # HTTP launcher (run-mcp-http.sh, from steps/87-install-mcp.sh) is
        # supervised as `bash run-mcp-http.sh`, which exec's the venv python on the
        # server script — so the child cmdline carries `pocket-mcp.py`. Restart
        # from the shell (ops/restart.sh mcp).
        procs.append({"name": "mcp", "pattern": "pocket-mcp\\.py"})
    if ENABLE["assistant"]:
        procs.append({"name": "assistant", "pattern": "pocket-assistant\\.py"})
    return procs

refresh_switches()


@app.before_request
def _refresh_switches():
    refresh_switches()


# Each request takes one of the four threads until its body has arrived. Four visitors who sent
# a form one byte at a time stopped the panel for as long as they liked. So the bodies of people
# who aren't signed in are read here, before anything else: at most two at once, where a third
# one ends the one that has been at it longest, and each with a limit of time and size.
_BODY_AT_ONCE, _BODY_MAX_S = 2, 20
_BODY_READERS = []                   # what ends each of them, the oldest first
_BODY_LOCK = threading.Lock()
# Forgejo's push message names every changed file, those of the last commit twice: 2 MB are about
# 14,000 files. Forgejo shows a refused one (413) under "Recent deliveries", and the next smaller
# push deploys everything, because a deploy takes the whole newest commit.
_WEBHOOK_MAX_BODY = 2 * 1024 * 1024


def _largest_body():
    """What a stranger may send to this address, in bytes. 0: nothing there wants to hear anything."""
    if request.endpoint == "sites_webhook_forgejo":
        return _WEBHOOK_MAX_BODY if ENABLE.get("sites") and ENABLE.get("sites-webhooks") else 0
    if request.endpoint == "sites_forms_submit":
        return SITES_FORMS_MAX_BODY_KB * 1024 if ENABLE.get("sites") and ENABLE.get("sites-forms") else 0
    return 64 * 1024                 # the sign-in; the other pages only say "sign in first"


@app.before_request
def _read_body_of_a_stranger():
    sock = request.environ.get("gunicorn.socket")
    if sock is None or _signed_in() or not (request.content_length or request.headers.get("Transfer-Encoding")):
        return
    cap = _largest_body()

    def give_up():
        try:
            sock.shutdown(socket.SHUT_RD)            # whoever reads from it gets the end at once
        except OSError:
            pass

    if not cap or (request.content_length or 0) > cap:
        give_up()
        abort(413 if cap else 404)
    with _BODY_LOCK:
        if len(_BODY_READERS) >= _BODY_AT_ONCE:
            _BODY_READERS.pop(0)()
        _BODY_READERS.append(give_up)
    timer = threading.Timer(_BODY_MAX_S, give_up)
    timer.daemon = True
    timer.start()
    try:
        body = request.environ["wsgi.input"].read(cap + 1)
    except Exception:
        body = None
    finally:
        timer.cancel()
        with _BODY_LOCK:
            if give_up in _BODY_READERS:
                _BODY_READERS.remove(give_up)
    if body is None or len(body) < (request.content_length or 0):
        abort(408)
    if len(body) > cap:
        give_up()
        abort(413)
    request.environ["wsgi.input"] = io.BytesIO(body)


def _probe_http(probe, timeout=5):
    """Returns dict with code, latency_ms, ok bool, error str."""
    import urllib.request, urllib.error
    if probe["scheme"] == "loopback":
        # Caddy is plain HTTP on loopback (TLS terminates at the CF edge); send
        # http:// with the public hostname in the Host header.
        url = f"http://{CADDY_BIND}:{CADDY_PORT}{probe['path']}"
        host_header = probe["host"]
    else:
        url = f"http://{probe['host']}{probe['path']}"
        host_header = probe["host"]
    req = urllib.request.Request(
        url, method="GET",
        headers={"Host": host_header, "User-Agent": "pocket-homeserver-admin-health/1"})
    # A 30x to a login page proves the vhost AND its gate are live; urlopen would
    # FOLLOW it and report the login page's 200. A no-follow opener surfaces the
    # 30x as an HTTPError whose code we read as-is.
    opener = getattr(_probe_http, "_opener", None)
    if opener is None:
        class _NoFollow(urllib.request.HTTPRedirectHandler):
            def redirect_request(self, *a, **k):
                return None
        opener = urllib.request.build_opener(_NoFollow)
        _probe_http._opener = opener
    t0 = time.time()
    unknown = False
    try:
        with opener.open(req, timeout=timeout) as r:
            code = r.status
            # Caddy answers a host it has no page for with an empty 200. The project's
            # own vhosts all remove the Server header.
            unknown = (probe["scheme"] == "loopback" and r.headers.get("Server") == "Caddy"
                       and not r.read(1))
    except urllib.error.HTTPError as ex:
        code = ex.code
    except Exception as ex:
        return {"code": 0, "latency_ms": int((time.time()-t0)*1000),
                "ok": False, "error": str(ex)[:80]}
    latency = int((time.time() - t0) * 1000)
    if unknown:
        return {"code": code, "latency_ms": latency, "ok": False,
                "error": "Caddy doesn't know this address yet: restart caddy"}
    ok = (code == probe["expect"])
    return {"code": code, "latency_ms": latency, "ok": ok, "error": ""}


_LOOK = threading.local()


@contextmanager
def _one_look():
    """Inside, every _proc_alive() answers from one walk over /proc: a page asks about up to 40 services."""
    _LOOK.procs = _processes()
    try:
        yield
    finally:
        _LOOK.procs = None


def _processes():
    """{pid: argv} of every process that has a command line."""
    found = {int(pid): _argv(pid) for pid in _listdir("/proc") if pid.isdigit()}
    return {pid: argv for pid, argv in found.items() if argv}


def _argv(pid):
    try:
        with open(f"/proc/{pid}/cmdline", "rb") as f:
            return f.read().rstrip(b"\0").split(b"\0")
    except OSError:
        return []


def _parent(pid):
    try:
        with open(f"/proc/{pid}/stat", "rb") as f:
            return int(f.read().rsplit(b")", 1)[1].split()[1])
    except (OSError, IndexError, ValueError):
        return 0


def _proc_alive(pattern):
    """Returns (alive_bool, pid_int_or_0). The pattern also finds the supervisor
    (`bash -c ... _sv NAME ...` in scripts/lib/common.sh), because its command line
    holds the launch command. That one lives on while the app is down."""
    try:
        want, procs = re.compile(pattern.encode()), getattr(_LOOK, "procs", None) or _processes()
        supervisors = set()
        for pid, argv in procs.items():
            if want.search(b" ".join(argv)):
                if argv[3:4] != [b"_sv"]:
                    return (True, pid)
                supervisors.add(pid)
        # The app may have replaced its command line. Its supervisor runs either the
        # app or, between two attempts, `sleep`.
        for pid, argv in procs.items() if supervisors else ():
            if argv[0] != b"sleep" and argv[3:4] != [b"_sv"] and _parent(pid) in supervisors:
                return (True, pid)
    except Exception:
        pass
    return (False, 0)


# cloudflared answers /ready on a local port with its number of live connections to
# Cloudflare. It logs that port when it starts and tries these first. Its log says
# when a connection was made, but not reliably whether it is still there.
TUNNEL_METRICS_PORTS = (20241, 20242, 20243, 20244, 20245)
_TUNNEL_PLACE_RE = re.compile(rb"Registered tunnel connection connIndex=(\d+)[^\n]*? location=(\w+)")
_TUNNEL_PORT_RE = re.compile(rb"Starting metrics server on \S*:(\d+)/metrics")


def _tunnel_connections():
    """Live connections to Cloudflare, or None if cloudflared doesn't say."""
    try:
        with open(os.path.join(LOGS, "cloudflared.log"), "rb") as f:
            f.seek(max(0, os.fstat(f.fileno()).st_size - 512 * 1024))
            ports = [int(p) for p in _TUNNEL_PORT_RE.findall(f.read())[-1:]]
    except OSError:
        ports = []
    for port in dict.fromkeys(ports + list(TUNNEL_METRICS_PORTS)):
        conn = http.client.HTTPConnection("127.0.0.1", port, timeout=2)
        try:
            conn.request("GET", "/ready")
            return int(json.loads(conn.getresponse().read(4096))["readyConnections"])
        except (OSError, http.client.HTTPException, ValueError, KeyError, TypeError):
            continue
        finally:
            conn.close()
    return None


def _tunnel_places():
    """The Cloudflare locations of the connections since cloudflared started, from its log."""
    try:
        with open(os.path.join(LOGS, "cloudflared.log"), "rb") as f:
            f.seek(max(0, os.fstat(f.fileno()).st_size - 512 * 1024))
            tail = f.read().rsplit(b"Starting metrics server on ", 1)[-1]
    except OSError:
        return []
    return sorted(set(place.decode() for place in dict(_TUNNEL_PLACE_RE.findall(tail)).values()))


def tunnel_status():
    """(up, note). A connection to Cloudflare doesn't prove that the public address works."""
    n = _tunnel_connections()
    if n:
        return True, f"connected to Cloudflare, {n} connection{'s' if n > 1 else ''}"
    if n == 0:
        return False, "running, but not connected to Cloudflare"
    if _proc_alive("cloudflared.*tunnel")[0]:
        return False, "running, but it doesn't say whether it is connected"
    return False, "not running"


def _never_started(name):
    """True until the supervisor has started this app once and recorded its command."""
    if name in ("matrix", "caddy", "cloudflared", "adminweb"):
        return False                    # the core is always meant to run
    if name == "cloud-bots":
        return not any(f.startswith("cloud-bot-") and f.endswith(".cmd") for f in _listdir(STATE))
    return not os.path.exists(os.path.join(STATE, f"{name}.cmd"))


def _listdir(path):
    try:
        return os.listdir(path)
    except OSError:
        return []


def _port_open(port):
    try:
        with socket.create_connection(("127.0.0.1", port), timeout=1):
            return True
    except OSError:
        return False


def panic_mode():
    """"soft" or "hard" while a panic stop holds, else "". Recorded by scripts/ops/panic-*.sh. An empty file is a soft one,
    as in scripts/lib/common.sh: the card was full when it was written. One that was made without DATA_DIR is recorded on
    the phone's own storage. The harder of the two holds."""
    modes = [read_file(path).strip() or "soft" for path in (os.path.join(STATE, "panic"), os.path.expanduser("~/.pocket/panic-without-data-dir/panic")) if os.path.exists(path)]
    return "hard" if "hard" in modes else modes[0] if modes else ""


def _stopped_by_panic(name, mode=None):
    """Same rule as may_start in scripts/start-stack.sh."""
    mode = panic_mode() if mode is None else mode
    return (mode == "soft" and name == "cloudflared") or (mode == "hard" and name != "adminweb")


def _panic_banner():
    mode = panic_mode()
    if not mode:
        return ""
    what = ("Everything except this panel was stopped on purpose: chat, websites, apps and the Cloudflare Tunnel."
            if mode == "hard" else
            "The Cloudflare Tunnel was stopped on purpose, so your public addresses don't work. "
            "Everything else keeps running.")
    return (f'<div class="flash warn"><strong>A {e(mode)} panic is active.</strong> {what} It stays that way, '
            'also after a reboot, until you <a href="/confirm/end-panic">end the panic</a> or run '
            '<code>scripts/start-stack.sh</code> in Termux.</div>')


def _degraded_marker(name):
    """If the supervisor has flagged this service as crash-looping, return the
    marker text (service/rc/fails/since); else None. Written by supervise() in
    scripts/lib/common.sh after POCKET_CRASHLOOP_FAILS rapid restarts. A service
    can pgrep-alive momentarily while crash-looping, so this marker — not the
    instantaneous proc/port check — is the reliable 'stuck' signal."""
    try:
        with open(os.path.join(STATE, f"{name}.degraded"), encoding="utf-8") as fh:
            return fh.read().strip() or None
    except Exception:
        return None


def _degraded_names():
    """Service names currently flagged DEGRADED (crash-looping) by the supervisor.
    Cheap — just lists *.degraded markers in STATE, no subprocess — so it is safe
    to call on every page render (drives the nav 'problems' badge)."""
    try:
        mode = panic_mode()
        names = (f[: -len(".degraded")] for f in os.listdir(STATE) if f.endswith(".degraded"))
        return sorted(n for n in names if not _stopped_by_panic(n, mode))
    except OSError:
        return []


def gather_health():
    """Run all probes and process checks. Returns structured report."""
    out = {"ts": time.strftime("%FT%TZ", time.gmtime()),
           "http": [], "procs": [], "summary": {}}
    mode = panic_mode()
    with ThreadPoolExecutor(max_workers=6) as pool:          # one after the other, a few apps that hang cost a minute
        out["http"] = [{**p, **r} for p, r in zip(HEALTH_HTTP_PROBES, pool.map(_probe_http, HEALTH_HTTP_PROBES))]
    t0 = time.time()
    up, note = tunnel_status()
    code = 200 if up else 503 if "not connected" in note else 0
    out["http"].append({"name": "cloudflared to Cloudflare", "host": "cloudflared", "path": "/ready",
                        "expect": 200, "scheme": "http", "service": "cloudflared", "code": code, "ok": up,
                        "latency_ms": int((time.time() - t0) * 1000), "error": "" if up else note})
    for r in out["http"]:
        if r["service"] != "caddy" and r["service"] in SERVICES:
            _remember(r["service"], r["ok"], r["latency_ms"], r["error"] or "")
        r["pending"] = not r["ok"] and _never_started(r["service"])
        r["stopped"] = not (r["ok"] or r["pending"]) and _stopped_by_panic(r["service"], mode)
    with _one_look():
        looked = [(proc, _proc_alive(proc["pattern"])) for proc in HEALTH_PROCS]
    for proc, (alive, pid) in looked:
        halted = _stopped_by_panic(proc["name"], mode)
        pending = not alive and _never_started(proc["name"])
        out["procs"].append({**proc, "alive": alive, "pid": pid,
                             "degraded": None if halted else _degraded_marker(proc["name"]),
                             "stopped": halted and not (alive or pending),
                             "survived": halted and alive, "pending": pending})
    http = [r for r in out["http"] if not (r["stopped"] or r["pending"])]
    procs = [p for p in out["procs"] if not (p["stopped"] or p["pending"])]
    # A crash-looping service is NOT healthy even if pgrep caught it mid-respawn.
    http_ok = sum(1 for r in http if r["ok"])
    proc_ok = sum(1 for p in procs if p["alive"] and not p["degraded"] and not p["survived"])
    out["summary"] = {
        "http_ok": http_ok, "http_total": len(http),
        "proc_ok": proc_ok, "proc_total": len(procs),
        "http_stopped": sum(r["stopped"] for r in out["http"]),
        "stopped": sum(p["stopped"] for p in out["procs"]),
        "pending": sum(p["pending"] for p in out["procs"]),
        "all_green": http_ok == len(http) and proc_ok == len(procs),
    }
    return out


# ---------- stat gathering ----------
_PROPS = {}
_WEB_MS = deque(maxlen=18)      # how long the web server took to answer, last looks


def _getprop(name):
    """An Android property. These two can't change while the panel runs, so ask once."""
    if name not in _PROPS:
        try:
            p = subprocess.run(["getprop", name], capture_output=True, text=True, timeout=3)
            _PROPS[name] = p.stdout.strip()
        except Exception:
            return "?"
    return _PROPS[name] or "?"


def gather_stats():
    """Collect device + stack stats. Best-effort — never raises."""
    s = {}

    si = _sysinfo()
    if si:
        s["uptime"] = human_seconds(si[0])
        s["load"] = " / ".join(f"{x:.2f}" for x in si[1])
    else:
        s["uptime"] = s["load"] = "?"

    # CPU model + cores + per-core freq
    try:
        cpuinfo = read_file("/proc/cpuinfo")
        cores = cpuinfo.count("processor\t:")
        model = "?"
        for line in cpuinfo.splitlines():
            if line.startswith("Hardware") or line.startswith("model name"):
                model = line.split(":", 1)[1].strip(); break
        s["cpu_model"] = model
        s["cpu_cores"] = cores

        freqs = []
        for i in range(cores):
            f = read_file(f"/sys/devices/system/cpu/cpu{i}/cpufreq/scaling_cur_freq").strip()
            if f.isdigit():
                freqs.append(int(f) // 1000)  # kHz → MHz
        if freqs:
            s["cpu_freq"] = f"{min(freqs)}-{max(freqs)} MHz (avg {sum(freqs)//len(freqs)})"
        else:
            s["cpu_freq"] = "?"
    except Exception:
        s["cpu_model"] = s["cpu_cores"] = s["cpu_freq"] = "?"

    s["gpu_note"] = "GPU utilisation needs root (vendor sysfs is restricted)"

    # memory
    try:
        meminfo = {}
        for line in read_file("/proc/meminfo").splitlines():
            parts = line.split(":")
            if len(parts) == 2:
                meminfo[parts[0].strip()] = int(parts[1].strip().split()[0]) * 1024
        total = meminfo.get("MemTotal", 0)
        avail = meminfo.get("MemAvailable", meminfo.get("MemFree", 0))
        used = total - avail
        s["mem_used"] = used
        s["mem_total"] = total
        s["mem_pct"] = int(100 * used / total) if total else 0
        stotal = meminfo.get("SwapTotal", 0)
        sfree = meminfo.get("SwapFree", 0)
        s["swap_used"] = stotal - sfree
        s["swap_total"] = stotal
    except Exception:
        s["mem_used"] = s["mem_total"] = s["mem_pct"] = 0
        s["swap_used"] = s["swap_total"] = 0

    # Storage (via os.statvfs — toybox df can't do -B1). Probe the large data
    # volume and home; both are derived from config, no hardcoded mounts.
    s["storage"] = []
    seen = set()
    for mount, label in ((DATA_DIR or os.path.expanduser("~"), "data volume"),
                         (os.path.expanduser("~"), "home")):
        if not mount or mount in seen:
            continue
        seen.add(mount)
        try:
            st = os.statvfs(mount)
            total = st.f_blocks * st.f_frsize
            avail = st.f_bavail * st.f_frsize
            used = total - avail
            s["storage"].append({
                "label": label, "mount": mount,
                "used": used, "total": total, "avail": avail,
                "pct": int(100 * used / total) if total else 0,
            })
        except Exception:
            pass

    # battery
    try:
        p = subprocess.run(["termux-battery-status"], capture_output=True, text=True, timeout=5)
        b = json.loads(p.stdout)
        s["battery"] = {
            "pct": b.get("percentage", "?"),
            "temp": b.get("temperature", "?"),
            "status": b.get("status", "?").lower(),
            "plugged": b.get("plugged", "?").lower().replace("plugged_", "").replace("unplugged", "on battery"),
        }
    except Exception:
        s["battery"] = None

    # thermal zones
    try:
        temps = []
        for i in range(20):
            t = read_file(f"/sys/class/thermal/thermal_zone{i}/temp").strip()
            tp = read_file(f"/sys/class/thermal/thermal_zone{i}/type").strip()
            if t and t.isdigit():
                c = int(t) / 1000.0
                if 10 < c < 150 and tp:
                    temps.append({"zone": tp, "temp": c})
        s["thermal"] = temps[:8]
        s["max_temp"] = max((z["temp"] for z in temps), default=0)
    except Exception:
        s["thermal"] = []; s["max_temp"] = 0

    # network — /proc/net/dev, read directly or via the optional Shizuku (rish)
    # bridge; None when blocked and Shizuku is unavailable. net_source drives a pill.
    s["net"] = _gather_net()
    s["net_source"] = _NET_SOURCE

    s["device"], s["android"] = _getprop("ro.product.model"), _getprop("ro.build.version.release")

    # kernel
    try:
        s["kernel"] = read_file("/proc/version").split()[2] if read_file("/proc/version") else "?"
    except Exception:
        s["kernel"] = "?"

    # Service health (loopback port probes)
    s["services"] = []
    port_checks = [("matrix", 8448), ("caddy", int(CADDY_PORT) if str(CADDY_PORT).isdigit() else 8443),
                   ("adminweb", BIND_PORT)]
    if ENABLE["auth-gw"]:
        port_checks.append(("auth-gw", int(AUTHGW_PORT) if str(AUTHGW_PORT).isdigit() else 9095))
    for name, port in port_checks:
        t0 = time.perf_counter()
        up = _port_open(port)
        if name == "caddy" and up:
            _WEB_MS.append(round((time.perf_counter() - t0) * 1000, 1))
        s["services"].append({"name": name, "port": port, "up": up, "ms": round((time.perf_counter() - t0) * 1000, 1),
                               "degraded": _degraded_marker(name)})

    up, note = tunnel_status()
    s["services"].append({"name": "cloudflared", "port": None, "up": up, "note": note,
                          "degraded": _degraded_marker("cloudflared")})
    mode = panic_mode()
    for svc in s["services"]:
        svc["halted"] = _stopped_by_panic(svc["name"], mode)

    return s


# ---------- one list of services ----------
# Line icons on an 18 px grid, drawn for this project. The apps have the icons they have
# on the website (pocket-site, src/components/Apps.astro).
_ICONS = {
    "note": '<path d="M5 3.5h8.5a1 1 0 0 1 1 1V14a1 1 0 0 1-1 1H5a1 1 0 0 1-1-1V4.5a1 1 0 0 1 1-1Z"/><path d="M6.5 7h6M6.5 9.5h6M6.5 12h3.5"/>',
    "kanban": '<rect x="3.5" y="3.5" width="11" height="11" rx="1.5"/><path d="M6 7.2l1.1 1.1L9.2 6.2"/><path d="M11 7.5h1.5M6 11h6.5"/>',
    "bookmark": '<path d="M5 3.5h8a.5.5 0 0 1 .5.5v10.2a.3.3 0 0 1-.48.24L9 11.5l-4.02 2.94A.3.3 0 0 1 4.5 14.2V4a.5.5 0 0 1 .5-.5Z"/>',
    "rss": '<path d="M4.5 12.5a1 1 0 1 0 .01 0"/><path d="M4.5 8.5a4 4 0 0 1 4 4"/><path d="M4.5 4.5a8 8 0 0 1 8 8"/>',
    "search": '<circle cx="8" cy="8" r="4"/><path d="M11 11l3 3"/>',
    "wrench": '<path d="M13.2 4.3a3 3 0 0 1-3.9 3.9L5 12.5a1.4 1.4 0 0 0 2 2l4.3-4.3a3 3 0 0 1 3.9-3.9l-2 2-1.7-.4-.4-1.7 2-2Z"/>',
    "pulse": '<path d="M3.5 9h2.5l1.5-3.5L9.5 12l1.5-3h2.5"/>',
    "share": '<path d="M9 11.5V4.5"/><path d="M6 7l3-3 3 3"/><path d="M4.5 11v2.2a1 1 0 0 0 1 1H12.5a1 1 0 0 0 1-1V11"/>',
    "key": '<circle cx="6" cy="6" r="2.5"/><path d="M7.8 7.8 13 13M11.5 11.5l1.2 1.2M10 13l1.2 1.2"/>',
    "gauge": '<path d="M3.5 12a5.5 5.5 0 1 1 11 0"/><path d="M9 12l3-2.5"/><circle cx="9" cy="12" r="0.6" fill="currentColor" stroke="none"/>',
    "bot": '<rect x="4" y="6" width="10" height="7.5" rx="1.5"/><path d="M9 6V3.5"/><circle cx="9" cy="3" r="0.7" fill="currentColor" stroke="none"/><path d="M6.8 9.2h.01M11.2 9.2h.01M7.2 11.5h3.6"/>',
    "sticker": '<path d="M14 4.5v6L10.5 14H4.5a1 1 0 0 1-1-1V4.5a1 1 0 0 1 1-1H13a1 1 0 0 1 1 1Z"/><path d="M10.5 14v-2.5a1 1 0 0 1 1-1H14"/><path d="M6.7 7.2h.01M9.3 7.2h.01M6.8 9.3a2 2 0 0 0 2.4 0"/>',
    "terminal": '<rect x="3.5" y="4" width="11" height="10" rx="1.5"/><path d="M6 7.5 8 9.5 6 11.5M9.5 11.5h2.5"/>',
    "mail": '<rect x="3.5" y="5" width="11" height="8" rx="1.5"/><path d="M4 6l5 4 5-4"/>',
    "plug": '<path d="M7 3.5v3M11 3.5v3"/><path d="M5.5 6.5h7V9a3.5 3.5 0 0 1-7 0Z"/><path d="M9 12.5v2"/>',
    "shield": '<path d="M9 3.5 13.5 5v4c0 3-2 4.8-4.5 5.5C6.5 13.8 4.5 12 4.5 9V5L9 3.5Z"/><path d="M7.2 8.8 8.6 10.2l2.4-2.6"/>',
    "filter": '<path d="M3.5 4.5h11l-4.2 5v4l-2.6 1.3v-5.3L3.5 4.5Z"/>',
    "archive": '<rect x="3.5" y="4" width="11" height="3" rx="0.8"/><path d="M4.5 7v6.5a1 1 0 0 0 1 1h7a1 1 0 0 0 1-1V7"/><path d="M7 10h4"/>',
    "folder": '<path d="M3 5.4a1 1 0 0 1 1-1h3.1l1.4 1.6H14a1 1 0 0 1 1 1v6a1 1 0 0 1-1 1H4a1 1 0 0 1-1-1V5.4Z"/>',
    "lock": '<rect x="4.5" y="8" width="9" height="6.2" rx="1.2"/><path d="M6.6 8V6.3a2.4 2.4 0 0 1 4.8 0V8"/><path d="M9 10.4v1.8"/>',
    "media": '<circle cx="9" cy="9" r="5.6"/><path d="M7.6 6.6 11.4 9l-3.8 2.4Z" fill="currentColor" stroke="none"/>',
    "network": '<circle cx="9" cy="4.4" r="1.7"/><circle cx="4.6" cy="13" r="1.7"/><circle cx="13.4" cy="13" r="1.7"/><path d="M8.1 5.9 5.5 11.4M9.9 5.9l2.6 5.5"/>',
    # the panel's own
    "globe": '<circle cx="9" cy="9" r="5.8"/><path d="M3.2 9h11.6M9 3.2c1.7 1.6 2.5 3.6 2.5 5.8S10.7 13.2 9 14.8C7.3 13.2 6.5 11.2 6.5 9S7.3 4.8 9 3.2Z"/>',
    "tunnel": '<path d="M3.5 14.5V9a5.5 5.5 0 0 1 11 0v5.5"/><path d="M6.7 14.5V9.3a2.3 2.3 0 0 1 4.6 0v5.2"/><path d="M2.5 14.5h13"/>',
    "server": '<rect x="3.5" y="3.8" width="11" height="4.5" rx="1.2"/><rect x="3.5" y="9.8" width="11" height="4.5" rx="1.2"/><path d="M6 6.05h.01M6 12.05h.01M9.5 6.05H12M9.5 12.05H12"/>',
    "grid": '<rect x="3.5" y="3.5" width="4.5" height="4.5" rx="1.1"/><rect x="10" y="3.5" width="4.5" height="4.5" rx="1.1"/><rect x="3.5" y="10" width="4.5" height="4.5" rx="1.1"/><rect x="10" y="10" width="4.5" height="4.5" rx="1.1"/>',
    "chat": '<path d="M14.5 8.7c0 2.7-2.5 4.8-5.5 4.8-.7 0-1.4-.1-2-.3L4 14.5l.8-2.5a4.5 4.5 0 0 1-1.3-3.3c0-2.7 2.5-4.9 5.5-4.9s5.5 2.2 5.5 4.9Z"/>',
    "page": '<rect x="3.5" y="4" width="11" height="10" rx="1.5"/><path d="M3.5 7h11M6 9.6h4M6 11.6h2.5"/>',
    "phone": '<rect x="5.5" y="2.8" width="7" height="12.4" rx="1.6"/><path d="M8.3 13h1.4"/>',
    "memory": '<rect x="2.8" y="5.2" width="12.4" height="6.4" rx="1.2"/><path d="M5.8 7.7v1.4M9 7.7v1.4M12.2 7.7v1.4M5 11.6v2M9 11.6v2M13 11.6v2"/>',
    "clock": '<circle cx="9" cy="9" r="5.8"/><path d="M9 5.8V9l2.3 1.5"/>',
    "heat": '<path d="M7.2 10.3V5a1.8 1.8 0 0 1 3.6 0v5.3a3 3 0 1 1-3.6 0Z"/><path d="M9 7.5v4.8"/>',
    "chart": '<path d="M3.5 14.5h11M4.8 11.8l2.9-3.3 2.5 2 3.5-4.6"/>',
    "people": '<circle cx="7" cy="6.3" r="2.2"/><path d="M3 14c0-2.2 1.8-3.8 4-3.8s4 1.6 4 3.8"/><path d="M11.3 4.4a2.1 2.1 0 0 1 0 3.9M12.7 10.5c1.5.4 2.4 1.7 2.4 3.5"/>',
    "calendar": '<rect x="3.5" y="4.5" width="11" height="10" rx="1.5"/><path d="M3.5 7.8h11M6.5 3v2.6M11.5 3v2.6"/>',
    "alert": '<path d="M9 3.5 15.3 14.3H2.7Z"/><path d="M9 7.7v3M9 12.3h.01"/>',
    "home": '<path d="M3.5 8.5 9 3.8l5.5 4.7v5.2a.8.8 0 0 1-.8.8h-2.9v-4H7.2v4H4.3a.8.8 0 0 1-.8-.8Z"/>',
    "dots": '<path d="M4.5 9h.01M9 9h.01M13.5 9h.01" stroke-width="2.6"/>',
    "chevron": '<path d="M5.2 7.2 9 11l3.8-3.8"/>',
    "restart": '<path d="M14.7 9a5.7 5.7 0 1 1-1.65-4.05M14.7 3.2v3.2h-3.2"/>',
    "up": '<path d="M9 14.5v-11M4.8 7.7 9 3.5l4.2 4.2"/>',
    "down": '<path d="M9 3.5v8M5.5 8.3 9 11.8l3.5-3.5M4 14.5h10"/>',
    "pause": '<path d="M6.5 4.5v9M11.5 4.5v9"/>',
    "check": '<path d="M4.2 9.5 7.5 12.8 13.8 5.6"/>',
    "cross": '<path d="M5 5l8 8M13 5l-8 8"/>',
    "leave": '<path d="M10.5 3.8H5a1 1 0 0 0-1 1v8.4a1 1 0 0 0 1 1h5.5M8 9h7M12.6 6.6 15 9l-2.4 2.4"/>',
    "theme": '<circle cx="9" cy="9" r="5.6"/><path d="M9 3.4a5.6 5.6 0 0 1 0 11.2Z" fill="currentColor" stroke="none"/>',
    "gear": '<circle cx="9" cy="9" r="2.3"/><path d="M9 3v2M9 13v2M3 9h2M13 9h2M4.8 4.8l1.4 1.4M11.8 11.8l1.4 1.4M13.2 4.8l-1.4 1.4M6.2 11.8l-1.4 1.4"/>',
}


def _ico(name, cls=""):
    return (f'<svg class="ic{" " + cls if cls else ""}" viewBox="0 0 18 18" aria-hidden="true">'
            f'{_ICONS.get(name, _ICONS["gear"])}</svg>')


def _mark(icon, kind=""):
    """The icon in front of a heading."""
    return f'<span class="chip {kind}">{_ico(icon)}</span>'


# service -> (name, icon, first part of its public address, kind, what it is). Kind is "app", "base" for what all
# apps need, or "job" for helpers without a page. A service that is missing here is shown as a job under its own name.
SERVICES = {
    "matrix":           ("Chat", "chat", "chat", "app", "The Matrix chat server, with Element as its web app."),
    "sites":            ("Pocket Pages", "page", "", "app", "Your own static websites. Drop a zip file, get an address, go back with one click."),
    "memos":            ("Memos", "note", "notes", "app", "Notes and quick capture."),
    "vikunja":          ("Vikunja", "kanban", "tasks", "app", "Tasks and kanban boards."),
    "linkding":         ("linkding", "bookmark", "links", "app", "A bookmark manager."),
    "freshrss":         ("FreshRSS", "rss", "rss", "app", "A feed reader."),
    "searxng":          ("SearXNG", "search", "search", "app", "A private search page. No accounts, no stored history."),
    "ittools":          ("IT-Tools", "wrench", "tools", "app", "Encoders, converters and generators that run in the browser."),
    "gatus":            ("Gatus", "pulse", "status", "app", "An uptime page."),
    "pingvin":          ("Pingvin Share", "share", "share", "app", "File sharing with links that expire."),
    "dufs":             ("Dufs", "folder", "files", "app", "Your files in the browser, and as a WebDAV drive. Read-only until you allow writing."),
    "filebrowser":      ("FileBrowser", "folder", "files", "app", "Your files in the browser, with accounts and share links."),
    "syncthing":        ("Syncthing", "folder", "", "app", "Keeps folders the same on all your devices. Its own page opens only on the phone."),
    "vaultwarden":      ("Vaultwarden", "lock", "vault", "app", "A password vault for the Bitwarden apps, with optional 2FA."),
    "radicale":         ("Radicale", "lock", "dav", "app", "Calendars and contacts for DAVx5, Thunderbird and iOS."),
    "trilium":          ("Trilium", "lock", "wiki", "app", "Notes in a tree, or a personal wiki, behind its own password."),
    "wallabag":         ("Wallabag", "lock", "read", "app", "Saves articles to read later. Accounts are made by you, there is no open sign-up."),
    "navidrome":        ("Navidrome", "media", "music", "app", "Your music, with a web player and Subsonic apps."),
    "kavita":           ("Kavita", "media", "books", "app", "A reader for comics, manga and e-books."),
    "audiobookshelf":   ("Audiobookshelf", "media", "audiobooks", "app", "Audiobooks and podcasts that remember where you stopped."),
    "forgejo":          ("Forgejo", "network", "git", "app", "Your own Git server with issues, pull requests and packages."),
    "adguard":          ("AdGuard Home", "network", "dns", "app", "Private DNS over HTTPS that filters ads and trackers."),
    "tailscaled":       ("Tailscale", "network", "", "app", "A private network between your devices and this phone. It works behind CGNAT."),
    "proxy-routes":     ("Your own routes", "network", "", "app", "Puts a program of yours on this phone behind an address of its own."),
    "snappymail-fpm":   ("Webmail", "mail", "webmail", "app", "Your mailbox in the browser."),
    "exobot-ui":        ("AI chat", "bot", "ai", "app", "Chat with the model on this phone."),
    "cloudflared":      ("Tunnel", "tunnel", "", "base", "Connects this phone to Cloudflare"),
    "caddy":            ("Web server", "server", "", "base", "Sends each address to its app"),
    "auth-gw":          ("Single sign-on", "key", "", "base", "One Matrix login for your apps"),
    "adminweb":         ("Admin panel", "gauge", "", "base", "This panel"),
    "linkding-tasks":   ("linkding tasks", "bookmark", "", "job", "Background work of linkding"),
    "freshrss-refresh": ("Feed refresh", "rss", "", "job", "Fetches new articles for FreshRSS"),
    "backup-daemon":    ("Scheduled backups", "archive", "", "job", "Makes the daily and monthly snapshots"),
    "honeypot-watcher": ("Honeypot", "shield", "", "job", "Notes scanners that probe your server"),
    "user-filter":      ("User filter", "filter", "", "job", "Hides accounts from the chat search"),
    "media-filter":     ("Media filter", "filter", "", "job", "Repairs chat files without a type"),
    "metrics-sampler":  ("History", "chart", "", "job", "One reading a minute for the charts"),
    "cloud-bots":       ("Chat bots", "bot", "", "job", "Answer in chat rooms"),
    "exobot":           ("On-device bot", "bot", "", "job", "Answers with the model on this phone"),
    "exobot-waker":     ("AI chat starter", "bot", "", "job", "Starts the AI chat when it is needed"),
    "sticker-backend":  ("Sticker picker", "sticker", "", "job", "Stickers for the chat"),
    "sticker-importer": ("Sticker import", "sticker", "", "job", "Takes in new sticker packs"),
    "adminbot":         ("Admin bot", "terminal", "", "job", "Runs your commands from a chat room"),
    "maddy":            ("Mail server", "mail", "", "job", "Keeps and sends your mail"),
    "mail-drain":       ("Mail pick-up", "mail", "", "job", "Fetches new mail from Cloudflare"),
    "mcp":              ("MCP server", "plug", "", "job", "Lets an AI client operate this server"),
    "assistant":        ("Assistant", "bot", "", "job", "Answers on its page and runs its jobs"),
}
# Switched on, but without a process of their own: the web server answers for them.
_STATIC_APPS = ("sites", "ittools", "proxy-routes")


def _when(iso):
    """A UTC stamp from a state file as <time>; the page's script turns it into local time."""
    m = re.fullmatch(r"(\d{4}-\d\d-\d\d)T(\d\d:\d\d):\d\dZ", iso)
    return f'<time datetime="{iso}">{m[1]}, {m[2]} UTC</time>' if m else ""


def _state_of(name, x):
    """(state, words, detail as HTML). States: up, crash, down, bad (survived a panic), off (stopped by one), new."""
    if x["pending"]:
        return "new", "not started yet", "still installing, or its installer failed"
    if x["halted"]:
        return (("bad", "still running", "the panic should have stopped it") if x["up"]
                else ("off", "stopped", ""))
    # A crash-looping service can look alive for a moment between two attempts.
    if x["degraded"]:
        fails, since = (re.search(p, x["degraded"]) for p in (r"\bfails=(\d+)", r"\bsince=(\S+)"))
        detail = (f"{fails[1]} failed starts" if fails else "") + (f", since {_when(since[1])}" if since and _when(since[1]) else "")
        if name == "matrix":
            detail += ". Its database may be damaged: see scripts/ops/restore.sh"
        return "crash", "keeps crashing", detail
    if x["up"]:
        return "up", "connected" if name == "cloudflared" else "running", ""
    note = x.get("note") or ""
    if name == "cloudflared" and note.startswith("running, but "):
        return "down", "not connected" if "not connected" in note else "not confirmed", e(note)
    return "down", "not running", ""


def service_list(stats):
    """Every service that is switched on, with its state in words. For an app that is its process;
    only /health also asks its page."""
    mode, core = panic_mode(), {x["name"]: x for x in stats["services"]}
    rows = []

    def add(name, x):
        label, icon, sub, kind, about = SERVICES.get(name, (name, "gear", "", "job", ""))
        state, words, detail = _state_of(name, x)
        cmd = f"restart-{name}"
        lines = re.search(r"(\d+) connection", x.get("note") or "")
        rows.append({"key": name, "lines": int(lines[1]) if lines and state == "up" else 0, "name": label, "icon": icon, "host": f"{sub}.{DOMAIN}" if sub else "", "kind": kind,
                     "about": about, "state": state, "words": words, "detail": detail,
                     "cmd": cmd if cmd in SCRIPTS_OK and name != "adminweb" and state not in ("off", "bad", "new") and
                     not _stopped_by_panic(name, mode) else ""})
    with _one_look():
        alive = {p["name"]: _proc_alive(p["pattern"])[0] for p in HEALTH_PROCS if p["name"] not in core}
    for name in (p["name"] for p in HEALTH_PROCS):
        x = core.get(name)
        if x is None:
            halted = _stopped_by_panic(name, mode)
            x = {"up": alive[name], "halted": halted,
                 "degraded": None if halted else _degraded_marker(name)}
        add(name, {**x, "halted": x.get("halted"), "pending": not x["up"] and _never_started(name)})
    caddy = next(r for r in rows if r["key"] == "caddy")
    for name in _STATIC_APPS:
        if ENABLE.get(name):
            add(name, {"up": True, "halted": False, "degraded": None, "pending": False})
            if caddy["state"] != "up":
                rows[-1].update(state="off", words=caddy["words"] if caddy["state"] == "off" else "waits for the web server")
    order = {k: i for i, k in enumerate(SERVICES)}
    return sorted(rows, key=lambda r: order.get(r["key"], 999))


_BAD = ("crash", "down", "bad")


def _sentence(r):
    return f'{e(r["name"])} {"" if r["state"] == "crash" else "is "}{r["words"]}'


def _restart_form(r, csrf, cls="quiet"):
    if not r["cmd"]:
        return ""
    return (f'<form method=post action=/action class=act><input type=hidden name=_csrf value="{e(csrf)}">'
            f'<input type=hidden name=cmd value="{e(r["cmd"])}">'
            f'<button type=submit class="{cls}" aria-label="Restart {e(r["name"])}">'
            f'{_ico("restart", "go-ic")}{_ico("check", "ok-ic")}{_ico("cross", "no-ic")}<span class=lb>Restart</span></button></form>')


def _host_link(host):
    sub, _, rest = host.partition(".")
    return f'<a href="https://{e(host)}/" target=_blank rel=noopener>{e(sub)}<span class=host>.{e(rest)}</span></a>'


def _service_item(r, csrf):
    key = e(r["key"])
    tech = "" if r["name"].lower().replace("-", "") == r["key"].replace("-", "") else f' <small>{key}</small>'
    adr = (_host_link(r["host"]) if r["host"] else '<a href="/sites">your sites</a>' if r["key"] == "sites" else e(r["about"].split(".")[0]))
    return (f'<li class=svc id="s-{key}" data-s="{r["state"]}" data-about="{e(r["about"])}"><span class=chip>{_ico(r["icon"])}</span>'
            f'<span class=who><b>{e(r["name"])}</b>{tech}</span><span class=st><i class=dot></i><span class=stt>{r["words"]}</span></span>'
            f'<span class=adr title="{e(r["host"] or r["about"])}">{adr}</span><span class=why><span>{r["detail"]}</span><a href="/logs/{key}">Log</a></span>'
            f'{_restart_form(r, csrf)}</li>')


# ---------- what the watchdog's rounds found: the state file of scripts/ops/alerts.sh, see docs/ALERTS.md ----------
HEALTH_FILE = os.environ.get("POCKET_HEALTH_FILE") or os.path.expanduser("~/.pocket/health/health.json")
_ALERTS_LOCK = threading.Lock()                 # one round or test message at a time
_WATCH = {"stamp": None}


def _age(iso):
    """Seconds since a UTC stamp, None if it is none."""
    try:
        return time.time() - calendar.timegm(time.strptime(iso, "%Y-%m-%dT%H:%M:%SZ"))
    except (TypeError, ValueError):
        return None


def _watch():
    """The state file, or the newer one on the card, which the checks write when the phone's own storage is full (`load` in
    scripts/ops/alerts.py), reduced to the parts that have the shape the guide promises. After an hour without a round
    `fresh` is False, and `problems` is empty: what was wrong then says nothing about now."""
    stamp = []
    for path in (HEALTH_FILE, os.path.join(STATE, "health-spare.json")):
        try:
            st = os.stat(path)
            stamp.append((path, st.st_mtime_ns, st.st_size, st.st_ino))
        except OSError:
            stamp.append((path,))
    if stamp != _WATCH["stamp"]:
        raw = {}
        for path, *_ in stamp:
            try:
                found = json.loads(read_file(path, "{}"))
            except ValueError:
                continue
            if not isinstance(raw, dict) or not raw or isinstance(found, dict) and str(found.get("saved", "")) > str(raw.get("saved", "")):
                raw = found

        def part(of, key):
            return of[key] if isinstance(of, dict) and isinstance(of.get(key), dict) else {}

        def items(of):
            return {str(k): v for k, v in of.items() if isinstance(v, dict)}
        listed = raw.get("problems") if isinstance(raw, dict) else None
        _WATCH.update(checked=raw.get("checked") if isinstance(raw, dict) else None,
                      all=[p for p in listed if isinstance(p, dict) and all(isinstance(p.get(k), str) for k in ("id", "kind", "text", "since"))]
                      if isinstance(listed, list) else [],
                      backups=items(part(raw, "backups")), tests=items(part(part(raw, "restore_test"), "items")), proofs=items(part(part(raw, "archive_test"), "items")),
                      phone=part(raw, "phone"), asked=part(raw, "exposure").get("time"), addresses=items(part(part(raw, "exposure"), "addresses")), stamp=stamp)
    age = _age(_WATCH["checked"])
    fresh = age is not None and age < 3600
    return {**_WATCH, "age": age, "fresh": fresh, "problems": _WATCH["all"] if fresh else []}


def _watch_problems(loud=False):
    """Everything but services and the tunnel: the panel looks at those itself. loud: without what the owner left out."""
    return [p for p in _watch()["problems"] if p["kind"] not in ("service", "tunnel") and not (loud and p.get("muted"))]


def _since(service):
    """", since ..." for a service that is down now, if the last round saw it too."""
    ident = "tunnel" if service == "cloudflared" else f"service:{service}"
    stamp = next((_when(p["since"]) for p in _watch()["problems"] if p["id"] == ident), "")
    return f", since {stamp}" if stamp else ""


def _alerts_html(rows):
    """The banners above the dashboard: a panic, and what is broken and has no place in the path below."""
    broken = [r for r in rows if r["kind"] == "app" and r["state"] in _BAD]
    seen = [r["key"] for r in broken[:2]] + ["cloudflared", "caddy"]
    bad = [r for r in rows if r["state"] in _BAD and r["key"] not in seen]
    out = _panic_banner()
    if bad:
        text = ", ".join(_sentence(r) for r in bad[:3]) + (f" and {len(bad) - 3} more" if len(bad) > 3 else "")
        out += (f'<div class="flash err row" role=status>{_ico("alert")}<span class=grow><strong>{text}.</strong></span>'
                '<a href="/problems">Open problems</a></div>')
    found = _watch_problems(loud=True)
    if found:
        cls = "err" if any(p["kind"] in ("card", "interrupted", "lost", "restore", "exposed") for p in found) else "warn"
        text = "<br>".join(f'<strong>{e(p["text"])}</strong> <small>since {_when(p["since"]) or "?"}</small>' for p in found[:2])
        text += f"<br><small>and {len(found) - 2} more</small>" if len(found) > 2 else ""
        out += (f'<div class="flash {cls} row" role=status>{_ico("alert")}<span class=grow>{text}</span>'
                '<a href="/problems">Open problems</a></div>')
    watch = _watch()
    if ENABLE.get("alerts") and watch["age"] is not None and not watch["fresh"]:
        out += (f'<div class="flash warn row" role=status>{_ico("alert")}<span class=grow><strong>The checks don\'t run.</strong> '
                f'<small>The last one was at {_when(watch["checked"])}. Until then you get no messages.</small></span><a href="/problems">What to do</a></div>')
    return out


def _path_html(rows, csrf):
    """The way a visitor takes: internet, tunnel, web server, apps. `data-l` says where the light has to stop.
    The page's script draws the light and opens the details; without it these are plain boxes, lines and links."""
    by = {r["key"]: r for r in rows}
    tunnel, web = by["cloudflared"], by["caddy"]
    apps = [r for r in rows if r["kind"] == "app"]
    broken = [r for r in apps if r["state"] in _BAD]
    up = sum(r["state"] == "up" for r in apps)

    def cut(r):
        return "held" if r["state"] == "off" else "cut"
    l1 = "ok" if tunnel["state"] == "up" else cut(tunnel)
    l2 = "idle" if l1 != "ok" else "ok" if web["state"] == "up" else cut(web)
    l3 = "idle" if l2 != "ok" else "ok" if up else cut(apps[0])

    def link(n, state):
        return f'<div class="plink l{n}" data-l={state}>{_ico("cross", "stop")}</div>'

    def node(key, icon, href, name, tech, state, inner):
        return (f'<div class="pnode p-{key}" data-k={key} data-s={state}>'
                f'<a class=hd href="{href}"><span class=chip>{_ico(icon)}</span><span><b>{name}</b><span class=tech>{tech}</span></span></a>{inner}</div>')

    def base(r, key, tech, live):
        if r["state"] == "up":
            inner = live
        elif r["state"] == "off":
            inner = "<span class=say>stopped by the panic</span>" + (
                '<a class="btn small" href="/confirm/end-panic">End the panic…</a>' if key == "tunnel" else "")
        else:
            means = "Your public addresses don't work. The apps keep running." if key == "tunnel" else "No address works until it is back."
            inner = f'<span class=say>{r["words"]}</span><span class="small">{means}</span>{_restart_form(r, csrf, "small")}'
        return node(key, r["icon"], f'#s-{r["key"]}', r["name"], tech, r["state"], inner)
    n = tunnel["lines"]
    strands = "".join(f'<i{" class=on" if i < n else ""}><b></b></i>' for i in range(max(4, min(n, 8))))
    hosts = len({r["host"] for r in rows if r["host"] and r["state"] != "new"})
    if not up and apps[0]["state"] == "off":
        summary, state = "stopped by the panic", "off"
    else:
        summary, state = f"<span id=n-up class=roll>{up}</span> of {len(apps)} running", "up" if up else "down"
    picos = "".join(
        f'<a class=pico href="#s-{e(r["key"])}" data-k="{e(r["key"])}" data-s={r["state"]} title="{e(r["name"])}: {html.unescape(r["words"])}">'
        f'{_ico(r["icon"])}<span class=sr>{e(r["name"])}: {r["words"]}</span></a>' for r in apps)
    fails = ""
    for i, r in enumerate(broken[:2]):      # each one gets a branch of its own that ends at the cross
        fails += (f'<div class=fork data-k="{e(r["key"])}" style="grid-row:1/{i + 3}">{_ico("cross", "stop")}</div>'
                  f'<div class=pfail data-k="{e(r["key"])}" style="grid-row:{i + 2}"><span class=chip>{_ico(r["icon"])}</span>'
                  f'<span class=txt><b>{_sentence(r)}</b><span>{r["detail"]}{" · " if r["detail"] else ""}<a href="/logs/{e(r["key"])}">Log</a></span></span>'
                  f'{_restart_form(r, csrf, "small")}</div>')
    if len(broken) > 2:
        fails += f'<p class="pmore small"><a href="/problems">and {len(broken) - 2} more</a></p>'
    bad = sum(r["state"] in _BAD for r in rows)
    pill = (f'<a class="pill down" href="/problems">{_n(bad, "problem")}</a>' if bad else
            '<span class="pill warn">stopped on purpose</span>' if panic_mode() else
            '<span class="pill ok">all running</span>' if all(r["state"] == "up" for r in rows) else
            '<span class="pill">not everything has started</span>')
    check = "" if l1 == "held" and l2 == "idle" and not up else (
        f'<form class=ask-all method=post action=/check><input type=hidden name=_csrf value="{e(csrf)}">'
        f'<button class=small type=submit>{_ico("pulse")}<span>Check now</span></button></form>')
    return f"""<header><h2>From the internet to your apps</h2><span class=told role=status></span>{pill}{check}</header>
<div class=pway>
{node("net", "globe", "/health", "Internet", "visitors", "out", "")}
{link(1, l1)}
<div class="phome f{min(2, len(broken))}"><span class=where>on your phone</span>
{base(tunnel, "tunnel", "cloudflared", f'<span class=say>connected</span><div class=strands aria-hidden=true>{strands}</div><span class=fact>{_n(n, "connection") if n else ""}</span>')}{link(2, l2)}
{base(web, "web", "caddy", f'<span class=say>running</span><div class=bars aria-hidden=true></div><span class="fact ms" data-n="{hosts} {"address" if hosts == 1 else "addresses"}"></span>')}{link(3, l3)}
{node("apps", "grid", "#svc", "Your apps", summary, state, f"<div class=picos>{picos}</div>")}
{fails}</div></div>"""


def _n(count, word):
    return f"{count} {word}{'' if count == 1 else 's'}"


# ---------- tiles: a value with its last 24 hours ----------
def _history(slots=96, span=86400):
    """The metrics file as {key: one mean per slot}, None where there was no sample. {} if history is off."""
    samples = _read_metrics(1500) if ENABLE.get("metrics") else []
    start = time.time() - span
    sums = {}
    for s in samples:
        ts = s.get("ts")
        if not isinstance(ts, (int, float)) or not start <= ts < start + span:
            continue
        i = int((ts - start) / span * slots)
        for key in ("mem", "l1", "temp", "deg"):
            v = s.get(key)
            if isinstance(v, (int, float)):
                slot = sums.setdefault(key, {}).setdefault(i, [0, 0])
                slot[0] += v
                slot[1] += 1
    out = {k: [v[i][0] / v[i][1] if i in v else None for i in range(slots)] for k, v in sums.items()}
    out = {k: v for k, v in out.items() if sum(x is not None for x in v) > 1}
    if out:
        out["start"], out["step"] = int(start), span // slots
        out["crashed"] = sum(1 for s in samples if (s.get("deg") or 0) > 0 and s.get("ts", 0) >= start)
    return out


def _chart(ident, vals, hist, lo, hi, unit="", digits=0):
    """A small line chart with the last 24 hours, or an empty one that the page fills while it is open."""
    known = [v for v in vals or [] if v is not None]
    if known:
        lo, hi = min(lo, min(known)), max(hi, max(known))
    data = {"lo": lo, "hi": hi, "u": unit, "d": digits,
            **({"t": hist["start"], "dt": hist["step"], "v": [None if v is None else round(v, 2) for v in vals]} if known else {})}
    ln, ar, seg = "", "", []
    for i, v in enumerate((vals or []) + [None]):
        if v is not None:
            seg.append((i, 40 - 40 * (v - lo) / ((hi - lo) or 1)))
        elif seg:                           # a gap in the samples stays a gap
            d = "M" + " ".join(f"{x},{y:.1f}" for x, y in seg)
            ln, ar = ln + d, ar + d + f" {seg[-1][0]},40 {seg[0][0]},40Z"
            seg = []
    label = (f"last 24 hours: {min(known):.{digits}f} to {max(known):.{digits}f}{unit}" if known else "since you opened this page")
    cap = (f'<span>last 24 h</span><span>{min(known):.{digits}f} to {max(known):.{digits}f}{unit}</span>' if known
           else "<span>since you opened this page</span>")
    return (f'<div class=chart id={ident} role=img aria-label="{label}" data-c="{e(json.dumps(data))}"><div class=clip><div>'
            f'<svg viewBox="0 0 {max(1, len(vals or []) - 1)} 40" preserveAspectRatio=none aria-hidden=true><path class=ar d="{ar}"/><path class=ln d="{ln}"/></svg>'
            f'</div></div><i class=rule></i><i class=pt></i><i class=now hidden></i></div><p class="cap{"" if known else " since"}">{cap}</p>')


def _tile(i, icon, label, value, chart):
    return (f'<div class="tile glass settle" style="--i:{i}"><div class=lbl>{_ico(icon)}{label}</div>'
            f'<div class=val>{value}</div>{chart}</div>')


def _tiles_html(s):
    h = _history()
    if h.get("deg"):
        cells = "".join(f'<i{"" if a is None and b is None else " class=b" if (a or 0) + (b or 0) > 0 else " class=g"}></i>'
                        for a, b in zip(h["deg"][::2], h["deg"][1::2]))
        said = "red: an app kept crashing" if h["crashed"] else "no app crashed"
        crashes = f'<div class=cells role=img aria-label="last 24 hours: {said}">{cells}</div><p class="cap whole"><span>last 24 h, {said}</span></p>'
    else:
        crashes = '<div class="cells fill" aria-hidden=true>' + "<i></i>" * 48 + '</div><p class="cap whole"><span>one bar for each check since you opened this page</span></p>'
    known = lambda x: "unknown" if x in ("", "?", None) else str(x)  # noqa: E731
    load = known(s.get("load"))
    b = s.get("battery") or {}
    heat = s.get("max_temp") or (b.get("temp") if isinstance(b.get("temp"), (int, float)) else 0)
    used, total = s.get("mem_used", 0) / 1073741824, s.get("mem_total", 0) / 1073741824
    cores = s.get("cpu_cores", 0)
    return "<div class=tiles>" + "".join((
        _tile(0, "clock", "Uptime", f'<span id=k-up>{e(" ".join(known(s.get("uptime")).split()[:2]))}</span>', crashes),
        _tile(1, "gauge", "Load", f'<span id=k-load class=roll title="Average of 1, 5 and 15 minutes: {e(load)}">{e(load.split(" / ")[0])}</span>'
              + (f' <small>on {cores} cores</small>' if cores and cores != "?" else ""), _chart("c-load", h.get("l1"), h, 0, 2, "", 1)),
        _tile(2, "memory", "Memory", f'<span id=k-ram class=roll>{used:.1f}</span>&nbsp;GB <small>of {total:.1f}, <span id=k-ram-pct>{s.get("mem_pct", 0)}</span> %</small>' if total else "unknown",
              _chart("c-mem", h.get("mem"), h, 0, 100, " %")),
        _tile(3, "heat", "Temperature", (f'<span id=k-temp class=roll>{heat:.0f}</span>&nbsp;°C' if heat else "unknown")
              + (f' <small id=k-batt>{_battery_words(b)}</small>' if heat or b else " <small>not readable</small>"), _chart("c-temp", h.get("temp"), h, 20, 60, " °C")))) + "</div>"


def _battery_words(b):
    return f'battery {e(str(b["pct"]))} %, {e(str(b["status"]).replace("_", " "))}' if b else "battery not readable"


# ---------- the readings that no tile shows ----------
_IFACES = (("wlan", "Wi-Fi"), ("rmnet", "Mobile data"), ("ccmni", "Mobile data"), ("eth", "Cable"), ("tailscale", "Tailscale"))
_ZONES = (("cpu", "processor"), ("gpu", "graphics"), ("batt", "battery"))


def _plain(name, table):
    return next((word for start, word in table if name.lower().startswith(start)), name)


def _net_html(net):
    if net is None:
        return ("Android doesn't let the panel read it<small>The Shizuku app can allow it, see docs/ADMIN.md</small>")
    out = []
    for n in net[:3]:
        label = _plain(n["iface"], _IFACES)
        rate = e(label) if n.get("rate_rx") is None else f'{human_bytes(n["rate_rx"])}/s in, {human_bytes(n["rate_tx"])}/s out'
        out.append(f'<span title="{e(n["iface"])}">{rate}<small>{e(label)}, {human_bytes(n["rx"])} in and {human_bytes(n["tx"])} out so far</small></span>')
    return "".join(out) or "no connection"


def _readings_html(s):
    read = lambda k: "" if s.get(k) in (None, "", 0, "?") else str(s[k])  # noqa: E731
    small = lambda *words: f"<small>{e(', '.join(w for w in words if w))}</small>" if any(words) else ""  # noqa: E731
    rows = [("Phone", e(read("device") or "unknown") + small(read("android") and "Android " + read("android")), ""),
            ("Processor", e(read("cpu_model") or "unknown") + small(read("cpu_cores") and read("cpu_cores") + " cores", read("cpu_freq")), "")]
    for d in s.get("storage", []):
        label = {"data volume": "Data", "home": "Termux home"}.get(d["label"], d["label"])
        rows.append((label, f'{human_bytes(d["avail"])} free<small>{human_bytes(d["used"])} of {human_bytes(d["total"])} used</small>', _bar(d["pct"])))
    zones = sorted(s.get("thermal", []), key=lambda z: -z["temp"])[:3]
    if zones:
        rows.append(("Sensors", ", ".join(f'<span title="{e(z["zone"])}">{e(_plain(z["zone"], _ZONES))} {z["temp"]:.0f} °C</span>' for z in zones), ""))
    rows.append(("Network", f'<span id=k-net>{_net_html(s.get("net"))}</span>'
                 + ("<small>read through Shizuku</small>" if s.get("net_source") == "rish" else ""), ""))
    return "<dl class=read>" + "".join(f"<div><dt>{a}</dt><dd>{b}</dd>{c}</div>" for a, b, c in rows) + "</dl>"


# ---------- CSS + templates ----------
# The mark. /icon.svg is made from it. One path in the text colour, which --mark sets for each theme.
LOGO_MARK_SVG = '''<svg class=mark viewBox="0 0 64 64" aria-hidden=true>
<path fill="currentColor" fill-rule="evenodd" d="M18 58.5a3.5 3.5 0 0 1-7 0V17A15 15 0 0 1 26 2H38A15 15 0 0 1 53 17V34A15 15 0 0 1 38 49H27a3.5 3.5 0 0 1 0-7H38A8 8 0 0 0 46 34V17A8 8 0 0 0 38 9H26A8 8 0 0 0 18 17ZM28 14h8a4 4 0 0 1 4 4v15a4 4 0 0 1-4 4h-8a4 4 0 0 1-4-4V18a4 4 0 0 1 4-4Zm.75 17.5a1.25 1.25 0 0 0 0 2.5h6.5a1.25 1.25 0 0 0 0-2.5Z"/></svg>'''
# In a browser tab: a drawing of its own on a grid of 16, so that the gap around the phone stays open.
TAB_ICON = "data:image/svg+xml," + urllib.parse.quote(
    '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 16 16"><style>path{fill:#1f8a6c}'
    "@media(prefers-color-scheme:dark){path{fill:#40c8a0}}</style>"
    '<path fill-rule="evenodd" d="M5 15a1 1 0 0 1-2 0V4A4 4 0 0 1 7 0H10A4 4 0 0 1 14 4V8A4 4 0 0 1 10 12H8a1 1 0 0 1 0-2H10A2 2 0 0 0 12 8V4A2 2 0 0 0 10 2H7A2 2 0 0 0 5 4ZM7 3h3a1 1 0 0 1 1 1v4a1 1 0 0 1-1 1H7a1 1 0 0 1-1-1V4a1 1 0 0 1 1-1Z"/></svg>')

# The website's values under the website's names (pocket-site, src/styles/tokens.css).
_THEME_SHARED = """
  --r-sm:6px; --r-md:10px; --r-lg:16px; --r-pill:999px;
  --s-1:4px; --s-2:8px; --s-3:12px; --s-4:16px; --s-5:24px; --s-6:32px; --s-7:48px; --s-8:64px;
  --font-sans:"Inter var","Inter",system-ui,-apple-system,"Segoe UI",Roboto,"Helvetica Neue",Arial,"Noto Sans",sans-serif,"Apple Color Emoji","Segoe UI Emoji";
  --font-mono:ui-monospace,"SF Mono","SFMono-Regular","JetBrains Mono","Cascadia Code","Fira Code","Source Code Pro",Menlo,Consolas,"Liberation Mono",monospace;
  --fs-xs:clamp(.75rem,.72rem + .15vw,.8125rem); --fs-sm:clamp(.875rem,.85rem + .15vw,.9375rem);
  --fs-base:clamp(1rem,.97rem + .18vw,1.0625rem); --fs-md:clamp(1.125rem,1.07rem + .3vw,1.25rem);
  --fs-lg:clamp(1.35rem,1.22rem + .66vw,1.75rem); --fs-xl:clamp(1.85rem,1.55rem + 1.5vw,2.75rem);
  --lh-tight:1.12; --lh:1.6; --tracking-tight:-.02em; --tracking-wide:.14em;
  --glass-blur:blur(12px) saturate(120%);
  --ease:cubic-bezier(.22,1,.36,1); --ease-in-out:cubic-bezier(.65,0,.35,1);
  --dur-fast:140ms; --dur:260ms; --dur-slow:560ms;
  --container:1200px; --nav-h:64px;
"""
_THEME_DARK = """
  color-scheme:dark;
  --bg:#0a0c12; --bg-elev:#0e111a; --surface:#141826; --surface-2:#1b2030; --border:#262c3d; --scroll:#5b647c;
  --text:#e7ebf3; --text-dim:#aab2c5; --text-muted:#7f8aa3;
  --mark:#40c8a0; --accent:#40c8a0; --accent-bright:#5fe0bb; --accent-dim:#2c8e72; --on-accent:#04130e;
  --danger:#ff6b73; --on-danger:#26070a; --warning:#f2b65a;
  --glass-bg:rgba(20,24,38,.55); --glass-border:rgba(255,255,255,.08); --glass-hi:rgba(255,255,255,.10);
  --glass-shadow:0 8px 28px rgba(0,0,0,.45);
  --glow-accent:0 0 0 1px rgba(64,200,160,.25),0 12px 40px rgba(64,200,160,.18);
  --wash-1:rgba(64,200,160,.10); --wash-2:rgba(70,90,160,.10);
"""
# The website is dark only. This is the panel's own light theme in the same character.
_THEME_LIGHT = """
  color-scheme:light;
  --bg:#f3f5fa; --bg-elev:#eaeef6; --surface:#ffffff; --surface-2:#edf1f8; --border:#d5dcea; --scroll:#8892aa;
  --text:#141826; --text-dim:#434d65; --text-muted:#5b6680;
  --mark:#1f8a6c; --accent:#40c8a0; --accent-bright:#08735a; --accent-dim:#6fbfa6; --on-accent:#04130e;
  --danger:#bb2438; --on-danger:#ffffff; --warning:#8a5600;
  --glass-bg:rgba(255,255,255,.82); --glass-border:rgba(24,34,66,.11); --glass-hi:rgba(255,255,255,.95);
  --glass-shadow:0 8px 28px rgba(30,42,80,.09);
  --glow-accent:0 0 0 1px rgba(20,130,100,.20),0 10px 28px rgba(20,130,100,.20);
  --wash-1:rgba(64,200,160,.16); --wash-2:rgba(90,115,200,.11);
"""
CSS = (":root{" + _THEME_SHARED + _THEME_DARK + "}\n"
       "@media (prefers-color-scheme:light){:root:not([data-theme=dark]){" + _THEME_LIGHT + "}}\n"
       ":root[data-theme=light]{" + _THEME_LIGHT + "}\n") + r"""
/* ===== base ===== */
*,*::before,*::after { box-sizing:border-box }
html { -webkit-text-size-adjust:100%; text-size-adjust:100%; scroll-padding-top:calc(var(--nav-h) + var(--s-4));
  -webkit-font-smoothing:antialiased; overflow-x:clip; scrollbar-gutter:stable; background:var(--bg) }
body { margin:0; min-height:100svh; color:var(--text); font-family:var(--font-sans); font-size:var(--fs-sm); line-height:var(--lh) }
body::before { content:""; position:fixed; inset:0; z-index:-1; pointer-events:none; background:
  radial-gradient(60rem 40rem at 78% -8%,var(--wash-1),transparent 60%),
  radial-gradient(50rem 38rem at 6% 4%,var(--wash-2),transparent 55%) }
h1,h2,h3 { margin:0; line-height:var(--lh-tight); font-weight:600; letter-spacing:var(--tracking-tight); text-wrap:balance }
p,li { text-wrap:pretty }
a { color:var(--accent-bright); text-decoration:none; text-underline-offset:.18em; transition:color var(--dur-fast) var(--ease) }
a:hover { text-decoration:underline }
svg { display:block } .ic { width:18px; height:18px; flex:none; fill:none; stroke:currentColor; stroke-width:1.6; stroke-linecap:round; stroke-linejoin:round }
code,pre,.mono,td.mono { font-family:var(--font-mono); font-size:.92em }
code { padding:.12em .38em; border-radius:var(--r-sm); background:var(--surface-2); border:1px solid var(--border);
  color:var(--accent-bright); font-size:.86em; overflow-wrap:anywhere }
pre { background:var(--bg-elev); border:1px solid var(--border); color:var(--text-dim); padding:var(--s-4) var(--s-5);
  border-radius:var(--r-md); overflow-x:auto; line-height:1.5; white-space:pre-wrap; overflow-wrap:anywhere }
pre code { padding:0; border:0; background:none; color:inherit; font-size:inherit }
hr { border:0; border-top:1px solid var(--border); margin:var(--s-4) 0 }
.small { font-size:var(--fs-xs); color:var(--text-dim) }
.sr { position:absolute; width:1px; height:1px; margin:-1px; overflow:hidden; clip-path:inset(50%); white-space:nowrap }
::selection { background:color-mix(in srgb,var(--accent) 30%,transparent); color:var(--text) }
:focus-visible { outline:2px solid var(--accent-bright); outline-offset:2px; border-radius:var(--r-sm) }
.wrap { width:100%; max-width:var(--container); margin-inline:auto; padding-inline:var(--s-5) }
main { padding-block:var(--s-5) var(--s-8) }
@media (hover:hover) and (pointer:fine) {
  ::-webkit-scrollbar { width:12px; height:12px } ::-webkit-scrollbar-track,::-webkit-scrollbar-corner { background:transparent }
  ::-webkit-scrollbar-thumb { background:var(--scroll) content-box; border:3px solid transparent; border-radius:var(--r-pill) }
  ::-webkit-scrollbar-thumb:hover { background-color:var(--text-muted) } ::-webkit-scrollbar-button { display:none }
}
@supports not selector(::-webkit-scrollbar) { * { scrollbar-width:thin; scrollbar-color:var(--scroll) transparent } }

/* ===== top bar. The blur sits on ::before: on the header itself it would hold the phone's bottom bar. ===== */
.top { position:sticky; top:0; z-index:100; padding-top:env(safe-area-inset-top); margin-bottom:var(--s-2) }
.top::before { content:""; position:absolute; inset:0; z-index:-1; border-bottom:1px solid var(--glass-border);
  background:var(--glass-bg); -webkit-backdrop-filter:var(--glass-blur); backdrop-filter:var(--glass-blur) }
.vt .top::before { background:linear-gradient(var(--glass-bg),var(--glass-bg)),var(--bg) }      /* a part of a transition can't blur what is behind it */
.top .wrap { display:flex; align-items:center; gap:var(--s-3); height:var(--nav-h) }
.brand { display:inline-flex; align-items:center; gap:var(--s-2); min-width:0; color:var(--text); font-weight:600 }
.brand:hover { text-decoration:none } .brand .mark { color:var(--mark); width:26px; height:26px; flex:none; transition:transform var(--dur) var(--ease) }
.brand:hover .mark { transform:translateY(-1px) }
.brand .word { font-family:var(--font-mono); font-size:var(--fs-sm); letter-spacing:-.01em; overflow:hidden; text-overflow:ellipsis; white-space:nowrap }
.brand .sub { color:var(--text-muted); font-size:var(--fs-xs); letter-spacing:var(--tracking-wide); text-transform:uppercase }
.nav { display:flex; align-items:center; gap:2px; margin-inline:auto }
.tab,.more>summary { position:relative; display:inline-flex; align-items:center; gap:.4em; padding:.45em .75em; border-radius:var(--r-md);
  color:var(--text-dim); font-weight:500; white-space:nowrap; cursor:pointer; list-style:none; user-select:none;
  transition:color var(--dur-fast) var(--ease),background-color var(--dur-fast) var(--ease) }
.more>summary::-webkit-details-marker { display:none }
.tab:hover,.more>summary:hover,.more[open]>summary { color:var(--text); background:var(--surface-2); text-decoration:none }
.tab .ic,.more .dots { display:none }
.tab.on,.more>summary.on { color:var(--accent-bright); background:none }
.tab .at,.more .at { position:absolute; inset:0; z-index:-1; border-radius:var(--r-md);
  background:color-mix(in srgb,var(--accent) 12%,transparent); border:1px solid color-mix(in srgb,var(--accent) 30%,transparent) }
.tab.bad { color:var(--danger) } .count { display:inline-grid; place-items:center; min-width:1.5em; height:1.5em; padding:0 .4em; border-radius:var(--r-pill);
  background:var(--danger); color:var(--on-danger); font-size:.75rem; font-weight:700; line-height:1 }
.more { position:relative } .more>summary .chev { width:14px; height:14px; transition:transform var(--dur) var(--ease) }
.more[open]>summary .chev { transform:rotate(180deg) }
.menu { position:absolute; right:0; top:calc(100% + var(--s-2)); width:min(34rem,92vw); display:grid; grid-template-columns:1fr 1fr; gap:2px; padding:var(--s-3);
  border:1px solid var(--border); border-radius:var(--r-lg); background:var(--bg-elev); box-shadow:0 16px 40px -12px rgba(0,0,0,.5);
  transform-origin:88% 0; animation:drop var(--dur) var(--ease) }
@keyframes drop { from { opacity:0; transform:translateY(-8px) scale(.98) } }
.menu a { display:grid; grid-template-columns:auto 1fr; gap:0 var(--s-3); align-items:center; padding:var(--s-2) var(--s-3); border-radius:var(--r-md); color:var(--text); font-weight:500 }
.menu a:hover,.menu a.on { background:var(--surface-2); text-decoration:none } .menu a.on { color:var(--accent-bright) }
.menu a .chip { grid-row:1/3 } .menu small { color:var(--text-muted); font-size:var(--fs-xs); font-weight:400; line-height:1.35 }
.menu .slim { display:none }
.acts { display:flex; align-items:center; gap:var(--s-1) }
.acts .bare { display:grid; place-items:center; width:38px; height:38px; min-height:0; padding:0; border:0; border-radius:var(--r-md); background:none; color:var(--text-dim); box-shadow:none }
.acts .bare:hover { color:var(--text); background:var(--surface-2); transform:none }
/* closing also fades, where the browser can (Chrome 131, Safari 18.4, Firefox 143) */
.more::details-content,.ask::details-content { opacity:0; transition:opacity var(--dur-fast) var(--ease),content-visibility var(--dur-fast) allow-discrete }
.more[open]::details-content,.ask[open]::details-content { opacity:1 }

/* ===== cards ===== */
.box,.glass { position:relative; background:var(--glass-bg); border:1px solid var(--glass-border); border-radius:var(--r-lg); box-shadow:var(--glass-shadow) }
.box::before,.glass::before { content:""; position:absolute; inset:-1px 0 auto; height:1px; margin-inline:var(--r-lg); pointer-events:none;
  background:linear-gradient(90deg,transparent,var(--glass-hi),transparent) }
.box { padding:var(--s-5); margin:var(--s-4) 0 }
.box h2 { display:flex; align-items:center; gap:var(--s-3); flex-wrap:wrap; font-size:var(--fs-md) }
.box h3 { margin:var(--s-4) 0 var(--s-2); color:var(--text-dim); font-size:var(--fs-xs); text-transform:uppercase; letter-spacing:.1em }
.box>:first-child,.box h2+*,.wrap>.box:first-child { margin-top:0 } .box h2 { margin-bottom:var(--s-3) } .box>:last-child { margin-bottom:0 }
.box p>form,.box>form,.box p>.btn { margin:0 .35rem .45rem 0 }
.chip { display:grid; place-items:center; flex:none; width:32px; height:32px; border-radius:var(--r-md); color:var(--accent-bright);
  background:color-mix(in srgb,var(--accent) 10%,transparent); border:1px solid color-mix(in srgb,var(--accent) 22%,transparent) }
.chip.warn { color:var(--warning); background:color-mix(in srgb,var(--warning) 11%,transparent); border-color:color-mix(in srgb,var(--warning) 32%,transparent) }
.chip.bad { color:var(--danger); background:color-mix(in srgb,var(--danger) 11%,transparent); border-color:color-mix(in srgb,var(--danger) 35%,transparent) }
.chip.big { width:40px; height:40px } .chip.big .ic { width:21px; height:21px }
.grid2 { display:grid; grid-template-columns:1fr 1fr; gap:var(--s-4) } .grid2>* { margin:0 }
.statgrid { display:grid; grid-template-columns:repeat(auto-fit,minmax(150px,1fr)); gap:var(--s-3) } .stat { padding:var(--s-3) var(--s-4); border:1px solid var(--border); border-radius:var(--r-md); background:var(--surface) }
.stat .lbl { color:var(--text-dim); font-size:var(--fs-xs) } .stat .val { font-size:var(--fs-lg); font-weight:700; line-height:1.3; font-variant-numeric:tabular-nums } .stat .val small { color:var(--text-dim); font-size:var(--fs-sm); font-weight:500 }
.cardgrid { display:grid; grid-template-columns:repeat(auto-fit,minmax(min(290px,100%),1fr)); gap:var(--s-4) } .cardgrid>.box { margin:0 }
.box.danger-zone { border-color:color-mix(in srgb,var(--danger) 35%,transparent);
  background:linear-gradient(180deg,color-mix(in srgb,var(--danger) 8%,transparent),transparent 60%),var(--glass-bg) }
.lede { max-width:62ch; margin:var(--s-3) 0 0; color:var(--text-dim); font-size:var(--fs-base) }
.eyebrow { display:inline-flex; align-items:center; gap:var(--s-2); margin:0; color:var(--accent-bright); font-size:var(--fs-xs); font-weight:600;
  letter-spacing:var(--tracking-wide); text-transform:uppercase }
.eyebrow::before { content:""; width:1.6em; height:1px; background:linear-gradient(90deg,var(--accent),transparent) }

/* ===== the path from the internet to the apps. The lines here are for a page without the script, which draws its own. ===== */
.path { position:relative; padding:var(--s-4) var(--s-5) var(--s-5); margin-bottom:var(--s-4) }
.path>* { position:relative }
.path>header { display:flex; align-items:center; gap:var(--s-2) var(--s-3); flex-wrap:wrap; margin-bottom:var(--s-4); min-height:36px }
.path h2 { margin-right:auto; font-size:var(--fs-md) }
.path>header .told { color:var(--text-dim); font-size:var(--fs-xs); font-variant-numeric:tabular-nums; transition:opacity var(--dur) }
.path a.pill:hover { text-decoration:none; border-color:var(--danger) }
.pway { position:relative; display:grid; grid-template-columns:160px 60px minmax(0,1fr) }
.phome { position:relative; display:grid; grid-template-columns:minmax(0,1.05fr) 52px minmax(0,1.05fr) 52px minmax(0,2.3fr); grid-template-rows:auto;
  padding:26px var(--s-4) var(--s-4); border:1px dashed color-mix(in srgb,var(--accent-dim) 75%,transparent); border-radius:22px; background:color-mix(in srgb,var(--accent) 3%,transparent) }
.phome>.where { position:absolute; top:-.95em; left:var(--s-4); padding:.3em .85em; border-radius:var(--r-pill); border:1px dashed var(--accent-dim); z-index:3;
  background:color-mix(in srgb,var(--accent) 10%,var(--bg-elev)); color:var(--accent-bright); font-family:var(--font-mono); font-size:var(--fs-xs); line-height:1.2; letter-spacing:var(--tracking-wide); text-transform:uppercase }
.pnode { position:relative; display:flex; flex-direction:column; gap:var(--s-2); min-width:0; padding:var(--s-4); border:1px solid var(--glass-border); border-radius:var(--r-lg);
  background:color-mix(in srgb,var(--surface) 80%,transparent); transition:border-color var(--dur-slow) var(--ease),background-color var(--dur-slow) var(--ease),opacity var(--dur) var(--ease),box-shadow var(--dur) var(--ease) }
.pnode .hd { display:flex; align-items:center; gap:var(--s-3); min-width:0; color:inherit } .pnode .hd:hover { text-decoration:none } .pnode .hd>span:last-child { min-width:0 }
.pnode .hd::after { content:""; position:absolute; inset:0; border-radius:inherit } .pnode .hd:focus-visible { outline:0 } .pnode .hd:focus-visible::after { outline:2px solid var(--accent-bright); outline-offset:2px; border-radius:var(--r-lg) }
.pnode .hd>span>b { display:block; font-size:var(--fs-base); font-weight:600; letter-spacing:var(--tracking-tight); line-height:1.25 }
.pnode .tech { display:block; color:var(--text-muted); font-family:var(--font-mono); font-size:var(--fs-xs); line-height:1.35; overflow:hidden; text-overflow:ellipsis; white-space:nowrap }
.pnode .say { color:var(--text-dim); line-height:1.4 } .pnode .fact { display:flex; justify-content:space-between; gap:var(--s-2); color:var(--text-muted); font-size:var(--fs-xs); line-height:1.3; font-variant-numeric:tabular-nums; white-space:nowrap } .pnode .ms { color:var(--accent-bright) }
.pnode .btn,.pnode .act { position:relative; z-index:1; align-self:start; margin-top:auto }
.pnode[data-s=up] { border-color:color-mix(in srgb,var(--accent-dim) 70%,transparent); background:color-mix(in srgb,color-mix(in srgb,var(--accent) 6%,var(--surface)) 82%,transparent) } .pnode[data-s=up] .tech { color:var(--accent-bright) }
.pnode[data-s=off] { border-style:dashed; border-color:var(--border) }
.p-net { align-self:start; margin-top:26px } .p-net .chip,:is([data-s=off],[data-s=new])>.hd>.chip { color:var(--text-dim); background:var(--surface-2); border-color:var(--border) }
.pnode:is([data-s=down],[data-s=crash],[data-s=bad]),.pfail { border-color:color-mix(in srgb,var(--danger) 55%,transparent); background:color-mix(in srgb,var(--danger) 9%,var(--surface)) }
:is([data-s=down],[data-s=crash],[data-s=bad])>.hd>.chip,.pfail .chip { color:var(--danger); background:color-mix(in srgb,var(--danger) 12%,transparent); border-color:color-mix(in srgb,var(--danger) 35%,transparent) }
:is([data-s=down],[data-s=crash],[data-s=bad])>.say { color:var(--danger) }
/* a box lights up when the light passes it; its edge also catches the light that follows the pointer */
.pnode::before,.pfail::before { content:""; position:absolute; inset:-1px; padding:1px; border-radius:inherit; pointer-events:none; opacity:var(--near,0); transition:opacity .4s; background:radial-gradient(130px circle at var(--ex,0) var(--ey,0),var(--accent-bright),transparent 75%);
  -webkit-mask:linear-gradient(#000 0 0) content-box,linear-gradient(#000 0 0); -webkit-mask-composite:xor; mask-composite:exclude }
.halo { position:absolute!important; left:0; top:0; width:440px; height:440px; margin:-220px 0 0 -220px; border-radius:50%; pointer-events:none; opacity:0; transition:opacity .5s var(--ease); background:radial-gradient(closest-side,color-mix(in srgb,var(--accent) 17%,transparent),color-mix(in srgb,var(--accent) 6%,transparent) 45%,transparent) }
.beam-box { position:absolute!important; inset:0; overflow:hidden; border-radius:inherit; pointer-events:none } .wire { position:absolute; inset:0; z-index:2; width:100%; height:100%; pointer-events:none }
/* tunnel: one strand for each live connection to Cloudflare. Web server: its last answer times. */
.strands { flex:1; display:flex; flex-direction:column; justify-content:space-evenly; gap:5px; min-height:34px } .strands i { position:relative; display:block; height:2px; border-radius:2px; overflow:clip; background:var(--border) } .strands i.on { background:color-mix(in srgb,var(--accent) 42%,transparent) }
.strands b { position:absolute; inset:0; opacity:0; background:linear-gradient(90deg,transparent 30%,var(--accent-bright) 95%) }
.bars { flex:1; display:flex; align-items:flex-end; gap:3px; min-height:34px } .bars i { flex:1; min-height:3px; border-radius:2px; background:var(--accent); opacity:.55; transform-origin:50% 100% } .bars i:last-child { opacity:1; background:var(--accent-bright) } .bars i.none { background:var(--border); opacity:1 }
/* the apps */
.picos { display:flex; flex-wrap:wrap; gap:12px 10px; padding-top:var(--s-2) } .pico { position:relative; z-index:1; display:grid; place-items:center; width:36px; height:36px; border-radius:var(--r-md); color:var(--accent-bright);
  background:color-mix(in srgb,var(--accent) 10%,var(--surface)); border:1px solid color-mix(in srgb,var(--accent) 26%,transparent); transition:transform var(--dur) var(--ease),background-color var(--dur-slow) var(--ease),border-color var(--dur-slow) var(--ease),color var(--dur-slow) var(--ease),opacity var(--dur) var(--ease),box-shadow var(--dur) var(--ease) }
.pico:hover,.pico.lit { transform:translateY(-2px); text-decoration:none; background:color-mix(in srgb,var(--accent) 22%,var(--surface)); border-color:var(--accent-bright); box-shadow:0 4px 18px color-mix(in srgb,var(--accent) 30%,transparent) }
.pico,.pnode .hd { -webkit-tap-highlight-color:transparent } .pico .ic { width:19px; height:19px; transition:opacity var(--dur-fast) }
.pico .t { position:absolute; inset:0; display:grid; place-content:center; font:600 10px/1.05 var(--font-mono); font-style:normal; text-align:center; opacity:0; transition:opacity var(--dur-fast) } .pico.told .ic { opacity:0 } .pico.told .t { opacity:1 }
.pico.asked { opacity:.55 }
.pico:is([data-s=down],[data-s=crash],[data-s=bad],.mute) { color:var(--danger); background:color-mix(in srgb,var(--danger) 13%,var(--surface)); border-color:color-mix(in srgb,var(--danger) 50%,transparent) }
.pico:is([data-s=down],[data-s=crash],[data-s=bad],.mute)::after { content:"!"; position:absolute; right:-6px; top:-7px; width:16px; height:16px; border-radius:50%; background:var(--danger); color:var(--on-danger); font:700 11px/16px var(--font-sans); text-align:center }
.pico.mute { color:var(--warning); background:color-mix(in srgb,var(--warning) 12%,var(--surface)); border-color:color-mix(in srgb,var(--warning) 45%,transparent) } .pico.mute::after { background:var(--warning); color:#231603 }
.pico:is([data-s=off],[data-s=new]) { color:var(--text-muted); background:var(--surface-2); border-color:var(--border) }
.pico.busy::before,.pfail.busy .chip::before { content:""; position:absolute; inset:-5px; border-radius:50%; background:conic-gradient(transparent 25%,var(--accent-bright)); -webkit-mask:radial-gradient(closest-side,transparent calc(100% - 3px),#000 calc(100% - 2px)); mask:radial-gradient(closest-side,transparent calc(100% - 3px),#000 calc(100% - 2px)); animation:turn .9s linear infinite }
.pfail .chip { position:relative }
/* lines without the script */
.plink { position:relative; align-self:start; height:2px; margin-top:calc(var(--s-4) + 16px) } .pway>.plink { margin-top:calc(26px + var(--s-4) + 16px) }
.plink::before { content:""; position:absolute; inset:0 5px; border-radius:2px; background:var(--accent-dim) } .plink[data-l=idle]::before { background:var(--border) }
.plink[data-l=cut]::before { background:repeating-linear-gradient(90deg,var(--danger) 0 5px,transparent 5px 10px) } .plink[data-l=held]::before { background:repeating-linear-gradient(90deg,var(--warning) 0 5px,transparent 5px 10px) }
.stop { position:absolute; right:-9px; top:50%; z-index:3; width:18px; height:18px; margin-top:-9px; padding:2px; border-radius:50%; color:var(--on-danger); background:var(--danger); stroke-width:2.6 }
.plink .stop { display:none } .plink:is([data-l=cut],[data-l=held]) .stop { display:block } .plink[data-l=held] .stop { background:var(--warning); color:#231603 }
.p-tunnel { grid-area:1/1/-1/2 } .l2 { grid-area:1/2 } .p-web { grid-area:1/3/-1/4 } .l3 { grid-area:1/4 } .p-apps { grid-area:1/5 } .phome.f1 { grid-template-rows:auto auto } .phome.f2 { grid-template-rows:auto auto auto }
.fork { grid-column:4; position:relative; margin:calc(var(--s-4) + 16px) -1px 34px 16px; border:2px dashed var(--danger); border-width:0 0 2px 2px; border-radius:0 0 0 14px } .fork .stop { top:auto; bottom:-10px }
.pfail { grid-column:5; position:relative; display:flex; align-items:center; gap:var(--s-3); min-height:68px; margin-top:var(--s-3); padding:var(--s-2) var(--s-3) var(--s-2) var(--s-4); border:1px solid color-mix(in srgb,var(--danger) 55%,transparent); border-radius:var(--r-lg); transition:background-color .7s var(--ease),border-color .7s var(--ease),opacity .3s,transform .3s }
.pfail .txt { flex:1; min-width:0; line-height:1.35 } .pfail b { font-weight:600; letter-spacing:var(--tracking-tight) } .pfail .txt span { display:block; color:var(--text-dim); font-size:var(--fs-xs) } .pfail form { flex:none } .pmore { grid-column:5; margin:var(--s-2) 0 0 }
.pfail i.throb,.pnode i.throb { position:absolute; inset:-1px; border-radius:inherit; pointer-events:none; box-shadow:0 0 26px color-mix(in srgb,var(--danger) 38%,transparent); animation:throb 2.6s var(--ease-in-out) infinite } @keyframes throb { 0%,100% { opacity:.15 } 50% { opacity:1 } }
.pfail.well { border-color:var(--accent); background:color-mix(in srgb,var(--accent) 9%,var(--surface)) } .pfail.well .chip { color:var(--accent-bright); background:color-mix(in srgb,var(--accent) 12%,transparent); border-color:color-mix(in srgb,var(--accent) 35%,transparent) } .pfail.well :is(.throb,form) { visibility:hidden }
/* with the script */
.fx .plink::before,.fx .stop { opacity:0 } .fx .fork { border-color:transparent }
.path.pick .pnode:not(.lit),.path.pick .pico:not(.lit),.path.pick .pfail:not(.lit) { opacity:.38 } .path.pick .p-apps:not(.lit) { opacity:1 } .path.pick .pnode.lit { border-color:var(--accent-bright); box-shadow:0 0 26px color-mix(in srgb,var(--accent) 20%,transparent) }
/* first load: hidden from the first picture on, so that the script doesn't have to take them away again; without the script they come after a moment */
.intro .path:not(.fx) :is(.pnode,.pfail,.where,.plink,.fork) { animation:hold 2.6s } @keyframes hold { from,to { opacity:0 } }
.path.rise .pnode,.path.rise .pico,.path.rise .pfail,.path.rise .where { opacity:0; transform:translateY(6px); transition:none } .path.rise .up { opacity:1!important; transform:none!important; transition:opacity .4s var(--ease),transform .5s var(--ease) }
/* what is it, how is it, what can I do */
.pop { position:absolute; z-index:90; width:min(312px,calc(100vw - 24px)); padding:var(--s-4); border:1px solid color-mix(in srgb,var(--accent-dim) 80%,transparent); border-radius:var(--r-lg); background:color-mix(in srgb,var(--bg-elev) 94%,transparent); -webkit-backdrop-filter:var(--glass-blur); backdrop-filter:var(--glass-blur); box-shadow:0 18px 44px -10px rgba(0,0,0,.55),0 0 0 1px color-mix(in srgb,var(--accent) 8%,transparent);
  opacity:0; transform:translateY(6px) scale(.985); visibility:hidden; pointer-events:none; transition:opacity var(--dur-fast) var(--ease),transform var(--dur) var(--ease),visibility 0s .15s }
.pop.show { opacity:1; transform:none; visibility:visible; transition-delay:0s } .pop.pinned { pointer-events:auto; border-color:var(--accent-bright) } .pop.wrong { border-color:color-mix(in srgb,var(--danger) 60%,transparent) }
.pop .hd { display:flex; align-items:center; gap:var(--s-3) } .pop .hd b { font-size:var(--fs-base); letter-spacing:var(--tracking-tight); line-height:1.2 } .pop .hd small { display:block; color:var(--text-muted); font-family:var(--font-mono); font-size:var(--fs-xs); font-weight:400; letter-spacing:0 }
.pop .st { display:flex; align-items:center; gap:.6em; margin-left:auto; color:var(--text-dim); font-size:var(--fs-xs); white-space:nowrap } .pop.wrong .st { color:var(--danger) } .pop.wrong .chip { color:var(--danger); background:color-mix(in srgb,var(--danger) 12%,transparent); border-color:color-mix(in srgb,var(--danger) 35%,transparent) }
.pop p { margin:var(--s-2) 0 0; color:var(--text-dim); font-size:var(--fs-xs); line-height:1.5 } .pop p.adr { overflow:hidden; text-overflow:ellipsis; white-space:nowrap; font-family:var(--font-mono) } .pop .ans { color:var(--text) }
.pop .does { display:none; flex-wrap:wrap; gap:var(--s-2); margin-top:var(--s-3) } .pop.pinned .does { display:flex; animation:settle var(--dur) var(--ease) } .pop.quiet .does { animation:none } .pop .tap { color:var(--text-muted) } .pop.pinned .tap { display:none }
.pop .btn,.pop button { padding:.62em 1em; font-size:var(--fs-xs) }

/* ===== tiles ===== */
.tiles { display:grid; grid-template-columns:repeat(4,minmax(0,1fr)); gap:var(--s-4); margin-bottom:var(--s-4) }
.tile { display:flex; flex-direction:column; min-width:0; padding:var(--s-4) var(--s-4) var(--s-3) }
.tile .lbl { display:flex; align-items:center; gap:var(--s-2); color:var(--text-dim); font-size:var(--fs-xs); font-weight:600; letter-spacing:.1em; text-transform:uppercase }
.tile .lbl .ic { width:16px; height:16px; color:var(--accent-bright) }
.tile .val { margin-top:var(--s-1); font-size:var(--fs-lg); font-weight:700; line-height:1.25; letter-spacing:var(--tracking-tight); font-variant-numeric:tabular-nums }
.tile .val small { display:inline-block; margin-left:.2em; color:var(--text-dim); font-size:var(--fs-sm); font-weight:500; letter-spacing:0 }
.dg { position:relative; display:inline-block; clip-path:inset(0) } .dg b { visibility:hidden; font-weight:inherit }
.dg i { position:absolute; left:0; top:0; white-space:pre; font-style:normal; transition:transform .7s var(--ease) }
.chart { position:relative; height:46px; margin-top:var(--s-2); touch-action:pan-y }
.chart .clip { position:absolute; inset:-3px 0 0; overflow:clip } .chart .clip>div { position:absolute; inset:3px 0 0 }
.chart svg { width:100%; height:100%; overflow:visible } .chart .ln { fill:none; stroke:var(--accent); stroke-width:2; stroke-linejoin:round; stroke-linecap:round; vector-effect:non-scaling-stroke }
.chart .ar { fill:var(--accent); opacity:.12 }
.chart .now,.chart .pt { position:absolute; left:100%; top:0; width:8px; height:8px; margin:-4px 0 0 -6px; border-radius:50%; background:var(--accent-bright); box-shadow:0 0 0 2px var(--surface); transition:transform .5s var(--ease) }
.chart .pt { left:0; margin-left:-4px; opacity:0; transition:opacity var(--dur-fast) } .chart .rule { position:absolute; top:0; bottom:0; left:0; width:1px; background:var(--text-muted); opacity:0; transition:opacity var(--dur-fast) }
.chart.at .pt { opacity:1 } .chart.at .rule { opacity:.5 } .chart.at .now { opacity:0 }
.cells { display:flex; gap:2px; height:22px; margin:auto 0 0 } .cells i { flex:1; border-radius:2px; background:var(--border) } .cells i.g { background:var(--accent); opacity:.8 } .cells i.b { background:var(--danger) }
.cap { display:flex; justify-content:space-between; gap:var(--s-2); margin:var(--s-2) 0 0; color:var(--text-muted); font-size:var(--fs-xs); line-height:1.35; font-variant-numeric:tabular-nums; white-space:nowrap }
.cap>* { overflow:hidden; text-overflow:ellipsis } .cap.whole { white-space:normal }

/* ===== services and readings ===== */
.duo { display:grid; grid-template-columns:minmax(0,2fr) minmax(0,1fr); gap:var(--s-4); align-items:start } .duo>*,.side>* { margin:0 }
.duo>.side:first-child { position:static } .side { display:grid; grid-template-columns:minmax(0,1fr); gap:var(--s-4); position:sticky; top:calc(var(--nav-h) + var(--s-4)) }
.svcs { display:grid; grid-template-columns:repeat(2,minmax(0,1fr)); gap:0 var(--s-5); list-style:none; margin:0; padding:0 }
.svc { position:relative; display:grid; grid-template-columns:34px minmax(0,1fr) auto 34px; align-items:center; gap:0 var(--s-3); min-height:56px; margin-inline:calc(-1*var(--s-2)); padding:7px var(--s-2); border-top:1px solid color-mix(in srgb,var(--border) 70%,transparent);
  transition:background-color var(--dur) var(--ease) }
.svc:hover { background:color-mix(in srgb,var(--surface-2) 60%,transparent) } .svc:target { background:color-mix(in srgb,var(--accent) 9%,transparent) }
.svc>.chip { grid-row:1/3; width:34px; height:34px; transition:color var(--dur-slow) var(--ease),background-color var(--dur-slow) var(--ease),border-color var(--dur-slow) var(--ease) }
.svc .who { grid-area:1/2; align-self:end; min-width:0; line-height:1.3; overflow:hidden; text-overflow:ellipsis; white-space:nowrap } .svc .who b { font-weight:600; letter-spacing:var(--tracking-tight) } .svc .who small { margin-left:.3em; color:var(--text-muted); font-family:var(--font-mono); font-size:.72rem }
.svc .st { grid-area:1/3; align-self:end; display:flex; align-items:center; gap:.6em; color:var(--text-dim); font-size:var(--fs-xs); line-height:1.5; white-space:nowrap }
.svc .adr,.svc .why { grid-area:2/2/3/4; align-self:start; min-width:0; overflow:hidden; text-overflow:ellipsis; white-space:nowrap; color:var(--text-muted); font-size:var(--fs-xs); line-height:1.45 } .svc .adr a { font-family:var(--font-mono) } .host { color:var(--text-muted) }
.svc .why { display:none; color:var(--text-dim) } .svc .why a { margin-left:.8em; font-weight:600 }
.svc .act { grid-area:1/4/3/5 } .svc .act button { width:34px; height:34px; min-height:0; padding:0; border-radius:var(--r-md) } .svc .act .lb { position:absolute; clip-path:inset(50%) }
.svc:is([data-s=down],[data-s=crash],[data-s=bad]) { background:color-mix(in srgb,var(--danger) 9%,transparent) }
.svc:is([data-s=down],[data-s=crash],[data-s=bad]) .stt { color:var(--danger); font-weight:600 } .svc:is([data-s=down],[data-s=crash],[data-s=bad],[data-s=new]) .why { display:block } .svc:is([data-s=down],[data-s=crash],[data-s=bad],[data-s=new]) .adr { display:none }
.svc:is([data-s=down],[data-s=crash],[data-s=bad])>.chip { color:var(--danger); background:color-mix(in srgb,var(--danger) 12%,transparent); border-color:color-mix(in srgb,var(--danger) 35%,transparent) }
.svc:is([data-s=down],[data-s=crash],[data-s=bad]) .act button { color:var(--text); border-color:color-mix(in srgb,var(--danger) 45%,transparent) }
.svc:is([data-s=off],[data-s=new])>.chip { color:var(--text-muted); background:var(--surface-2); border-color:var(--border) }
.dot { display:inline-block; flex:none; width:9px; height:9px; margin-right:.45rem; border-radius:50%; background:var(--accent); box-shadow:0 0 0 3px color-mix(in srgb,var(--accent) 18%,transparent);
  transition:background-color var(--dur-slow) var(--ease),border-radius var(--dur-slow) var(--ease),transform var(--dur-slow) var(--ease),box-shadow var(--dur-slow) var(--ease) }
.st .dot { margin-right:0; width:8px; height:8px }
.dot.down,.dot.degraded,:is([data-s=down],[data-s=crash],[data-s=bad]) .dot { background:var(--danger); border-radius:2px; transform:rotate(45deg); box-shadow:0 0 0 3px color-mix(in srgb,var(--danger) 18%,transparent) }
.dot.off,[data-s=off] .dot,[data-s=new] .dot { background:transparent; box-shadow:inset 0 0 0 2px var(--text-muted) }
.jobs { margin-top:var(--s-4); border-top:1px solid var(--border) } .jobs>summary { display:flex; align-items:center; gap:var(--s-2); padding:var(--s-3) 0; color:var(--text-dim); font-weight:600; cursor:pointer; list-style:none }
.jobs>summary::-webkit-details-marker { display:none } .jobs>summary:hover { color:var(--text) } .jobs>summary .ic { width:16px; height:16px; transition:transform var(--dur) var(--ease) } .jobs[open]>summary .ic { transform:rotate(180deg) }
.jobs[open]>.svcs { animation:settle var(--dur) var(--ease) }
.read { margin:0; border-top:1px solid var(--border) } .read>div { display:grid; grid-template-columns:max-content minmax(0,1fr); gap:0 var(--s-3); padding:10px 0; border-bottom:1px solid var(--border) } .read>div:last-child { border-bottom:0; padding-bottom:0 }
.read dt { color:var(--text-dim) } .read dd span[title] { display:inline-block } .read dd { margin:0; text-align:right; font-variant-numeric:tabular-nums; line-height:1.45; overflow-wrap:anywhere } .read dd small { display:block; color:var(--text-muted); font-size:var(--fs-xs) } .read .bar { grid-column:1/-1 }
.doing { display:grid; gap:var(--s-3); margin:var(--s-3) 0 0; padding:0; list-style:none } .doing li { display:flex; align-items:center; justify-content:space-between; gap:var(--s-3) } .doing p { margin:0; line-height:1.35 } .doing small { display:block; color:var(--text-muted); font-size:var(--fs-xs) }
.foot { display:flex; align-items:center; justify-content:space-between; gap:var(--s-2) var(--s-4); flex-wrap:wrap; margin:var(--s-4) 0 0; padding:var(--s-3) var(--s-5); color:var(--text-dim); font-size:var(--fs-xs) }
.ver { margin:var(--s-5) 0 0; color:var(--text-muted); font-size:var(--fs-xs); text-align:center } .flash.ver { color:var(--text); text-align:left }
.foot .live { display:inline-flex; align-items:center; gap:.7em } .foot .dot { margin:0; width:8px; height:8px }

/* ===== catalog ===== */
.phead { margin:0 0 var(--s-5) } .phead h1 { font-size:var(--fs-lg) } .phead .lede { margin-top:var(--s-2); max-width:86ch; font-size:var(--fs-sm) }
.cluster { display:flex; align-items:baseline; flex-wrap:wrap; gap:var(--s-1) var(--s-3); margin:var(--s-5) 0 var(--s-3); font-size:var(--fs-md) }
.cluster small { color:var(--text-muted); font-size:var(--fs-sm); font-weight:400; letter-spacing:0 }
.apps { display:grid; grid-template-columns:repeat(3,minmax(0,1fr)); gap:var(--s-4); margin:0; padding:0; list-style:none }
.app { display:flex; flex-direction:column; gap:var(--s-3); padding:var(--s-5); transition:border-color var(--dur) var(--ease),transform var(--dur) var(--ease) }
.app:hover { border-color:var(--accent-dim) }
.app .hd { display:grid; grid-template-columns:auto minmax(0,1fr) auto; align-items:center; gap:var(--s-3) } .app h3 { font-size:var(--fs-md); overflow:hidden; text-overflow:ellipsis; white-space:nowrap; line-height:1.3 }
.app .adr { display:block; color:var(--text-muted); font-family:var(--font-mono); font-size:var(--fs-xs); overflow:hidden; text-overflow:ellipsis; white-space:nowrap } .app .pill { align-self:start }
.app p { margin:0; color:var(--text-dim); line-height:1.55 } .app .fine { font-size:var(--fs-xs); color:var(--text-muted) }
.app .end { position:relative; display:flex; align-items:center; justify-content:space-between; gap:var(--s-3); min-height:40px; margin-top:auto; padding-top:var(--s-1) }
.ask>summary { list-style:none } .ask>summary::-webkit-details-marker { display:none }
.ask>summary .x { display:none } .ask[open]>summary { position:absolute; right:0; top:var(--s-1); width:40px; padding-inline:0 } .ask[open]>summary .go { display:none } .ask[open]>summary .x { display:block }
.ask form { position:absolute; inset:var(--s-1) 48px auto 0; display:flex; gap:var(--s-2); animation:slide var(--dur) var(--ease) } .ask input { flex:1; min-width:0; margin:0; height:40px } .ask button { height:40px; padding-inline:1.3em } .ask[open]>summary { height:40px }
.ask[open]~* { visibility:hidden }
@keyframes slide { from { opacity:0; transform:translateX(14px) } }
.app .adr i { font-family:var(--font-sans); font-style:normal }

/* ===== sign in ===== */
.door { display:grid; place-content:center; min-height:100svh; padding:var(--s-5) var(--s-4) } .door .glass { width:min(25rem,calc(100vw - 2*var(--s-4))); padding:var(--s-6) }
.door .brand { justify-content:center; margin-bottom:var(--s-5) } .door .brand .mark { width:34px; height:34px } .door .brand .word { font-size:var(--fs-md) }
.door h1 { font-size:var(--fs-lg) } .door label { display:block; margin:var(--s-5) 0 var(--s-2); color:var(--text-dim); font-weight:500 } .door input[type=password] { display:block; width:100%; height:46px; margin:0 }
.door button { width:100%; margin-top:var(--s-4); min-height:46px } .door p { margin:var(--s-2) 0 0; color:var(--text-dim) }

/* ===== small parts ===== */
.pill,.badge,.health-banner { display:inline-flex; align-items:center; gap:.4em; padding:.3em .75em; border-radius:var(--r-pill); font-size:var(--fs-xs); font-weight:500; line-height:1.2; letter-spacing:0;
  color:var(--text-dim); background:var(--surface-2); border:1px solid var(--border); white-space:nowrap }
.pill.ok,.health-ok.health-banner { color:var(--accent-bright); background:color-mix(in srgb,var(--accent) 10%,transparent); border-color:color-mix(in srgb,var(--accent) 28%,transparent) }
.pill.warn,.health-warn.health-banner { color:var(--warning); background:color-mix(in srgb,var(--warning) 10%,transparent); border-color:color-mix(in srgb,var(--warning) 32%,transparent) }
.pill.down,.health-err.health-banner { color:var(--danger); background:color-mix(in srgb,var(--danger) 10%,transparent); border-color:color-mix(in srgb,var(--danger) 35%,transparent) }
.ok { color:var(--accent-bright) } .err { color:var(--danger) }
.metrics { display:grid; grid-template-columns:max-content minmax(0,1fr); gap:var(--s-2) var(--s-4); margin:0; align-items:baseline } .metrics dt { color:var(--text-dim) } .metrics dd { margin:0; font-variant-numeric:tabular-nums; overflow-wrap:anywhere }
.bar { height:6px; margin-top:var(--s-2); border-radius:var(--r-pill); background:var(--surface-2); overflow:hidden } .bar>span { display:block; height:100%; border-radius:inherit; background:linear-gradient(90deg,var(--accent-dim),var(--accent)); transform-origin:0 50%; transition:width .5s var(--ease) }
.bar.warn>span { background:var(--warning) } .bar.danger>span { background:var(--danger) }
svg.spark { display:block; margin-block:var(--s-3) } svg.spark .ln { fill:none; stroke:var(--accent); stroke-width:1.5; stroke-linejoin:round; stroke-linecap:round; vector-effect:non-scaling-stroke } svg.spark .ar { fill:var(--accent); opacity:.12 }
.flash,.warn-box { display:flow-root; padding:var(--s-3) var(--s-5); margin:0 0 var(--s-4); border-radius:var(--r-md); border:1px solid var(--border); background:var(--surface); color:var(--text) }
.flash { animation:settle var(--dur) var(--ease) } @keyframes settle { from { opacity:0; transform:translateY(-8px) } }
.flash.ok { border-color:color-mix(in srgb,var(--accent) 32%,transparent); background:color-mix(in srgb,var(--accent) 9%,var(--surface)) }
.flash.warn,.warn-box { border-color:color-mix(in srgb,var(--warning) 35%,transparent); background:color-mix(in srgb,var(--warning) 8%,var(--surface)) }
.flash.err { border-color:color-mix(in srgb,var(--danger) 40%,transparent); background:color-mix(in srgb,var(--danger) 9%,var(--surface)) }
.flash.row { display:flex; align-items:center; gap:var(--s-2) var(--s-3); flex-wrap:wrap } .flash.row>.ic { color:var(--danger) } .flash.warn.row>.ic { color:var(--warning) } .flash.row .grow { flex:1 1 16rem; min-width:0 }
.flash .shut { float:right; width:28px; height:28px; min-height:0; margin:-2px -10px 0 var(--s-2); padding:5px; border:0; background:none; color:var(--text-dim) }
.warn-box ul { margin:var(--s-2) 0; padding-left:1.4rem } .warn-box li { margin:var(--s-1) 0 }

/* ===== buttons and forms ===== */
button,.btn { display:inline-flex; align-items:center; justify-content:center; gap:var(--s-2); max-width:100%; padding:.7em 1.25em; border:1px solid var(--glass-border); border-radius:var(--r-pill);
  background:var(--surface-2); color:var(--text); font:600 var(--fs-sm)/1 var(--font-sans); letter-spacing:.01em; text-decoration:none; white-space:nowrap; cursor:pointer;
  transition:transform var(--dur-fast) var(--ease),background-color var(--dur-fast) var(--ease),border-color var(--dur-fast) var(--ease),box-shadow var(--dur-fast) var(--ease),color var(--dur-fast) var(--ease) }
button:hover,.btn:hover { transform:translateY(-1px); border-color:var(--accent-dim); color:var(--accent-bright); text-decoration:none } button:active,.btn:active { transform:none }
button .ic,.btn .ic { width:16px; height:16px }
button.primary,.btn.primary { background:var(--accent); border-color:transparent; color:var(--on-accent); box-shadow:var(--glow-accent) }
button.primary:hover,.btn.primary:hover { background:color-mix(in srgb,var(--accent) 82%,#fff); color:var(--on-accent) }
button.danger { background:var(--danger); border-color:transparent; color:var(--on-danger) } button.danger:hover { background:color-mix(in srgb,var(--danger) 85%,#fff); color:var(--on-danger) }
a.btn.danger { background:color-mix(in srgb,var(--danger) 9%,transparent); border-color:color-mix(in srgb,var(--danger) 38%,transparent); color:var(--danger) } a.btn.danger:hover { background:color-mix(in srgb,var(--danger) 16%,transparent); border-color:var(--danger) }
button.small,.btn.small { padding:.6em 1em; font-size:var(--fs-xs); color:inherit } button.small.danger { color:var(--on-danger) } a.btn.small.danger { color:var(--danger) } button.small.primary { color:var(--on-accent) } .btn.small:hover { color:var(--accent-bright) }
button.quiet { padding:.55em .8em; border-color:transparent; background:none; color:var(--text-dim); font-size:var(--fs-xs) } button.quiet:hover { border-color:var(--border); background:var(--surface-2); color:var(--accent-bright) }
button[disabled] { opacity:.55; cursor:default; transform:none }
form { display:inline-block; max-width:100%; margin:0 } form.block { display:block; margin-top:var(--s-3) }
input[type=password],input[type=text],input[type=search],input[type=number],input:not([type]),select,textarea { min-width:0; max-width:100%; padding:.6em .85em; margin:.15rem .3rem .15rem 0; border:1px solid var(--border); border-radius:var(--r-md);
  background:var(--bg-elev); color:var(--text); font:400 var(--fs-sm)/1.4 var(--font-sans); transition:border-color var(--dur-fast) var(--ease) }
input::placeholder { color:var(--text-muted); opacity:1 } input:hover,select:hover { border-color:var(--scroll) } input:focus-visible,select:focus-visible,textarea:focus-visible { outline-offset:0; border-color:transparent; border-radius:var(--r-md) }
/* restart: the arrow turns while the script runs, then its exit code decides */
.act .ok-ic,.act .no-ic { display:none } .act[data-b=busy] .go-ic { animation:turn 1s linear infinite } @keyframes turn { to { transform:rotate(360deg) } }
.act[data-b=ok] .go-ic,.act[data-b=err] .go-ic { display:none } .act[data-b=ok] .ok-ic,.act[data-b=err] .no-ic { display:block } .act[data-b=ok] button { color:var(--accent-bright) } .act[data-b=err] button { color:var(--danger) }
.act .ok-ic path { stroke-dasharray:16; animation:draw .45s var(--ease-in-out) both } @keyframes draw { from { stroke-dashoffset:16 } to { stroke-dashoffset:0 } } .act[data-b=busy] button { cursor:progress; color:var(--text) }
.msg { grid-column:1/-1; position:relative; margin:var(--s-2) 0 var(--s-1); padding:var(--s-3) var(--s-6) var(--s-3) var(--s-4); border:1px solid color-mix(in srgb,var(--danger) 40%,transparent); border-radius:var(--r-md); background:var(--surface); animation:settle var(--dur) var(--ease); transition:opacity var(--dur-fast),transform var(--dur-fast) }
.msg pre { margin:var(--s-2) 0; padding:var(--s-2) var(--s-3); font-size:var(--fs-xs) } .msg button { position:absolute; right:6px; top:6px; width:30px; height:30px; min-height:0; padding:6px; border:0; background:none }

/* ===== tables, uploads ===== */
.tablewrap { overflow-x:auto; border:1px solid var(--border); border-radius:var(--r-md); margin-top:var(--s-3); background:var(--surface) } table { width:100%; border-collapse:collapse } .tablewrap table { min-width:640px }
th,td { padding:.6rem .85rem; text-align:left; border-bottom:1px solid var(--border); white-space:nowrap } thead th { background:var(--surface-2); color:var(--text-dim); font-size:var(--fs-xs); font-weight:600; letter-spacing:.06em; text-transform:uppercase }
tbody tr:last-child td { border-bottom:0 } tbody tr:hover { background:color-mix(in srgb,var(--surface-2) 55%,transparent) } td.path { max-width:340px; overflow:hidden; text-overflow:ellipsis } td.long { min-width:15rem; white-space:normal; overflow-wrap:anywhere }
/* the honeypot's counts: name, number, bar */
.facets { display:grid; grid-template-columns:repeat(auto-fit,minmax(210px,1fr)); gap:var(--s-4) var(--s-6) } .frow { display:grid; grid-template-columns:minmax(0,1fr) auto; gap:3px var(--s-3); padding:3px 0; font-size:var(--fs-sm) }
.fn { overflow-wrap:anywhere } .fc { color:var(--text-dim); font-variant-numeric:tabular-nums } .fb { grid-column:1/-1; height:3px; border-radius:2px; overflow:hidden; background:var(--border) } .fb span { display:block; height:100%; background:var(--accent) }
tr.health-ok td:first-child::before { content:"\25CF "; color:var(--accent) } tr.health-err td:first-child::before { content:"\25C6 "; color:var(--danger) } tr.health-off td:first-child::before { content:"\25CB "; color:var(--text-muted) }
.dropzone { border:2px dashed var(--border); border-radius:var(--r-lg); padding:var(--s-6); text-align:center; cursor:pointer; color:var(--text-dim); transition:border-color var(--dur-fast),background-color var(--dur-fast) } .dropzone.drag,.dropzone:hover { border-color:var(--accent-dim); background:color-mix(in srgb,var(--accent) 5%,transparent) }
.progress { height:6px; border-radius:var(--r-pill); background:var(--surface-2); overflow:hidden; margin-top:var(--s-3) } #upload-bar { height:100%; background:var(--accent); width:0; transition:width .2s }
details>summary.small { cursor:pointer; padding:var(--s-1) 0 }

/* ===== first load of a session: one second, once ===== */
.intro .settle { animation:rise .55s var(--ease) both; animation-delay:calc(var(--i,0)*55ms) } @keyframes rise { from { opacity:0; transform:translateY(14px) } }
.intro .path:not(.fx) :is(.pnode,.pfail,.plink) { animation:hold 1.6s linear } @keyframes hold { 0%,99% { opacity:0 } }
.intro .bar>span { animation:fill .8s .25s var(--ease) both } @keyframes fill { from { transform:scaleX(0) } }
.intro .chart .clip,.intro .cells { animation:out .9s .25s var(--ease-in-out) both } .intro .chart .clip>div { animation:in .9s .25s var(--ease-in-out) both } .intro .chart { overflow-x:clip } .intro .chart .now { animation:pop .3s 1.05s var(--ease) both }
@keyframes out { from { transform:translateX(-100%) } } @keyframes in { from { transform:translateX(100%) } } @keyframes pop { from { opacity:0 } } .intro .cells { animation-name:rise }

/* ===== between pages (Chrome 126, Safari 18.2, Firefox 162; others just load the page) ===== */
@media (prefers-reduced-motion:no-preference) {
  @view-transition { navigation:auto }
  .nav .at { view-transition-name:at }
  /* What is new is there at once, and parts only slide to their new place. No fade: on a busy computer the old picture is
     sometimes gone before the new one is there, and that one dark frame is the flicker. */
  ::view-transition-old(*) { display:none } ::view-transition-new(*) { animation:none }
  ::view-transition-group(at) { animation-duration:320ms; animation-timing-function:var(--ease) }
  /* While something slides, the browser shows pictures instead of the page, and they swallow every click. So the page
     itself takes no part, and the layer with the pictures lets clicks through. */
  :root { view-transition-name:none } ::view-transition { pointer-events:none }
  /* A change inside the page: only these parts take part, the rest is not touched. */
  .vt { view-transition-name:none } .vt .top { view-transition-name:top } .vt #alerts { view-transition-name:alerts } .vt #path { view-transition-name:path } .vt .tiles { view-transition-name:tiles } .vt .duo { view-transition-name:duo } .vt .foot { view-transition-name:foot } .vt .pop.show { view-transition-name:pop }
}

/* ===== narrower ===== */
@media (max-width:1080px) { .brand .sub { display:none } .tab,.more>summary { padding-inline:.55em } .duo { grid-template-columns:minmax(0,1fr) } .side { position:static } .side:last-child { grid-template-columns:repeat(auto-fit,minmax(min(300px,100%),1fr)); align-items:start } .apps { grid-template-columns:1fr 1fr } .tiles { grid-template-columns:1fr 1fr } }
@media (max-width:980px) { .brand .word { display:none } .door .word { display:block } .grid2 { grid-template-columns:1fr }
  /* the path goes down the page: internet, then the phone with tunnel and web server side by side, then the apps */
  .pway { grid-template-columns:minmax(0,1fr) } .p-net { margin:0; padding-block:var(--s-3); align-self:auto } .pway>.plink.l1 { width:2px; height:34px; margin:0 0 0 59px } .plink.l1::before { inset:3px 0 } .plink.l1 .stop,.plink.l3 .stop { right:-8px; top:50% }
  .phome { grid-template-columns:minmax(0,1fr) 34px minmax(0,1fr); padding:26px 14px 14px 26px } .p-tunnel { grid-area:1/1 } .l2 { grid-area:1/2 } .p-web { grid-area:1/3 } .plink.l3 { grid-area:2/3; width:2px; height:26px; margin:0 0 0 31px } .plink.l3::before { inset:3px 0 } .p-apps { grid-area:3/1/4/-1 }
  .phome>.where { left:82px } .fork { display:none } .pfail,.pmore { grid-column:1/-1; grid-row:auto!important } .phome.phome { grid-template-rows:none }
  }
@media (max-width:720px) {
  .wrap { padding-inline:var(--s-4) } main { padding-block:var(--s-3) calc(96px + env(safe-area-inset-bottom)) } :root { --nav-h:56px } html { scroll-padding-bottom:calc(76px + env(safe-area-inset-bottom)) } .acts { margin-left:auto } .brand .word { display:block }
  .nav { position:fixed; inset:auto 0 0; z-index:100; display:grid; grid-auto-flow:column; grid-auto-columns:minmax(0,1fr); gap:0; margin:0; padding:6px var(--s-2) calc(6px + env(safe-area-inset-bottom)); background:var(--bg-elev); border-top:1px solid var(--border) }
  .tab.wide { display:none } .menu .slim { display:grid } .more { position:static } .more>summary { width:100% }
  .tab,.more>summary { flex-direction:column; justify-content:center; gap:3px; min-height:50px; padding:4px 0; font-size:.72rem; line-height:1.2 } .tab .ic,.more .dots { display:block; width:21px; height:21px } .more>summary .chev { display:none } .tab .at,.more .at { inset:0 1px }
  .menu { position:fixed; inset:auto var(--s-3) calc(72px + env(safe-area-inset-bottom)); width:auto; max-height:70svh; overflow-y:auto; transform-origin:88% 100%; animation-name:lift } @keyframes lift { from { opacity:0; transform:translateY(12px) scale(.98) } } .menu a { min-height:52px }
  button,button.small,.btn { min-height:44px } summary.small:not(.btn) { min-height:44px; line-height:44px; padding-block:0 } input:not([type]) { min-height:44px; font-size:1rem } .acts .bare { width:44px; height:44px } .box { padding:var(--s-4) } .path { padding:var(--s-4) var(--s-3) var(--s-3) } .path>header .told { order:9; flex-basis:100% } .path .told:empty { display:none } .path h2 { flex:1 0 100%; font-size:var(--fs-md) } .path>header form { margin-left:auto } .path>header form button { min-height:44px } .path>header { min-height:0; margin-bottom:var(--s-3) } .pico { width:44px; height:44px } .pico .ic { width:21px; height:21px } .picos { gap:12px 9px }
  .tiles { gap:var(--s-3) } .tile { padding:var(--s-3) } .tile .val { font-size:1.35rem } .tile .val small { display:block; margin:0; font-size:var(--fs-xs); line-height:1.4 } .tile .cap :nth-child(2) { display:none }
  .svcs { grid-template-columns:minmax(0,1fr) } .svc { min-height:62px; grid-template-columns:34px minmax(0,1fr) auto 44px } .svc .who small { display:none } .svc .act button { width:44px; height:44px; border-color:var(--glass-border) }
  .apps { grid-template-columns:1fr } .app { padding:var(--s-4) } .app .end:empty { display:none } .ask:not([open])>summary { padding-inline:1.7em } .app .end,.ask input { min-height:44px } .ask input,.ask button,.ask[open]>summary { height:44px } .ask[open]>summary { width:44px } .ask form { right:52px } .flash.row .grow { flex:1 1 10rem }
  input[type=password],input[type=text],select { min-height:44px; font-size:1rem } .phead { margin-bottom:var(--s-5) } .foot { padding-inline:var(--s-4) } td.path { max-width:160px } .box>table,.box>form>table { display:block; overflow-x:auto }
}
@media (max-width:480px) {
  .cap.since { white-space:normal; min-height:2.7em }
  .phome { grid-template-columns:minmax(0,1fr) 18px minmax(0,1fr); padding-inline:22px 10px } .phome>.pnode { padding:var(--s-3) 10px } .pnode .hd { gap:8px } .phome>.pnode>.hd>.chip { width:28px; height:28px } .phome>.pnode .hd>span>b { font-size:.9rem; letter-spacing:-.02em } .phome>.pnode .tech { font-size:.68rem; letter-spacing:-.02em }
  .pfail { flex-wrap:wrap; padding-block:var(--s-3) } .pfail form { flex:1 0 100% } .pfail form button { width:100% }
}
@media (max-width:380px) { .phome>.pnode .hd { gap:6px } .phome>.pnode>.hd>.chip { width:24px; height:24px } .phome>.pnode .hd>span>b { font-size:.84rem } .phome>.pnode .tech { font-size:.64rem } }
@media (prefers-reduced-motion:reduce) { *,*::before,*::after { animation-duration:.001ms!important; animation-delay:0s!important; animation-iteration-count:1!important; transition-duration:.001ms!important } }
"""


# Serve the CSS from a cached, content-hashed route (smaller pages + browser
# caching). ?v=<hash> changes only when the CSS changes, so it caches hard.
_CSS_VER = hashlib.sha256(CSS.encode("utf-8")).hexdigest()[:12]


# ---------- the panel's script ----------
# Everything works without it: it only adds live numbers, restarts without a page change and
# motion. Each movement shows something that happened: a value that changed, a check that came
# back, a script that ended. Nothing runs while the tab is hidden or if motion is switched off.
PANEL_JS = r"""(function () {
"use strict";
var D = document, H = D.documentElement, calm = matchMedia("(prefers-reduced-motion: reduce)");
function $(s, r) { return (r || D).querySelector(s); }
function $$(s, r) { return Array.prototype.slice.call((r || D).querySelectorAll(s)); }
function still() { return calm.matches || D.hidden || !H.animate; }
function data(el, k) { try { return JSON.parse(el.dataset[k]); } catch (_) { return null; } }
var intro = H.classList.contains("intro");
if (intro) setTimeout(function () { H.classList.remove("intro"); }, 2600);

/* ---- times: the server writes UTC, the reader wants their own clock ---- */
function clock(ms, s) { return new Date(ms).toLocaleTimeString([], {hour: "2-digit", minute: "2-digit", second: s ? "2-digit" : undefined, hourCycle: "h23"}); }
function localTimes(root) {
  $$("time[datetime]", root).forEach(function (t) {
    var d = new Date(t.dateTime);
    if (!isNaN(d)) t.textContent = (d.toDateString() === new Date().toDateString() ? "" :
      d.toLocaleDateString([], {day: "numeric", month: "short"}) + ", ") + clock(d);
  });
}
localTimes();

/* ---- numbers roll to their new value ---- */
function roll(el, to) {
  to = String(to);
  if (!el || el._to === to) return;
  var from = el._to || el.textContent; el._to = to;
  if (still()) { el.textContent = to; el._dg = null; return; }
  if (!el._dg || from.replace(/\d/g, "0") !== to.replace(/\d/g, "0")) {
    el.textContent = ""; el._dg = []; el._sr = el.appendChild(D.createElement("span")); el._sr.className = "sr";
    var show = el.appendChild(D.createElement("span")); show.setAttribute("aria-hidden", "true");
    var old = from && from.length === to.length ? from : to.replace(/\d/g, "0");
    to.split("").forEach(function (c, i) {
      if (!/\d/.test(c)) { show.appendChild(D.createTextNode(c)); el._dg.push(null); return; }
      var g = show.appendChild(D.createElement("span")), b = g.appendChild(D.createElement("b")), s = g.appendChild(D.createElement("i"));
      g.className = "dg"; b.textContent = c; s.textContent = "0\n1\n2\n3\n4\n5\n6\n7\n8\n9";
      s.style.transform = "translateY(-" + (/\d/.test(old[i]) ? old[i] : 0) * 10 + "%)"; el._dg.push(s);
    });
    void el.offsetWidth;
  }
  el._sr.textContent = to;
  to.split("").forEach(function (c, i) { if (el._dg[i]) el._dg[i].style.transform = "translateY(-" + c * 10 + "%)"; });
}
$$(".roll").forEach(function (el) {
  var v = el.textContent;
  if (!intro || still()) { el._to = v; return; }
  setTimeout(function () { roll(el, v); }, 180);
});

/* ---- small charts ---- */
var KEEP = 90;
function Chart(box) {
  var c = data(box, "c"), svg = $("svg", box), ln = $(".ln", box), ar = $(".ar", box), now = $(".now", box), pt = $(".pt", box),
      cap = box.nextElementSibling, capHtml = cap.innerHTML, day = !!c.v, v = c.v || [], t = [], self = {};
  function y(x) { return 40 - 40 * (Math.min(c.hi, Math.max(c.lo, x)) - c.lo) / ((c.hi - c.lo) || 1); }
  function draw() {
    var a = "", b = "", seg = [], off = day ? 0 : KEEP - v.length;
    v.concat([null]).forEach(function (x, i) {
      if (x != null) { seg.push((i + off) + "," + y(x).toFixed(1)); return; }
      if (!seg.length) return;
      a += "M" + seg.join(" ");
      b += "M" + seg.join(" ") + " " + seg[seg.length - 1].split(",")[0] + ",40 " + seg[0].split(",")[0] + ",40Z";
      seg = [];
    });
    ln.setAttribute("d", a); ar.setAttribute("d", b);
  }
  function mark(x) { now.hidden = false; now.style.transform = "translateY(" + (y(x) / 40 * box.clientHeight).toFixed(1) + "px)"; }
  self.push = function (x) {
    if (x == null || isNaN(x)) return;
    if (x > c.hi) c.hi = x * 1.15;
    if (day) { v[v.length - 1] = x; draw(); mark(x); return; }     // the last point is "now"
    v.push(x); t.push(Date.now()); if (v.length > KEEP) { v.shift(); t.shift(); }
    draw(); mark(x);
    if (!still() && v.length > 1) svg.animate([{transform: "translateX(" + 100 / (KEEP - 1) + "%)"}, {transform: "none"}],
      {duration: 420, easing: "cubic-bezier(.22,1,.36,1)"});
  };
  if (day) { var l = v.length - 1; while (l > 0 && v[l] == null) l--; mark(v[l]); }
  else svg.setAttribute("viewBox", "0 0 " + (KEEP - 1) + " 40");
  /* point at a moment: its time and value replace the line below the chart */
  function at(e) {
    var r = box.getBoundingClientRect(), n = day ? v.length : KEEP, off = n - v.length,
        i = Math.round((e.clientX - r.left) / r.width * (n - 1)) - off;
    i = Math.max(0, Math.min(v.length - 1, i));
    if (v[i] == null) return leave();
    var px = (i + off) / (n - 1) * r.width;
    pt.style.transform = "translate(" + px.toFixed(1) + "px," + (y(v[i]) / 40 * r.height).toFixed(1) + "px)";
    $(".rule", box).style.transform = "translateX(" + px.toFixed(1) + "px)";
    cap.innerHTML = "<span></span><span></span>";
    cap.firstChild.textContent = clock(day ? (c.t + (i + .5) * c.dt) * 1000 : t[i]);
    cap.lastChild.textContent = v[i].toFixed(c.d) + c.u;
    box.classList.add("at");
  }
  function leave() { box.classList.remove("at"); cap.innerHTML = capHtml; }
  box.addEventListener("pointermove", at); box.addEventListener("pointerdown", at); box.addEventListener("pointerleave", leave);
  return self;
}
var charts = {};
$$(".chart").forEach(function (b) { charts[b.id] = Chart(b); });

/* ---- the path card -------------------------------------------------------------------------
   One canvas draws the lines and the light. Its loop runs only while something moves: a check, a
   pointer, a repair. A light always stands for a question that goes out or an answer that came. */
var svcBox = $("#svc"), ANS = (svcBox && data(svcBox, "ans")) || {};
function stamp(s) { return clock(s * 1000); }
var Path = (function () {
  var root = $("#path"), cv = D.createElement("canvas"), g = cv.getContext && cv.getContext("2d");
  if (!root || !g) return null;
  var halo = D.createElement("div"), under = D.createElement("div"), way, W = 0, H = 0, tall = false, pal = {}, dot,
      S = {}, routes = {}, forks = {}, bed = [], lights = [], rings = [], sparks = [], cells = [], edges = [], boxes = {}, jobs = [], raf = 0, last = 0,
      sel = null, flowAt = 0, asking = false, words = "", quiet = 0, held = {}, later = null, webMs = (svcBox && data(svcBox, "web")) || [];
  halo.className = "halo"; under.className = "beam-box"; under.appendChild(halo); cv.className = "wire"; cv.setAttribute("aria-hidden", "true");
  function node(k) { return $(".pnode[data-k=" + k + "]", root); }
  function app(k) { return $('.pico[data-k="' + k + '"]', root); }

  /* -- lines: rounded polylines, one point every 3 px -- */
  function line(p, r, s) {
    var x = [], y = [], i, a = p[0];
    function to(b) { var n = Math.max(1, Math.round(Math.hypot(b[0] - a[0], b[1] - a[1]) / 3)); for (var j = 0; j < n; j++) { x.push(a[0] + (b[0] - a[0]) * j / n); y.push(a[1] + (b[1] - a[1]) * j / n); } a = b; }
    for (i = 1; i < p.length; i++) {
      var c = p[i], d = p[i + 1];
      if (!d) { to(c); break; }
      var l1 = Math.hypot(c[0] - a[0], c[1] - a[1]), l2 = Math.hypot(d[0] - c[0], d[1] - c[1]), q = Math.min(r, l1 / 2, l2 / 2);
      if (q < 1) { to(c); continue; }
      to([c[0] - (c[0] - a[0]) / l1 * q, c[1] - (c[1] - a[1]) / l1 * q]);
      var e = [c[0] + (d[0] - c[0]) / l2 * q, c[1] + (d[1] - c[1]) / l2 * q], n = Math.max(2, Math.round(q / 2));
      for (var j = 0; j < n; j++) { var t = j / n, u = 1 - t; x.push(u * u * a[0] + 2 * u * t * c[0] + t * t * e[0]); y.push(u * u * a[1] + 2 * u * t * c[1] + t * t * e[1]); }
      a = e;
    }
    x.push(a[0]); y.push(a[1]);
    return {x: x, y: y, n: x.length - 1, s: s || "ok", from: 0, to: 1, lit: 0, want: 0, soft: 0, mend: 0, cross: 1, flick: 0};
  }
  function measure() {
    var o = way.getBoundingClientRect(), k = Math.min(2, devicePixelRatio || 1);
    W = o.width; H = o.height; if (!W) return;
    cv.width = Math.round(W * k); cv.height = Math.round(H * k); g.setTransform(k, 0, 0, k, 0, 0);
    function R(el) { var r = el.getBoundingClientRect(); return {l: r.left - o.left, r: r.right - o.left, t: r.top - o.top, b: r.bottom - o.top, x: (r.left + r.right) / 2 - o.left, y: (r.top + r.bottom) / 2 - o.top}; }
    var net = R(node("net")), tun = R(node("tunnel")), web = R(node("web")), all = R(node("apps")), tc = R($(".chip", node("tunnel"))), wc = R($(".chip", node("web"))),
        y = Math.round(tc.y) + .5, tx = all.l + 8.5, rows = {}, state = {};
    $$(".plink", root).forEach(function (l, i) { state["l" + (i + 1)] = l.dataset.l; });
    tall = all.t > web.b;
    var mid = Math.round((web.b + all.t) / 2) + .5, x3 = Math.round(wc.x) + .5, x1 = Math.round(tc.x) + .5,
        start = tall ? [[x3, web.b + 1], [x3, mid], [tx, mid]] : [[web.r + 1, y], [tx, y]];
    boxes = {"#net": net, "#tunnel": tun, "#web": web};
    S = {l1: line(tall ? [[x1, net.b + 1], [x1, tun.t - 1]] : [[net.r + 1, y], [tun.l - 1, y]], 0, state.l1), l2: line([[tun.r + 1, y], [web.l - 1, y]], 0, state.l2)};
    routes = {}; forks = {}; bed = [];
    $$(".pico", root).forEach(function (el) {
      var p = R(el), ry = Math.round(p.t - 6) + .5, bad = /^(down|crash|bad)$/.test(el.dataset.s);
      (rows[ry] = rows[ry] || []).push(p.x); boxes[el.dataset.k] = p;
      routes[el.dataset.k] = line(start.concat([[tx, ry], [p.x, ry], [p.x, p.t]]), 7, state.l3);
      var up = line([[p.x, ry], [p.x, p.t]], 0, bad ? "bad" : state.l3); up.soft = 1; up.k = el.dataset.k; bed.push(up);
    });
    var ys = Object.keys(rows).map(Number).sort(function (a, b) { return a - b; });
    S.l3 = line(start.concat([[tx, ys[ys.length - 1] || y]]), 7, state.l3);
    ys.forEach(function (ry) { var l = line([[tx, ry], [Math.max.apply(0, rows[ry]), ry]], 0, state.l3); l.soft = 1; bed.push(l); });
    $$(".pfail", root).forEach(function (el, i) {
      var f = R(el), x = tall ? all.l - 12.5 - i * 6 : web.r + 19.5 - i * 7, fy = Math.round(f.y) + .5;
      forks[el.dataset.k] = line(tall ? [[tx, mid], [x, mid], [x, fy], [f.l, fy]] : [[x, y], [x, fy], [f.l, fy]], 12, state.l3 === "ok" || state.l3 === "cut" ? "bad" : "idle");
      if (el.classList.contains("well")) { forks[el.dataset.k].mend = 1; forks[el.dataset.k].cross = 0; }
      forks[el.dataset.k].lead = line(tall ? start : [[web.r + 1, y], [x, y]], 7);
    });
    if (sel) { aim(sel); [S.l1, S.l2, S.l3].concat(bed, [routes, forks].reduce(function (a, o) { return a.concat(Object.keys(o).map(function (k) { return o[k]; })); }, [])).forEach(function (l) { l.lit = l.want; }); }
    var under = lights.filter(function (l) { return !l.there && l.end; }); lights = []; edges = []; cells = []; rings = []; sparks = [];      /* they belong to the old lines */
    under.forEach(function (l) { l.end(); });
    if (raf) cancelAnimationFrame(raf); frame(performance.now(), 1);          /* a new size empties the canvas: fill it before anybody sees that */
  }
  function colours() {
    kept = false;
    var c = getComputedStyle(D.documentElement), v = function (n) { return c.getPropertyValue(n).trim(); };
    pal = {accent: v("--accent"), bright: v("--accent-bright"), dim: v("--accent-dim"), danger: v("--danger"), warn: v("--warning"), border: v("--border"), dark: c.colorScheme !== "light"};
    dot = D.createElement("canvas"); dot.width = dot.height = 64;
    var q = dot.getContext("2d"), r = q.createRadialGradient(32, 32, 0, 32, 32, 32);
    r.addColorStop(0, pal.dark ? "#fff" : pal.bright); r.addColorStop(.12, pal.bright); r.addColorStop(.3, pal.accent + "66"); r.addColorStop(1, pal.accent + "00");
    q.fillStyle = r; q.fillRect(0, 0, 64, 64);
  }

  /* -- drawing -- */
  function stroke(l, a, b, w, c, al) {
    if (al <= .004 || b <= a) return;
    g.globalAlpha = Math.min(1, al); g.lineWidth = w; g.strokeStyle = c; g.beginPath();
    var i = Math.floor(a), f = a - i, j = Math.floor(b);
    g.moveTo(l.x[i] + ((l.x[i + 1] === undefined ? l.x[i] : l.x[i + 1]) - l.x[i]) * f, l.y[i] + ((l.y[i + 1] === undefined ? l.y[i] : l.y[i + 1]) - l.y[i]) * f);
    for (i++; i <= j; i++) g.lineTo(l.x[i], l.y[i]);
    if (b > j && j < l.n) g.lineTo(l.x[j] + (l.x[j + 1] - l.x[j]) * (b - j), l.y[j] + (l.y[j + 1] - l.y[j]) * (b - j));
    g.stroke();
  }
  function draw(l, now) {
    var a = l.n * l.from, b = l.n * l.to, k = l.soft ? .42 : 1, back = sel ? 1 - .72 * (1 - l.lit) : 1, up = l.lit;
    if (!l.soft) stroke(l, 0, l.n, 6, pal.border, .28 * back);                                      /* the track */
    stroke(l, 0, l.n, 1, pal.border, (l.soft ? .75 : .9) * back);
    if (l.s === "ok") {
      stroke(l, a, b, 9, pal.accent, (.045 + .10 * up) * k * back); stroke(l, a, b, 4.5, pal.accent, (.10 + .22 * up) * k * back);   /* the glow */
      stroke(l, a, b, 1.6 + .7 * up, up > .5 ? pal.bright : pal.accent, (.62 + .38 * up) * (l.soft ? .55 + .45 * up : 1) * back);   /* the core */
    } else if (l.s === "bad" || l.s === "cut" || l.s === "held") {
      var c = l.s === "held" ? pal.warn : pal.danger, m = l.n * l.mend, f = now < l.flick ? (Math.random() < .35 ? .18 : .55 + Math.random() * .45) : .9;
      g.setLineDash([5, 5]); stroke(l, m, l.n * l.to, l.soft ? 1.5 : 2, c, f * (sel && !l.lit ? .4 : 1)); g.setLineDash([]);
      if (!l.soft) stroke(l, m, l.n * l.to, 8, c, .09 * f);
      if (m > 0) { stroke(l, 0, m, 9, pal.accent, .12); stroke(l, 0, m, 4.5, pal.accent, .3); stroke(l, 0, m, 2.2, pal.bright, 1); }
      if (!l.soft && l.to === 1 && l.cross > 0) cross(l.x[l.n], l.y[l.n], c, l.cross);
    }
  }
  function cross(x, y, c, al) {
    g.globalAlpha = al; g.fillStyle = c; g.beginPath(); g.arc(x, y, 9, 0, 7); g.fill();
    g.strokeStyle = pal.dark ? "#1c0609" : "#fff"; g.lineWidth = 2.2; g.beginPath(); g.moveTo(x - 3, y - 3); g.lineTo(x + 3, y + 3); g.moveTo(x + 3, y - 3); g.lineTo(x - 3, y + 3); g.stroke();
  }
  function round(b, d, r) { var x = b.l + d, y = b.t + d, w = b.r - b.l - 2 * d, h = b.b - b.t - 2 * d; g.beginPath(); if (g.roundRect) g.roundRect(x, y, w, h, r); else g.rect(x, y, w, h); }
  /* While only light moves, the lines are one picture that is made once. */
  var base = D.createElement("canvas"), kept = false;
  function frame(now, fill) {
    raf = 0; var turning = fill === 1 || !!sel || jobs.some(function (j) { return j.fn; });
    var dt = fill === 1 ? 0 : Math.min(50, now - (last || now)), live = false, i; last = now;
    jobs = jobs.filter(function (j) {
      j.t += dt; var t = Math.min(1, j.t / j.ms); if (j.fn) j.fn(j.ease ? 1 - Math.pow(1 - t, 3) : t);
      if (t < 1) return true; if (j.end) later_.push(j.end); return false;
    });
    later_.splice(0).forEach(function (f) { f(); });
    if (sel && !still() && now - flowAt > pace(sel)) { flowAt = now; stream(sel); }
    g.clearRect(0, 0, W, H); g.lineCap = "round"; g.lineJoin = "round";
    function one(l) { var d = l.want - l.lit; if (Math.abs(d) > .01) { l.lit += d * Math.min(1, dt / 90); live = true; } else l.lit = l.want; draw(l, now); if (now < l.flick) live = true; }
    if (kept && !turning) { g.save(); g.setTransform(1, 0, 0, 1, 0, 0); g.drawImage(base, 0, 0); g.restore(); }
    else {
      bed.forEach(one); one(S.l3); one(S.l1); one(S.l2); if (sel && routes[sel] && !forks[sel]) one(routes[sel]); for (i in forks) one(forks[i]);
      kept = !turning && !live; if (kept) { base.width = cv.width; base.height = cv.height; base.getContext("2d").drawImage(cv, 0, 0); }
    }
    cells = cells.filter(function (c) {                                      /* up in a quarter of a second, down in the rest */
      c.t += dt; var t = c.t / 560, p = c.p; if (t >= 1) return false; t = 1 - (1 - t) * (1 - t);
      g.globalAlpha = c.al * (t < .5 ? t * 2 : 2 - t * 2); g.fillStyle = pal.bright; round(p, 0, 10); g.fill(); return true;
    });
    g.globalCompositeOperation = pal.dark ? "lighter" : "source-over";
    edges = edges.filter(function (e) {                                      /* the edge of a box the light passes */
      e.t += dt; var t = e.t / 850, a; if (t >= 1) return false; a = t < .16 ? t / .16 : Math.pow((1 - t) / .84, 1.6);
      [[1, .95], [4, .3], [9, .14], [17, .07]].forEach(function (w) { g.globalAlpha = a * w[1]; g.lineWidth = w[0]; g.strokeStyle = w[0] === 1 ? pal.bright : pal.accent; round(e.p, .5, 15.5); g.stroke(); });
      return true;
    });
    lights = lights.filter(function (l) {
      var p = l.path; l.p += l.v * dt / 3; if (l.p >= l.stop && !l.there) { l.there = true; l.p = l.stop; if (l.end) later_.push(l.end); }
      if (l.there) { l.p = l.stop; l.tail -= l.v * dt; } if (l.tail <= 0) return false;
      for (var s = 0; s < 7; s++) stroke(p, Math.max(0, l.p - (s + 1) * l.tail / 21), Math.max(0, l.p - s * l.tail / 21), l.w * (1 - s * .1), s < 2 ? l.head : l.c, Math.pow(1 - s / 7, 1.7) * l.al);
      if (!l.there) { g.globalAlpha = l.al; i = Math.min(p.n, Math.round(l.p)); g.drawImage(dot, p.x[i] - l.r, p.y[i] - l.r, l.r * 2, l.r * 2); }
      return true;
    });
    rings = rings.filter(function (r) {
      r.t += dt; var t = r.t / r.ms; if (t >= 1) return false; if (t < 0) return true;
      var e = 1 - Math.pow(1 - t, 3); g.globalAlpha = (1 - t) * (1 - t) * r.al; g.strokeStyle = r.c; g.lineWidth = 2.6 * (1 - t) + .4; g.beginPath(); g.arc(r.x, r.y, r.a + (r.b - r.a) * e, 0, 7); g.stroke(); return true;
    });
    sparks = sparks.filter(function (s) {
      s.t += dt; if (s.t >= s.ms) return false; s.vy += .00042 * dt; s.x += s.vx * dt; s.y += s.vy * dt; var t = 1 - s.t / s.ms;
      g.globalAlpha = t; g.strokeStyle = t > .7 ? "#ffe9c9" : t > .4 ? pal.warn : pal.danger; g.lineWidth = 1.5 * t + .3; g.beginPath(); g.moveTo(s.x, s.y); g.lineTo(s.x - s.vx * 34, s.y - s.vy * 34); g.stroke(); return true;
    });
    g.globalCompositeOperation = "source-over"; g.globalAlpha = 1;
    later_.splice(0).forEach(function (f) { f(); });
    if (live || jobs.length || lights.length || rings.length || sparks.length || cells.length || edges.length || (sel && !still())) kick(); else last = 0;
  }
  var later_ = [], looks = 0;
  function kick() { if (!raf && S.l1) raf = requestAnimationFrame(frame); }
  function job(ms, fn, end, ease) { if (still()) { if (fn) fn(1); if (end) end(); kick(); return; } jobs.push({t: 0, ms: ms, fn: fn, end: end, ease: ease}); kick(); }
  function wait(ms, end) { job(ms, null, end); }
  function send(l, o, end) {
    if (still()) { if (end) end(); return; }
    o = o || {}; lights.push({path: l, p: 0, stop: l.n * (o.stop || 1), v: o.v || .55, tail: o.tail || 90, w: o.w || 2.6, r: o.r || 15, al: o.al || 1, c: o.c || pal.accent, head: o.head || pal.bright, end: end}); kick();
  }
  function ring(x, y, a, b, c, ms, al) { if (!still()) { rings.push({x: x, y: y, a: a, b: b, c: c || pal.bright, ms: ms || 900, t: 0, al: al || .9}); kick(); } }
  function ringAt(el, b, c, ms) { var o = way.getBoundingClientRect(), r = el.getBoundingClientRect(); ring((r.left + r.right) / 2 - o.left, (r.top + r.bottom) / 2 - o.top, r.width / 2, b, c, ms); }

  /* -- what happens at the stations -- */
  function glow(k) { if (boxes["#" + k] && !still()) { edges.push({p: boxes["#" + k], t: 0}); kick(); } if (k === "tunnel") strands(); if (k === "web") bar(true); }
  function strands() { if (!still()) $$(".strands .on b", root).forEach(function (b, i) { b.animate([{opacity: 0, transform: "translateX(-100%)"}, {opacity: 1, offset: .3}, {opacity: 1, offset: .75}, {opacity: 0, transform: "translateX(100%)"}], {duration: 620, delay: i * 60, easing: "cubic-bezier(.5,0,.3,1)"}); }); }
  function bar(grow) {
    var b = $(".bars", root), t = $(".p-web .ms", root); if (!b) return;
    var top = Math.max.apply(0, webMs.concat([1])), h = "", i;
    for (i = 0; i < 18; i++) { var v = webMs[i - 18 + webMs.length]; h += v == null ? "<i class=none></i>" : '<i style="height:' + Math.round(14 + 86 * v / top) + '%"></i>'; }
    b.innerHTML = h; if (t) t.textContent = webMs.length ? "answers in " + num(webMs[webMs.length - 1]) : "";
    if (grow && webMs.length && !still()) b.lastChild.animate([{transform: "scaleY(0)"}, {transform: "none"}], {duration: 420, easing: "cubic-bezier(.22,1,.36,1)"});
  }
  function num(ms) { return ms >= 1000 ? (ms / 1000).toFixed(1) + " s" : (ms < 10 && ms % 1 ? ms.toFixed(1) : Math.round(ms)) + " ms"; }
  function snuff(l) {                                       /* the light goes out at the break */
    var x = l.x[l.n], y = l.y[l.n], warm = l.s === "held"; if (still() || l.s === "ok") return;
    kept = false; l.flick = performance.now() + (warm ? 0 : 750); ring(x, y, 7, 24, warm ? pal.warn : pal.danger, 520, .7);
    for (var i = 0; i < (warm ? 3 : 11); i++) { var a = Math.PI * (.75 + Math.random() * 1.1), v = .03 + Math.random() * .11; sparks.push({x: x - 6, y: y, vx: Math.cos(a) * v, vy: Math.sin(a) * v - .02, t: 0, ms: 330 + Math.random() * 420}); }
    kick();
  }
  function flash(el, to) { var p = boxes[el.dataset.k]; if (p && !still()) { cells.push({p: p, al: to || .5, t: 0}); kick(); } }

  /* -- the light of a finished check -- */
  function beat() {
    if (still() || asking || !S.l1 || root.classList.contains("rise")) return;
    var o = {v: .62, tail: 80};
    glow("net");
    send(S.l1, o, function () {
      if (S.l1.s !== "ok") return snuff(S.l1);
      glow("tunnel"); wait(210, function () { send(S.l2, o, function () {
        if (S.l2.s !== "ok") return snuff(S.l2);
        glow("web"); wait(170, function () {
          Object.keys(forks).forEach(function (k) { var f = forks[k]; if (!resting(k)) send(f.lead, {v: .62, tail: 40}, function () { send(f, {v: .5, tail: 60, c: pal.warn}, function () { snuff(f); }); }); });
          if (S.l3.s !== "ok") return snuff(S.l3);
          send(S.l3, {v: .62, tail: 80}); 
          Object.keys(routes).forEach(function (k) { var el = app(k); if (el.dataset.s === "up") wait(routes[k].n * 3 / .62, function () { flash(el, .32); }); });
        });
      }); });
    });
  }

  /* the words beside the button and on it; the card may be replaced in between */
  function label() {
    var b = $(".ask-all button", root), t = $(".told", root), off = asking || Date.now() < quiet;
    if (t && t.textContent !== words) t.textContent = words;
    if (b) { b.disabled = off; $("span", b).textContent = asking ? "Checking\u2026" : off ? "Checked" : "Check now"; }
  }
  function walk(k, o, end) { var f = forks[k]; if (f) send(f.lead, o, function () { send(f, o, end); }); else send(routes[k], o, end); }

  /* -- check now: the light waits at each station until the real answer is there -- */
  function ask(form) {
    var got = {}, open = {}, over = false, dead = false, left = 0, good = 0, total = 0, slow = null;
    if (asking) return;
    if (!busy()) { lights = []; jobs = []; }                 /* the light of the last look would arrive in between */
    asking = true; pop.close(); words = "asking every app"; label();
    function need(k, fn) { if (got[k] || over) fn(got[k] || {k: k, ok: false, say: "no answer"}); else open[k] = fn; }
    function finish(text, pause) {
      if (dead) return;
      dead = true; asking = false; words = text; quiet = Date.now() + (pause || 10) * 1000; label(); $$(".pico.asked", root).forEach(function (el) { el.classList.remove("asked"); });
      setTimeout(label, (pause || 10) * 1000 + 50); setTimeout(function () { if (words === text) { words = ""; label(); } }, 14000);
      rest();
    }
    function answer(el, r) {
      if (dead) return;
      var k = el.dataset.k, t = $(".t", el) || el.appendChild(D.createElement("em")); t.className = "t"; el.classList.remove("asked"); el.classList.toggle("mute", !r.ok && el.dataset.s === "up");
      total++; if (r.ok) { good++; flash(el, .85); ringAt(el, 34, pal.bright, 620); if (r.ms != null && (!slow || r.ms > slow.ms)) slow = r; }
      else if (forks[k]) snuff(forks[k]);
      else if (!still()) { var o = way.getBoundingClientRect(), b = el.getBoundingClientRect(); snuff({x: [b.left - o.left + 18], y: [b.top - o.top], n: 0, s: "bad"}); }
      if (r.ok && r.ms != null) { t.textContent = r.ms >= 1000 ? (r.ms / 1000).toFixed(1) + "\ns" : Math.round(r.ms) + "\nms"; t.style.whiteSpace = "pre"; el.classList.add("told"); setTimeout(function () { el.classList.remove("told"); }, 4200); }
      if (--left === 0) finish(good + " of " + total + " answered" + (S.l1.s === "cut" ? " here, but the tunnel is down" : slow ? ", slowest " + nameOf(slow.k) + " with " + num(slow.ms) : ""), 10);
    }
    function fan() {
      var els = $$(".pico", root).filter(function (el) { return !/^(off|new)$/.test(el.dataset.s); }); left = els.length;
      if (!left) return finish("nothing to ask", 10);
      els.forEach(function (el, i) {
        el.classList.add("asked");
        wait(i * 14, function () { walk(el.dataset.k, {v: .75, tail: 60, w: 2, r: 11}, function () {
          need(el.dataset.k, function (r) { wait(still() ? 0 : 60 + Math.min(1500, (r.ms || 0) * 4), function () { answer(el, r); }); });    /* slowed down, so that the eye can follow */
        }); });
      });
    }
    post("/check", new URLSearchParams(new FormData(form)), function (r) {
      if (r.wait) { over = true; open = {}; return finish("just checked, again in " + r.wait + " s", r.wait); }
      if (r.end) { over = true; Object.keys(open).forEach(function (k) { open[k]({k: k, ok: false, say: "no answer"}); }); return; }
      if (!r.k) return; got[r.k] = r; ANS[r.k] = [r.ok, r.ms, r.say, Date.now() / 1000]; if (open[r.k]) { var f = open[r.k]; delete open[r.k]; f(r); }
    }, function (code) { if (!over) { over = true; open = {}; finish(code ? "the panel refused it, reload the page" : "the connection broke, try again", 3); } });
    glow("net");
    send(S.l1, {v: .5, tail: 110}, function () { need("cloudflared", function (r) {
      if (dead) return; if (r.ok) glow("tunnel"); else snuff(S.l1);
      wait(r.ok ? 260 : 700, function () { (r.ok ? send : function (l, o, f) { f(); })(S.l2, {v: .5, tail: 110}, function () { need("caddy", function (q) {
        if (dead) return; if (!q.ok) { snuff(S.l2); return finish("the web server doesn't answer", 5); } glow("web"); wait(240, fan);
      }); }); });
    }); });
  }

  /* -- repair, stop, start -- */
  function heal(k, ms, end) {
    var f = forks[k], card = $('.pfail[data-k="' + k + '"]', root), el = app(k), n = $("#n-up");
    function well() {
      kept = false;
      if (forks[k]) { forks[k].mend = 1; forks[k].cross = 0; }
      if (card) { card.classList.add("well"); $("b", card).textContent = nameOf(k) + " is back"; $(".txt span", card).textContent = ms == null ? "it runs again" : "answered in " + num(ms); ringAt($(".chip", card), 74, pal.bright, 1100); }
      if (el) { el.dataset.s = "up"; el.classList.remove("mute"); bed.forEach(function (b) { if (b.k === k) b.s = "ok"; }); flash(el, .9); ringAt(el, 70, pal.bright, 1200); ringAt(el, 110, pal.accent, 1700); }
      if (n) roll(n, Number(n._to || n.textContent) + 1);
      var pill = $("header .pill.down", root), left = pill ? parseInt(pill.textContent, 10) - 1 : 0; words = ""; label();        /* "16 of 17 answered" is old news now */
      if (pill) { pill.textContent = left > 1 ? left + " problems" : left ? "1 problem" : "all running"; if (!left) { pill.className = "pill ok"; pill.removeAttribute("href"); } }
      wait(2100, end);
    }
    if (still()) { well(); return; }
    glow("web"); if (!f) { send(routes[k] || S.l3, {v: .6}, well); return; }
    send(f.lead, {v: .6, tail: 40}, function () { f.cross = 1; send(f, {v: .42, tail: 50}); job(f.n * 3 / .42, function (t) { f.mend = t; f.cross = Math.max(0, 1 - Math.max(0, t - .7) * 3.4); }, function () { send(routes[k], {v: .6, tail: 90}); well(); }); });
  }
  function states(r) { var o = {}; $$(".pnode[data-k],.pico[data-k]", r).forEach(function (n) { o[n.dataset.k] = n.dataset.s; }); return o; }
  var ORDER = ["l1", "tunnel", "l2", "web", "l3", "apps"];
  function relay(keys, state, lines, end) {                /* one station after the other, from the internet inwards */
    var i = 0;
    (function next() {
      kept = false; if (i >= ORDER.length) { if (end) wait(260, end); return; }
      var k = ORDER[i++], l = S[k];
      if (l) { if (lines[k] === undefined) return next(); if (state === "off") job(130, function (t) { l.from = t; if (k === "l3") bed.forEach(function (b) { b.from = t; }); }, next); else { l.s = lines[k]; l.to = 0; job(170, function (t) { l.to = t; }, next); } return; }
      if (k === "apps") { var all = $$(".pico", root).filter(function (p) { return keys[p.dataset.k]; }); if (state === "up") bed.forEach(function (b) { b.s = b.s === "bad" ? "bad" : lines.l3 || "idle"; }); all.forEach(function (p, j) { wait(j * 38, function () { p.dataset.s = keys[p.dataset.k]; if (state === "up") flash(p, .8); }); }); if (keys.apps) node("apps").dataset.s = keys.apps; return wait(all.length * 38 + 60, next); }
      if (keys[k]) { node(k).dataset.s = keys[k]; if (state === "up") glow(k); return wait(150, next); }
      next();
    })();
  }

  /* -- a new version of the card from the server: show the way from the old state to the new one -- */
  function fresh(part) {
    var had = $$(".pfail", root).map(function (el) { return el.dataset.k; }); root.innerHTML = part.html; root.dataset.sig = part.sig;
    if (!still()) $$(".pfail", root).forEach(function (el) { if (had.indexOf(el.dataset.k) < 0) el.animate([{opacity: 0, transform: "translateY(-10px)"}, {opacity: 1, transform: "none"}], {duration: 420, easing: "cubic-bezier(.22,1,.36,1)"}); });
    localTimes(root); $$("form.act", root).forEach(function (f) { paint(f.cmd.value); }); mount(); }
  function busy() { return asking || Object.keys(held).length > 0 || root.classList.contains("rise"); }
  function rest() { if (!later || busy()) return false; var p = later; later = null; if (p.sig === root.dataset.sig) return false; apply(p, []); return true; }
  function settle(part, todo) { part = later || part; later = null; change((todo || []).concat(function () { fresh(part); pop.again(); }), function () { if (!rest()) beat(); }); }
  /* `todo`: the other changes of this moment. They must not wait for a sequence of the card. */
  function apply(part, todo) {
    if (!part) return change(todo, function () { if (looks++ % 2) beat(); });                   /* every second look is enough to see that it lives */
    if (busy()) { later = part; return change(todo); }
    var t = D.createElement("div"); t.innerHTML = part.html;
    var was = states(root), will = states(t), lines = {}, off = {}, on = {}, back = [];
    $$(".plink", t).forEach(function (l, i) { lines["l" + (i + 1)] = l.dataset.l; });
    Object.keys(will).forEach(function (k) {
      if (will[k] === "off" && was[k] !== "off") off[k] = "off"; if (was[k] === "off" && will[k] !== "off") on[k] = will[k];
      if (/^(down|crash|bad)$/.test(was[k]) && will[k] === "up" && routes[k]) { back.push(k); if (ANS[k] && !ANS[k][0]) delete ANS[k]; }
    });
    if (JSON.stringify(was) !== JSON.stringify(will)) words = "";                /* what the last check said is no longer so */
    if (still()) return settle(part, todo);
    if (off.tunnel) { held.relay = 1; pop.close(); change(todo.concat(function () { root.replaceChild($("header", t), $("header", root)); words = ""; label(); })); return relay(off, "off", {l1: 1, l2: 1, l3: 1}, function () { delete held.relay; settle(part); }); }
    if (on.tunnel) { held.relay = 1; pop.close(); return change(todo.concat(function () {
      fresh(part); Object.keys(on).forEach(function (k) { var n = app(k) || node(k); if (n) n.dataset.s = "off"; }); Object.keys(S).forEach(function (k) { S[k].s = "idle"; }); bed.forEach(function (b) { b.s = "idle"; });
    }), function () { relay(on, "up", lines, function () { delete held.relay; measure(); if (!rest()) beat(); }); }); }
    if (back.length) { held.heal = 1; change(todo); var i = 0; return (function next() { if (i < back.length) { var k = back[i++]; heal(k, ANS[k] ? ANS[k][1] : null, next); } else { delete held.heal; settle(part); } })(); }
    settle(part, todo);
  }
  /* after a restart: ask the app itself until it answers, then mend the line */
  function revive(key, token, done) {
    var r0 = null, again = 0; held[key] = 1;
    (function go() { post("/check", new URLSearchParams({_csrf: token, app: key}), function (r) { if (r.k) r0 = r; else if (r.wait) again++; }, function () {
      if (!r0 && again && again < 10) { setTimeout(go, 3000); return; }
      var r = r0 || {ok: false, say: "the connection broke"}; ANS[key] = [r.ok, r.ms, r.say, Date.now() / 1000];
      function end() { delete held[key]; if (later && !busy()) settle(later); else if (!es) renew(); }
      var el = app(key), sick = el && /^(down|crash|bad)$/.test(el.dataset.s); done(r);
      if (!r.ok) return end();
      if (sick) heal(key, r.ms, end); else { if (el && routes[key]) { send(routes[key], {v: .7}, function () { flash(el, .9); ringAt(el, 70); }); } end(); }
    }); })();
  }

  /* -- first load: the path builds itself from left to right -- */
  function build() {
    root.classList.add("rise");
    [S.l1, S.l2, S.l3].concat(bed, Object.keys(forks).map(function (k) { return forks[k]; })).forEach(function (l) { l.to = 0; });
    function show(el) { if (el) el.classList.add("up"); }
    function grow(l, ms, end) { job(ms, function (t) { l.to = t; }, end); if (l.s === "ok") send(l, {v: l.n * 3 / ms, tail: 60}); }
    show(node("net")); $(".where", root).classList.add("up");
    wait(120, function () { grow(S.l1, 170, function () { show(node("tunnel")); if (S.l1.s === "ok") glow("tunnel"); wait(110, function () { grow(S.l2, 170, function () { show(node("web")); if (S.l2.s === "ok") glow("web"); wait(90, function () {
      show(node("apps")); grow(S.l3, 260); bed.forEach(function (b) { wait(200, function () { job(260, function (t) { b.to = t; }); }); });
      $$(".pico", root).forEach(function (p, i) { wait(170 + i * 24, function () { show(p); if (p.dataset.s === "up") flash(p, .5); }); });
      wait(420, function () { Object.keys(forks).forEach(function (k) { job(240, function (t) { forks[k].to = t; }, function () { snuff(forks[k]); }); }); $$(".pfail", root).forEach(show); });
      wait(900, function () { root.classList.remove("rise"); $$(".up", root).forEach(function (n) { n.classList.remove("up"); }); if (S.l1.s !== "ok") snuff(S.l1); rest(); });
    }); }); }); }); });
  }

  /* -- pointing at a part: its whole way lights up, the rest steps back -- */
  function aim(k) {
    [S.l1, S.l2, S.l3].concat(bed).forEach(function (l) { l.want = 0; }); Object.keys(forks).forEach(function (f) { forks[f].want = 0; });
    if (!k || k === "net") return; S.l1.want = 1; if (k === "tunnel") return; S.l2.want = 1; if (k === "web") return;
    if (k === "apps") { S.l3.want = 1; bed.forEach(function (l) { l.want = 1; }); return; }
    if (forks[k]) forks[k].want = 1; else if (routes[k]) { routes[k].lit = routes[k].lit || 0; routes[k].want = 1; }
  }
  function pick(k) {
    if (k === sel) return; kept = false; sel = k; flowAt = 0; root.classList.toggle("pick", !!k); $$(".lit", root).forEach(function (n) { n.classList.remove("lit"); });
    if (k) {
      var on = {net: 1, tunnel: k !== "net", web: k !== "net" && k !== "tunnel", apps: k !== "net" && k !== "tunnel" && k !== "web"};
      Object.keys(on).forEach(function (n) { if (on[n]) node(n).classList.add("lit"); }); if (app(k)) { app(k).classList.add("lit"); var c = $('.pfail[data-k="' + k + '"]', root); if (c) c.classList.add("lit"); }
      if (k === "apps") $$(".pico", root).forEach(function (p) { p.classList.add("lit"); });
    }
    if (S.l1) aim(k); kick();
  }
  function pace(k) { var a = ANS[k === "tunnel" ? "cloudflared" : k === "web" ? "caddy" : k]; return 950 + Math.min(2200, ((a && a[1]) || 20) * 5); }       /* a slow app sends its light less often */
  function resting(k) { var el = app(k); return !!held[k] || held.heal || (el && el.classList.contains("busy")); }
  function stream(k) {
    if (resting(k)) return;
    var o = {v: .6, tail: 75, al: .9}, list = k === "net" ? [] : k === "tunnel" ? [S.l1] : k === "web" ? [S.l1, S.l2] : [S.l1, S.l2, k === "apps" ? S.l3 : forks[k] || routes[k]];
    (function next() { var l = list.shift(); if (!l || sel !== k) return; send(l.lead || l, o, function () { if (l.s !== "ok") { if (l.lead) send(l, {v: .5, tail: 50, c: pal.warn}, function () { snuff(l); }); else snuff(l); return; } wait(90, next); }); })();
  }

  /* -- the light behind the glass follows the pointer; edges near it catch some -- */
  var px = 0, py = 0, moving = 0;
  function shine() {
    moving = 0; var o = root.getBoundingClientRect(); halo.style.transform = "translate(" + (px - o.left) + "px," + (py - o.top) + "px)";
    $$(".pnode,.pfail", root).forEach(function (n) { var r = n.getBoundingClientRect(), dx = Math.max(r.left - px, 0, px - r.right), dy = Math.max(r.top - py, 0, py - r.bottom), near = Math.max(0, 1 - Math.hypot(dx, dy) / 110);
      if (near) { n.style.setProperty("--ex", px - r.left + "px"); n.style.setProperty("--ey", py - r.top + "px"); } n.style.setProperty("--near", near.toFixed(2)); });
  }
  root.addEventListener("pointermove", function (e) { if (calm.matches) return; px = e.clientX; py = e.clientY; halo.style.opacity = 1; if (!moving) moving = requestAnimationFrame(shine); });
  root.addEventListener("pointerleave", function () { halo.style.opacity = 0; $$(".pnode,.pfail", root).forEach(function (n) { n.style.setProperty("--near", 0); }); });

  function mount() {
    way = $(".pway", root); root.insertBefore(under, root.firstChild); way.appendChild(cv); root.classList.add("fx"); bar();
    $$(".pfail,.pnode[data-s=down],.pnode[data-s=crash]", root).forEach(function (n) { var t = D.createElement("i"); t.className = "throb"; n.insertBefore(t, n.firstChild); });
    $$(".pico", root).forEach(function (p) { var a = ANS[p.dataset.k]; p.removeAttribute("title"); p.classList.toggle("mute", !!a && !a[0] && p.dataset.s === "up"); });
    label(); if (sel) { var k = sel; sel = null; pick(k); } measure();
  }
  colours();
  var self = {apply: apply, beat: beat, pick: pick, ask: ask, revive: revive, build: build, mount: mount, app: app, node: node, num: num,
    web: function (ms) { webMs.push(ms); if (webMs.length > 18) webMs.shift(); }, theme: function () { colours(); kick(); }, busy: function () { return asking; }};
  new ResizeObserver(function () { if (way && Math.abs(way.clientWidth - W) + Math.abs(way.clientHeight - H) > 1) measure(); }).observe(root);
  matchMedia("(prefers-color-scheme: light)").addEventListener("change", function () { colours(); kick(); });
  D.addEventListener("visibilitychange", function () {
    last = 0; if (!D.hidden) return;
    var open = lights.filter(function (l) { return !l.there; }).concat(jobs), due = later_.splice(0); lights = []; jobs = []; sparks = []; rings = []; cells = []; edges = [];
    due.forEach(function (f) { f(); }); open.forEach(function (x) { if (x.fn) x.fn(1); if (x.end) x.end(); });
  });
  return self;
})();
function nameOf(k) { var r = D.getElementById("s-" + k); return r ? $(".who b", r).textContent : k; }
/* a POST whose answer comes in pieces */
function post(url, body, each, end) {
  fetch(url, {method: "POST", body: body, headers: {Accept: "text/event-stream"}, credentials: "same-origin"}).then(function (r) {
    if (r.redirected) { location.href = "/login"; return; }
    if (!r.ok || !r.body) throw r.status;
    var rd = r.body.getReader(), dec = new TextDecoder(), buf = "";
    return rd.read().then(function more(x) {
      if (x.done) return end(); buf += dec.decode(x.value, {stream: true}); var p = buf.split("\n\n"); buf = p.pop();
      p.forEach(function (m) { try { each(JSON.parse(m.replace(/^data: /, ""))); } catch (_) {} }); return rd.read().then(more);
    });
  }).catch(function (x) { end(typeof x === "number" ? x : 0); });
}

/* ---- the details of a part: what is it, how is it, what can I do ---- */
var ABOUT = {net: ["Internet", "visitors", "Visitors reach your addresses through Cloudflare. No port of this phone is open to them."],
  tunnel: ["Tunnel", "cloudflared", "This phone calls Cloudflare and keeps the line open. Every visit comes back down that line."],
  web: ["Web server", "caddy", "Takes every visit and hands it to the right app, by its address."]};
var pop = (function () {
  var el = D.createElement("div"), at = null, pinned = false, timer = 0, by = null, leaving = false;
  el.className = "pop"; el.setAttribute("role", "dialog"); el.setAttribute("aria-label", "Details"); el.id = "pop";
  function row(k) { return D.getElementById("s-" + ({tunnel: "cloudflared", web: "caddy"}[k] || k)); }
  function add(tag, cls, text, to) { var n = (to || el).appendChild(D.createElement(tag)); if (cls) n.className = cls; if (text) n.textContent = text; return n; }
  function fill(k, src) {
    var r = row(k), a = ABOUT[k], s = r ? r.dataset.s : "up", bad = /^(down|crash|bad)$/.test(s), link = r && $(".adr a", r), ans = ANS[{tunnel: "cloudflared", web: "caddy"}[k] || k];
    el._seen = seen(k); el.textContent = ""; el.classList.toggle("wrong", bad); el.dataset.s = s;
    var hd = add("div", "hd"), chip = add("span", "chip", "", hd); chip.innerHTML = $("svg", src).outerHTML; $("svg", chip).setAttribute("class", "ic");
    var b = add("b", "", a ? a[0] : $(".who b", r).textContent, hd), tech = a ? a[1] : r ? r.id.slice(2) : ""; if (tech.toLowerCase() !== b.textContent.toLowerCase()) add("small", "", tech, b);
    if (r) { var st = add("span", "st", "", hd); add("i", "dot", "", st); add("span", "", $(".stt", r).textContent, st); }
    if (link && !a) { var p = add("p", "adr"); p.appendChild(link.cloneNode(true)); } add("p", "", a ? a[2] : r ? r.dataset.about : "");
    if (bad && $(".why span", r).textContent) add("p", "ans", $(".why span", r).textContent);
    if (k === "tunnel" && s === "up") { var n = $$(".strands .on", D).length, pl = svcBox.dataset.places; add("p", "ans", n + (n === 1 ? " live connection" : " live connections") + (pl ? " to " + pl : "")); }
    if (k === "web" && s === "up") { var f = $(".p-web .fact"); add("p", "ans", f.dataset.n + (f.textContent ? ", " + f.textContent : "")); }
    if (!a || (ans && !ans[0])) add("p", "ans", !ans ? "Not asked yet. \u201cCheck now\u201d asks." : ans[0] ? (ans[1] == null ? "Runs, seen at " : "Answered in " + Path.num(ans[1]) + " at ") + stamp(ans[3]) : "No answer at " + stamp(ans[3]) + (ans[2] ? ": " + ans[2] : ""));
    var does = add("div", "does"), x;
    if (k === "net") { x = add("a", "btn small", "All checks", does); x.href = "/health"; }
    if (link && !a && !bad) { x = add("a", "btn small primary", "Open", does); x.href = link.href; if (link.target) { x.target = "_blank"; x.rel = "noopener"; } }
    if (r) { x = add("a", "btn small", "Log", does); x.href = "/logs/" + encodeURIComponent(r.id.slice(2)); var f = $("form.act", r); if (f) { f = does.appendChild(f.cloneNode(true)); $("button", f).className = bad ? "small primary" : "small"; paint(f.cmd.value); } }
    add("p", "tap", matchMedia("(hover: hover)").matches ? "Click to keep it open" : "");
  }
  /* Under the part. If its red box is there: above the part, or under that box. */
  function place(src) {
    var b = src.getBoundingClientRect(), red = $('#path .pfail[data-k="' + at + '"]'), low = red ? red.getBoundingClientRect().bottom : b.bottom, w = el.offsetWidth, h = el.offsetHeight, m = 12,
        x = Math.min(D.documentElement.clientWidth - w - m, Math.max(m, b.left + b.width / 2 - w / 2)), above = b.top - h - 10 > 70, fits = low + 10 + h < innerHeight - 70, under = red ? !above : fits || !above;
    el.style.left = x + scrollX + "px"; el.style.top = (under ? low + 10 : b.top - h - 10) + scrollY + "px"; el.style.transformOrigin = (b.left + b.width / 2 - x) + "px " + (under ? "0" : "100%");
  }
  function open(k, src, pin) {
    clearTimeout(timer); if (!Path || Path.busy()) return; if (!el.parentNode) D.body.appendChild(el);
    if (at !== k || !el.classList.contains("show")) { el.classList.remove("quiet"); fill(k, src); }
    at = k; by = src; pinned = !!pin; el.classList.toggle("pinned", pinned); el.classList.add("show"); place(src); Path.pick(k); src.setAttribute("aria-expanded", "true");
  }
  function close() { clearTimeout(timer); if (!at) return; at = null; pinned = false; el.classList.remove("show", "pinned"); if (by) by.removeAttribute("aria-expanded"); if (Path) Path.pick(null); }
  function part(t) { t = t.closest && t.closest("#path .pico,#path .pnode"); return t && t.dataset.k !== "apps" && !(t.closest(".rise")) ? t : null; }
  if (Path) {
    D.addEventListener("pointerover", function (e) { if (e.pointerType === "touch" || pinned) return; var t = part(e.target); clearTimeout(timer); if (t && t.dataset.k !== at) timer = setTimeout(function () { open(t.dataset.k, $(".chip", t) || t); }, at ? 40 : 160); else if (!t && at) timer = setTimeout(close, 180);
      if (!t && !at) { var red = !Path.busy() && e.target.closest && e.target.closest("#path .pfail"); Path.pick(red ? red.dataset.k : null); } });      /* the red box lights up its way too */
    D.addEventListener("focusin", function (e) { if (leaving) return; var t = part(e.target); if (t && e.target.matches(":focus-visible") && !pinned) open(t.dataset.k, $(".chip", t) || t); else if (at && !el.contains(e.target) && !t) close(); });
    D.addEventListener("click", function (e) {
      var t = part(e.target); if (e.ctrlKey || e.metaKey || e.target.closest("#path .btn,#path form")) return;
      if (t) { e.preventDefault(); if (pinned && at === t.dataset.k) return close(); open(t.dataset.k, $(".chip", t) || t, true); if (!e.detail) { var f = $(".does a,.does button", el); if (f) f.focus(); } }
      else if (at && !el.contains(e.target)) close();
    });
    D.addEventListener("keydown", function (e) {
      if (e.key === "Escape" && at) { var b = by.closest("a") || by; close(); leaving = true; b.focus(); leaving = false; return; }
      var i = {ArrowRight: 1, ArrowDown: 1, ArrowLeft: -1, ArrowUp: -1}[e.key], p = i && D.activeElement && D.activeElement.classList.contains("pico") && D.activeElement;
      if (p) { var all = $$("#path .pico"), n = all[(all.indexOf(p) + i + all.length) % all.length]; e.preventDefault(); pinned = false; n.focus(); }
    });
    addEventListener("resize", function () { if (at) place(by); });
  }
  function seen(k) { var r = row(k); return (r ? r.dataset.s + $(".stt", r).textContent + $(".why", r).textContent : "") + JSON.stringify(ANS[k] || ""); }
  return {close: close, again: function () {
    if (!at) return; if (!by.isConnected) { by = Path.app(at) || $(".chip", Path.node(at)); if (!by) return close(); by.setAttribute("aria-expanded", "true"); }
    if (el._seen !== seen(at)) { var i = $$("a,button", el).indexOf(D.activeElement); el.classList.add("quiet"); fill(at, by); if (i >= 0) ($$("a,button", el)[i] || by).focus(); }
    place(by);
  }};
})();
if (Path) { Path.mount(); if (intro && !still()) Path.build(); }

/* ---- restart in place. The result is the script's exit code, never a timer ---- */
var say = D.body.appendChild(D.createElement("p")); say.className = "sr"; say.setAttribute("role", "status");
var state = {}, TEXT = {busy: "Restarting\u2026", ok: "Restarted", err: "Failed", wait: "Waiting\u2026"};
function same(cmd) { return $$("form.act").filter(function (f) { return f.cmd.value === cmd; }); }
function paint(cmd) {
  same(cmd).forEach(function (f) {
    var s = state[cmd]; if (s) f.dataset.b = s === "wait" ? "busy" : s; else delete f.dataset.b;
    $(".lb", f).textContent = TEXT[s] || "Restart";
  });
  var key = cmd.replace("restart-", ""), busy = state[cmd] === "busy" || state[cmd] === "wait";
  $$('.pico[data-k="' + key + '"],.pfail[data-k="' + key + '"]').forEach(function (n) { n.classList.toggle("busy", busy); });
}
function set(cmd, s) { if (s) state[cmd] = s; else delete state[cmd]; paint(cmd); }
function shut(el) { el.style.opacity = 0; el.style.transform = "translateY(-6px)"; setTimeout(function () { el.remove(); }, calm.matches ? 0 : 160); }
function shutButton(el) {
  var b = D.createElement("button"); b.type = "button"; b.setAttribute("aria-label", "Close"); b.className = "shut";
  b.innerHTML = '<svg class=ic viewBox="0 0 18 18"><path d="M5 5l8 8M13 5l-8 8"/></svg>';
  b.onclick = function () { shut(el); }; el.insertBefore(b, el.firstChild);
}
function complain(key, title, out) {
  var row = D.getElementById("s-" + key), m = D.createElement("div"); if (!row) return;
  $$(".msg", row).forEach(function (x) { x.remove(); });
  m.className = "msg"; m.innerHTML = "<strong></strong><pre></pre><a>Open the log</a>";
  m.children[0].textContent = title; m.children[1].textContent = out || "The script gave no reason.";
  m.children[2].href = "/logs/" + encodeURIComponent(key); shutButton(m); row.appendChild(m);
}
D.addEventListener("submit", function (e) {
  if (Path && e.target.classList.contains("ask-all")) { e.preventDefault(); Path.ask(e.target); }
});
D.addEventListener("submit", function (e) {
  var f = e.target; if (!f.classList || !f.classList.contains("act") || !window.fetch) return;
  e.preventDefault();
  var cmd = f.cmd.value, key = cmd.replace("restart-", ""), name = $("button", f).getAttribute("aria-label").replace("Restart ", "");
  if (state[cmd] === "busy" || state[cmd] === "wait") return;
  $$("#s-" + CSS.escape(key) + " .msg").forEach(shut);
  set(cmd, "busy"); say.textContent = "Restarting " + name;
  fetch("/action", {method: "POST", body: new URLSearchParams(new FormData(f)), headers: {Accept: "application/json"}, credentials: "same-origin"})
    .then(function (r) {
      if (r.redirected) { location.href = "/login"; throw 0; }
      return r.ok ? r.json() : {ok: false, out: "The panel refused it (" + r.status + "). Reload the page and try again."};
    }).then(function (r) {
      function done(ok, words) { set(cmd, ok ? "ok" : "err"); say.textContent = words; setTimeout(function () { set(cmd, ""); }, 6000); }
      if (!r.ok) { done(false, name + " was not restarted"); return complain(key, name + " was not restarted.", r.out); }
      if (!Path || !Path.app(key)) return done(true, name + " restarted");
      set(cmd, "wait"); say.textContent = name + " was restarted, waiting for its answer";     /* the script is done, the app may need a while */
      Path.revive(key, f._csrf.value, function (a) {
        done(a.ok, name + (a.ok ? " is back" : " doesn't answer"));
        if (!a.ok) complain(key, name + " was restarted, but it doesn't answer yet.", a.say);
      });
    }).catch(function (x) {
      if (x === 0) return;
      /* This page comes through the tunnel and the web server. If one of them restarts, the answer is lost,
         so the next check has to tell. */
      set(cmd, "wait"); say.textContent = "The connection broke, waiting for " + name;
    });
});

/* ---- live values. One small message a second; the state of the services every fifth, and only what changed ---- */
var es = null, foot = $("#live"), tries = 0;
function live(on, text) { if (foot) { foot.dataset.s = on ? "up" : "off"; $("span", foot).textContent = text; } }
function text(id, t) { var el = D.getElementById(id); if (el && t != null && el.textContent !== t) el.textContent = t; }
/* All changes of one moment in one transition: a second one cancels the first. */
var changing = 0;
function change(todo, after) {
  function go() { todo.forEach(function (f) { f(); }); }
  if (!todo.length) return after && after();
  if (!D.startViewTransition || still()) { go(); return after && after(); }
  function end() { if (!--changing) H.classList.remove("vt"); if (after) after(); }
  changing++; H.classList.add("vt"); var v = D.startViewTransition(go), no = function () {};
  v.ready.catch(no); v.updateCallbackDone.catch(no); v.finished.then(end, end);
}
function news(el, part) { return el && part && el.dataset.sig !== part.sig; }
function put(el, part) {
  el.innerHTML = part.html; el.dataset.sig = part.sig; localTimes(el); $$("form.act", el).forEach(function (f) { paint(f.cmd.value); });
}
/* Rows or buttons that this page doesn't have: fetch the card, don't reload the page. */
function renew() {
  fetch("/", {credentials: "same-origin"}).then(function (r) { return r.text(); }).then(function (t) {
    var n = new DOMParser().parseFromString(t, "text/html").getElementById("svc"), el = $("#svc");
    if (!n) { location.href = "/login"; return; }
    put(el, {html: n.innerHTML, sig: n.dataset.sig}); if (es || !Path) return;
    n = n.ownerDocument.getElementById("path"); Path.apply({html: n.innerHTML, sig: n.dataset.sig}, []);
  }).catch(function () {});
}
function services(svc) {
  var again = $$(".svc").length !== Object.keys(svc).length;
  Object.keys(svc).forEach(function (k) {
    var row = D.getElementById("s-" + k), x = svc[k]; if (!row) { again = true; return; }
    var words = $(".stt", row), change = row.dataset.s !== x[0], why = $(".why span", row);
    if (!change && row._x === x.join()) return;
    if (x[3] !== !!$("form", row) && x[0] !== "crash") { again = true; return; }    // a panic began or ended
    row._x = x.join(); row.dataset.s = x[0]; words.innerHTML = x[1]; why.innerHTML = x[2]; localTimes(why);
    if (change && !still()) words.animate([{opacity: 0, transform: "translateY(5px)"}, {opacity: 1, transform: "none"}], {duration: 320, easing: "ease-out"});
    if (state["restart-" + k] === "wait" && x[0] === "up") { set("restart-" + k, "ok"); setTimeout(function () { set("restart-" + k, ""); }, 6000); }
  });
  if (again) renew();
}
function message(e) {
  var d; try { d = JSON.parse(e.data); } catch (_) { return; }
  roll($("#k-load"), d.load1.toFixed(2)); roll($("#k-ram"), d.mem_used_gb); text("k-ram-pct", String(d.mem_pct)); text("k-up", d.uptime);
  if (charts["c-load"]) charts["c-load"].push(d.load1);
  if (charts["c-mem"] && d.mem_pct) charts["c-mem"].push(d.mem_pct);
  if (!d.check) return;
  tries = 0; live(true, "live, last check " + clock(Date.now(), 1));
  if (d.temp) { roll($("#k-temp"), String(Math.round(d.temp))); if (charts["c-temp"]) charts["c-temp"].push(d.temp); }
  text("k-batt", d.batt); if (d.net != null && $("#k-net").innerHTML !== d.net) $("#k-net").innerHTML = d.net;
  if (d.svc) { $("#svc").dataset.sig = d.svc.sig; services(d.svc.all); }
  Object.keys(state).forEach(function (c) { if (state[c] === "wait" && !d.svc) { var r = D.getElementById("s-" + c.replace("restart-", ""));
    if (r && r.dataset.s === "up") { set(c, "ok"); setTimeout(function () { set(c, ""); }, 6000); } } });
  var todo = [], alerts = $("#alerts"), nav = $(".nav");
  if (news(alerts, d.alerts)) todo.push(function () { put(alerts, d.alerts); });
  if (news(nav, d.nav)) todo.push(function () { put(nav, d.nav); });
  if (Path) { if (d.web_ms != null) Path.web(d.web_ms); Path.apply(news($("#path"), d.path) ? d.path : null, todo); pop.again(); }
  else { if (news($("#path"), d.path)) todo.push(function () { put($("#path"), d.path); }); change(todo); }
  var fill = $(".cells.fill"); if (fill) { fill.removeChild(fill.firstChild); fill.appendChild(D.createElement("i")).className = d.bad ? "b" : "g"; }
}
function open() {
  if (es || D.hidden || !window.EventSource) return;
  es = new EventSource("/events?" + ["alerts", "path", "svc"].map(function (k) { return k + "=" + D.getElementById(k).dataset.sig; }).join("&") + "&nav=" + $(".nav").dataset.sig);
  es.onmessage = message;
  /* One stream per session. After a quick reload the server still holds the last one for a second. */
  es.addEventListener("toomany", function () {
    es.close(); es = null; setTimeout(open, ++tries < 4 ? 1500 : 30000);
    if (tries > 3) live(false, "not live: this page is open in another window");
  });
  es.onerror = function () {
    if (es && es.readyState === 2) { es = null; live(false, "not live: reload the page"); } else live(false, "connection lost, trying again\u2026");
  };
}
function close() { if (es) { es.close(); es = null; live(false, "paused"); } }
if (foot) {
  open();
  D.addEventListener("visibilitychange", function () { if (D.hidden) close(); else open(); });
  addEventListener("pagehide", close); addEventListener("pageshow", open);
}

/* ---- menus, password fields, messages, theme ---- */
D.addEventListener("click", function (e) { $$("details.more[open]").forEach(function (d) { if (!d.contains(e.target)) d.open = false; }); });
D.addEventListener("keydown", function (e) {
  if (e.key !== "Escape") return;
  $$("details.more[open],details.ask[open]").forEach(function (d) { d.open = false; $("summary", d).focus(); });
});
$$("details.ask").forEach(function (d) {
  d.addEventListener("toggle", function () { var i = $("input[type=password]", d); if (d.open) i.focus({preventScroll: true}); else i.value = ""; });
});
$$(".flash[data-shut]").forEach(shutButton);
var theme = $("form.theme");
if (theme && window.fetch) theme.addEventListener("submit", function (e) {
  e.preventDefault();
  var sys = matchMedia("(prefers-color-scheme: light)").matches ? "light" : "dark", is = H.dataset.theme || sys, to = is === "dark" ? "light" : "dark",
      body = new URLSearchParams(new FormData(theme)); body.set("to", to === sys ? "auto" : to);
  fetch("/theme", {method: "POST", body: body, credentials: "same-origin", redirect: "manual"});
  function go() { if (to === sys) delete H.dataset.theme; else H.dataset.theme = to; if (Path) Path.theme(); }
  if (!D.startViewTransition || still()) return go();
  var v = D.startViewTransition(go), no = function () {}; v.ready.catch(no); v.finished.catch(no);
});
})();
"""
_JS_VER = hashlib.sha256(PANEL_JS.encode("utf-8")).hexdigest()[:12]
# In the head, so that the first load of a session starts hidden parts hidden.
_INTRO_JS = ('<script>try{if(!sessionStorage.seen&&!matchMedia("(prefers-reduced-motion: reduce)").matches)'
             'document.documentElement.classList.add("intro");if(%d)sessionStorage.seen=1}catch(_){}</script>')


# address, label, icon, one line for the menu, the switch it needs. The first six are tabs, the others are in "More".
_PAGES = (
    ("/", "Dashboard", "home", "", None),
    ("/assistant", "Assistant", "bot", "Ask your server, give it jobs", None),
    ("/catalog", "Apps", "grid", "Install another app", "app-catalog"),
    ("/health", "Health", "pulse", "Every check, one by one", None),
    ("/backups", "Backups", "archive", "Snapshots and copies", None),
    ("/logs", "Logs", "terminal", "What each service wrote", None),
    ("/sites", "Sites", "page", "Publish your own websites", "sites"),
    ("/stats", "Stats", "gauge", "Sensors, memory, network", None),
    ("/metrics", "Metrics", "chart", "The last day as charts", "metrics"),
    ("/users", "Users", "people", "Chat accounts and invites", "user-admin"),
    ("/dav", "Calendar", "calendar", "Connect a phone or computer", "radicale"),
    ("/honeypot", "Security", "shield", "Who probed this server", "honeypot"),
    ("/tokens", "Tokens", "key", "The sign-up token", None),
    ("/danger", "Danger", "alert", "Panic stop, new passwords", None),
)


_SEEN_BAD = [0, 0.0]          # how many services the last look found broken, and when


def _nav_html(cur):
    pages = [p for p in _PAGES if p[4] is None or ENABLE.get(p[4])]
    first = [p[0] for p in _PAGES[:7] if p[0] != "/assistant" or ENABLE.get("assistant")]      # a tab once it is switched on
    tabs, menu = [p for p in pages if p[0] in first], [p for p in pages if p[0] not in first]
    # Loud, and only there while something is broken. No look of its own at the services: the marker files
    # of crashed ones, and what the dashboard saw within the last minute.
    problems = max(len(_degraded_names()), _SEEN_BAD[0] if time.time() - _SEEN_BAD[1] < 60 else 0) + len(_watch_problems(loud=True))
    if problems:
        tabs.insert(1, ("/problems", "Problems", "alert", "What is broken, and the way out", None))

    def on(href):
        return cur == href if href == "/" else cur.startswith(href)
    out = item = ""
    on_phone = [p[0] for p in tabs if p[0] != "/problems"][:4]
    for href, label, icon, about, _ in tabs + menu:
        here = ' aria-current=page' if on(href) else ""
        count = f' <span class=count>{problems}</span>' if href == "/problems" else ""
        if href not in on_phone:            # on a phone these tabs are in the menu
            slim = "" if href not in first + ["/problems"] else "slim"
            item += (f'<a class="{slim}{" on" if here else ""}" href="{href}"{here}><span class=chip>{_ico(icon)}</span>'
                     f'<span>{label}{count}</span><small>{about}</small></a>')
        if (href, label, icon, about, _) in tabs:
            cls = "tab" + ("" if href in on_phone else " wide") + (" bad" if count else "") + (" on" if here else "")
            out += f'<a class="{cls}" href="{href}"{here}>{"<i class=at></i>" if here else ""}{_ico(icon)}{label}{count}</a>'
    inside = next((p[1] for p in menu if on(p[0])), "")
    return (f'{out}<details class=more><summary{" class=on" if inside else ""}>'
            f'{"<i class=at></i>" if inside else ""}{_ico("dots", "dots")}{inside or "More"}{_ico("chevron", "chev")}</summary>'
            f'<div class=menu>{item}</div></details>')


# ---------- which version this is ----------
def _released(path):
    """The newest release that a CHANGELOG.md names, with "and newer changes" if something stands under Unreleased. As pocket_version in scripts/lib/common.sh."""
    new = more = False
    try:
        with open(path, encoding="utf-8", errors="replace") as f:
            for line in f:
                m = re.match(r"## \[(\d[^\]]*)\]", line)
                if m:
                    return m[1] + (" and newer changes" if more else "")
                new = new or line.startswith("## [Unreleased]")
                more = more or (new and bool(line.strip()) and line[0] != "#")
    except OSError:
        pass
    return ""


def _sum_of(path):
    try:
        with open(path, "rb") as f:
            return hashlib.sha256(f.read()).hexdigest()
    except OSError:
        return ""


# steps/70-install-admin.sh copies this file to ~/pocket-admin and writes the version beside it. What runs is what stood in the
# file at the start: by its checksum an old panel is known also after a `git pull` that changes no version.
_OWN_FILE, _FOLDER_FILE = os.path.abspath(__file__), os.path.join(POCKET_ROOT, "admin", "app.py")
_RUNS = _sum_of(_OWN_FILE)
VERSION = read_file(os.path.join(os.path.dirname(_OWN_FILE), "version")).strip() or _released(os.path.join(POCKET_ROOT, "CHANGELOG.md"))
_SUMS = {}                      # path -> [when it was changed and its size, checksum]
if os.path.realpath(_OWN_FILE) != os.path.realpath(_FOLDER_FILE):
    try:                        # for scripts/ops/doctor.sh
        with open(os.path.join(STATE, "adminweb.sum"), "w", encoding="utf-8") as _f:
            _f.write(_RUNS + "\n")
    except OSError:
        pass


def _sum_now(path):
    """Read again only if the file has changed since the last look."""
    try:
        st = os.stat(path)
    except OSError:
        return ""
    at = (st.st_mtime_ns, st.st_size, st.st_ino)
    if _SUMS.get(path, [None])[0] != at:
        _SUMS[path] = [at, _sum_of(path)]
    return _SUMS[path][1]


def _version_html():
    """The end of every page: the version, and what is left to do if the folder has another panel by now."""
    there = _sum_now(_FOLDER_FILE)
    if there in ("", _RUNS) or not _RUNS:
        return f"<p class=ver>pocket-homeserver {e(VERSION)}</p>" if VERSION else ""
    copied = _sum_now(_OWN_FILE) == there                    # then only the running program is the old one
    return (f'<p class="flash warn ver">{f"This panel is version {e(VERSION)}. " if VERSION else ""}The files in the folder pocket-homeserver are newer than this panel. '
            + ("Start the new one in Termux, in that folder: <code>bash scripts/ops/restart.sh adminweb</code>" if copied else
               "What this version needs stands in CHANGELOG.md under Update. If you are not sure, <code>bash scripts/install.sh --force</code> in Termux, in that folder, is always enough, but takes longer.") + "</p>")


def render(title, body_html, hide_nav=False, head=""):
    theme = request.cookies.get("theme", "auto")
    theme_attr = f" data-theme={theme}" if theme in ("dark", "light") else ""
    brand = (f'<a class=brand href="/">{LOGO_MARK_SVG}<span class=word>{e(BRAND)}</span>'
             f'{"" if hide_nav else "<span class=sub>admin</span>"}</a>')
    nav = actions = ""
    if not hide_nav and _signed_in():        # not only a cookie that once was good: the menu says what is installed and how much is broken
        nav = _nav_html(request.path)
        nav = f'<nav class=nav aria-label="Pages" data-sig={_signed(nav)["sig"]}>{nav}</nav>'
        hidden = f'<input type=hidden name=_csrf value="{e(new_csrf())}">'
        here = request.full_path.rstrip("?") if request.method == "GET" else "/"        # the pages send no Referer
        actions = ('<div class=acts>'
                   f'<form class=theme method=post action=/theme>{hidden}<input type=hidden name=back value="{e(here)}"><button class=bare title="Light or dark" aria-label="Light or dark">{_ico("theme")}</button></form>'
                   f'<form method=post action=/logout>{hidden}<button class=bare type=submit title="Log out" aria-label="Log out">{_ico("leave")}</button></form></div>')
    flashes = ""
    for cat, msg in session.pop("_flashes", []):
        flashes += f'<div class="flash {e(cat)}" role=status data-shut>{e(msg)}</div>'
    pwa_head = (
        '<link rel="manifest" href="/manifest.json">'
        '<meta name="theme-color" media="(prefers-color-scheme: dark)" content="#0a0c12">'
        '<meta name="theme-color" media="(prefers-color-scheme: light)" content="#f3f5fa">'
        '<meta name="apple-mobile-web-app-capable" content="yes">'
        f'<meta name="apple-mobile-web-app-title" content="{e(BRAND)}">'
        '<meta name="apple-mobile-web-app-status-bar-style" content="black-translucent">'
        f'<link rel="icon" type="image/svg+xml" href="{TAB_ICON}">'
        '<link rel="apple-touch-icon" href="/icon.svg">'
    )
    page = (f'<main class=door>{brand}{flashes}{body_html}</main>' if hide_nav else
            f'<header class=top><div class=wrap>{brand}{nav}{actions}</div></header><main class=wrap>{flashes}{body_html}{_version_html() if nav else ''}</main>')
    return (
        f"<!doctype html><html lang=en{theme_attr}><head><meta charset=utf-8>"
        '<meta name=viewport content="width=device-width,initial-scale=1,viewport-fit=cover">'
        + pwa_head + _INTRO_JS % (not hide_nav) +
        f"<title>{e(title)}</title>"
        f'<link rel="stylesheet" href="/admin.css?v={_CSS_VER}"><script defer src="/admin.js?v={_JS_VER}"></script>{head}</head>'
        f"<body>{page}</body></html>"
    )


def flash_msg(msg, cat="ok"):
    session.setdefault("_flashes", []).append((cat, msg))


def action_btn(cmd, label, cls=""):
    klass = f' class="{cls}"' if cls else ""
    return (
        '<form method=post action=/action>'
        f'<input type=hidden name=_csrf value="{e(new_csrf())}">'
        f'<input type=hidden name=cmd value="{e(cmd)}">'
        f"<button type=submit{klass}>{e(label)}</button></form>"
    )


# ---------- Cloudflare Access JWT validation (optional, RS256, pure stdlib) ----------
# When the panel's public hostname is protected by Cloudflare Access, requests
# arrive with a `Cf-Access-Jwt-Assertion` header. This validates that JWT against
# Cloudflare's published JWKS (RSASSA-PKCS1-v1.5: pow(sig,e,n) + PKCS#1 v1.5 unpad
# + SHA-256 DigestInfo), with a matching issuer/audience and an unexpired window —
# else 403 in enforce mode. Requests WITHOUT the header are loopback-only (Caddy
# blocks header-less public requests before they reach us), so they pass through to
# the normal login. This gate is purely ADDITIVE and the loopback escape hatch
# means a bug here cannot lock the operator out.
#
# Config (env vars, or ${DATA_DIR}/secrets/cf-access.env; all optional):
#   CF_ACCESS_MODE=log|enforce              (default log — observe before blocking)
#   CF_ACCESS_TEAM_DOMAIN=<team>.cloudflareaccess.com   (gate is inert if unset)
#   CF_ACCESS_AUD=<application audience tag> (aud enforced only when set)
_CFA = _load_env(os.path.join(SECRETS, "cf-access.env"))
def _cfa_cfg(key, default=""):
    return (os.environ.get(key) or _CFA.get(key) or default).strip()
CF_ACCESS_MODE = (_cfa_cfg("CF_ACCESS_MODE", "log")).lower()
CF_ACCESS_TEAM_DOMAIN = _cfa_cfg("CF_ACCESS_TEAM_DOMAIN", "")
CF_ACCESS_AUD = _cfa_cfg("CF_ACCESS_AUD", "")
CF_ACCESS_ISSUER = f"https://{CF_ACCESS_TEAM_DOMAIN}" if CF_ACCESS_TEAM_DOMAIN else ""
CF_ACCESS_CERTS_URL = f"{CF_ACCESS_ISSUER}/cdn-cgi/access/certs" if CF_ACCESS_ISSUER else ""
_CFA_LEEWAY = 60
_CFA_JWKS_TTL = 3600
_CFA_JWKS = {"keys": {}, "ts": 0.0}
_CFA_JWKS_LOCK = threading.Lock()
# ASN.1 DigestInfo prefix for SHA-256 (RFC 8017 §9.2, EMSA-PKCS1-v1_5).
_CFA_SHA256_DI = bytes.fromhex("3031300d060960864801650304020105000420")


def _cfa_b64d(s):
    return base64.urlsafe_b64decode(s + "=" * (-len(s) % 4))


def _cfa_b64uint(s):
    return int.from_bytes(_cfa_b64d(s), "big")


def _cfa_jwks(force=False):
    """{kid: (n, e)} from Cloudflare Access, cached for _CFA_JWKS_TTL. Keeps the
    last good set if a refresh fails so a transient fetch error can't lock out
    every request."""
    now = time.time()
    with _CFA_JWKS_LOCK:
        if not force and _CFA_JWKS["keys"] and (now - _CFA_JWKS["ts"]) < _CFA_JWKS_TTL:
            return _CFA_JWKS["keys"]
        try:
            req = urllib.request.Request(
                CF_ACCESS_CERTS_URL, headers={"User-Agent": "pocket-homeserver-admin/1.0"})
            with urllib.request.urlopen(req, timeout=10) as r:
                doc = json.loads(r.read())
            keys = {}
            for k in doc.get("keys", []):
                if k.get("kty") == "RSA" and k.get("n") and k.get("e"):
                    keys[k.get("kid", "")] = (_cfa_b64uint(k["n"]), _cfa_b64uint(k["e"]))
            if keys:
                _CFA_JWKS["keys"], _CFA_JWKS["ts"] = keys, now
        except Exception as ex:
            log_audit("cf-access-jwks-fetch-failed", err=str(ex)[:120])
        return _CFA_JWKS["keys"]


def _cfa_verify_rs256(signing_input, sig, n, e):
    """RSASSA-PKCS1-v1.5 verify (pure stdlib). True iff sig is valid for n,e."""
    k = (n.bit_length() + 7) // 8
    if len(sig) != k:
        return False
    em = pow(int.from_bytes(sig, "big"), e, n).to_bytes(k, "big")
    t = _CFA_SHA256_DI + hashlib.sha256(signing_input).digest()
    ps = k - len(t) - 3
    if ps < 8:
        return False
    expected = b"\x00\x01" + b"\xff" * ps + b"\x00" + t
    return hmac.compare_digest(em, expected)


def _cfa_validate(token):
    """Validate a Cloudflare Access JWT; return claims dict or raise ValueError."""
    parts = token.split(".")
    if len(parts) != 3:
        raise ValueError("not a compact JWS")
    h_b64, p_b64, s_b64 = parts
    header = json.loads(_cfa_b64d(h_b64))
    if header.get("alg") != "RS256":
        raise ValueError(f"alg {header.get('alg')!r} != RS256")
    kid = header.get("kid", "")
    ke = _cfa_jwks().get(kid) or _cfa_jwks(force=True).get(kid)  # refetch once on rotation
    if not ke:
        raise ValueError(f"unknown kid {kid!r}")
    if not _cfa_verify_rs256((h_b64 + "." + p_b64).encode(), _cfa_b64d(s_b64), *ke):
        raise ValueError("bad signature")
    claims = json.loads(_cfa_b64d(p_b64))
    now = time.time()
    if claims.get("iss") != CF_ACCESS_ISSUER:
        raise ValueError(f"iss {claims.get('iss')!r}")
    exp = claims.get("exp")
    if not isinstance(exp, (int, float)) or now > exp + _CFA_LEEWAY:
        raise ValueError("expired")
    nbf = claims.get("nbf")
    if isinstance(nbf, (int, float)) and now + _CFA_LEEWAY < nbf:
        raise ValueError("not yet valid")
    if CF_ACCESS_AUD:
        aud = claims.get("aud")
        if CF_ACCESS_AUD not in (aud if isinstance(aud, list) else [aud]):
            raise ValueError("aud mismatch")
    return claims


# ---------- routes ----------
@app.before_request
def _cf_access_gate():
    """Validate the Cloudflare Access JWT on every request that carries one.
    Inert unless a team domain is configured. log mode = observe only; enforce
    mode = 403 on any invalid token."""
    if not CF_ACCESS_TEAM_DOMAIN or CF_ACCESS_MODE not in ("log", "enforce"):
        return None
    tok = request.headers.get("Cf-Access-Jwt-Assertion")
    if not tok:
        return None      # loopback-only path — allow
    try:
        claims = _cfa_validate(tok)
    except Exception as ex:
        log_audit("cf-access-reject", ip=request.remote_addr or "?",
                  mode=CF_ACCESS_MODE, err=str(ex)[:120])
        if CF_ACCESS_MODE == "enforce":
            abort(403)
        return None
    if CF_ACCESS_MODE == "log":
        log_audit("cf-access-ok", ip=request.remote_addr or "?",
                  email=(claims.get("email") or claims.get("sub") or "")[:80],
                  aud=claims.get("aud"), iss=claims.get("iss"))
    request.environ["cf_access_email"] = claims.get("email") or claims.get("sub") or ""
    return None


@app.before_request
def _permanent():
    session.permanent = True


@app.route("/login", methods=["GET", "POST"])
def login():
    if session.get("auth"):
        return redirect(url_for("dashboard"))
    error = None
    if request.method == "POST":
        ip, sent = _lockout_ip(), csrf_ok()
        right = try_password(ip, request.form.get("password", "")) if sent else False if rate_limit_login(ip) else None
        if right is None:
            error = "too many failed attempts; try again in 15 min"
            if _may_try(ip):         # not this visitor's: somebody else's in the same /48
                error = ("too many failed attempts from your provider's network, perhaps not your own; try again in 15 min. "
                         "If somebody goes on guessing there, sign in with a browser that has signed in since the password "
                         "was last changed, from another network (mobile data instead of Wi-Fi, or the other way round), "
                         "or through an SSH tunnel (docs/ADMIN.md)")
            log_audit("login-blocked-ratelimit", ip=_visitor())
        elif not sent:
            error = "CSRF mismatch"
        elif right:
            session["auth"] = True; session["user"] = ADMIN_USER
            session["boot_nonce"] = BOOT_NONCE; session["pw_id"] = _password_id()
            session.pop("csrf", None); new_csrf()
            log_audit("login", ok=True)
            return _remember_browser(redirect(url_for("dashboard")))
        else:
            log_audit("login", ok=False)
            error = "wrong password"
    err_html = f'<div class="flash err" role=alert>{e(error)}</div>' if error else ''
    if not os.path.exists(PASSWORD_FILE):
        err_html += ('<div class="flash warn">The data folder (DATA_DIR) is missing or was emptied. What runs goes on running, but nothing can be '
                     'started or saved. In Termux, <code>bash scripts/ops/doctor.sh</code> says what to do.</div>')
    body = f"""
<div class="glass settle">
<h1>Sign in</h1><p>to the admin panel of this server</p>
<form method=post class=block>
<input type=hidden name=_csrf value="{e(new_csrf())}">
{err_html}<label for=pw>Admin password</label>
<input id=pw name=password type=password autocomplete=current-password autofocus required>
<button class=primary type=submit>Sign in</button>
</form>
</div>"""
    return render(f"login — {BRAND} admin", body, hide_nav=True)


@app.route("/logout", methods=["POST"])
def logout():
    if not csrf_ok(): abort(403)
    log_audit("logout")
    _SIGNED_OUT.add(session["csrf"])
    session.clear()
    return redirect(url_for("login"))


@app.route("/theme", methods=["POST"])
def theme_toggle():
    if not csrf_ok(): abort(403)
    cur = request.cookies.get("theme", "auto")
    nxt = request.form.get("to")            # the script knows which one the browser shows now
    if nxt not in ("auto", "dark", "light"):
        nxt = {"auto": "dark", "dark": "light"}.get(cur, "auto")
    back = request.form.get("back", "")
    if not re.fullmatch(r"/(?!/)[^\\\x00-\x20]*", back):         # a path of this panel, nothing else
        back = url_for("dashboard")
    resp = make_response(redirect(back))
    resp.set_cookie("theme", nxt, max_age=60*60*24*365, samesite="Strict", httponly=False)
    return resp


# ---------- dashboard ----------
def _bar(pct, threshold_warn=70, threshold_danger=90):
    cls = ""
    if pct >= threshold_danger: cls = "danger"
    elif pct >= threshold_warn: cls = "warn"
    return f'<div class="bar {cls}"><span style="width:{pct}%"></span></div>'


def _services_html(rows, csrf):
    def items(kind):
        return "<ul class=svcs>" + "".join(_service_item(r, csrf) for r in rows if r["kind"] == kind) + "</ul>"
    jobs = [r for r in rows if r["kind"] == "job"]
    out = f'<h3>Apps</h3>{items("app")}<h3>What all of them need</h3>{items("base")}'
    if jobs:
        still = " open" if any(r["state"] in _BAD for r in jobs) else ""
        out += (f'<details class=jobs{still}><summary>{_ico("chevron")}{_n(len(jobs), "helper")} in the background</summary>'
                f'{items("job")}</details>')
    return out


def _signed(markup):
    """A piece of the page that the live stream sends again only when it has changed."""
    return {"html": markup, "sig": hashlib.sha256(markup.encode("utf-8")).hexdigest()[:12]}


def _states(rows):
    states = {r["key"]: [r["state"], r["words"], r["detail"], bool(r["cmd"])] for r in rows}
    return {"all": states, "sig": _signed(json.dumps(states))["sig"]}


def _live_part(ident, cls, markup):
    return f'<div id={ident} class="{cls}" data-sig={_signed(markup)["sig"]}>{markup}</div>'


@app.route("/")
@login_required
def dashboard():
    s = gather_stats()
    rows, csrf = service_list(s), new_csrf()
    _SEEN_BAD[:] = sum(r["state"] in _BAD for r in rows), time.time()
    if panic_mode():
        restart_all = "<li><p><small>What the panic stopped can't be restarted until the panic ends.</small></p></li>"
    else:
        restart_all = ('<li><p>Restart everything<small>Asks for your password first</small></p>'
                       '<a href="/confirm/restart-stack" class="btn danger small">Restart all…</a></li>')
    # Optional admin-bot quick-command widget — each button POSTs one allowlisted
    # read-only !command to the admin-ops room (the bot replies in Element).
    bot_widget = ""
    if ENABLE.get("adminbot"):
        _bbtns = "".join(
            '<form method=post action="/bot/send" style="display:inline">'
            f'<input type=hidden name=_csrf value="{e(csrf)}">'
            f'<input type=hidden name=cmd value="!{c}">'
            f'<button class="small" type=submit>!{c}</button></form> '
            for c in ("status", "users", "private-list", "invite-token", "whoami")
        )
        bot_widget = (f'<section class="box settle"><h2><span class=chip>{_ico("terminal")}</span>Ask the admin bot</h2><p>{_bbtns}</p>'
                      "<p class=small>!invite-token makes a new invite, the others only read. The bot answers in its room, open Element to see it.</p></section>")
    tools = f"""<section class="box settle" style="--i:6"><h2><span class=chip>{_ico("wrench")}</span>When something is wrong</h2>
<ul class=doing>
<li><p>Look for the cause<small>The doctor script checks everything and changes nothing</small></p>{action_btn("run-doctor", "Run the doctor", "small")}</li>
{restart_all}
</ul></section>"""
    short = sum(r["kind"] == "app" for r in rows) < 9       # then it fits below the services
    history = "" if ENABLE.get("metrics") else '<a href="/metrics">Keep 24 hours of history</a>'
    body = f"""
<h1 class=sr>Dashboard</h1>
{_live_part("alerts", "", _alerts_html(rows))}
{_live_part("path", "path glass settle", _path_html(rows, csrf))}
{_tiles_html(s)}
<div class=duo>
<div class=side>
<section class="box settle" id=svc data-sig={_states(rows)["sig"]} data-ans="{e(json.dumps(_answers()))}" data-web="{e(json.dumps(list(_WEB_MS)))}" data-places="{e(", ".join(_tunnel_places()))}" style="--i:4"><h2><span class=chip>{_ico("pulse")}</span>Services</h2>
{_services_html(rows, csrf)}
</section>
{tools if short else ""}
</div>
<div class=side>
<section class="box settle" style="--i:5"><h2><span class=chip>{_ico("phone")}</span>This phone</h2>{_readings_html(s)}</section>
{"" if short else tools}
{bot_widget}
</div>
</div>
<div class="foot glass"><span class=live id=live data-s=off role=status><i class=dot></i><span>checked at {_when(time.strftime("%FT%TZ", time.gmtime()))}</span></span>
{history}<a href="/stats">All numbers</a></div>
"""
    return render(f"dashboard — {BRAND} admin", body)


@app.route("/health")
@login_required
def health_page():
    h = gather_health()
    s = h["summary"]
    overall_class = "ok" if s["all_green"] else ("warn" if s["http_ok"] == s["http_total"] else "err")
    overall_label = "ALL GREEN" if s["all_green"] else (
        "DEGRADED" if s["http_ok"] == s["http_total"] else "FAIL")
    if s["all_green"] and panic_mode():
        overall_class, overall_label = "warn", "PANIC STOP"

    http_rows = ""
    for r in h["http"]:
        cls = "ok" if r["ok"] else "off" if r["stopped"] or r["pending"] else "err"
        code_disp = r["code"] if r["code"] else "—"
        err = ("stopped by the panic" if r["stopped"] else "not started yet" if r["pending"]
               else e(r["error"]) if r["error"] else "")
        scheme_disp = "loop" if r["scheme"] == "loopback" else "http"
        http_rows += (
            f'<tr class="health-{cls}"><td>{e(r["name"])}</td>'
            f'<td>{e(r["host"])}{e(r["path"])}</td>'
            f'<td>{scheme_disp}</td>'
            f'<td>{code_disp} <span class=small>(want {r["expect"]})</span></td>'
            f'<td>{r["latency_ms"]} ms</td>'
            f'<td>{err}</td></tr>'
        )

    proc_rows = ""
    for r in h["procs"]:
        if r.get("degraded"):
            cls = "err"
            status = "CRASH-LOOPING ⚠ (see logs)"
        elif r["stopped"]:
            cls = "off"; status = "stopped by the panic"
        elif r["pending"]:
            cls = "off"; status = "not started yet: still installing, or its installer failed"
        elif r["survived"]:
            cls = "err"; status = f"still running (pid {r['pid']}), although the panic should have stopped it"
        elif r["alive"]:
            cls = "ok"; status = f"alive (pid {r['pid']})"
        else:
            cls = "err"; status = "DOWN"
        proc_rows += (
            f'<tr class="health-{cls}"><td>{e(r["name"])}</td>'
            f'<td><code class=small>{e(r["pattern"])}</code></td>'
            f'<td>{status}</td></tr>'
        )

    body = f"""
{_panic_banner()}<div class=box>
<h2><span class=chip>{_ico("pulse")}</span>Health <span class="health-banner health-{overall_class}">{overall_label}</span></h2>
<p class=small>probed {e(h['ts'])} · auto-refresh every 30s</p>
<dl class=metrics style="margin-top:.4rem">
<dt>HTTP probes</dt><dd>{s['http_ok']} / {s['http_total']} ok{f", {s['http_stopped']} stopped by the panic" if s['http_stopped'] else ""}</dd>
<dt>processes</dt><dd>{s['proc_ok']} / {s['proc_total']} alive{f", {s['stopped']} stopped by the panic" if s['stopped'] else ""}{f", {s['pending']} not started yet" if s['pending'] else ""}</dd>
</dl>
</div>
<div class=box>
<h2><span class=chip>{_ico("globe")}</span>HTTP endpoints</h2>
<p class=small>loopback probes hit <code>http://{e(CADDY_BIND)}:{e(CADDY_PORT)}</code> (Caddy is plain HTTP on-device; TLS terminates at the Cloudflare edge) with the public hostname in the Host header. A direct conduwuit probe verifies the upstream regardless of Caddy. cloudflared reports its own live connections to Cloudflare. Nothing here tests your public addresses from outside.</p>
<div class=tablewrap><table>
<thead><tr><th>name</th><th>endpoint</th><th>via</th><th>status</th><th>latency</th><th>error</th></tr></thead>
<tbody>{http_rows}</tbody>
</table></div>
</div>
<div class=box>
<h2><span class=chip>{_ico("gear")}</span>Processes</h2>
<div class=tablewrap><table>
<thead><tr><th>service</th><th>pgrep pattern</th><th>state</th></tr></thead>
<tbody>{proc_rows}</tbody>
</table></div>
</div>
<meta http-equiv="refresh" content="30">
"""
    return render(f"health — {BRAND} admin", body)


@app.route("/stats")
@login_required
def stats_page():
    s = gather_stats()
    body = f"""
<div class=cardgrid>
<div class=box>
<h2><span class=chip>{_ico("phone")}</span>Device</h2>
<dl class=metrics style="margin-top:.4rem">
<dt>model</dt><dd>{e(s.get('device','?'))}</dd>
<dt>Android</dt><dd>{e(s.get('android','?'))}</dd>
<dt>kernel</dt><dd>{e(s.get('kernel','?'))}</dd>
<dt>uptime</dt><dd>{e(s.get('uptime','?'))}</dd>
</dl>
</div>
<div class=box>
<h2><span class=chip>{_ico("gauge")}</span>CPU</h2>
<dl class=metrics style="margin-top:.4rem">
<dt>model</dt><dd>{e(s.get('cpu_model','?'))}</dd>
<dt>cores</dt><dd>{s.get('cpu_cores','?')}</dd>
<dt>freq</dt><dd>{e(s.get('cpu_freq','?'))}</dd>
<dt>load 1/5/15m</dt><dd>{e(s.get('load','?'))}</dd>
</dl>
</div>
<div class=box>
<h2><span class=chip>{_ico("memory")}</span>Memory</h2>
<dl class=metrics style="margin-top:.4rem">
<dt>RAM</dt><dd>{human_bytes(s.get('mem_used',0))} / {human_bytes(s.get('mem_total',0))} ({s.get('mem_pct',0)}%){_bar(s.get('mem_pct',0))}</dd>
<dt>swap</dt><dd>{human_bytes(s.get('swap_used',0))} / {human_bytes(s.get('swap_total',0))}</dd>
</dl>
</div>
</div>
<div class=box>
<h2><span class=chip>{_ico("heat")}</span>Thermal zones</h2>
<div class=tablewrap><table><thead><tr><th>zone</th><th>temp</th></tr></thead>
<tbody>{''.join(f'<tr><td>{e(z["zone"])}</td><td>{z["temp"]:.1f}°C</td></tr>' for z in s.get('thermal', []))}</tbody>
</table></div>
</div>
<div class=box>
<h2><span class=chip>{_ico("network")}</span>Network interfaces{' <span class=small>(via Shizuku)</span>' if s.get('net_source') == 'rish' else ''}</h2>
<div class=tablewrap><table><thead><tr><th>interface</th><th>rx</th><th>tx</th><th>rate</th></tr></thead>
<tbody>{('<tr><td colspan=4 class=small>restricted — the OS blocks /proc/net/dev for this app. Install Shizuku + its rish bridge to read it as shell uid (optional; see docs/ADMIN.md).</td></tr>' if s.get('net') is None else ''.join(f'<tr><td class=mono>{e(n["iface"])}</td><td>{human_bytes(n["rx"])}</td><td>{human_bytes(n["tx"])}</td><td class=small>{(human_bytes(n["rate_rx"])+"/s↓ "+human_bytes(n["rate_tx"])+"/s↑") if n.get("rate_rx") is not None else "—"}</td></tr>' for n in (s.get('net') or [])))}</tbody>
</table></div>
</div>
"""
    return render(f"stats — {BRAND} admin", body)


# ---------- admin-bot quick-command widget ----------
# Posts a SAFE, read-only `!command` to the private admin-ops room as the operator
# (their ADMIN_TOKEN from admin-credentials.env) so the supervised adminbot — whose
# handle() gate only obeys ADMIN_MXID — picks it up and replies in Element. The
# panel never shows the reply; it just queues the command. Destructive commands are
# DELIBERATELY excluded from the allowlist (issue those in Element so the bot's
# in-band confirm gate + audit trail apply).
_BOT_SEND_ALLOWLIST = {
    "status",        # ops/status.sh output (read-only)
    "users",         # list users sharing a room with the operator (read-only)
    "private-list",  # list hidden users (read-only)
    "invite-token",  # make one invite (operator-only room; audited)
    "whoami",        # bot identity (read-only)
    "help",          # command list (read-only)
}


@app.route("/bot/send", methods=["POST"])
@login_required
def bot_send():
    if not csrf_ok():
        abort(403)
    cmd = (request.form.get("cmd") or "").strip()
    # Shape gate: a single short `!word`-ish command, no shell metacharacters. The
    # strict allowlist below is the real authority; this just rejects garbage early.
    if not cmd.startswith("!") or len(cmd) > 120 or not re.fullmatch(r"![\w\-:@. ]+", cmd):
        log_audit("bot-send", cmd=cmd, ok=False, reason="malformed")
        flash_msg("malformed command", "err")
        return redirect(url_for("dashboard"))
    # Only SAFE (read-only / trivially undoable) commands. Anything else must be
    # issued from Element directly (audit trail + the bot's confirm gate).
    cmd_root = cmd[1:].split()[0] if len(cmd) > 1 else ""
    if cmd_root not in _BOT_SEND_ALLOWLIST:
        log_audit("bot-send", cmd=cmd, ok=False, reason="not-in-allowlist")
        flash_msg(f"command !{cmd_root} not allowed via the panel — use Element + the bot directly", "err")
        return redirect(url_for("dashboard"))
    # Send as the OPERATOR (their ADMIN_TOKEN) into the admin-ops room so the bot's
    # ADMIN_MXID gate accepts it. Both come from 0600 secrets files; the token is
    # used only in the Authorization header (never logged / flashed).
    admin = _load_env(ADMIN_CRED_FILE)
    bot   = _load_env(ADMINBOT_CRED_FILE)
    tok  = admin.get("ADMIN_TOKEN")
    room = bot.get("ADMIN_ROOM")
    if not tok or not room:
        log_audit("bot-send", cmd=cmd, ok=False, reason="creds-missing")
        flash_msg("can't send — operator token or admin-ops room missing", "err")
        return redirect(url_for("dashboard"))
    import urllib.parse as up, urllib.request as ur
    txn = str(time.time_ns())
    body = json.dumps({"msgtype": "m.text", "body": cmd}).encode()
    url = (f"{MATRIX_HS_API}/_matrix/client/v3/rooms/{up.quote(room)}"
           f"/send/m.room.message/{txn}")
    req = ur.Request(url, method="PUT", data=body,
                     headers={"Authorization": f"Bearer {tok}",
                              "Content-Type": "application/json"})
    try:
        ur.urlopen(req, timeout=10).read()
        log_audit("bot-send", cmd=cmd, ok=True)
        flash_msg(f"sent {cmd} to the admin-ops room — open Element to see the bot reply", "ok")
    except Exception as ex:
        log_audit("bot-send", cmd=cmd, ok=False, reason=str(ex))
        flash_msg(f"send failed: {ex}", "err")
    return redirect(url_for("dashboard"))


# ---------- simple action dispatch (quick-click) ----------
@app.route("/action", methods=["POST"])
@login_required
def action():
    if not csrf_ok(): abort(403)
    cmd = request.form.get("cmd", "")
    spec = SCRIPTS_OK.get(cmd)
    if spec is None:
        abort(400, description="unknown command")
    if spec["kind"] == "danger":
        log_audit("action", cmd=cmd, ok=False, reason="danger-needs-explicit-confirm")
        flash_msg("that command is danger-tier — use the danger page", "err")
        return redirect(url_for("danger_page"))
    if spec["kind"] == "install":
        # Installing asks for the password again, so it only runs from /catalog.
        log_audit("action", cmd=cmd, ok=False, reason="install-needs-catalog")
        abort(400, description="install modules from the catalog page")
    feature = ACTION_NEEDS.get(cmd)
    if feature and not ENABLE.get(feature):
        log_audit("action", cmd=cmd, ok=False, reason="feature-disabled")
        abort(400, description="that feature is not enabled")
    if cmd == "restart-stack":
        return redirect(url_for("confirm_action", action_key="restart-stack"))
    if spec["kind"] == "async":
        ok, logname = run_script_detached(cmd)
        log_audit("action-async", cmd=cmd, ok=ok, log=logname)
        icon = _mark("check") if ok else _mark("cross", "bad")
        verb = "started in the background" if ok else "FAILED to launch"
        body = f"""
<div class=box>
<h2>{icon}{e(cmd)} {verb}</h2>
<p>This runs detached from the web worker, so this page does not block on it.</p>
<p class=small>Its output, and whether it worked, is at the end of
<a href="/logs/adminweb-async">the log</a>. New archives appear
on the <a href="/backups">backups page</a> as they finish.</p>
<a href="/backups">← backups</a> &nbsp; <a href="/">dashboard</a>
</div>"""
        return render(f"{cmd} — {BRAND} admin", body)
    if cmd in ("alerts-check", "alerts-test"):
        if not _ALERTS_LOCK.acquire(blocking=False):
            flash_msg("A check is already running. Wait until it is done.", "err")
            return redirect(url_for("problems_page"))
        try:
            rc, out = run_script(cmd, timeout=170)
        finally:
            _ALERTS_LOCK.release()
        log_audit("action", cmd=cmd, rc=rc)
        said = redact_secrets(out).strip()[-600:]
        if cmd == "alerts-check" and rc == 0:            # what it found is on the page
            unsent = re.search(r"NOT sent: (.+)", said)
            said, rc = (f"Checked. The message was not sent: {unsent[1]}", 1) if unsent else ("Checked.", 0)
        flash_msg(said or f"It ended with exit code {rc}.", "ok" if rc == 0 else "err")
        return redirect(url_for("problems_page"))
    log_audit("action-start", cmd=cmd, kind=spec["kind"])
    rc, out = run_script(cmd)
    log_audit("action-end", cmd=cmd, rc=rc)
    if request.headers.get("Accept") == "application/json":      # the panel's own script
        return json_response({"ok": rc == 0, "out": redact_secrets(out).strip()[-1500:]})
    icon = _mark("check") if rc == 0 else _mark("cross", "bad")
    body = f"""
<div class=box>
<h2>{icon}{e(cmd)} → exit={rc}</h2>
<pre>{e(redact_secrets(out))}</pre>
<a href="/">← dashboard</a>
</div>"""
    return render(f"{cmd} — {BRAND} admin", body)


# ---------- confirm-action page ----------
@app.route("/confirm/<action_key>", methods=["GET", "POST"])
@login_required
def confirm_action(action_key):
    """Two-page confirmation flow for any DANGER_META action:
      GET stage 1: show impact + Continue button.
      GET stage 2 (?stage=2): typed phrase + literal 'yes' + password.
      POST: validate all three, then dispatch.
    """
    meta = DANGER_META.get(action_key)
    if not meta or not _script_present(action_key):
        abort(404)

    if request.method == "POST":
        if not csrf_ok(): abort(403)
        typed_phrase = request.form.get("phrase", "").strip().lower()
        typed_yes    = request.form.get("yes", "").strip().lower()
        pw           = request.form.get("password", "")

        if typed_phrase != meta["phrase"]:
            log_audit("confirm", target=action_key, ok=False, reason="phrase-mismatch")
            flash_msg(f"confirmation phrase mismatch — type exactly: {meta['phrase']}", "err")
            return redirect(url_for("confirm_action", action_key=action_key, stage=2))
        if typed_yes != "yes":
            log_audit("confirm", target=action_key, ok=False, reason="yes-not-typed")
            flash_msg("you must literally type 'yes' to confirm", "err")
            return redirect(url_for("confirm_action", action_key=action_key, stage=2))
        if not pw or not confirm_password(pw):
            log_audit("confirm", target=action_key, ok=False, reason="bad-password")
            flash_msg("password incorrect — re-auth required", "err")
            return redirect(url_for("confirm_action", action_key=action_key, stage=2))

        log_audit("confirm-go", target=action_key)
        rc, out = run_script(action_key)
        if action_key == "rotate-admin-pass":
            session["pw_id"] = _password_id()    # keep this session, end the others
        log_audit("action-end", cmd=action_key, rc=rc)
        icon = _mark("check") if rc == 0 else _mark("cross", "bad")
        # This page is the only place the new password is ever shown, so it must not
        # be redacted like every other script's output.
        shown = out if action_key == "rotate-admin-pass" else redact_secrets(out)
        body = f"""
<div class=box>
<h2>{icon}{e(meta['title'])} → exit={rc}</h2>
<pre>{e(shown)}</pre>
<a href="/">← dashboard</a>
</div>"""
        page = make_response(render(f"{action_key} — {BRAND} admin", body))
        # The new password makes all browsers unknown again, except this one.
        return _remember_browser(page) if action_key == "rotate-admin-pass" else page

    impact_html = "\n".join(f"<li>{e(x)}</li>" for x in meta["impact"])
    rev = "reversible" if meta.get("reversible") else "NOT reversible"
    stage = request.args.get("stage", "1")

    if stage == "1":
        body = f"""
<div class="box danger-zone">
<h2>{_mark("alert", "warn")}{e(meta['title'])} — review</h2>
<div class=warn-box>
<strong>What this does:</strong>
<ul>{impact_html}</ul>
<p><strong>Reversibility:</strong> {rev}</p>
</div>
<p class=small style="margin-top:1rem">If you really want to proceed, click Continue. The next page asks for typed confirmation, the literal word <code>yes</code>, and your password — three independent inputs, designed to stop accidental clicks.</p>
<form method=get action="{url_for('confirm_action', action_key=action_key)}">
<input type=hidden name=stage value="2">
<button type=submit class=danger>Continue →</button>
<a href="/danger" class="btn small">cancel</a>
</form>
</div>"""
        return render(f"confirm step 1 — {meta['title']}", body)

    body = f"""
<div class="box danger-zone">
<h2>{_mark("alert", "warn")}{e(meta['title'])} — final confirm</h2>
<div class=warn-box>
<p class=small><a href="{url_for('confirm_action', action_key=action_key)}">← back to impact summary</a></p>
<p>Three inputs. All required. None can be auto-completed.</p>
</div>
<form method=post>
<input type=hidden name=_csrf value="{e(new_csrf())}">
<p>1. Type exactly <code>{e(meta['phrase'])}</code>:</p>
<input name=phrase type=text autocomplete=off required placeholder="{e(meta['phrase'])}">
<p>2. Type literally <code>yes</code>:</p>
<input name=yes type=text autocomplete=off required placeholder="yes" pattern="[Yy][Ee][Ss]" maxlength=3>
<p>3. Re-enter your admin password:</p>
<input name=password type=password autocomplete=current-password required>
<button type=submit class=danger>confirm {e(meta['title'].lower())}</button>
<a href="/danger" class="btn small">cancel</a>
</form>
</div>"""
    return render(f"confirm step 2 — {meta['title']}", body)


# ---------- the pages Backups, Logs and Sites: what they share ----------
# Their styles and their script are files of their own (/pages.css, /pages.js), loaded only by them.
_ICONS.update({
    "drive": '<rect x="3" y="9.5" width="12" height="4.8" rx="1.2"/><path d="M3.3 10 5 4.6a1 1 0 0 1 1-.7h6a1 1 0 0 1 1 .7L14.7 10M12.2 12h.01"/>',
    "plus": '<path d="M9 4v10M4 9h10"/>',
    "copy": '<rect x="6.5" y="6.5" width="8" height="8" rx="1.3"/><path d="M11.5 6.5V4.6a1 1 0 0 0-1-1H4.6a1 1 0 0 0-1 1v5.9a1 1 0 0 0 1 1h1.9"/>',
    "open": '<path d="M8 4.5H5a1 1 0 0 0-1 1V13a1 1 0 0 0 1 1h7.5a1 1 0 0 0 1-1v-3M10.5 3.8h3.7v3.7M14 4 8.5 9.5"/>',
    "branch": '<circle cx="5.5" cy="4.8" r="1.6"/><circle cx="5.5" cy="13.2" r="1.6"/><circle cx="12.5" cy="6.4" r="1.6"/><path d="M5.5 6.4v5.2M12.5 8c0 2.6-3.4 2.4-6.2 3.9"/>',
    "qr": '<rect x="3.5" y="3.5" width="4.4" height="4.4" rx=".8"/><rect x="10.1" y="3.5" width="4.4" height="4.4" rx=".8"/><rect x="3.5" y="10.1" width="4.4" height="4.4" rx=".8"/><path d="M10.3 10.4h1.6v1.6M14.4 10.4v1.4M10.4 14.4h1.5M14.4 13.6v.8h-1"/>',
    "back": '<path d="M6.5 4.5 3.5 7.5l3 3"/><path d="M3.8 7.5h6.4a3.6 3.6 0 0 1 0 7.2H7"/>',
})


def _tail(path, size):
    """The last `size` bytes of a file as text, from the first whole line on. "" if it can't be read."""
    try:
        with open(path, "rb") as f:
            end = f.seek(0, os.SEEK_END)
            f.seek(max(0, end - size))
            raw = f.read(size)
    except OSError:
        return ""
    if end > size:
        raw = raw.partition(b"\n")[2]
    return raw.decode("utf-8", "replace")


_PAGES_CSS_PARTS, _PAGES_JS_PARTS = [r"""
/* ===== Backups, Logs, Sites ===== */
.quietbad { background:none; border-color:transparent; color:var(--text-dim) } .quietbad:hover { color:var(--danger); border-color:color-mix(in srgb,var(--danger) 40%,transparent); background:color-mix(in srgb,var(--danger) 8%,transparent) } button.small.quietbad:hover { color:var(--danger) }
button[disabled]:hover { transform:none; border-color:var(--glass-border); color:inherit } button.primary[disabled]:hover { color:var(--on-accent); border-color:transparent }
.fold { padding:0 } .fold>summary { display:flex; align-items:center; gap:var(--s-3); padding:var(--s-4) var(--s-5); font-weight:600; cursor:pointer; list-style:none } .fold>summary::-webkit-details-marker { display:none } .fold>summary small { margin-left:auto; color:var(--text-muted); font-weight:400 }
.fold>summary .chev { width:16px; height:16px; color:var(--text-dim); transition:transform var(--dur) var(--ease) } .fold[open]>summary .chev { transform:rotate(180deg) } .fold>:not(summary),.fold.fold>:last-child:not(summary) { margin:0 var(--s-5) var(--s-4) }
.segs { display:inline-flex; gap:2px; padding:3px; border:1px solid var(--border); border-radius:var(--r-pill); background:var(--bg-elev) } .segs a { padding:.4em .95em; border-radius:var(--r-pill); color:var(--text-dim); font-size:var(--fs-xs); font-weight:600; line-height:1.3; white-space:nowrap; transition:color var(--dur-fast),background-color var(--dur) var(--ease) }
.segs a:hover { color:var(--text); text-decoration:none } .segs a[aria-current] { color:var(--accent-bright); background:color-mix(in srgb,var(--accent) 14%,transparent); box-shadow:0 0 0 1px color-mix(in srgb,var(--accent) 30%,transparent) }
.ptip { position:absolute; z-index:60; left:0; top:0; max-width:min(300px,calc(100vw - 24px)); padding:var(--s-2) var(--s-3); border:1px solid color-mix(in srgb,var(--accent-dim) 80%,transparent); border-radius:var(--r-md); background:color-mix(in srgb,var(--bg-elev) 96%,transparent); box-shadow:0 12px 32px -8px rgba(0,0,0,.55); color:var(--text-dim); font-size:var(--fs-xs); line-height:1.4; pointer-events:none; opacity:0; transition:opacity var(--dur-fast) }
.ptip b { display:block; color:var(--text); font-weight:600 } .ptip.show { opacity:1 }
.cmd { position:relative; margin:var(--s-2) 0 } .cmd pre { margin:0; padding:var(--s-3) var(--s-4); font-size:var(--fs-xs); white-space:pre-wrap; overflow-wrap:anywhere } .cmd pre:has(+button) { padding-right:52px } .cmd button { position:absolute; right:6px; top:6px; width:34px; height:34px; min-height:0; padding:0 } .cmd button.did { color:var(--accent-bright); border-color:var(--accent-dim) }
"""], [r"""
var D = document, H = D.documentElement, calm = matchMedia("(prefers-reduced-motion: reduce)");
function $(s, r) { return (r || D).querySelector(s); }
function $$(s, r) { return Array.prototype.slice.call((r || D).querySelectorAll(s)); }
function still() { return calm.matches || D.hidden || !H.animate; }
function make(tag, cls, text) { var n = D.createElement(tag); if (cls) n.className = cls; if (text != null) n.textContent = text; return n; }
function clock(d, s) { return d.toLocaleTimeString([], {hour: "2-digit", minute: "2-digit", second: s ? "2-digit" : undefined, hourCycle: "h23"}); }
function day(d) { return d.toLocaleDateString([], {day: "numeric", month: "short"}); }
function when(d, s) { return (d.toDateString() === new Date().toDateString() ? "today, " : day(d) + ", ") + clock(d, s); }
function localTimes(root) { $$("time[datetime]", root).forEach(function (t) { var d = new Date(t.dateTime); if (!isNaN(d)) t.textContent = when(d); }); }
function get(url, json) { return fetch(url, {credentials: "same-origin", redirect: "manual", headers: json ? {Accept: "application/json"} : {}}).then(function (r) { if (!r.ok) throw r; return json ? r.json() : r.text(); }); }
function parse(html) { var d = new DOMParser().parseFromString(html, "text/html"); $$("noscript", d).forEach(function (n) { n.remove(); }); return d; }      // there a <noscript> has real elements, and Chrome would obey its reload
function icon(d) { var s = D.createElementNS("http://www.w3.org/2000/svg", "svg"); s.setAttribute("class", "ic"); s.setAttribute("viewBox", "0 0 18 18"); s.setAttribute("aria-hidden", "true"); var p = s.appendChild(D.createElementNS("http://www.w3.org/2000/svg", "path")); p.setAttribute("d", d); return s; }
var CHECK = "M4.2 9.5 7.5 12.8 13.8 5.6", COPY = "M7.5 6.5h6a1 1 0 0 1 1 1v6a1 1 0 0 1-1 1h-6a1 1 0 0 1-1-1v-6a1 1 0 0 1 1-1ZM11.5 6.5V4.6a1 1 0 0 0-1-1H4.6a1 1 0 0 0-1 1v5.9a1 1 0 0 0 1 1h1.9";
/* one note beside a mark, for the pointer and for the keyboard */
var tip = null;
function note(at, title, text) {
  if (!tip) { tip = D.body.appendChild(make("div", "ptip")); tip.setAttribute("aria-hidden", "true"); }
  tip.textContent = ""; tip.appendChild(make("b", "", title)); if (text) tip.appendChild(D.createTextNode(text));
  var r = at.getBoundingClientRect(), w = tip.offsetWidth, h = tip.offsetHeight, x = Math.max(8, Math.min(H.clientWidth - w - 8, r.left + r.width / 2 - w / 2)), y = r.top - h - 10;
  if (y < 70) y = r.bottom + 10;
  tip.style.transform = "translate(" + Math.round(x + scrollX) + "px," + Math.round(y + scrollY) + "px)"; tip.classList.add("show");
}
function unnote() { if (tip) tip.classList.remove("show"); }
addEventListener("scroll", unnote, {passive: true});
function room(box, span) {                  // the words above the lines never touch: from "now" to the left, what has no room is left out
  var tr = $(".axis .track", box); if (!tr) return;
  var w = tr.clientWidth - 28, edge = tr.clientWidth - $(".nowl", tr).offsetWidth;
  $$(".tk", tr).forEach(function (t) { t.classList.remove("tight"); });
  $$(".tk.is", tr).map(function (t) { return {t: t, x: 14 + w * (1 - parseFloat(t.style.getPropertyValue("--x")) / span), h: t.offsetWidth / 2}; }).sort(function (a, b) { return b.x - a.x; })
    .forEach(function (o) { if (o.x + o.h + 4 > edge) o.t.classList.add("tight"); else edge = o.x - o.h; });
}
function copies(root) {
  if (!navigator.clipboard) return;
  $$(".cmd", root).forEach(function (c) {
    if ($("button", c)) return;
    var b = c.appendChild(make("button")); b.type = "button"; b.title = "Copy"; b.setAttribute("aria-label", "Copy the command"); b.appendChild(icon(COPY));
    b.onclick = function () { navigator.clipboard.writeText($("pre", c).textContent).then(function () { b.className = "did"; b.replaceChild(icon(CHECK), b.firstChild); setTimeout(function () { b.className = ""; b.replaceChild(icon(COPY), b.firstChild); }, 1600); }); };
  });
}
function say(text, bad, where) { var f = make("div", "flash " + (bad ? "err" : "ok"), text); f.setAttribute("role", "status"); where.insertAdjacentElement("beforebegin", f); setTimeout(function () { f.remove(); }, 9000); }
copies();
"""]


def _page_assets():
    v = _pages_version()
    return f'<link rel=stylesheet href="/pages.css?v={v}"><script defer src="/pages.js?v={v}"></script>'


def _pages_version():
    return hashlib.sha256((_pages_css() + _pages_js()).encode("utf-8")).hexdigest()[:12]


def _pages_css():
    return "".join(_PAGES_CSS_PARTS)


def _pages_js():
    return '(function () {\n"use strict";' + "".join(_PAGES_JS_PARTS) + "})();\n"


def _asset(text, kind):
    r = make_response(text)
    r.headers["Content-Type"] = kind + "; charset=utf-8"
    r.headers["Cache-Control"] = "public,max-age=31536000,immutable"
    return r


@app.route("/pages.css")
def pages_css():
    return _asset(_pages_css(), "text/css")


@app.route("/pages.js")
def pages_js():
    return _asset(_pages_js(), "text/javascript")


# ---------- backups ----------
_SAFE_BKP_NAME = re.compile(r"^[\w.:\-+]+\.tar\.zst(\.age)?$")
BACKUP_BUCKETS = ("db", "apps", "rootfs")
_SAFE_BUCKET = re.compile(r"^(%s)$" % "|".join(BACKUP_BUCKETS))


_BACKUP_NAMES = {"chat": "Chat", "settings": "Settings and keys", "system": "Whole system", "snappymail": "Webmail", "sites-forms": "Messages from site forms"}
_BACKUP_ICONS = {"chat": "chat", "settings": "key", "system": "phone", "snappymail": "mail", "sites-forms": "mail"}
_BACKUP_MAX = 400                               # archives per folder that the page shows

# What /backups/run may start: its name -> the step of ops/backup-job.sh. With a target the step is about one app only.
_BACKUP_JOBS = {"backup-everything": ("chat", "apps"), "backup-now": ("chat",), "backup-apps": ("apps",), "full-backup": ("system",),
                "verify-backups": ("prove",), "offsite-push": ("offsite",)}
_BACKUP_JOB_LOCK = threading.Lock()
BACKUP_JOB_SCRIPT = "ops/backup-job.sh"
BACKUP_JOB_LOG = "backup-job"


_WAIT = "Wait until the running job is done"


def _backup_settings():
    """What the backup scripts read from .env, as it is now. Of the key for encryption only whether there is one."""
    names = ("BACKUP_KEEP_DB", "BACKUP_KEEP_ROOTFS", "BACKUP_KEEP_APPS", "BACKUP_APPS_SKIP", "BACKUP_DB_CADENCE", "ALERT_BACKUP_DAYS", "BACKUP_AGE_RECIPIENT")
    found = {n: _ENV_AT_START.get(n, "") for n in names}
    for line in read_file(ENV_FILE).splitlines():
        m = re.match(r"""\s*(?:export\s+)?([A-Z_]+)=(?:"([^"]*)"|'([^']*)'|([^\s#]*))""", line)
        if m and m[1] in found:
            found[m[1]] = m[2] or m[3] or m[4] or ""

    def number(name, default):
        return max(1, int(found[name])) if re.fullmatch(r"\d{1,5}", found[name]) else default
    days = {"weekly": 8, "monthly": 32}.get(found["BACKUP_DB_CADENCE"], 2) if ENABLE.get("backup-daemon") else 8     # as in ops/alerts.py
    return {"keep": {"db": number("BACKUP_KEEP_DB", 3), "rootfs": number("BACKUP_KEEP_ROOTFS", 4), "apps": number("BACKUP_KEEP_APPS", 7)},
            "skip": found["BACKUP_APPS_SKIP"].split(), "days": number("ALERT_BACKUP_DAYS", days), "key": found["BACKUP_AGE_RECIPIENT"].startswith("age1")}


def _data_apps():
    """The apps whose data ops/backup-apps.sh saves: the list in scripts/lib/backup.sh."""
    m = re.search(r"^POCKET_DATA_APPS=\(([^)]*)\)", read_file(os.path.join(SCRIPTS, "lib", "backup.sh")), re.M)
    return m[1].split() if m else []


def _app_has_data(app_):
    """As app_has_data in scripts/lib/backup.sh."""
    if app_ == "sites-forms":
        return os.path.isfile(SITES_FORMS_DB) and os.path.getsize(SITES_FORMS_DB) > 0
    if app_ == "assistant":
        return bool(read_file(os.path.join(_env("ASSISTANT_HOME") or os.path.expanduser("~/.pocket/assistant"), "jobs.json")))
    path = {"snappymail": os.path.join(DATA_DIR, "snappymail"), "syncthing": _env("POCKET_SYNCTHING_HOME")}.get(app_) or os.path.expanduser(f"~/.pocket/{app_}")
    return any(files for _, _, files in os.walk(path))


def _app_switch(app_):
    """As app_switch in scripts/lib/backup.sh."""
    return _FLAGS.get({"maddy": "email", "snappymail": "email"}.get(app_, app_), "")


def _app_gone(app_, mine, until=None):
    """As app_gone there: it has backups and no data any more, and .env doesn't say that it was switched off. None: not known yet.
    `until`, on time.monotonic(): no longer waited for than that."""
    if _app_has_data(app_) or _switch(_app_switch(app_), "") in ("false", "no", "off", "0"):
        return False
    if any(f["holds"] not in ("", "no", "none") for f in mine):
        return True
    new = tuple((f["file"], f["size"]) for f in mine if not f["holds"])
    if not new:
        return False
    gone = _look_into_backups(app_, new, until)
    for f in mine:
        f["holds"], f["why"] = _holds(read_file(os.path.join(BACKUP_DIR, "apps", f["file"].removesuffix(".age") + ".holds")))
    return gone


_IN_DOUBT = "the archive can't be read to its end"           # as IN_DOUBT there: written by versions up to 1.3.0, also beside good ones


def _holds(text):
    """(what an archive holds, why) from the note beside it."""
    holds, _, why = text.strip().partition("\t")
    return ("", "") if holds == "broken" and why == _IN_DOUBT else (holds, why)


_LOOKS, _LOOKS_LOCK, _LOOK_TURN = {}, threading.Lock(), threading.Lock()
BACKUP_LOOK_S = 3


def _look_into_backups(app_, files, until=None):
    """app_gone itself, for backups without a note, from v1.1.1 and before: it looks into them and writes the notes, so each is read
    once. On a memory card that can take minutes. So it goes on by itself, one app after the other, and the page waits only a moment.
    None: it still looks, or Android ended it, and the next page begins anew."""
    def look(this):
        try:
            with _LOOK_TURN:
                p = subprocess.run(["bash", "-c", '. "$1/lib/common.sh"; . "$1/lib/backup.sh"; load_env; if app_gone "$2"; then echo gone; else echo never; fi', "_", SCRIPTS, app_],
                                   capture_output=True, text=True, timeout=1800, stdin=subprocess.DEVNULL)
            this["gone"] = {"gone": True, "never": False}.get(p.stdout.strip())
        except subprocess.TimeoutExpired:
            this["gone"] = True                 # when in doubt it had data
        except OSError:
            pass
        this["done"].set()
    with _LOOKS_LOCK:
        this = _LOOKS.get(app_)
        # One look for each app. It writes its notes one by one, so the files without a note are fewer each time somebody asks.
        if not this or this["done"].is_set() and (this["gone"] is None or this["files"] != files):
            this = _LOOKS[app_] = {"done": threading.Event(), "gone": None, "files": files}
            threading.Thread(target=look, args=(this,), daemon=True).start()
    this["done"].wait(BACKUP_LOOK_S if until is None else max(0, until - time.monotonic()))
    return this["gone"]


def _backup_label(kind):
    return _BACKUP_NAMES.get(kind) or (SERVICES[kind][0] if kind in SERVICES else kind)


def _backup_files():
    """Every archive in BACKUP_DIR, newest first, or None if the folder can't be read. The time is the one in the name
    that the scripts give; a file with another name counts with the time of its last change."""
    out = []
    try:
        os.listdir(BACKUP_DIR)
    except FileNotFoundError:
        return []
    except OSError:
        return None
    for bucket in BACKUP_BUCKETS:
        d, some = os.path.join(BACKUP_DIR, bucket), []
        names = set(_listdir(d))

        def note(fn, kind):
            """What lib/backup.sh wrote beside an archive ("What an archive holds")."""
            name = f"{fn.removesuffix('.age')}.{kind}"
            return read_file(os.path.join(d, name)).strip() or "kept" if name in names else ""
        for fn in names:
            if not _SAFE_BKP_NAME.fullmatch(fn):
                continue
            try:
                st = os.stat(os.path.join(d, fn))
            except OSError:
                continue
            m = re.search(r"-?(\d{4}-\d\d-\d\dT\d\d-\d\dZ)\.tar\.zst", fn)
            try:
                ts = calendar.timegm(time.strptime(m[1], "%Y-%m-%dT%H-%MZ")) if m else int(st.st_mtime)
            except ValueError:
                ts = int(st.st_mtime)
            prefix = fn[:m.start()] if m else re.split(r"-?\d|\.", fn)[0]
            holds, why = _holds(note(fn, "holds"))
            size = re.search(r"\((\d+) bytes\)$", why.split("\n")[0])
            some.append({"bucket": bucket, "bytes": int(size[1]) if size else 0, "file": fn, "id": f"{bucket}/{fn}", "kind": {"db": "chat", "rootfs": "system"}.get(bucket) or prefix or fn, "ts": ts,
                         "holds": holds, "why": why, "keep": note(fn, "keep"), "size": st.st_size, "locked": fn.endswith(".age"), "open": "inflight" in fn, "sum": os.path.isfile(os.path.join(d, fn + ".sha256"))})
        out += sorted(some, key=lambda f: -f["ts"])[:_BACKUP_MAX]
    return sorted(out, key=lambda f: -f["ts"])


def _backup_rotation(files, keep):
    """What ops/rotate-backups.sh deletes: (now, at the end of the next backup of the same thing), as sets of ids. It keeps
    the newest by name, and an encrypted archive counts as one with its readable twin. If none of those has the app's data,
    as many older ones stay that may have it, and what has a .keep beside it always stays."""
    apps, groups = set(_data_apps()), {}
    for f in files:
        ours = {"db": "db", "rootfs": "rootfs"}.get(f["bucket"], f["kind"])
        if (f["bucket"] != "apps" or f["kind"] in apps or f["kind"] == "settings") and re.match(re.escape(ours) + r"-\d{4}-\d\d-\d\dT\d\d-\d\dZ\.tar", f["file"]):
            groups.setdefault((f["bucket"], f["kind"]), {}).setdefault(f["file"].removesuffix(".age"), []).append(f)
    now, after = set(), set()
    for (bucket, kind), bases in groups.items():
        names, unknown = sorted(bases, reverse=True), "" if kind in apps else "yes"
        said = [bases[name][0]["holds"] or unknown for name in names]
        for stay, more, out in ((keep[bucket], [], now), (keep[bucket] - 1, said[:1] if said[0] in ("no", "none") else ["yes"], after)):
            spare = 0 if "yes" in said[:stay] + more else keep[bucket]
            for name, holds in list(zip(names, said))[stay:]:
                if bases[name][0]["keep"]:
                    continue
                if holds in ("yes", "") and spare:
                    spare -= 1
                    continue
                out.update(f["id"] for f in bases[name])
    return now, after


def _backup_test(f):
    """What the last proof of this very archive said: of the newest ones, or of one that somebody chose."""
    newest = _watch()["tests"].get(f["kind"], {})
    return newest if newest.get("archive") == f["file"] else _watch()["proofs"].get(f["file"], {})


_ONLY_ENCRYPTED = ("settings", "assistant")


def _backup_things(files, cfg):
    """One row for each thing that has a backup or should have one: its archives, what the last test said, what is wrong.
    `bad` is no (fine), warn or down; `say` the words for it."""
    watch, rows, until = _watch(), [], time.monotonic() + BACKUP_LOOK_S
    apps = _data_apps()
    have = {f["kind"] for f in files}
    kinds = ["chat"] + [k for k in SERVICES if k in apps] + [k for k in apps if k not in SERVICES] + ["settings", "system"]
    kinds += sorted((have | set(watch["backups"]) | set(watch["tests"])) - set(kinds))
    for kind in kinds:
        mine = [f for f in files if f["kind"] == kind and not f["open"]]
        made, test = watch["backups"].get(kind, {}), watch["tests"].get(kind)
        test = mine and _backup_test(mine[0]) or test       # the newest one was deleted: what about the one that is left?
        gone = kind in apps and _app_gone(kind, mine, until)
        needed = kind in ("chat", "settings") or (kind in apps and (gone is not False or _app_has_data(kind)))
        never = kind in apps and gone is False and not _app_has_data(kind) and all(f["holds"] in ("no", "none") for f in mine)
        if not (mine or needed or made or test or kind == "system"):
            continue
        skipped = kind in cfg["skip"]
        newest = mine[0]["ts"] if mine else None
        last = _when(str(test.get("proven"))) if test else ""
        detail = e(test.get("detail") or "") if test else ""
        result = test.get("result") if test else None
        tested = test.get("archive") if test else None
        for f in mine:
            f["test"] = _backup_test(f).get("result")
        fine = next((f for f in mine if f["test"] == "proven"), None)
        row = {"kind": kind, "label": _backup_label(kind), "icon": _BACKUP_ICONS.get(kind) or SERVICES.get(kind, ("", "archive"))[1], "files": mine, "needed": needed and not skipped,
               "newest": newest, "seen": "" if mine else _when(str(made.get("time"))), "days": 35 if kind == "system" else cfg["days"], "proven": result == "proven", "blind": result == "proven" and "keeps no database" in detail,
               # a proof is about one archive; a newer one has its own to come
               "older": bool(result in ("proven", "failed") and tested and mine and tested != mine[0]["file"]), "sealed": result == "checksum only", "last": last}
        if result == "proven" and mine and not any(f["file"] == tested for f in mine):      # it was deleted since, and says nothing about those that are left
            result, detail = "gone", f"the one that was tested{' ' + last if last else ''} is no longer there"
            row.update(proven=False, blind=False)
        row["late"] = bool(newest and time.time() - newest > row["days"] * 86400)
        locked = kind in _ONLY_ENCRYPTED and not cfg["key"] and needed and not skipped
        if locked and not mine:
            row.update(bad="warn", say="in no backup", more="only saved encrypted, and there is no key yet")
        elif skipped and not mine:
            row.update(bad="no", say="left out", more="BACKUP_APPS_SKIP in .env")
        elif gone is None:
            row.update(bad="warn", say="being looked into", more="The app has no data here. Did it ever have any? Load the page again in a minute")
        elif gone or mine and mine[0]["holds"] == "no" and not never:
            good = next((f for f in mine if f["holds"] == "yes"), None)
            row.update(bad="down", say="its data is gone" if gone else "without its data", more=(f"If you removed the app yourself: {_app_switch(kind)}=false in .env" if gone else e(mine[0]["why"]))
                       + (f". The one of {_when_ts(good['ts'])} has it, and is kept" if good else ""))
        elif mine and (never or mine[0]["holds"] == "none"):
            row.update(bad="no", say="no data yet", more="and in no older one. Fine if the app has never run")
        elif result == "failed" and row["older"]:
            row.update(bad="warn", say="not proven", more="an older one could not be read back. Prove the newest")
        elif result == "failed":
            row.update(bad="down", say="can't be read back", more=detail + (f". The one of {_when_ts(fine['ts'])} can be read back" if fine else f". It last worked on {last}" if last else ". It never worked"))
        elif not mine and not row["seen"]:
            row.update(bad="no" if kind == "system" or not needed else "down", say="no backup yet", more="")
        elif locked:
            row.update(bad="warn", say="nothing new is saved", more=f"only saved encrypted, and there is no key any more. Newest: {_when_ts(newest)}")
        elif row["late"]:
            row.update(bad="warn", say=f'{int((time.time() - newest) // 86400)} days old', more="newest: " + _when_ts(newest))
        elif smaller := next((f for f in sorted(mine, key=lambda f: (-f["bytes"], f["ts"])) if " is much smaller: " in f["keep"] and 2 * mine[0]["bytes"] < f["bytes"]), None):
            row.update(bad="warn", say="much smaller than before", more=f"The one of {_when_ts(smaller['ts'])} is kept. Look into the app. If all is well, delete that one")
        elif result == "proven":
            row.update(bad="no", say="can be read back", more=("an older one was, " if row["older"] else "tested ") + last if last else "")
        elif result == "checksum only":
            row.update(bad="no", say="not proven", more="It is encrypted, so only its checksum was compared")
        elif result:
            row.update(bad="warn", say="not proven", more=detail)
        else:
            row.update(bad="no", say="never proven", more="only its age is watched" if kind == "system" else "")
        rows.append(row)
    return rows


def _iso(ts):
    return time.strftime("%Y-%m-%dT%H:%M:00Z", time.gmtime(ts))


def _when_ts(ts):
    return _when(_iso(ts))


def _ago(ts):
    s = max(0, time.time() - ts)
    return (f"{int(s // 60)} min ago" if s < 5400 else f"{round(s / 3600)} hours ago" if s < 48 * 3600 else f"{int(s // 86400)} days ago") if s >= 60 else "just now"


def _only_in_the_system(rows):
    """What only a backup of the whole system holds, and the time of the newest one if that is too old for it."""
    newest = next((r["newest"] for r in rows if r["kind"] == "system"), None)
    versions = [v["ts"] for s in _sites_known() for v in s["versions"] if v["on"]] if ENABLE.get("sites") else []
    names = ([_n(len(versions), "site")] if versions and (not newest or max(versions) > newest) else []) + (["Pingvin"] if ENABLE.get("pingvin") and not newest else [])
    return " and ".join(names), newest


def _backup_answer(files, rows, cfg):
    """"Could I get everything back today?" as (state, answer, what it rests on, points with a link to their row)."""
    if files is None:
        return "down", "Not now.", f"The folder with the backups can't be read: {e(BACKUP_DIR)}. Is the memory card loose?", []
    void = [r for r in rows if r["needed"] and r["say"] == "no data yet"]
    want = [r for r in rows if r["needed"] and r not in void]
    points = []

    def names(some):
        out = [f'<a href="#bk-{e(r["kind"])}">{e(r["label"])}</a>' for r in some[:4]]
        return ", ".join(out) + (f" and {len(some) - 4} more" if len(some) > 4 else "")
    lost = [r for r in want if r["say"] in ("without its data", "its data is gone")]
    broken = [r for r in want if r["say"] == "can't be read back"]
    smaller = [r for r in want if r["say"] == "much smaller than before"]
    locked = [r for r in want if r["say"] == "in no backup"]
    missing = [r for r in want if not r["files"] and not r["seen"] and r not in locked and r not in broken]
    stale = [r for r in want if r["say"] == "nothing new is saved"]
    looking = [r for r in want if r["say"] == "being looked into"]
    late = [r for r in want if r["late"] and r not in broken + lost + stale + looking]
    sealed = [r for r in want if r["files"] and r["sealed"] and r not in lost]
    open_ = [r for r in want if r["files"] and not r["proven"] and r not in broken + lost + sealed + looking]
    if lost:
        points.append(("down", f"{names(lost)}: the app on this phone has lost its data, so the newest backups are without it. Before you start or update the app: docs/BACKUPS.md, “When an app has lost its data”."))
    if looking:
        points.append(("warn", f"{names(looking)}: no data here. Whether there is any in the backups is being looked into. Load the page again in a minute."))
    if broken:
        points.append(("down", f"{names(broken)}: the last test failed, so the newest backup is worth nothing."))
    if smaller:
        points.append(("warn", f"{names(smaller)}: the database is less than half as large as before. The app may have lost its data and begun anew. Look into it. If your data is missing: docs/BACKUPS.md, “When an app has lost its data”. If all is well, delete the backup that is kept."))
    if missing:
        points.append(("down", f"{names(missing)}: there is no backup yet."))
    if locked:
        points.append(("warn", f'{names(locked)}: in no backup, because they are only saved encrypted. <a href="#bk-key">Make a key, once</a>.'))
    if stale:
        points.append(("warn", f'{names(stale)}: nothing new is saved, because they are only saved encrypted and there is no key any more. <a href="#bk-key">Make a key</a>, or write the old one into <code>.env</code> again.'))
    if late:
        points.append(("warn", f"{names(late)}: the newest backup is older than {cfg['days']} days. What came later would be lost."))
    if open_:
        points.append(("no", f"{names(open_)}: saved, but nobody has read {'it' if len(open_) == 1 else 'them'} back yet."))
    blind = [r for r in want if r["files"] and r["blind"]]
    if blind:
        points.append(("no", f"{names(blind)}: {'keeps' if len(blind) == 1 else 'keep'} no database. The files are there, and nobody has looked into them."))
    if sealed:
        points.append(("no", f"{names(sealed)}: encrypted, so here only the checksum could be compared. To read them back you need your private key: docs/BACKUPS.md."))
    kept = [r for r in want if r not in lost + smaller and any(f["keep"] for f in r["files"])]
    if kept:
        points.append(("no", f"{names(kept)}: an older backup is kept for you, because a later one was without the data, or much smaller, or damaged. If the app is as you know it, you can delete that backup."))
    if void:
        points.append(("no", f"{names(void)}: no backup has any data of {'it' if len(void) == 1 else 'them'}. That is fine if {'the app has' if len(void) == 1 else 'these apps have'} never run. If you use {'it' if len(void) == 1 else 'one of them'}, its data is missing."))
    only, since = _only_in_the_system(rows)
    if only:
        points.append(("warn", f"{only}: {'in no backup. Only a backup of the' if not since else f'what is newer than {_when_ts(since)} is in no backup. Only one of the'} <a href=\"#bk-system\">whole system</a> has it."))
    saved = [r for r in want if r["files"]]
    if not saved and not any(r["seen"] for r in want):
        return "down", "No.", "There is no backup yet. Make the first one now.", [p for p in points if "no backup yet" not in p[1]]
    proven, before = sum(r["proven"] for r in saved), sum(r["proven"] and r["older"] for r in saved)
    if lost or broken or missing:
        return "down", "Not everything.", "", points
    if looking:
        return "warn", "Not known yet.", "", points
    if smaller:
        return "warn", "Perhaps not everything.", "", points
    if locked or only:
        return "warn", "Almost everything.", "", points
    if late or stale:
        return "warn", "Not the last days.", "", points
    if open_:
        return "warn", "Probably.", f"{proven} of {len(want)} were read back as a test.", points
    if sealed:
        return "warn", "Probably, with your key.", "", points
    return "ok", "Yes.", f"All {len(want)} were read back as a test, without a fault." + (f" For {before} of them that was an older one, not the newest." if before else ""), points


# -- the job that runs: state and log of ops/backup-job.sh --
_JOB_WORDS = {"chat": "Chat", "apps": "Apps, settings and keys", "settings": "Settings and keys", "system": "Whole system", "prove": "Reading backups back", "offsite": "Sending copies off the phone"}


def _job_word(step):
    what, _, target = step.partition(":")
    one = re.match(r"(db|apps)/(.+?)-(\d{4}-\d\d-\d\d)T(\d\d)-(\d\d)Z", target)
    if one:                                     # an archive that somebody chose
        return f"Reading back: {_backup_label('chat' if one[1] == 'db' else one[2])} of {one[3]}, {one[4]}:{one[5]} UTC"
    return (f"Reading back: {_backup_label(target)}" if what == "prove" else _backup_label(target)) if target else _JOB_WORDS.get(what, step)


def _backup_job(lines=40):
    """The last job as the page needs it. `state`: running, done, failed, stopped (ended from outside, or Android killed it), or "" if there never was one."""
    try:
        with open(os.path.join(STATE, "backup-job.json")) as f:
            raw = json.load(f)
        job = {k: raw[k] for k in ("job", "state", "step", "started", "ended")}
        steps = [(str(s["step"]), s["rc"]) for s in raw["steps"]]
        pid = int(raw["pid"])
    except (OSError, ValueError, KeyError, TypeError):
        return {"state": "", "job": "", "steps": [], "log": "", "now": "", "kinds": [], "prove": False}
    if job["state"] == "running" and b"backup-job" not in b" ".join(_argv(pid)):
        job["state"] = "stopped"
    text = _tail(os.path.join(LOGS, BACKUP_JOB_LOG + ".log"), 1 << 16)
    text = redact_secrets(re.sub(r"\x1b\[[0-9;]*m", "", text))
    now, kinds = "", []                         # what it is busy with, and what it has finished: from its own messages
    for m in re.finditer(r"^\[(.)\] (?:step (\S+)|backing up ([\w-]+) \(|([\w-]+): )", text, re.M):
        mark, step, app_, name = m.groups()
        if step:
            now = {"chat": "chat", "system": "system", "settings": "settings"}.get(step, step.partition(":")[2])
        elif app_ or (mark == "*" and name):
            now = app_ or name
        elif mark in "+!" and name and name not in kinds:
            kinds.append(name)
    age = _age(job["started"])
    job.update(steps=[{"word": _job_word(s), "state": ("wait" if s != job["step"] else "run") if rc is None else "ok" if rc == 0 else "bad"} for s, rc in steps],
               log="\n".join(text.strip().splitlines()[-lines:])[-6000:], now=now if job["state"] == "running" else "", kinds=kinds,
               prove=any(s.startswith("prove") for s, _ in steps), seconds=int(age) if age is not None else 0)
    return job


def _other_backup():
    """The script that holds the lock of all backups, if it was not started here: the daemon, the bot, somebody in Termux."""
    pid, _, name = read_file(os.path.join(STATE, ".backup.lock")).strip().partition(" ")
    return name if pid.isdigit() and name and name.encode() in b" ".join(_argv(int(pid))) else ""


def _job_html(job):
    if not job["state"]:
        return '<div id=bk-job data-state="" hidden></div>'
    run = job["state"] == "running"
    word = {"running": "Running", "done": "Done", "failed": "Not everything worked", "stopped": "Cut off before the end"}[job["state"]]
    cls = {"running": "", "done": "ok", "failed": "down", "stopped": "warn"}[job["state"]]
    steps = "".join(f'<li data-s={s["state"]}><i class=sm></i>{e(s["word"])}</li>' for s in job["steps"])
    when = f'<span class=jt data-from="{e(job["started"])}">{human_seconds(job["seconds"])}</span>' if run else _when(str(job["ended"] or job["started"]))
    more = ("" if job["state"] != "stopped" else "<p class=small>Android or a restart ended it. What was finished before is kept. Start it again.</p>")
    return (f'<div id=bk-job class=jobbox data-state={job["state"]} data-now="{e(job["now"])}" data-kinds="{e(" ".join(job["kinds"]))}" data-prove={int(job["prove"])}>'
            f'<header><b class=jw>{word}</b><span class="pill {cls}">{when}</span><ol>{steps}</ol></header>{more}'
            f'<details class=jlog{" open" if run or job["state"] == "failed" else ""}><summary>What it wrote</summary><pre tabindex=0>{e(job["log"]) or "nothing yet"}</pre></details>'
            + ('<noscript><meta http-equiv=refresh content="5;url=/backups"></noscript>' if run else "") + "</div>")


def _run_btn(cmd, label, target="", cls="", icon="", off="", title=""):
    """A button that starts a backup job. Works without the script too."""
    return (f'<form method=post action=/backups/run class=run><input type=hidden name=_csrf value="{e(new_csrf())}"><input type=hidden name=cmd value="{e(cmd)}">'
            + (f'<input type=hidden name=target value="{e(target)}">' if target else "")
            + f'<button type=submit class="{cls}"{f" disabled title={chr(34)}{e(off)}{chr(34)}{' data-held=1' if off == _WAIT else ''}" if off else f" title={chr(34)}{e(title)}{chr(34)}" if title else ""}>{_ico(icon) if icon else ""}<span>{e(label)}</span></button></form>')


def _backup_point(f, chosen, gone, days, thin):
    """One archive on its line. Words for everybody, positions as hours before now."""
    state = {"proven": "ok", "failed": "bad", "checksum only": "sum"}.get(f.get("test"), "")
    words = {"ok": "read back, no fault", "bad": "can't be read back", "sum": "only the checksum compared", "": "not tested"}[state]
    say = f'{human_bytes(f["size"])}{", encrypted" if f["locked"] else ""}, {words}{", goes with the next backup" if f["id"] in gone else ""}'
    ic, x = {"ok": "check", "bad": "cross"}.get(state), (time.time() - f["ts"]) / 3600
    return (f'<a class="bp{" on" if f["id"] == chosen else ""}{" go" if f["id"] in gone else ""}{" out" if x > days * 24 else ""}{" thin" if thin else ""}" data-s="{state}" style="--x:{x:.2f}" data-t={f["ts"]} data-w="{e(say)}" '
            f'href="/backups?at={urllib.parse.quote(f["id"], safe="")}#bk-more" aria-label="{e(_iso(f["ts"])[:16].replace("T", " "))} UTC, {e(say)}">{_ico(ic) if ic else ""}</a>')


def _backup_ranges(files):
    """The ranges to choose from, as days, and the one to begin with: the shortest that shows most of the archives."""
    ages = sorted((time.time() - f["ts"]) / 86400 for f in files if not f["open"])
    if not ages:
        return [7], 7
    whole = int(ages[-1] * 1.04) + 1
    out = [d for d in (7, 30, 90) if whole > d * 1.2]
    out.append(max(7, whole))
    return out, next(d for d in out if sum(a <= d for a in ages) >= .8 * len(ages))


def _backup_ticks(days, ranges):
    out = ""
    for r in ranges:
        step = next(s for s in (1, 2, 3, 7, 14, 30, 60, 90, 180, 365, 9999) if r / s <= 7.5)
        day = int(time.time() // 86400)
        for i in range(0, int(r / step) + 1):
            ts = (day - i * step) * 86400
            x = (time.time() - ts) / 3600
            if .03 * r * 24 < x < 1.03 * r * 24:           # the script moves them to the local midnight and hides what doesn't fit
                odd = r / step > 5 and (i % 2 or x < .14 * r * 24)      # left out on a phone without JavaScript, where seven don't fit
                out += f'<time class="tk{" odd" if odd else ""}{" is" if r == days and .06 * r * 24 < x < .97 * r * 24 else ""}" data-r={r} datetime="{_iso(ts)}" style="--x:{x:.2f}">{time.strftime("%d %b", time.gmtime(ts)).lstrip("0")}</time>'
    return out


def _backup_lines_html(files, rows, cfg, chosen, days, job, busy):
    """The showpiece: one line per thing, time from left to right, a point for each archive."""
    ranges, first = _backup_ranges(files)
    days = days if days in ranges else first
    pick = next((f for f in files if f["id"] == chosen), None)
    if pick and (time.time() - pick["ts"]) / 86400 > days:
        days = next(d for d in ranges if (time.time() - pick["ts"]) / 86400 <= d)
    _, gone = _backup_rotation(files, cfg["keep"])
    out = ""
    for r in rows:
        mine, line = r["files"], ""
        for new, old in zip(mine, mine[1:]):
            hole = new["ts"] - old["ts"] > r["days"] * 86400 * 1.25
            line += f'<i class="seg{" hole" if hole else ""}" style="--x:{(time.time() - old["ts"]) / 3600:.2f};--w:{(new["ts"] - old["ts"]) / 3600:.2f}"></i>'
        if mine:
            line += f'<i class="seg tail{" hole" if r["late"] else ""}" style="--x:{(time.time() - r["newest"]) / 3600:.2f};--w:{(time.time() - r["newest"]) / 3600:.2f}"></i>'
        near = days * 86400 * 14 / 560          # points closer than 14 px are thin marks; the page's script measures it again
        thin = {f["id"] for a, b in zip(mine, mine[1:]) if a["ts"] - b["ts"] < near for f in (a, b)}
        early = [f for f in mine if time.time() - f["ts"] > days * 86400]
        if early:
            line += f'<a class=early href="/backups?days={ranges[-1]}#bk-{e(r["kind"])}">{_ico("chevron")}{len(early)} older</a>'
        small = f'{human_bytes(mine[0]["size"])}, {_ago(r["newest"])}' if mine else f'newest seen: {r["seen"]}' if r["seen"] else ""
        what = {"chat": ("backup-now", ""), "settings": ("backup-apps", "settings"), "system": ("full-backup", "")}.get(r["kind"], ("backup-apps", r["kind"]))
        # Not where the script would refuse it: without a key, without age, or when there is nothing left to save.
        can = r["kind"] in ("chat", "system") or (cfg["key"] and shutil.which("age") if r["kind"] in _ONLY_ENCRYPTED else True) and (r["needed"] or r["kind"] == "settings") and r["say"] not in ("its data is gone", "being looked into")
        btn = _run_btn(*what[:1], "Back up", what[1], "quiet", "archive", busy, f"Back up now: {r['label']}") if can else "<span></span>"
        points = "".join(_backup_point(f, chosen, gone, days, f["id"] in thin) for f in reversed(mine))
        out += (f'<li class="tl{" live" if job["now"] == r["kind"] else ""}" id="bk-{e(r["kind"])}" data-k="{e(r["kind"])}" data-b={r["bad"]}>'
                f'<span class=who>{_mark(r["icon"], {"down": "bad", "warn": "warn"}.get(r["bad"], ""))}<span><b>{e(r["label"])}</b><small>{small}</small></span></span>'
                f'<div class=track><span class=edge></span>{line}{points}</div>'
                f'<span class=say><b>{r["say"]}</b><small>{r["more"]}</small></span>{btn}</li>')
        if pick and pick["kind"] == r["kind"]:
            out += f"<li class=morebox>{_backup_more_html(pick, files, r, cfg, busy)}</li>"
    names = {7: "1 week", 30: "1 month", 90: "3 months"}
    seg = "" if len(ranges) < 2 else "<nav class=segs aria-label='How far back'>" + "".join(
        f'<a href="/backups?days={d}" data-d={d}{" aria-current=true" if d == days else ""}>{"all" if d == ranges[-1] else names[d]}</a>' for d in ranges) + "</nav>"
    return f"""<section class="box tlbox" id=bk-lines style="--span:{days * 24}" data-days={days} data-now={int(time.time())}>
<header><h2><span class=chip>{_ico("clock")}</span>Every backup, through time</h2>{seg}</header>
<ul class=tls><li class=axis aria-hidden=true><span class=asof></span><div class=track>{_backup_ticks(days, ranges)}<b class=nowl>now</b></div></li>{out}</ul>
<p class="small hint">Choose a point to see what it is and what you can do with it.</p></section>"""


def _restore_words(f):
    """(what a restore replaces, the command that only looks, the command that does it). As in docs/BACKUPS.md."""
    path = shlex.quote(os.path.join(BACKUP_DIR, f["bucket"], f["file"]))
    key = ' --key="$HOME/pocket-backup-key.txt"' if f["locked"] else ""
    go = f"cd {shlex.quote(POCKET_ROOT)}\n"
    if f["kind"] == "settings":
        cmd = f"{go}bash scripts/ops/restore-settings.sh {path}{key}"
        return "Your .env, the folder secrets and the keys of the sign-in. You only need this on a new phone. What is there is renamed, not deleted.", cmd, f"{cmd} --confirm=RESTORE-SETTINGS"
    if f["bucket"] == "db":
        cmd = f"{go}bash scripts/ops/restore.sh --db-only --db={path}{key}"
        return "The whole chat: every room, message and uploaded file goes back to that moment. What was written later is no longer there. The present database is renamed, not deleted, and the chat is down meanwhile.", cmd, f"{cmd} --confirm=ERASE-AND-RESTORE"
    if f["bucket"] == "rootfs":
        cmd = f"{go}bash scripts/ops/restore.sh --rootfs={path}{key}"
        return ("The whole Debian system with every installed program, and the chat from its newest backup. Everything stops meanwhile, this panel too. The present system is renamed, not deleted. "
                "The data of the apps is not touched."), cmd, f"{cmd} --confirm=ERASE-AND-RESTORE"
    if f["kind"] not in _data_apps():
        return "", "", ""
    cmd = f"{go}bash scripts/ops/restore-app.sh {shlex.quote(f['kind'])} --from={path}{key}"
    return f"The data of {_backup_label(f['kind'])}: it goes back to that moment, and what came later is no longer there. The present data is renamed, not deleted. The app stops meanwhile.", cmd, f"{cmd} --confirm=RESTORE-APP"


def _provable(f):
    return (f["bucket"] in ("db", "apps") and not f["open"] and bool(re.fullmatch(r"[A-Za-z0-9._+:-]+", f["file"]) and re.search(r"-\d{4}-\d\d-\d\dT", f["file"]))
            and (f["kind"] in ("chat", "settings") or f["kind"] in _data_apps()))


def _last_good(f, files):
    """A warning if this is the last archive of its kind, or the one that is known to work."""
    if f["open"]:
        return ""
    others = [x for x in files if x["kind"] == f["kind"] and x["id"] != f["id"] and not x["open"]]
    label, said = _backup_label(f["kind"]), ["failed" if x["holds"] in ("no", "none", "broken") else _backup_test(x).get("result") for x in others]
    if not others:
        return f"This is the only backup of {label}. Without it there is no way back."
    if _backup_test(f).get("result") == "proven" and "proven" not in said:
        return f"This is the only backup of {label} that was read back as a test. The {len(others)} other{'s' if len(others) > 1 else ''} may be fine, but nobody has looked."
    if all(x == "failed" for x in said):
        return f"The other backup{'s' if len(others) > 1 else ''} of {label} can't be read back. This may be the last good one."
    return ""


def _backup_more_html(f, files, row, cfg, busy):
    """The details of one archive: what it is, and what can be done with it."""
    _, gone = _backup_rotation(files, cfg["keep"])
    mine = [x for x in files if x["kind"] == f["kind"] and not x["open"]]
    i = next((n for n, x in enumerate(mine) if x["id"] == f["id"]), 0)
    test = _backup_test(f)
    checked = _when(str(test.get("checked")))
    proof = {"proven": f"Read back without a fault{', ' + checked if checked else ''}{': ' + e(test['detail']) if test.get('detail') else ''}", "failed": f"Can't be read back: {e(test.get('detail') or 'no reason given')}",
             "checksum only": "Encrypted, and the key is not on this phone, as it should be. Only the checksum was compared"}.get(f.get("test"))
    if not proof:
        proof = "Not tested. The test covers the chat, the apps and the settings, not this" if f["bucket"] == "rootfs" else f"Not proven: {e(test.get('detail') or 'no reason given')}" if test else "Not tested yet"
    after = len(mine) - i                       # how many new ones until it goes
    left = cfg["keep"][f["bucket"]] - i
    stays = (f"Until you delete it: {e(f['keep'])}" if f["keep"] else "" if f["bucket"] == "apps" and f["kind"] not in {*_data_apps(), "settings"} else
             "Goes when the next one is made" if f["id"] in gone and after else f"Kept until {_n(left, 'newer one')} {'is' if left == 1 else 'are'} there")
    step = "".join(f'<a class="btn small st" href="/backups?at={urllib.parse.quote(mine[n]["id"], safe="")}#bk-more" data-id="{e(mine[n]["id"])}" aria-label="{w}">{_ico("chevron", c)}</a>' if 0 <= n < len(mine) else
                   f'<span class="btn small st" aria-hidden=true>{_ico("chevron", c)}</span>' for n, w, c in ((i + 1, "the one before", "l"), (i - 1, "the one after", "r")))
    what, look, do = _restore_words(f)
    warn = _last_good(f, files)
    prove = ""
    if _script_present("verify-backups") and _provable(f):
        prove = _run_btn("verify-backups", *(("Prove it now", f["kind"], "primary small") if i == 0 else ("Prove this one", f["id"], "small")), "shield", busy, "Unpacks it into a scratch folder and checks the databases in it")
    restore = f"""<h3>If you want it back</h3><p>{e(what)}</p>
<p class=small>A restore runs in Termux, not here. The first command only looks, the second one does it.</p>
<div class=cmd><pre>{e(look)}</pre></div><div class=cmd><pre>{e(do)}</pre></div>
{'<p class=small>It is encrypted: copy the file with your private key to the phone first, and delete it there afterwards.</p>' if f["locked"] else ""}""" if look else ""
    return f"""<article id=bk-more class=more-in data-id="{e(f["id"])}" data-kind="{e(f["kind"])}" tabindex=-1>
<header><h3 class=tt>{e(row["label"])}, {_when_ts(f["ts"])}</h3><span class=steps>{step}<a class="btn small st shutb" href="/backups#bk-lines" aria-label="Close">{_ico("cross")}</a></span></header>
<div class=mcols><div><dl class=facts>
<div><dt>Size</dt><dd>{human_bytes(f["size"])}</dd></div>
<div><dt>Encrypted</dt><dd>{"yes, only your private key opens it" if f["locked"] else "no, whoever has the file can read it"}</dd></div>
<div><dt>Tested</dt><dd class="{'err' if f.get('test') == 'failed' else ''}">{proof}</dd></div>
<div><dt>Checksum</dt><dd>{"there" if f["sum"] else "missing"}</dd></div>
{f"<div><dt>Data</dt><dd class=err>missing: {e(f['why'])}</dd></div>" if f["holds"] in ("no", "none") else ""}
{f"<div><dt>How long</dt><dd>{stays}</dd></div>" if stays else ""}
<div><dt>File</dt><dd class=mono>{e(f["file"])}</dd></div></dl>
{f'<p class="small keepit">{_ico("shield")}{e(warn)}</p>' if warn else ""}
<div class=does>{prove}<form method=get action="/backups/delete"><input type=hidden name=bucket value="{e(f["bucket"])}"><input type=hidden name=file value="{e(f["file"])}"><button class="small quietbad" type=submit>Delete…</button></form></div></div>
<div class=back>{restore}</div></div></article>"""


def _backup_space_html(files, rows, cfg):
    total = sum(f["size"] for f in files)
    now, gone = _backup_rotation(files, cfg["keep"])
    parts = sorted(((sum(f["size"] for f in r["files"]), len(r["files"]), r) for r in rows if r["files"]), key=lambda x: -x[0])
    top = parts[0][0] if parts else 1
    bars = "".join(f'<li><span>{e(r["label"])}<small>{_n(n, "archive")}</small></span><b>{human_bytes(size)}</b><i class=sb><i style="width:{max(1, 100 * size / (top or 1)):.1f}%"></i></i></li>'
                   for size, n, r in parts[:5])
    if len(parts) > 5:
        bars += f'<li><span>{len(parts) - 5} more</span><b>{human_bytes(sum(p[0] for p in parts[5:]))}</b></li>'
    try:
        disk = shutil.disk_usage(BACKUP_DIR)
        room = f"{human_bytes(disk.free)} free where they are kept"
    except OSError:
        room = ""
    leave = sorted((f for f in files if f["id"] in gone), key=lambda f: f["ts"])
    size = human_bytes(sum(f["size"] for f in leave))
    keep = cfg["keep"]
    rest = (f'<p>With the next round of backups {_n(len(leave), "old archive")} will go, {size}: '
            + ", ".join(f'{e(_backup_label(f["kind"]))} of {_when_ts(f["ts"])}' for f in leave[:3]) + (f" and {len(leave) - 3} more" if len(leave) > 3 else "") + ".</p>"
            if leave else "<p>The next backups delete nothing yet.</p>")
    return f"""<section class=box id=bk-space><h2><span class=chip>{_ico("drive")}</span>Space</h2>
<p class=big>{human_bytes(total)}<small>{room}</small></p>
{f"<ul class=bars2>{bars}</ul>" if bars else ""}
<h3>What goes next</h3>{rest}
<p class=small>Kept are the newest {keep["db"]} of the chat, {keep["apps"]} of each app and of the settings, {keep["rootfs"]} of the whole system, and older ones as long as the newer ones are without the app's data. Change it in <code>.env</code>: <code>BACKUP_KEEP_DB</code>, <code>BACKUP_KEEP_APPS</code>, <code>BACKUP_KEEP_ROOTFS</code>.</p>
{f'<p class=small>{_n(len(now), "archive")} could go right now.</p>' if now else ""}{action_btn("rotate-backups", "Delete the old ones now", "small")}
</section>"""


def _backup_care_html(cfg, busy):
    key = ('<li id=bk-key><p><b>A key is set, but backups are not encrypted</b><small>The program <code>age</code> is missing. In Termux: <code>pkg install age</code>. '
           'Until then new backups can be read by whoever has the file, and your settings and keys, and the chats with the assistant, are in none.</small></p></li>' if cfg["key"] and not shutil.which("age") else
           '<li id=bk-key><p><b>A key is set</b><small>Every new backup is encrypted. The private half belongs somewhere else than on this phone.</small></p></li>' if cfg["key"] else
           '<li id=bk-key><p><b>Make a key, once</b><small>Your settings, passwords and keys, and the chats with the assistant, are only saved encrypted, and there is no key yet. In Termux: <code>pkg install age</code>, then '
           '<code>age-keygen -o ~/pocket-backup-key.txt</code>. Write the public key it prints into <code>.env</code> as <code>BACKUP_AGE_RECIPIENT=age1…</code>, and move the file off the phone. See docs/BACKUPS.md.</small></p></li>')
    off = (f'<li><p><b>Copies off the phone</b><small>Sends the encrypted archives to your storage. The addresses and keys are in <code>{e(os.path.join(SECRETS, "offsite.env"))}</code>.</small></p>{_run_btn("offsite-push", "Send now", cls="small", off=busy)}</li>'
           if ENABLE.get("offsite") else
           f'<li><p><b>Copies off the phone</b><small>All of this is on the phone itself, in <code>{e(BACKUP_DIR)}</code>. If the phone or its card is lost, the backups are too. Copy the folder now and then, or let the phone send '
           'encrypted copies to online storage: docs/BACKUPS.md.</small></p></li>')
    daemon = ('<li><p><b>Every day by itself</b><small>The chat, the apps and the settings, on the first of the month the whole system too.</small></p><span class="pill ok">on</span></li>' if ENABLE.get("backup-daemon") else
              '<li><p><b>Every day by itself</b><small>Off. Set <code>ENABLE_BACKUP_DAEMON=true</code> in <code>.env</code> and run <code>bash scripts/start-stack.sh</code>.</small></p><span class=pill>off</span></li>')
    return f"""<section class=box id=bk-care><h2><span class=chip>{_ico("shield")}</span>So that they help you one day</h2>
<ul class=doing>{daemon}{key}{off}
<li><p><b>The whole system</b><small>Every installed program with its settings, about 1 GB. The chat stops meanwhile. Your sites and Pingvin are only in this one.</small></p>{_run_btn("full-backup", "Back it up", cls="small", off=busy)}</li>
<li><p><b>In no backup</b><small>Music, books, audiobooks and shared files. They are large and stay where they are: copy them yourself.</small></p></li></ul></section>"""


def _backup_files_html(files):
    now = time.time()
    rows = "".join(
        f'<tr><td>{e(f["bucket"])}</td><td><a href="/backups?at={urllib.parse.quote(f["id"], safe="")}#bk-more">{e(f["file"])}</a></td><td>{f["size"] / 1048576:.1f} MB</td><td>{(now - f["ts"]) / 3600:.1f} h</td>'
        f'<td><form method=get action="/backups/delete"><input type=hidden name=bucket value="{e(f["bucket"])}"><input type=hidden name=file value="{e(f["file"])}">'
        f'<button class="small quietbad" type=submit>Delete…</button></form></td></tr>' for f in files) or "<tr><td colspan=5>no backups yet</td></tr>"
    return f"""<details class="box fold" id=bk-files><summary>{_ico("chevron", "chev")}All files as a table<small>{_n(len(files), "archive")}</small></summary>
<div class=tablewrap><table><thead><tr><th>folder</th><th>file</th><th>size</th><th>age</th><th></th></tr></thead><tbody>{rows}</tbody></table></div>
<p class=small>In <code>{e(BACKUP_DIR)}</code>.</p></details>"""


def _backup_busy(job):
    """Why no backup can start now, or ""."""
    if panic_mode():
        return "Not during an emergency stop"
    if job["state"] == "running":
        return _WAIT
    other = _other_backup()
    return f"A backup is running already: {other}" if other else ""


@app.route("/backups")
@login_required
def backups():
    chosen = request.args.get("at", "")
    try:
        days = int(request.args.get("days", 0))
    except ValueError:
        days = 0
    cfg, found, job = _backup_settings(), _backup_files(), _backup_job()
    files, busy = found or [], _backup_busy(job)
    rows = _backup_things(files, cfg)
    if request.args.get("part") == "more":      # the page's own script asks for the details of one archive
        pick = next((f for f in files if f["id"] == chosen), None)
        row = next((r for r in rows if pick and r["kind"] == pick["kind"]), None)
        return _backup_more_html(pick, files, row, cfg, busy) if row and not pick["open"] else ("", 404)
    cls, answer, why, points = _backup_answer(found, rows, cfg)
    newest = max((f["ts"] for f in files if not f["open"]), default=None)
    facts = (f'<div><dt>Newest</dt><dd>{_ago(newest)}</dd></div>' if newest else "") + f'<div><dt>Archives</dt><dd>{len(files)}</dd></div><div><dt>In total</dt><dd>{human_bytes(sum(f["size"] for f in files))}</dd></div>'
    marks, kind = {"down": "cross", "warn": "alert", "no": "shield"}, {"ok": "", "warn": "warn", "down": "bad"}[cls]
    list_ = "".join(f"<li data-s={s}>{_ico(marks[s])}<span>{t}</span></li>" for s, t in points)
    other = f'<p class="flash warn">{e(busy)}.</p>' if busy and job["state"] != "running" else ""
    body = f"""{_page_assets()}
<section class="box answer" id=bk-answer data-s={cls}><div class=q><span class="chip big {kind}">{_ico("shield")}</span>
<div><h2>Could you get everything back today?</h2><p class=ans>{answer}</p>{f"<p>{why}</p>" if why else ""}</div></div>
{f"<ul class=pts>{list_}</ul>" if list_ else ""}<dl class=nums>{facts}</dl>
<div class=does>{_run_btn("backup-everything", "Back up now", cls="primary", icon="archive", off=busy, title="The chat, every app, your settings and keys")}{_run_btn("verify-backups", "Prove the newest backups", icon="shield", off=busy, title="Unpacks the newest of each into a scratch folder and checks the databases") if _script_present("verify-backups") else ""}
<p class=small>A backup stops the chat for less than a minute, then one app after the other. A test stops nothing and touches none of your data.</p></div>
{other}{_job_html(job)}</section>
{_backup_lines_html(files, rows, cfg, chosen, days, job, busy)}
<div class=grid2>{_backup_space_html(files, rows, cfg)}{_backup_care_html(cfg, busy)}</div>
{_backup_files_html(files)}"""
    return render(f"backups — {BRAND} admin", body)


@app.route("/backups/job.json")
@login_required
def backups_job():
    """What the page asks for every two seconds while a job runs."""
    job = _backup_job()
    return json_response({**job, "html": _job_html(job)})


@app.route("/backups/run", methods=["POST"])
@login_required
def backups_run():
    """Start one job of ops/backup-job.sh. One at a time, never during a panic, always in the audit log."""
    if not csrf_ok():
        abort(403)
    cmd, target = request.form.get("cmd", ""), request.form.get("target", "")
    steps = _BACKUP_JOBS.get(cmd)
    chosen = next((f for f in _backup_files() or [] if f["id"] == target and _provable(f)), None) if cmd == "verify-backups" and "/" in target else None
    if not steps or (target and not chosen and (cmd not in ("backup-apps", "verify-backups") or target not in {*_data_apps(), "settings", *(["chat"] if cmd == "verify-backups" else [])})):
        abort(400, description="unknown backup")
    if cmd == "offsite-push" and not ENABLE.get("offsite"):
        log_audit("backup-job", cmd=cmd, ok=False, reason="feature-disabled")
        abort(400, description="that feature is not enabled")
    if target:
        steps = ("settings",) if cmd == "backup-apps" and target == "settings" else (f"{'prove' if cmd == 'verify-backups' else 'app'}:{target}",)
    asked = request.headers.get("Accept") == "application/json"
    with _BACKUP_JOB_LOCK:
        why = _backup_busy(_backup_job(0))
        job = time.strftime("%Y%m%dT%H%M%SZ", time.gmtime()) + "-" + secrets.token_hex(2)
        ok = False
        if not why:
            ok, _ = run_script_detached_argv(BACKUP_JOB_SCRIPT, [f"--job={job}", *steps], BACKUP_JOB_LOG)
            why = "" if ok else "It could not be started"
            for _ in range(30 if ok else 0):    # its state file says that it has begun, so that a second click finds it
                if _backup_job(0)["job"] == job:
                    break
                time.sleep(.1)
            else:
                if ok:
                    ok, why = False, "It did not begin. The reason is at the end of the log adminweb-async"
    log_audit("backup-job", cmd=cmd, target=target, job=job if ok else "", ok=ok, **({"reason": why} if why else {}))
    if asked:
        return json_response({"ok": ok, "error": why}, 200 if ok else 409)
    if not ok:
        flash_msg(f"Nothing was started. {why}.", "err")
    return redirect(url_for("backups") + "#bk-job")


_PAGES_CSS_PARTS.append(r"""
/* ----- Backups: the answer ----- */
.answer { display:grid; grid-template-columns:minmax(0,1fr) auto; gap:var(--s-3) var(--s-6); align-items:start } .answer>* { margin:0 }
.answer .q { display:flex; gap:var(--s-4); align-items:flex-start } .answer h2 { margin:2px 0 var(--s-1); color:var(--text-dim); font-size:var(--fs-sm); font-weight:500; letter-spacing:0 } .answer .chip.big { width:52px; height:52px; border-radius:var(--r-lg) } .answer .chip.big .ic { width:27px; height:27px }
.answer .ans { margin:0; font-size:clamp(1.7rem,1.3rem + 1.4vw,2.3rem); font-weight:700; line-height:1.15; letter-spacing:var(--tracking-tight) } .answer .ans+p { margin:var(--s-1) 0 0; color:var(--text-dim) }
.nums { grid-area:1/2; display:flex; gap:var(--s-5) } .nums div { text-align:right } .nums dt { color:var(--text-muted); font-size:var(--fs-xs) } .nums dd { margin:0; font-size:var(--fs-md); font-weight:600; line-height:1.35; white-space:nowrap }
.pts { grid-column:1/-1; display:grid; gap:var(--s-2); padding:0; list-style:none } .pts li { display:flex; gap:var(--s-3); align-items:flex-start; line-height:1.5 } .pts .ic { width:17px; height:17px; margin-top:3px; color:var(--text-muted) } .pts [data-s=down] .ic { color:var(--danger) } .pts [data-s=warn] .ic { color:var(--warning) }
.answer>.does { grid-column:1/-1; display:flex; flex-wrap:wrap; align-items:center; gap:var(--s-2) var(--s-3) } .answer>.does p { flex:1 1 18rem; margin:0 } .answer>.flash,.answer>.jobbox { grid-column:1/-1 }
/* the job */
.jobbox { padding:var(--s-3) var(--s-4); border:1px solid var(--border); border-radius:var(--r-md); background:color-mix(in srgb,var(--surface) 70%,transparent); animation:settle var(--dur) var(--ease) } .jobbox[data-state=running] { border-color:var(--accent-dim) }
.jobbox header { display:flex; flex-wrap:wrap; align-items:center; gap:var(--s-2) var(--s-3) } .jobbox ol { display:flex; flex-wrap:wrap; gap:var(--s-1) var(--s-4); margin:0; padding:0; list-style:none } .jobbox li { display:flex; align-items:center; gap:.55em; color:var(--text-dim); font-size:var(--fs-xs) }
.sm { width:12px; height:12px; flex:none; border-radius:50%; border:2px solid var(--text-muted) } [data-s=ok]>.sm { border:0; background:var(--accent) } [data-s=bad]>.sm { border:0; border-radius:2px; transform:rotate(45deg) scale(.8); background:var(--danger) } [data-s=run]>.sm { border-color:color-mix(in srgb,var(--accent) 30%,transparent); border-top-color:var(--accent-bright); animation:turn .9s linear infinite } .jobbox [data-s=run] { color:var(--text) }
.jlog { margin-top:var(--s-2) } .jlog summary { color:var(--text-dim); font-size:var(--fs-xs); cursor:pointer } .jlog pre { max-height:13.5em; margin:var(--s-2) 0 0; padding:var(--s-3) var(--s-4); overflow:auto; font-size:var(--fs-xs); overscroll-behavior:contain } .jobbox .jt { font-variant-numeric:tabular-nums }
/* ----- the lines through time. --x: hours before now, --span: hours from the left edge to now. ----- */
@property --span { syntax:"<number>"; inherits:true; initial-value:336 }
.tlbox { transition:--span .75s var(--ease-in-out) } .tlbox>header { display:flex; align-items:center; justify-content:space-between; gap:var(--s-3); flex-wrap:wrap } .tlbox>header h2 { margin:0 } .tlbox .hint { margin-top:var(--s-3) }
.tls { margin:var(--s-3) 0 0; padding:0; list-style:none } .tl,.axis { display:grid; grid-template-columns:minmax(9.5rem,12.5rem) minmax(0,1fr) minmax(8.5rem,11.5rem) 36px; align-items:center; gap:0 var(--s-4) } .tl { position:relative; min-height:54px; margin-inline:calc(-1*var(--s-2)); padding:4px var(--s-2); border-top:1px solid color-mix(in srgb,var(--border) 70%,transparent); transition:background-color var(--dur) var(--ease) }
.tl:hover,.tl:has(.bp.on) { background:color-mix(in srgb,var(--surface-2) 45%,transparent) } .tl:target { background:color-mix(in srgb,var(--accent) 8%,transparent) } .axis .track { grid-column:2; height:30px } .axis .asof { grid-column:1; align-self:end; padding-bottom:3px; color:var(--accent-bright); font-size:var(--fs-xs); font-weight:600; line-height:1.3 }
.early { z-index:2; top:50%; left:0; display:inline-flex; align-items:center; gap:2px; padding:4px 9px 4px 4px; transform:translateY(-50%); border-radius:var(--r-pill); background:var(--surface-2); color:var(--text-dim); font-size:var(--fs-xs); line-height:1.2 } .early[hidden] { display:none } .early .ic { width:13px; height:13px; transform:rotate(90deg) }
/* go back in time: the pointer's moment runs through all lines, and in each one lights up what would come back */
.tls { position:relative } .beam { position:absolute; z-index:5; top:30px; bottom:0; left:0; width:1px; pointer-events:none; opacity:0; transition:opacity var(--dur-fast); background:linear-gradient(var(--accent-bright),color-mix(in srgb,var(--accent) 30%,transparent)); box-shadow:0 0 14px 1px color-mix(in srgb,var(--accent) 55%,transparent) } .beam b { font-style:normal; position:absolute; top:-27px; left:0; transform:translateX(-50%); padding:3px 9px; border-radius:var(--r-pill); background:var(--accent); color:var(--on-accent); font-size:var(--fs-xs); font-weight:600; line-height:1.3; white-space:nowrap }
.past .beam { opacity:1 } .past .tk,.past .nowl { opacity:0!important } .past .bp:not(.back):not(.on) { opacity:.28 } .past .bp.back { transform:scale(1.3); box-shadow:0 0 0 2px var(--surface),0 0 16px 4px color-mix(in srgb,var(--accent) 50%,transparent) } .past .bp[data-s=bad].back { box-shadow:0 0 0 2px var(--surface),0 0 16px 4px color-mix(in srgb,var(--danger) 50%,transparent) } .past .tl:not(.has) .who { opacity:.45 } .tl .who { transition:opacity var(--dur) }
.tl .who { display:flex; align-items:center; gap:var(--s-3); min-width:0 } .tl .who>span:last-child { min-width:0 } .tl .who b,.tl .who small { display:block; overflow:hidden; text-overflow:ellipsis; white-space:nowrap } .tl .who b { font-weight:600; letter-spacing:var(--tracking-tight); line-height:1.3 } .tl .who small,.tl .say small { color:var(--text-muted); font-size:var(--fs-xs); line-height:1.35 }
.tl .say { min-width:0; line-height:1.3 } .tl .say b { display:block; color:var(--text-dim); font-size:var(--fs-xs); font-weight:600 } .tl .say small { display:block } .tl[data-b=down] .say b { color:var(--danger) } .tl[data-b=warn] .say b { color:var(--warning) }
.tl .run button { width:36px; height:36px; min-height:0; padding:0; border-radius:var(--r-md) } .tl .run span { position:absolute; clip-path:inset(50%) }
.track { position:relative; align-self:stretch; min-height:44px; overflow-x:clip; overflow-y:visible } .track>* { position:absolute } .tk,.nowl { bottom:2px; left:calc(14px + (100% - 28px)*(1 - var(--x)/var(--span))); transform:translateX(-50%); color:var(--text-muted); font-size:var(--fs-xs); font-style:normal; font-variant-numeric:tabular-nums; white-space:nowrap; opacity:0; transition:opacity var(--dur) }
.nowl { --x:0; left:auto; right:0; transform:none; opacity:1; color:var(--text-dim); font-weight:600 } .tlbox .tk.is { opacity:1 } .tk.tight { visibility:hidden } @media (max-width:480px) and (scripting:none) { .tk.odd { visibility:hidden } }
.seg { top:50%; height:2px; margin-top:-1px; border-radius:2px; background:color-mix(in srgb,var(--accent) 42%,var(--border)); left:calc(14px + (100% - 28px)*(1 - var(--x)/var(--span))); width:calc((100% - 28px)*var(--w)/var(--span)); transform-origin:0 50% } .seg.tail { background:linear-gradient(90deg,color-mix(in srgb,var(--accent) 42%,var(--border)),var(--border)) }
.seg.hole { background:repeating-linear-gradient(90deg,color-mix(in srgb,var(--warning) 85%,transparent) 0 5px,transparent 5px 10px) }
.bp { top:50%; left:calc(14px + (100% - 28px)*(1 - var(--x)/var(--span))); display:grid; place-items:center; width:12px; height:12px; margin:-6px 0 0 -6px; border-radius:50%; color:var(--on-accent); background:var(--accent); box-shadow:0 0 0 2px var(--surface); transition:transform var(--dur) var(--ease),box-shadow var(--dur) var(--ease),opacity var(--dur) var(--ease) }
.bp::after { content:""; position:absolute; inset:-16px -5px } .bp:hover { transform:scale(1.35); text-decoration:none; z-index:3 } .bp:focus-visible { border-radius:50%; outline-offset:3px } .bp.out { visibility:hidden } .bp { translate:var(--dx,0) }
.bp[data-s=ok],.bp[data-s=bad] { width:22px; height:22px; margin:-11px 0 0 -11px; z-index:1 } .bp[data-s=bad] { color:var(--on-danger); background:var(--danger) } .bp .ic { width:14px; height:14px; stroke-width:2.4 } .bp.go { background:color-mix(in srgb,var(--accent) 22%,var(--surface)); box-shadow:0 0 0 2px var(--surface),inset 0 0 0 1.5px var(--accent-dim); color:var(--accent-bright) }
.bp.on { z-index:4; box-shadow:0 0 0 3px var(--surface),0 0 0 5px var(--accent-bright),0 0 22px 6px color-mix(in srgb,var(--accent) 45%,transparent) } .bp[data-s=bad].on { box-shadow:0 0 0 3px var(--surface),0 0 0 5px var(--danger),0 0 22px 6px color-mix(in srgb,var(--danger) 45%,transparent) }
.bp.thin:not([data-s=ok],[data-s=bad]) { width:4px; height:16px; margin:-8px 0 0 -2px; border-radius:2px; box-shadow:0 0 0 1px var(--surface) } .bp.thin:not([data-s=ok],[data-s=bad])::after { inset:-14px 0 }
/* something is happening on this line: a light runs along it, towards now for a backup, back to the newest point for a test */
.live .track::after { content:""; position:absolute; top:50%; right:14px; width:calc(100% - 28px); height:2px; margin-top:-1px; background:linear-gradient(90deg,transparent,var(--accent-bright)) no-repeat; background-size:32% 100%; animation:lightrun 1.5s var(--ease-in-out) infinite } @keyframes lightrun { from { background-position:-50% 0 } to { background-position:150% 0 } }
.live .track::before { content:""; position:absolute; z-index:2; top:50%; right:4px; width:20px; height:20px; margin-top:-10px; border-radius:50%; border:2.5px solid color-mix(in srgb,var(--accent) 25%,transparent); border-top-color:var(--accent-bright); background:var(--surface); animation:turn .9s linear infinite } .live .say b { color:var(--accent-bright) }
.bp.new { animation:land .8s var(--ease) both } @keyframes land { 0% { transform:translateX(60px) scale(.2); opacity:0 } 60% { transform:scale(1.5) } 100% { transform:none } } .bp.new::before { content:""; position:absolute; inset:-3px; border-radius:50%; border:2px solid var(--accent-bright); animation:ripple 1.1s .35s var(--ease) both } @keyframes ripple { from { transform:scale(.6); opacity:1 } to { transform:scale(3); opacity:0 } }
.bp.passed { animation:grow .6s var(--ease) both } @keyframes grow { from { transform:scale(.4) } 55% { transform:scale(1.35) } } .bp.passed .ic path { stroke-dasharray:16; animation:draw .5s .25s var(--ease-in-out) both }
.begin .seg { animation:unroll .9s var(--ease) both } @keyframes unroll { from { transform:scaleX(0); opacity:0 } } .begin .bp { animation:popin .45s var(--ease) both; animation-delay:calc(.25s + .55s*(1 - var(--x)/var(--span))) } @keyframes popin { from { transform:scale(0) } 70% { transform:scale(1.25) } }
/* the details of a point */
.morebox { position:relative; z-index:6; display:grid; grid-template-rows:1fr; margin-inline:calc(-1*var(--s-2)) } .morebox.anim { transition:grid-template-rows .38s var(--ease) } .morebox.shut { grid-template-rows:0fr } .morebox>* { min-height:0; overflow:hidden } .more-in { position:relative; padding:0 var(--s-4); border-block:1px solid color-mix(in srgb,var(--accent-dim) 55%,transparent); background:color-mix(in srgb,var(--accent) 4%,var(--surface)); outline:0 }
.more-in>header { display:flex; align-items:center; justify-content:space-between; gap:var(--s-3); padding-top:var(--s-3) } .more-in h3.tt { margin:0; color:var(--text); font-size:var(--fs-base); letter-spacing:var(--tracking-tight); text-transform:none } .more-in .steps { display:flex; gap:var(--s-1) } .more-in .st { width:36px; height:36px; min-height:0; padding:0; border-radius:var(--r-md) } span.st { opacity:.3 } .more-in .l { transform:rotate(90deg) } .more-in .r { transform:rotate(-90deg) }
.mcols { display:grid; grid-template-columns:minmax(0,1fr) minmax(0,1.15fr); gap:var(--s-5); padding-block:var(--s-2) var(--s-4) } .mcols h3 { margin:var(--s-2) 0 } .mcols p { margin:0 0 var(--s-2) } .mcols .does { display:flex; flex-wrap:wrap; align-items:center; gap:var(--s-2); margin-top:var(--s-3) } .mcols .flash { margin:var(--s-3) 0 0; animation:none }
.facts { margin:0 } .facts>div { display:grid; grid-template-columns:6.4rem minmax(0,1fr); gap:var(--s-3); padding:7px 0; border-bottom:1px solid color-mix(in srgb,var(--border) 70%,transparent) } .facts dt { color:var(--text-muted) } .facts dd { margin:0; overflow-wrap:anywhere }
.keepit { display:flex; gap:var(--s-2); margin:var(--s-3) 0 0!important } .keepit .ic { color:var(--accent-bright) }
.wait .more-in>* { opacity:.45 }
/* space */
.box p.big { margin:0 0 var(--s-3); font-size:var(--fs-lg); font-weight:700; letter-spacing:var(--tracking-tight); line-height:1.2 } .box p.big small { margin-left:.7em; color:var(--text-dim); font-size:var(--fs-sm); font-weight:400; letter-spacing:0 }
.bars2 { display:grid; gap:var(--s-3); margin:0; padding:0; list-style:none } .bars2 li { display:grid; grid-template-columns:minmax(0,1fr) auto; gap:4px var(--s-3) } .bars2 small { margin-left:.6em; color:var(--text-muted); font-size:var(--fs-xs) } .bars2 b { font-weight:500; font-variant-numeric:tabular-nums } .sb { grid-column:1/-1; height:6px; border-radius:var(--r-pill); background:var(--surface-2) } .sb i { display:block; height:100%; border-radius:inherit; background:var(--accent) }
#bk-care .doing li { align-items:flex-start } #bk-care .doing li>:last-child:not(p) { flex:none } #bk-care .doing p { max-width:46ch } #bk-care .doing li+li { padding-top:var(--s-3); border-top:1px solid color-mix(in srgb,var(--border) 70%,transparent) }
@media (max-width:980px) { .tl,.axis { grid-template-columns:minmax(0,1fr) auto 44px; gap:0 var(--s-3) } .tl .track { grid-area:2/1/3/-1 } .axis .track { grid-column:1/-1 } .tl { padding-top:var(--s-3) } .tl .say { text-align:right; max-width:11.5rem } .mcols { grid-template-columns:minmax(0,1fr); gap:var(--s-2) } }
@media (max-width:720px) { .answer { grid-template-columns:minmax(0,1fr) } .nums { justify-content:space-between; gap:var(--s-3); padding:var(--s-3) 0 0; border-top:1px solid var(--border) } .nums div { text-align:left } .nums { grid-area:auto } .answer .chip.big { width:44px; height:44px } .answer>.does form,.answer>.does button { width:100% } .answer>.does p { flex-basis:100% }
  .tl .run button,.more-in .st { width:44px; height:44px } .segs a { padding:.75em 1em } .fold>summary { min-height:52px; padding:var(--s-3) var(--s-4) } .fold>:not(summary) { margin-inline:var(--s-4) } .jlog summary { min-height:44px; line-height:44px } .cmd button { width:44px; height:44px } .cmd pre:has(+button) { padding-right:60px } .more-in { padding-inline:var(--s-3) } .facts>div { grid-template-columns:5.4rem minmax(0,1fr) } .bp::after { inset:-18px -4px } }
@media (max-width:480px) { .tl .say { max-width:8.2rem } #bk-lines .who :is(b,small) { white-space:normal } }
""")
_PAGES_JS_PARTS.append(r"""
/* ===== Backups ===== */
(function () {
var box = $("#bk-lines"); if (!box) return;
var job = $("#bk-job"), poll = 0, turn = 0, fresh = 0, seen = "";
function hours(p) { return parseFloat(p.style.getPropertyValue("--x")); }
function span() { return +box.dataset.days * 24; }
function dress(root) {                     // tab stops, ranges and local days for new marks
  $$(".tl", root).forEach(function (row) {
    var ps = $$(".bp", row), stop = $(".bp.on", row) || ps.filter(function (p) { return hours(p) <= span(); }).pop();
    var near = 14 * span() / Math.max(1, $(".track", row).clientWidth - 28), x = ps.map(hours);       // closer than 14 px: thin marks
    ps.forEach(function (p, i) { p.classList.toggle("out", x[i] > span()); p.classList.toggle("thin", x[i - 1] - x[i] < near || x[i] - x[i + 1] < near); p.tabIndex = p === stop ? 0 : -1; });
    var w = $(".track", row).clientWidth - 28, edge = Infinity, by = ps.map(function () { return 0; });        // one that would lie on another stands beside it, so that both can be chosen
    for (var i = ps.length - 1; i >= 0; i--) if (x[i] <= span()) { var at = w * (1 - x[i] / span()), half = ps[i].dataset.s === "ok" || ps[i].dataset.s === "bad" ? 12 : ps[i].classList.contains("thin") ? 3 : 7, to = Math.min(at, edge - half); by[i] = to - at; edge = to - half; }
    ps.forEach(function (p, i) { p.style.setProperty("--dx", (edge > -8 ? Math.round(by[i]) : 0) + "px"); });       // so many that they don't fit: each where it belongs
  });
  early();
}
function ticks() {
  $$(".tk", box).forEach(function (t) {
    var u = new Date(t.dateTime), l = new Date(u.getUTCFullYear(), u.getUTCMonth(), u.getUTCDate());
    var x = (box.dataset.now * 1000 - l) / 36e5; t.textContent = day(l); t.style.setProperty("--x", x);
    t.classList.toggle("is", t.dataset.r === box.dataset.days && x > .06 * span() && x < .97 * span());       // whole words only, at both ends
  });
  room(box, span());
}
function range(d) {
  if (box.dataset.days === String(d)) return;
  box.dataset.days = d; box.style.setProperty("--span", d * 24);
  $$(".segs a", box).forEach(function (a) { if (+a.dataset.d === +d) a.setAttribute("aria-current", "true"); else a.removeAttribute("aria-current"); });
  $$(".bp", box).forEach(function (p) { if (hours(p) <= span()) p.classList.remove("out"); });
  $$(".early", box).forEach(function (a) { a.hidden = true; }); ticks(); setTimeout(function () { dress(box); }, still() ? 0 : 760);
}
function early() {                         // how many are left of the edge
  $$(".tl", box).forEach(function (row) { var n = $$(".bp", row).filter(function (p) { return hours(p) > span(); }).length, a = $(".early", row); if (a) { a.hidden = !n; a.lastChild.data = n + " older"; } });
}
function tell(p) { note(p, when(new Date(p.dataset.t * 1000)), p.dataset.w); }
box.addEventListener("pointerover", function (e) { var p = e.target.closest(".bp"); if (p && e.pointerType !== "touch") tell(p); });
box.addEventListener("pointerout", unnote); box.addEventListener("focusin", function (e) { if (e.target.matches(".bp:focus-visible")) tell(e.target); }); box.addEventListener("focusout", unnote);

/* ---- back in time: for the moment under the pointer, the backup of each line that would come back ---- */
var list = $(".tls", box), beam = list.appendChild(make("i", "beam")), chip = beam.appendChild(make("b")), asof = $(".asof", box), at = 0, asked = 0;
function past(e) {
  var tr = $(".tl .track", box); if (!tr || box.classList.contains("begin")) return;
  var r = tr.getBoundingClientRect(), x = e.clientX - r.left - 14, w = r.width - 28, inside = x >= -6 && x <= w + 6 && !e.target.closest(".morebox,.run");
  if (!inside) return leave();
  at = span() * (1 - Math.max(0, Math.min(1, x / w)));
  if (asked) return; asked = requestAnimationFrame(function () {
    asked = 0; if (at === null) return;
    var n = 0, all = 0; beam.style.left = r.left - list.getBoundingClientRect().left + 14 + w * (1 - at / span()) + "px"; chip.textContent = when(new Date(box.dataset.now * 1000 - at * 36e5));
    $$(".tl", box).forEach(function (row) { var hit = null, ps = $$(".bp", row); all++; ps.forEach(function (p) { p.classList.remove("back"); if (hours(p) >= at - .02) hit = p; }); row.classList.toggle("has", !!hit); if (hit) { hit.classList.add("back"); n++; } });
    box.classList.add("past"); asof.textContent = n + " of " + all + " could go back to then";
  });
}
function leave() { at = null; box.classList.remove("past"); asof.textContent = ""; $$(".bp.back", box).forEach(function (p) { p.classList.remove("back"); }); }
list.addEventListener("pointermove", function (e) { if (e.pointerType !== "touch" || e.target.closest(".axis")) past(e); }); list.addEventListener("pointerleave", leave);

/* ---- the details open under their line ---- */
function shut(back) {
  var m = $(".morebox", box), on = $(".bp.on", box); turn++;
  if (on) on.classList.remove("on");
  if (m) { m.classList.add("anim"); void m.offsetHeight; m.classList.add("shut"); setTimeout(function () { m.remove(); }, still() ? 0 : 380); }
  if (back && on) on.focus({preventScroll: true});
  history.replaceState(null, "", "/backups");
}
function choose(p, focus) {
  var id = decodeURIComponent(p.href.split("at=")[1].split("#")[0]), row = p.closest(".tl"), m = $(".morebox", box), mine = ++turn;
  $$(".bp.on", box).forEach(function (x) { x.classList.remove("on"); }); p.classList.add("on");
  if (hours(p) > span()) range($$(".segs a", box).map(function (a) { return +a.dataset.d; }).filter(function (d) { return d * 24 >= hours(p); })[0]);
  dress(box); unnote();
  if (m && m.previousElementSibling !== row) { m.remove(); m = null; }
  if (m) m.classList.add("wait");
  get("/backups?part=more&at=" + encodeURIComponent(id)).then(function (html) {
    if (mine !== turn) return;
    var n = parse(html).body.firstElementChild, had = !!m; if (!had) { m = make("li", "morebox shut"); row.insertAdjacentElement("afterend", m); }
    m.textContent = ""; m.appendChild(D.importNode(n, true)); m.classList.remove("wait"); localTimes(m); copies(m); busy();
    if (!had) { void m.offsetHeight; m.classList.add("anim"); m.classList.remove("shut"); }
    history.replaceState(null, "", "/backups?at=" + encodeURIComponent(id));
    if (focus) $("#bk-more").focus({preventScroll: true});
    setTimeout(function () { var r = m.getBoundingClientRect(); if (r.bottom > innerHeight || r.top < 70) m.scrollIntoView({block: "nearest", behavior: still() ? "auto" : "smooth"}); }, had ? 0 : 400);
  }).catch(function () { if (mine === turn) location.href = p.href; });
}
box.addEventListener("click", function (e) {
  var p = e.target.closest(".bp"), s = e.target.closest(".st"), r = e.target.closest(".segs a");
  if (e.ctrlKey || e.metaKey || e.shiftKey) return;
  var older = e.target.closest(".early");
  if (older) { e.preventDefault(); range(Math.max.apply(null, $$(".segs a", box).map(function (a) { return +a.dataset.d; }))); }
  else if (r) { e.preventDefault(); range(r.dataset.d); }
  else if (p) { e.preventDefault(); if (p.classList.contains("on") && $(".morebox", box)) shut(true); else choose(p); }
  else if (s && s.classList.contains("shutb")) { e.preventDefault(); shut(true); }
  else if (s && s.dataset.id) { e.preventDefault(); var to = $$(".bp", box).filter(function (x) { return x.href.indexOf("at=" + encodeURIComponent(s.dataset.id) + "#") > 0; })[0]; if (to) choose(to, true); else location.href = s.href; }
});
box.addEventListener("keydown", function (e) {
  var p = e.target.closest(".bp"), step = {ArrowLeft: -1, ArrowRight: 1, ArrowUp: -2, ArrowDown: 2}[e.key];
  if (e.key === "Escape" && $(".morebox", box)) return shut(true);
  if (!p || !step) return;
  e.preventDefault();
  var row = p.closest(".tl"), to, ps = $$(".bp:not(.out)", row);
  if (Math.abs(step) === 1) to = ps[ps.indexOf(p) + step];
  else {
    var rows = $$(".tl", box).filter(function (r) { return $(".bp:not(.out)", r); }), next = rows[rows.indexOf(row) + step / 2];
    if (next) to = $$(".bp:not(.out)", next).sort(function (a, b) { return Math.abs(hours(a) - hours(p)) - Math.abs(hours(b) - hours(p)); })[0];
  }
  if (to) { p.tabIndex = -1; to.tabIndex = 0; to.focus(); }
});

/* ---- a job: started here or found running ---- */
function busy() { var on = job.dataset.state === "running"; $$(".run button").forEach(function (b) { if (on) { if (!b.disabled) { b.disabled = true; b.dataset.held = 1; } } else if (b.dataset.held) { b.disabled = false; delete b.dataset.held; if (/^Wait/.test(b.title)) b.title = ""; } }); }
function live() { $$(".tl.live", box).forEach(function (r) { if (r.dataset.k !== job.dataset.now) r.classList.remove("live"); }); var r = job.dataset.now && D.getElementById("bk-" + job.dataset.now); if (r) r.classList.add("live"); }
function sig(row) { return $$(".bp", row).map(function (p) { return p.href + p.dataset.s + p.classList.contains("go"); }).join() + $(".say", row).textContent; }
function renew() {                         // the page again, and only what is new in it
  fresh = Date.now();
  return get("/backups?days=" + box.dataset.days).then(function (html) {
    var d = parse(html);
    ["#bk-answer .q", "#bk-answer .pts", "#bk-answer .nums", "#bk-space", "#bk-care", "#bk-files>.tablewrap", "#bk-files>summary"].forEach(function (s) {
      var a = $(s), b = $(s, d); if (a && b) { if (a.innerHTML !== b.innerHTML) { b = D.importNode(b, true); a.replaceWith(b); localTimes(b); } } else if (a) a.remove(); else if (b) $(".q").insertAdjacentElement("afterend", D.importNode(b, true));
    });
    if ($("#bk-answer", d)) $("#bk-answer").dataset.s = $("#bk-answer", d).dataset.s;
    box.dataset.now = $("#bk-lines", d).dataset.now;
    $$(".tl", d).forEach(function (n) {
      var o = D.getElementById(n.id); if (!o) return;
      if (sig(o) === sig(n)) { $$(".bp", n).forEach(function (p, i) { $$(".bp", o)[i].style.cssText = p.style.cssText; }); return; }
      var was = {}; $$(".bp", o).forEach(function (p) { was[p.href] = p; });
      n = D.importNode(n, true); localTimes(n);
      $$(".bp", n).forEach(function (p) { var b = was[p.href]; if (b && b.classList.contains("on")) p.classList.add("on"); if (still()) return; if (!b) p.classList.add("new"); else if (b.dataset.s !== p.dataset.s) p.classList.add("passed"); });
      if (o.classList.contains("live")) n.classList.add("live");
      o.replaceWith(n);
    });
    ticks(); dress(box); live(); busy();
    var on = $(".bp.on", box); if (on && $(".morebox", box)) choose(on);
  }).catch(function () {});
}
function show(j) {
  var pre = $("pre", job), end = !pre || pre.scrollTop + pre.clientHeight > pre.scrollHeight - 30, top = pre ? pre.scrollTop : 0, open = $("details", job), was = job.dataset.state, n = D.importNode(parse(j.html).body.firstElementChild, true);
  if (open && $("details", n)) $("details", n).open = open.open;
  if (was === "running") n.style.animation = "none";
  job.replaceWith(n); job = n; localTimes(n); pre = $("pre", n); if (pre) pre.scrollTop = end ? 1e6 : top;
  live(); busy();
  var kinds = j.kinds.join();
  if (j.state !== "running" && was === "running") renew(); else if (kinds !== seen && Date.now() - fresh > 4000) renew();
  seen = kinds; clearTimeout(poll); if (j.state === "running") poll = setTimeout(ask, 2000);
}
function ask() { if (D.hidden) { poll = setTimeout(ask, 2000); return; } get("/backups/job.json", true).then(show).catch(function (r) { if (r && r.type === "opaqueredirect") location.reload(); else poll = setTimeout(ask, 5000); }); }
D.addEventListener("submit", function (e) {
  var f = e.target; if (!f.matches("form.run")) return;
  e.preventDefault(); var b = $("button", f), body = new URLSearchParams(new FormData(f)); b.disabled = true; b.dataset.held = 1;
  fetch("/backups/run", {method: "POST", body: body, credentials: "same-origin", redirect: "manual", headers: {Accept: "application/json"}}).then(function (r) { if (r.type === "opaqueredirect") { location.reload(); return null; } return r.json(); }).then(function (j) {
    if (!j) return; if (!j.ok) { say("Nothing was started. " + j.error + ".", true, $("#bk-answer")); busy(); return; }
    seen = ""; job.dataset.state = "running"; ask(); $("#bk-answer").scrollIntoView({block: "nearest", behavior: still() ? "auto" : "smooth"});
  }).catch(function () { say("The panel didn't answer. Reload the page to see whether it was started.", true, $("#bk-answer")); });
});
setInterval(function () { var t = $(".jt", job); if (!t || D.hidden) return; var s = Math.max(0, Math.round((Date.now() - new Date(t.dataset.from)) / 1000)), m = Math.floor(s / 60); t.textContent = m >= 60 ? Math.floor(m / 60) + "h " + m % 60 + "m" : m ? m + " min " + s % 60 + " s" : s + " s"; }, 1000);
localTimes(); ticks(); dress(box); live(); busy();
var log = $("pre", job); if (log) log.scrollTop = 1e6;
if (job.dataset.state === "running") { seen = job.dataset.kinds.split(" ").join(); poll = setTimeout(ask, 1200); }
var wide = 0; addEventListener("resize", function () { clearTimeout(wide); wide = setTimeout(function () { dress(box); room(box, span()); }, 150); });
var first = true; try { first = !sessionStorage.bk; sessionStorage.bk = 1; } catch (_) {}
if (first && !still()) { box.classList.add("begin"); setTimeout(function () { box.classList.remove("begin"); }, 1500); }
})();
""")


@app.route("/backups/delete", methods=["GET", "POST"])
@login_required
def backups_delete():
    bucket = request.values.get("bucket", "")
    fn = request.values.get("file", "")
    if not _SAFE_BUCKET.fullmatch(bucket) or not _SAFE_BKP_NAME.fullmatch(fn):
        abort(400, description="invalid bucket or filename")
    path = os.path.join(BACKUP_DIR, bucket, fn)
    real = os.path.realpath(path)
    expected_prefix = os.path.realpath(os.path.join(BACKUP_DIR, bucket))
    if not real.startswith(expected_prefix + os.sep):
        abort(400, description="path traversal rejected")
    if not os.path.isfile(real):
        flash_msg(f"file not found: {fn}", "err")
        return redirect(url_for("backups"))

    meta = DANGER_META["delete-backup"]

    if request.method == "POST":
        if not csrf_ok(): abort(403)
        typed_phrase = request.form.get("phrase", "").strip().lower()
        typed_yes    = request.form.get("yes", "").strip().lower()
        pw           = request.form.get("password", "")
        if typed_phrase != meta["phrase"]:
            flash_msg(f"phrase mismatch — type exactly: {meta['phrase']}", "err")
            return redirect(url_for("backups_delete", bucket=bucket, file=fn, stage=2))
        if typed_yes != "yes":
            flash_msg("you must literally type 'yes' to confirm", "err")
            return redirect(url_for("backups_delete", bucket=bucket, file=fn, stage=2))
        if not pw or not confirm_password(pw):
            log_audit("backup-delete", bucket=bucket, file=fn, ok=False, reason="bad-password")
            flash_msg("password incorrect — re-auth required", "err")
            return redirect(url_for("backups_delete", bucket=bucket, file=fn, stage=2))
        try:
            os.unlink(real)
            for side in (real + ".sha256", real + ".age.sha256"):
                if os.path.isfile(side):
                    os.unlink(side)
            base = real.removesuffix(".age")
            for note in (base + ".holds", base + ".keep") if not os.path.exists(base) and not os.path.exists(base + ".age") else ():
                if os.path.isfile(note):
                    os.unlink(note)
            log_audit("backup-delete", bucket=bucket, file=fn, ok=True)
            flash_msg(f"deleted {fn}", "ok")
        except Exception as ex:
            log_audit("backup-delete", bucket=bucket, file=fn, ok=False, reason=str(ex))
            flash_msg(f"delete failed: {ex}", "err")
        return redirect(url_for("backups"))

    size_mb = os.path.getsize(real) / 1024 / 1024
    age_h = (time.time() - os.path.getmtime(real)) / 3600
    impact_html = "\n".join(f"<li>{e(x)}</li>" for x in meta["impact"])
    stage = request.args.get("stage", "1")
    files = _backup_files() or []
    last = next((_last_good(f, files) for f in files if f["id"] == f"{bucket}/{fn}"), "")
    last = f'<div class="flash err" role=alert><strong>{e(last)}</strong></div>' if last else ""

    if stage == "1":
        body = f"""
<div class="box danger-zone">
<h2>{_mark("alert", "warn")}Delete backup — review</h2>
{last}
<div class=warn-box>
<p><strong>File:</strong> <code>{e(bucket)}/{e(fn)}</code> — {size_mb:.1f} MB, {age_h:.1f} h old</p>
<strong>Impact:</strong>
<ul>{impact_html}</ul>
<p><strong>Reversibility:</strong> NOT reversible — keep another copy off-device.</p>
</div>
<p class=small style="margin-top:1rem">If you really want to delete this file, click Continue. The next page asks for the typed phrase, the literal word <code>yes</code>, and your password.</p>
<form method=get action="{url_for('backups_delete')}">
<input type=hidden name=stage value="2">
<input type=hidden name=bucket value="{e(bucket)}">
<input type=hidden name=file value="{e(fn)}">
<button type=submit class=danger>Continue →</button>
<a href="/backups" class="btn small">cancel</a>
</form>
</div>"""
        return render("review delete backup", body)

    body = f"""
<div class="box danger-zone">
<h2>{_mark("alert", "warn")}Delete backup — final confirm</h2>
{last}
<div class=warn-box>
<p><strong>File:</strong> <code>{e(bucket)}/{e(fn)}</code> — {size_mb:.1f} MB, {age_h:.1f} h old</p>
<p class=small><a href="{url_for('backups_delete', bucket=bucket, file=fn)}">← back to impact summary</a></p>
</div>
<form method=post>
<input type=hidden name=_csrf value="{e(new_csrf())}">
<input type=hidden name=bucket value="{e(bucket)}">
<input type=hidden name=file value="{e(fn)}">
<p>1. Type exactly <code>{e(meta['phrase'])}</code>:</p>
<input name=phrase type=text autocomplete=off required placeholder="{e(meta['phrase'])}">
<p>2. Type literally <code>yes</code>:</p>
<input name=yes type=text autocomplete=off required placeholder="yes" pattern="[Yy][Ee][Ss]" maxlength=3>
<p>3. Re-enter your admin password:</p>
<input name=password type=password autocomplete=current-password required>
<button type=submit class=danger>delete backup</button>
<a href="/backups" class="btn small">cancel</a>
</form>
</div>"""
    return render("confirm delete backup", body)


# ---------- tokens / logs ----------
@app.route("/tokens", methods=["GET", "POST"])
@login_required
def tokens_page():
    """The registration token is masked by default. Reveal requires re-entering
    the admin password (POST), rate-limited via the same backoff as /login."""
    reg_full = ""
    try:
        with open(os.path.join(SECRETS, "registration-token.txt")) as f:
            reg_full = f.read().strip()
    except Exception:
        pass

    if len(reg_full) >= 12:
        reg_display = f"{reg_full[:4]}…{reg_full[-4:]}"
    elif reg_full:
        reg_display = "•" * len(reg_full)
    else:
        reg_display = ""

    revealed = False
    msg_html = ""
    if request.method == "POST":
        if not csrf_ok(): abort(403)
        right = try_password(_lockout_ip(), request.form.get("password", ""))
        if right is None:
            log_audit("tokens-reveal", ok=False, reason="ratelimit", ip=_visitor())
            msg_html = '<div class="flash err">too many recent failed reveals — try again later.</div>'
        elif right:
            revealed = True
            reg_display = reg_full or "(no token set yet)"
            log_audit("tokens-reveal", ok=True, ip=_visitor())
        else:
            log_audit("tokens-reveal", ok=False, reason="bad-password", ip=_visitor())
            msg_html = '<div class="flash err">password incorrect — token still masked.</div>'

    if revealed:
        action_html = '<p class=small>Token revealed for this view only — refresh hides it.</p>'
    elif not reg_full:
        action_html = ('<p>There is no token. Registration is closed, or open with invites only. '
                       '<a href="/confirm/rotate-reg-token">Make a token</a> to let in everybody who has it.</p>')
    else:
        action_html = f"""
<form method=post>
<input type=hidden name=_csrf value="{e(new_csrf())}">
<p class=small>Token is masked. Re-enter your password to reveal.</p>
<input name=password type=password autocomplete=current-password required>
<button type=submit>reveal token</button>
</form>
"""
    body = f"""
<div class=box>
<h2>Registration token (shared invite code)</h2>
{f"<pre>{e(reg_display)}</pre>" if reg_display else ""}
{msg_html}
{action_html}
<p class=small>Distribute privately to invited users; never post it publicly. Rotate it from the <a href="/danger">danger zone</a> if it leaks.</p>
</div>
<div class=box>
<h2>Admin user</h2>
<ul>
<li>Panel login user: <code>{e(ADMIN_USER)}</code></li>
<li>Rotate the panel password from the <a href="/danger">danger zone</a>.</li>
</ul>
</div>"""
    return render(f"tokens — {BRAND} admin", body)


# ---------- logs ----------
# One view over all logs. Nothing is kept on the card: the end of each file is read, with fixed limits for bytes and time,
# and what was found is remembered, so that later looks read only what is new.
LOG_TAIL = 256 * 1024           # of each file, for the strips
LOG_LOOK_S = 2.0                # for all files in one request; the page asks again for the rest
LOG_DEEP = 8 * 1024 * 1024      # of one log, for its list and for a search. Of each log if all are searched: an eighth
_LOG_NAME = re.compile(r"[A-Za-z0-9_-][A-Za-z0-9_.-]{0,120}")
_LOG_BUCKET = 300
_LOG_NOW_S = 1800               # an error counts as "now" for half an hour
_LOG_RANGES = {6: ("6 hours", 300), 24: ("24 hours", 900), 168: ("7 days", 7200)}       # hours: (words, seconds per bar)
_LOG_LABELS = {"adminweb-async": ("Installs and updates", "archive"), "admin-audit": ("What was done here", "key"), "watchdog": ("Watchdog", "shield"), "watchdog-last": ("Watchdog, last round", "shield"),
               "backup-job": ("Backups from this panel", "archive"), "boot": ("Start of the phone", "phone"), "sites-access": ("Visits to your sites", "globe"), "landing-access": ("Visits to the start page", "globe"), "caddy-access": ("Visits to the chat", "globe"),
               "mcp-access": ("Calls to the MCP server", "plug"), "honeypot": ("Scanners", "shield"), "alerts": ("Alerts", "alert")}
_LOG_APART = ("caddy-access", "sites-access", "landing-access", "mcp-access", "honeypot")       # strangers' visits: their own view, not among the others
_LOGS_SEEN = {}                 # path -> what was found in it
_LOGS_LOCK = threading.Lock()
_MONTHS = {m: i + 1 for i, m in enumerate("Jan Feb Mar Apr May Jun Jul Aug Sep Oct Nov Dec".split())}
_LOG_TIME = re.compile(r'(\d{4})[-/](\d\d)[-/](\d\d)[T ](\d\d):(\d\d):(\d\d)(?:[.,]\d+)?(?: ?(Z|UTC|[+-]\d\d:?\d\d)(?!\d))?'
                       r'|"(?:ts|time)": ?(\d{10})(?:\.\d+)?\b'
                       r'|(\d\d)[-/ ]([A-Z][a-z]{2})[-/ ](\d{4})[: ](\d\d):(\d\d):(\d\d)(?: ?(UTC|[+-]\d{4}))?'
                       r'|([A-Z][a-z]{2}) +(\d{1,2}) (\d\d):(\d\d):(\d\d) (\d{4})')
_LOG_LEVEL = re.compile(r'"level": ?"(\w+)"|\blevel=(\w+)|^\[([x!+*])\] '
                        r'|(?<![\w/.=-])(TRACE|DEBUG|INFO|NOTICE|WARN|WARNING|ERROR|CRITICAL|FATAL|PANIC|TRC|DBG|INF|WRN|ERR|FTL)(?![\w/.=-])'
                        r'|\[(debug|info|notice|warn|warning|error|crit|critical|alert|emerg|fatal|Verbose|Debug|Information|Warning|Error|Fatal|[TDIWEFC])\]'
                        r'|^(PHP (?:Fatal|Parse) error|Traceback \(most recent call last\)|panic: |fatal error: )|^(PHP Warning)|"status": ?(\d)\d\d\b')
_LOG_BAD = frozenset("error err fatal ftl critical crit panic emerg alert e f c x".split())
_LOG_WARN = frozenset("warn warning wrn w !".split())
_LOG_RESPAWN = re.compile(r"\[[^\]]{19,21}\] supervise:\S+ (exited rc=(\S+) after (\d+)s|RECOVERED|DEGRADED)")
_LOG_ANSI = re.compile(r"\x1b\[[0-9;]*[A-Za-z]")
_LOG_CONTROL = re.compile("[\x00-\x08\x0b-\x1f\x7f-\x9f\u200e\u200f\u202a-\u202e\u2066-\u2069]")     # also the ones that turn the direction of a text around


@lru_cache(4096)
def _utc_day(y, m, d):
    try:
        return calendar.timegm((y, m, d, 0, 0, 0)) if 1 <= m <= 12 and 1 <= d <= 31 and y > 2000 else None
    except ValueError:
        return None


def _log_time(line):
    """(seconds, whether it says its zone, match) for the time a line begins with, or None. Only at the beginning:
    a date further on is what the line is about."""
    m = _LOG_TIME.search(line, 0, 400 if line.startswith("{") else 200 if line.startswith("[pid: ") else 64)
    if not m:
        return None
    g = m.groups()
    if g[7]:
        return int(g[7]), True, m
    if g[0]:
        y, mo, d, h, mi, s, zone = g[:7]
    elif g[8]:
        d, mo, y, h, mi, s, zone = g[8:15]
        mo = _MONTHS.get(mo, 0)
    else:
        mo, d, h, mi, s, y = g[15:]
        mo, zone = _MONTHS.get(mo, 0), None
    day = _utc_day(int(y), int(mo), int(d))
    if day is None:
        return None
    t = day + int(h) * 3600 + int(mi) * 60 + int(s)
    if zone and zone[0] in "+-":
        t -= (1 if zone[0] == "+" else -1) * (int(zone[1:3]) * 3600 + int(zone[-2:]) * 60)
    return t, bool(zone), m


def _log_level(line):
    """2 for an error, 1 for a warning, 0 for anything milder, None if the line doesn't say."""
    m = _LOG_LEVEL.search(line, 0, 400 if line.startswith("{") else 160)
    if not m:
        return None
    if m[6] or m[8] == "5":
        return 2
    if m[5] == "Fatal" and "This is not an error" in line:      # Kavita, about each step while it brings its database up to date
        return 0
    word = (m[1] or m[2] or m[3] or m[4] or m[5] or "").lower()
    return 2 if word in _LOG_BAD else 1 if word in _LOG_WARN or m[7] else 0


def _log_zone(raw, mtime):
    """What to take off a time that names no zone, in seconds. Programs in Debian write UTC, those of Termux the phone's
    time: it is the one that fits the last change of the file."""
    here = time.localtime(mtime).tm_gmtoff
    for line in reversed(raw[-32768:].split(b"\n")) if here else ():
        t = _log_time(line[:500].decode("utf-8", "replace"))
        if t and not t[1]:
            fits = [(gap, z) for gap, z in ((mtime - t[0], 0), (mtime - t[0] + here, here)) if gap > -120]
            return min(fits)[1] if fits else 0
    return 0


def _log_lines_of(raw, start, zone, latest):
    """(offset, time or None, level, what the supervisor says or None, text) for each line of a piece that begins at `start`."""
    at = start
    for b in raw.split(b"\n"):
        off, at = at, at + len(b) + 1
        if not b.strip():
            continue
        line = b[:8192].decode("utf-8", "replace")
        if "\x1b" in line:
            line = _LOG_ANSI.sub("", line)
        t = _log_time(line)
        ts = None if t is None else t[0] if t[1] else t[0] - zone
        if ts is not None and ts > latest:                  # a time to come is not the line's own
            ts = None
        again = _LOG_RESPAWN.match(line)
        level = (0 if again[1] == "RECOVERED" else 1 if again[2] == "0" else 2) if again else _log_level(line)
        yield off, ts, level, again, line


def _log_plain(line):
    """A line without its time, for the list, and without its numbers, to find the same one again."""
    if line.startswith("{"):
        try:
            d = json.loads(line)
        except ValueError:
            d = None
        if isinstance(d, dict):
            req = d.get("request")
            if isinstance(req, dict):
                visit = f'{req.get("method", "")} {req.get("host", "")}{str(req.get("uri", "")).split("?")[0]}: {d.get("status", "")}'
                return visit if d.get("msg", "handled request") == "handled request" else f'{d["msg"]} ({visit})'
            if d.get("msg"):
                return " ".join(str(d[k]) for k in ("logger", "msg", "error", "err") if d.get(k))
            if d.get("action"):
                said = [f"{k} {v}" for k, v in d.items() if k not in ("ts", "action", "ua", "ip", "user", "ok") and v not in ("", None)]
                return ": ".join(x for x in (str(d["action"]).replace("-", " ") + (" refused" if d.get("ok") is False else ""), ", ".join(said)) if x)
        return line
    again = _LOG_RESPAWN.match(line)
    if again:
        return (f"ended after {again[3]} s with the code {again[2]} and was started again" if again[2] else
                "runs again" if again[1] == "RECOVERED" else "keeps ending. It is tried again, with longer and longer pauses")
    m = re.search(r'\bmsg=("(?:[^"\\]|\\.)*"|\S+)', line)
    if m:
        why = re.search(r'\berr(?:or)?=("(?:[^"\\]|\\.)*"|\S+)', line)
        return ": ".join(x[1].strip('"') for x in (m, why) if x)
    t = _log_time(line)
    if t and t[2].start() < 12:
        line = line[t[2].end():].lstrip(" ]:|") if not line[:t[2].start()].strip(' ["time=') else line
        m = _LOG_LEVEL.match(line) or re.match(r'\[(?:DEBUG|INFO|WARN|WARNING|ERROR)\]', line)
        if m and m.end() < 14:
            line = line[m.end():].lstrip(" ]:|")
    return line.strip()


def _log_same(text):
    return re.sub(r"[0-9a-f]{8,}|\d+", "#", re.sub(r" \([A-Z]+ \S+: \d+\)$", "", text))[:160]


def _log_scan(path, st):
    """What the end of a file says, kept from look to look. Only what is new is read."""
    seen = _LOGS_SEEN.get(path)
    fresh = not seen or seen["ino"] != st.st_ino or not 0 <= st.st_size - seen["end"] <= LOG_TAIL
    start = max(0, st.st_size - LOG_TAIL) if fresh else seen["end"]
    if fresh:
        seen = {"ino": st.st_ino, "end": start, "slots": {}, "first": None, "last": None, "wait": [0, 0, 0], "loose": [0, 0, 0], "errors": {}, "open": [], "telling": False, "whole": start == 0, "zone": None}
    if st.st_size > seen["end"]:
        with open(path, "rb") as f:
            f.seek(start)
            raw = f.read(st.st_size - start)
        cut = raw.find(b"\n") + 1 if fresh and start else 0
        end = raw.rfind(b"\n") + 1                          # a line that isn't finished waits for the next look
        if end > cut:
            raw, start = raw[cut:end], start + cut
            if seen["zone"] is None:
                seen["zone"] = _log_zone(raw, st.st_mtime)
            for off, ts, level, again, line in _log_lines_of(raw, start, seen["zone"], st.st_mtime + 120):
                seen["telling"] |= level is not None
                if ts is None:
                    seen["wait"][0] += 1
                    if level:
                        seen["wait"][level] += 1
                else:
                    # Lines without a time stand between two that have one. If both are in the same five minutes, so are they.
                    if seen["wait"][0]:
                        same = seen["last"] is not None and seen["last"] // _LOG_BUCKET == ts // _LOG_BUCKET
                        to = seen["slots"].setdefault(ts // _LOG_BUCKET, [0, 0, 0, 0]) if same else seen["loose"]
                        for i, n in enumerate(seen["wait"]):
                            to[i] += n
                        seen["wait"] = [0, 0, 0]
                    slot = seen["slots"].setdefault(ts // _LOG_BUCKET, [0, 0, 0, 0])
                    slot[0] += 1
                    if level:
                        slot[level] += 1
                    if again and again[2]:
                        slot[3] += 1
                    for x in seen["open"]:                  # between two times: they count with the one before
                        x["times"] = deque((seen["last"] if t == -1 else t for t in x["times"]), maxlen=400)
                    seen["open"] = []
                    seen["first"], seen["last"] = seen["first"] or ts, ts
                if level == 2:
                    text = _log_plain(line)[:400]
                    known = seen["errors"].setdefault(_log_same(text), {"times": deque(maxlen=400)})
                    known.update(text=text, off=off, own=ts is not None)
                    # Behind the last time, and the log was written much later: an install that fails after 40 minutes.
                    late = ts is None and seen["last"] is not None and st.st_mtime - seen["last"] > _LOG_BUCKET
                    known["times"].append(-1 if late else ts or seen["last"] or 0)
                    if late:
                        seen["open"].append(known)
                    if len(seen["errors"]) > 60:
                        seen["errors"].pop(min(seen["errors"], key=lambda k: seen["errors"][k]["times"][-1]))
            seen["end"] = start + len(raw)
    if len(seen["slots"]) > 4096:                           # two weeks
        for old in sorted(seen["slots"])[:-3000]:
            del seen["slots"][old]
    _LOGS_SEEN[path] = seen
    return seen


def _log_files():
    """[(name, path, stat)] of every log, the one written last first."""
    out = []
    for fn in _listdir(LOGS):
        if fn.endswith(".log"):
            path = os.path.join(LOGS, fn)
            try:
                out.append((fn[:-4], path, os.stat(path)))
            except OSError:
                continue
    return sorted((f for f in out if os.path.isfile(f[1])), key=lambda f: -f[2].st_mtime)


def _log_label(name):
    if name in SERVICES:
        return SERVICES[name][:2]
    return _LOG_LABELS.get(name) or (name, "terminal")


def _log_known(name):
    """One that pages link to although nothing may be written yet: a service, or an install that nobody has started."""
    return name in SERVICES or name in _LOG_LABELS


def _log_rows(files, hours, deadline):
    """One row per log that was written in this time: its bars, what is wrong in it. The names of those there was no time for
    are `rest`, of those that can't be read `shut`."""
    step = _LOG_RANGES[hours][1]
    n = hours * 3600 // step
    t1 = (int(time.time()) // step + 1) * step
    t0, rows, rest, shut = t1 - n * step, [], [], []
    with _LOGS_LOCK:
        for name, path, st in files:
            if st.st_mtime < t0 or not re.fullmatch(r"[a-z][a-z0-9_-]*", name) or name.startswith("site-deploy-"):
                continue
            seen = _LOGS_SEEN.get(path)
            if time.monotonic() > deadline and not (seen and seen["end"] == st.st_size):
                rest.append(_log_label(name)[0])
                continue
            try:
                seen = _log_scan(path, st)
            except OSError:
                shut.append(_log_label(name)[0])
                continue
            bars = [[0, 0, 0, 0] for _ in range(n)]
            for bucket, counts in seen["slots"].items():
                i = (bucket * _LOG_BUCKET - t0) // step
                if 0 <= i < n:
                    for k in range(4):
                        bars[i][k] += counts[k]
            last = seen["last"] is not None and seen["last"] // _LOG_BUCKET == st.st_mtime // _LOG_BUCKET       # what stands behind the last time was written before the last change
            i = int((seen["last"] or 0) - t0) // step
            if last and 0 <= i < n:
                for k in range(3):
                    bars[i][k] += seen["wait"][k]
            loose = seen["loose"] if last else [a + b for a, b in zip(seen["loose"], seen["wait"])]
            errors, undated = [], []
            for x in seen["errors"].values():
                times = [t for t in x["times"] if t >= t0]
                if times:
                    errors.append({"text": x["text"], "off": x["off"], "n": len(times), "last": times[-1], "own": x["own"], "name": name})
                loose_ones = x["times"].count(-1) or (not times and (seen["first"] or t1) >= t0 and x["times"].count(0))       # no line before it says a time, and the first one after it is not older than what is shown
                if loose_ones:
                    undated.append({"text": x["text"], "off": x["off"], "n": loose_ones, "last": 0, "own": False, "name": name})
            label, icon = _log_label(name)
            rows.append({"name": name, "label": label, "icon": icon, "bars": bars, "lines": sum(b[0] for b in bars), "warn": sum(b[1] for b in bars), "bad": sum(b[2] for b in bars), "again": sum(b[3] for b in bars),
                         "now": any(time.time() - x["last"] < _LOG_NOW_S for x in errors), "loose": loose, "errors": sorted(errors, key=lambda x: -x["last"]), "undated": undated, "short": not seen["whole"] and (seen["first"] or t1) > t0, "telling": seen["telling"], "timed": seen["last"] is not None, "size": st.st_size, "wrote": st.st_mtime,
                         "known": t0 if seen["whole"] or (seen["first"] or t1) < t0 else seen["first"] or t1, "stuck": bool(_degraded_marker(name)) and not _stopped_by_panic(name)})
        for path in set(_LOGS_SEEN) - {f[1] for f in files}:
            del _LOGS_SEEN[path]
    rows.sort(key=lambda r: (not r["stuck"], r["name"] in _LOG_APART, not (r["bad"] or r["again"] or r["undated"]), -max([x["last"] for x in r["errors"]] or [0]), not r["warn"], -r["lines"], r["label"]))
    return rows, t0, t1, step, rest, shut


def _log_seek(f, size, zone, ts):
    """An offset behind which every line is from `ts` or later. A log is in order, so that some looks are enough, also in 50 MB."""
    lo, hi = 0, size
    while hi - lo > 65536:
        mid = (lo + hi) // 2
        f.seek(mid)
        piece = f.read(16384)
        found = next((t for _, t, *_ in _log_lines_of(piece[piece.find(b"\n") + 1:], 0, zone, 1 << 40) if t is not None), None)
        if found is None:
            break
        lo, hi = (mid, hi) if found < ts else (lo, mid)
    return min(size, hi + 16384)


def _log_find(name, path, st, want, t0, t1, level, words, deep, deadline):
    """The newest lines of one log that fit, newest first, and why it stopped: "", "time" (or bytes) or "more".
    A line is a dict: off, ts (its own time or None), near (that of the last line before it that has one), level, text, before."""
    out, waiting, head, words = [], [], None, words.lower()
    with open(path, "rb") as f:
        f.seek(max(0, st.st_size - 32768))
        zone = _log_zone(f.read(32768), st.st_mtime)
        end = _log_seek(f, st.st_size, zone, t1) if t1 else st.st_size
        first = max(0, end - deep)
        while end > first:
            start = max(0, end - LOG_TAIL)
            f.seek(start)
            raw = f.read(end - start)
            if start:
                cut = raw.find(b"\n") + 1
                if cut in (0, len(raw)):                    # inside one line that is longer than a piece: its beginning is further ahead
                    end = start
                    continue
                raw, start = raw[cut:], start + cut
            piece, near, before = [], None, ""
            for off, ts, lv, again, line in _log_lines_of(raw, start, zone, st.st_mtime + 120):
                near = ts if ts is not None else near
                piece.append({"name": name, "off": off, "ts": ts, "near": near, "level": lv, "text": line, "before": before})
                before = line
            for x in waiting:                               # the first lines of the piece after this one had no time before them
                x["near"] = near
            waiting = [x for x in piece + waiting if x["near"] is None]
            if head:
                head["before"] = before
            head = piece[0] if piece else head
            fits = [x for x in piece if (not level or (x["level"] or 0) >= level) and (not words or words in x["text"].lower())]
            out += reversed(fits)
            if (t0 and any(x["ts"] is not None and x["ts"] < t0 for x in piece[:50])) or start == 0:
                end = 0
                break
            end = start
            enough = sum(1 for x in out if x["near"] is not None and (not t0 or x["near"] >= t0) and (not t1 or x["near"] < t1)) if t0 or t1 else len(out)
            if enough > want or time.monotonic() > deadline:
                break
    if t0 or t1:
        out = [x for x in out if x["near"] is not None and (not t0 or x["near"] >= t0) and (not t1 or x["near"] < t1)]
    return out[:want], "more" if len(out) > want else "time" if end > 0 else ""


def _log_mask(line, before, vals):
    """A line as the panel may show it. A name at the end of the line before may belong to a secret at the beginning of this one."""
    out = redact_secrets(_LOG_CONTROL.sub(" ", before[-200:]) + "\n" + _LOG_CONTROL.sub(" ", line), vals)
    return out.split("\n", 1)[1] if "\n" in out else "***REDACTED***"


def _log_list(files, name, want, t0, t1, level, words, deadline):
    """The lines for the list, newest first, and what is not in it, in words."""
    lines, notes, some, silent = [], [], [f for f in files if (f[0] == name if name else re.fullmatch(r"[a-z][a-z0-9_-]*", f[0]) and f[0] not in _LOG_APART and not f[0].startswith("site-deploy-"))], []
    late, cut = [], False
    for f in some:
        edge = sorted((x["near"] for x in lines), reverse=True)[want - 1] if len(lines) >= want else 0
        if f[2].st_mtime < max(edge, t0 or 0):
            continue
        if time.monotonic() > deadline:
            late.append(_log_label(f[0])[0])
            continue
        try:
            found, why = _log_find(*f, want, t0, t1, level, words, LOG_DEEP if name else LOG_DEEP // 8, deadline)
        except OSError:
            notes.append(f"{_log_label(f[0])[0]} can't be read.")
            continue
        cut |= why == "more"
        if why == "time" and (words or level or t0):
            size = human_bytes(LOG_DEEP if name else LOG_DEEP // 8)
            notes.append(f"Of {_log_label(f[0])[0]} only the last {size} were looked through." if f[2].st_size > (LOG_DEEP if name else LOG_DEEP // 8) and time.monotonic() < deadline else f"{_log_label(f[0])[0]} is long: the time ran out before all of it was looked through.")
        elif why == "time":
            cut = True
        if not name:
            if found and all(x["near"] is None for x in found):
                silent.append(_log_label(f[0])[0])
                continue
            found = [x for x in found if x["near"] is not None]
        lines += found
    if not name:
        lines.sort(key=lambda x: -x["near"])                # stable: inside one log its own order stays
    cut |= len(lines) > want
    if silent:
        notes.append(f"{', '.join(silent[:4])}{f' and {len(silent) - 4} more' if len(silent) > 4 else ''}: no line says when it was written, so {'it is' if len(silent) == 1 else 'they are'} not here. Choose {'it' if len(silent) == 1 else 'one'} above.")
    if late:
        notes.append(f"The time ran out before {', '.join(late[:4])}{' and others' if len(late) > 4 else ''}. Ask again for the rest.")
    vals, out = _secret_values(), []
    for x in lines[:want]:
        whole = _log_mask(x["text"], x["before"], vals)
        if words and words.lower() not in whole.lower():    # it was only in what is masked
            continue
        x["show"] = _log_mask(_log_plain(whole), "", vals)              # again: JSON may have written a password or a control character in another way
        same = (x["name"], x["level"], _log_same(x["show"]))
        if out and out[-1]["same"] == same and x["near"] is not None and not words:
            out[-1]["n"] += 1
            out[-1]["until"] = x["near"]
            continue
        out.append({**x, "same": same, "n": 1, "until": x["near"]})
    return out, notes, cut


def _log_around(files, at, vals):
    """One line with its neighbours: [(is it the one, own time, text)] and the line, or None if there is no line at that place."""
    m = re.fullmatch(r"([A-Za-z0-9_.-]+):(\d{1,15})", at)
    f = next((f for f in files if m and f[0] == m[1]), None)
    if not f or int(m[2]) >= f[2].st_size:
        return None
    off, back = int(m[2]), max(0, int(m[2]) - 12288)
    try:
        with open(f[1], "rb") as h:
            h.seek(max(0, f[2].st_size - 32768))
            zone = _log_zone(h.read(32768), f[2].st_mtime)
            h.seek(back)
            raw = h.read(off - back + 20480)
    except OSError:
        return None
    if off and raw[off - back - 1:off - back] != b"\n":
        return None
    cut = raw.find(b"\n") + 1 if back else 0
    some = list(_log_lines_of(raw[cut:], back + cut, zone, f[2].st_mtime + 120))
    i = next((i for i, x in enumerate(some) if x[0] == off), None)
    if i is None:
        return None
    near = next((x[1] for x in reversed(some[:i + 1]) if x[1] is not None), None)
    first = max(0, i - 7)
    return {"name": f[0], "off": off, "ts": some[i][1], "near": near, "level": some[i][2],
            "lines": [(x[0] == off, _log_mask(x[4], some[first + k - 1][4] if first + k else "", vals)[:4000]) for k, x in enumerate(some[first:i + 8])]}


def _log_url(name="", **more):
    q = urllib.parse.urlencode({k: v for k, v in more.items() if v})
    return f"/logs{'/' + urllib.parse.quote(name) if name else ''}{'?' + q if q else ''}"


def _names(some):
    """A / A and B / A, B and C / A, B, C and 4 more."""
    some = some if len(some) < 5 else [*some[:3], f"{len(some) - 3} more"]
    return " and ".join([", ".join(some[:-1]), some[-1]] if len(some) > 1 else some)


def _logs_answer(rows, hours, files, vals, rest=(), shut=()):
    """"What happened, and when?" as (state, answer, what it rests on, the errors that count). It only speaks of what was read, and names the rest."""
    span = _LOG_RANGES[hours][0]
    if not files:
        return "no", "Nothing yet.", "No service has written anything so far.", []
    ours = [r for r in rows if r["name"] not in _LOG_APART]
    stuck, bad, undated = [r for r in ours if r["stuck"]], [r for r in ours if r["errors"]], [r for r in ours if r["undated"]]
    short = sorted((r for r in ours if r["short"]), key=lambda r: r["label"])
    found = sorted((x for r in ours for x in r["errors"] + r["undated"]), key=lambda x: (-any(x["name"] == r["name"] for r in stuck), -(x["last"] or time.time() - _LOG_NOW_S)))
    gaps = "".join(" " + t for t in ([f"There was no time for {e(_names(rest))}."] if rest else []) + ([f"{e(_names(shut))} can't be read."] if shut else []) + (
        [f"Of {e(short[0]['label'])} only the end was read, back to <span class=sh>{_when_ts(short[0]['known'])}</span>."] if len(short) == 1 and short[0]["timed"] else
        [f"Of {e(_names([r['label'] for r in short]))} only the end was read."] if short else []))
    points, had = [], {}
    for x in found:                                         # two per log at most, so that one of them doesn't hide the others
        had[x["name"]] = had.get(x["name"], 0) + 1
        if had[x["name"]] <= 2 and len(points) < 4:
            text = _log_mask(x["text"], "", vals)
            when_ = f'<span class=sh>{_when_ts(x["last"])}</span>' if x["last"] else ""
            points.append(("down" if time.time() - x["last"] < _LOG_NOW_S else "no", _log_label(x["name"])[1],
                           f'<b>{e(_log_label(x["name"])[0])}</b> <a class=said href="{e(_log_url(x["name"], h=hours, at=x["name"] + ":" + str(x["off"])))}#lg-open">{e(text[:150])}{"…" if len(text) > 150 else ""}</a>'
                           f'<small>{f"{_n(x["n"], "time")}, last " if x["n"] > 1 and when_ else ""}{"" if x["own"] or not when_ else "shortly after "}{when_ or "It doesn&#39;t say when"}</small>'))
    if stuck:
        first = stuck[0]
        since = re.search(r"\bsince=(\S+)", _degraded_marker(first["name"]) or "")
        since = _when(since[1]) if since else ""
        return ("down", f'{e(first["label"])} keeps crashing' + (f' and {_n(len(stuck) - 1, "other")} too.' if len(stuck) > 1 else "."),
                (f"Since {since}. " if since else "") + "It is started again and again. What it wrote last:" + gaps, points)
    last = max((x["last"] for r in bad for x in r["errors"]), default=0)
    if last and time.time() - last < _LOG_NOW_S:
        some = [r for r in bad if r["now"]]
        return "warn", f"{e(some[0]['label'])} has errors." if len(some) == 1 else f"{len(some)} logs have errors.", f"The last one was {_ago(last)}.{gaps}", points
    if undated:
        one, n = undated[0], sum(x["n"] for x in undated[0]["undated"])
        return ("warn", f"{e(one['label'])} has {_n(n, 'error')} without a time." if len(undated) == 1 else f"{len(undated)} logs have errors without a time.",
                ("The log was" if len(undated) == 1 else "The logs were") + f" last written {_ago(max(r['wrote'] for r in undated))}, but the lines don't say when.{gaps}", points)
    if bad:
        unsure = rest or shut or any(r["known"] > last for r in short)
        return "no" if unsure else "ok", f"Quiet since <span class=sh>{_when_ts(last)}</span>{', in what was read' if unsure else ''}.", f"Before that there were errors.{gaps}" if gaps else "Before that:", points
    mute = sum(not r["telling"] for r in ours)
    mute = f" {_n(mute, 'log')} {'does' if mute == 1 else 'do'} not say how bad a line is." if mute else ""
    if ours and not gaps:
        return "ok", "Nothing went wrong.", f"No log has an error in the last {span}.{mute}", []
    if ours:
        return "no", "No error in what was read.", f"{gaps.strip()}{mute}", []
    return ("no", "Not read yet." if rest else "Not read.", gaps.strip(), []) if gaps else ("no", "Nobody wrote anything.", f"No log has a new line in the last {span}.", [])


def _log_bars(row, top, t0, t1, step, keep):
    """The strip of one log. Upwards how much it wrote, downwards its errors. Both by the same measure, on a scale on which one line is visible beside a thousand."""
    n = len(row["bars"])
    scale = lambda x, most: most * math.log1p(x) / math.log1p(max(top, 20))  # noqa: E731
    up = "".join(f"M{i + .14:.2f} 62v-{max(5, scale(b[0], 60)):.1f}h.72v{max(5, scale(b[0], 60)):.1f}z" for i, b in enumerate(row["bars"]) if b[0])
    down = "".join(f"M{i + .14:.2f} 67v{max(9, scale(b[2], 33)):.1f}h.72v-{max(9, scale(b[2], 33)):.1f}z" for i, b in enumerate(row["bars"]) if b[2])
    runs = []                                               # ends that stand close together are one sign
    for i, b in enumerate(row["bars"]):
        if b[3] and runs and i - runs[-1][1] <= max(2, n // 36):
            runs[-1][1:] = i, runs[-1][2] + b[3]
        elif b[3]:
            runs.append([i, i, b[3]])
    again = "".join(f'<a class=rs style="--x:{(t1 - t0 - ((i + k) / 2 + .5) * step) / 3600:.2f}" href="{e(_log_url(row["name"], **{**keep, "from": t0 + i * step, "to": t0 + (k + 1) * step}))}" data-from={t0 + i * step} data-to={t0 + (k + 1) * step} '
                    f'aria-label="{e(row["label"])} ended {_n(c, "time")} and was started again">{_ico("restart")}</a>' for i, k, c in runs)
    gap = f'<span class=unread style="--w:{(row["known"] - t0) / 3600:.2f}"></span>' if row["known"] - t0 > step else ""
    return f'<svg class=bars3 viewBox="0 0 {n} 100" preserveAspectRatio=none aria-hidden=true><path class=u d="{up}"/><path class=d d="{down}"/></svg>{gap}{again}'


def _logs_strips_html(rows, name, hours, t0, t1, step, rest, chosen, keep):
    span = (t1 - t0) / 3600
    top = max([b[0] for r in rows for b in r["bars"]] or [0])
    every = {6: 3600, 24: 3 * 3600, 168: 86400}[hours]
    ticks, t = "", (t1 // every) * every
    while t > t0:
        x = (t1 - t) / 3600
        if x > .05 * span:
            words = time.strftime("%d %b" if hours == 168 else "%H:%M", time.gmtime(t)).lstrip("0" if hours == 168 else "")
            odd = hours * 3600 / every > 5 and ((t1 // every - t // every) % 2 or x < .14 * span)
            ticks += f'<a class="tk is{" odd" if odd else ""}" data-t={t} style="--x:{x:.2f}" href="{e(_log_url(name, **{**keep, "from": t, "to": t + every}))}" title="Only what was written from here on">{words}</a>'
        t -= every
    show = [r for r in rows if r["bad"] or r["again"] or r["stuck"] or r["undated"] or r["name"] == name]
    show += [r for r in rows if r not in show][:max(0, 8 - len(show))]

    def row(r):
        data = json.dumps([[i, *b] for i, b in enumerate(r["bars"]) if any(b)], separators=(",", ":"))
        state = "down" if r["stuck"] or r["now"] else "over" if r["errors"] or r["undated"] else "no"
        loose = r["loose"][2] if r["errors"] else sum(x["n"] for x in r["undated"])
        words = ("keeps crashing" if r["stuck"] else _n(r["bad"], "error") if r["bad"] else f'{_n(loose, "error")} without a time' if loose else
                 _n(r["warn"], "warning") if r["warn"] else "empty" if not r["size"] else "says no level" if not r["telling"] else "no errors" if not r["short"] else "none read")
        more = f'last <span class=sh>{_when_ts(r["errors"][0]["last"])}</span>' if r["errors"] and r["errors"][0]["last"] else "" if not r["size"] else "says no times" if not r["timed"] else f'read from <span class=sh>{_when_ts(r["known"])}</span> on' if r["short"] else ""
        sr = f'{r["label"]}: {_n(r["lines"], "line")}, {_n(r["bad"], "error")} in {_LOG_RANGES[hours][0]}'
        small = f"{human_bytes(r['size'])}, last line {_ago(r['wrote'])}" if r["size"] else "nothing is in it"
        return (f'<li class="tl{" on" if r["name"] == name else ""}" id="lg-{e(r["name"])}" data-k="{e(r["name"])}" data-b={state} data-n="{r["size"]}" data-v="{e(data)}">'
                f'<a class=who href="{e(_log_url("" if r["name"] == name else r["name"], **keep))}"{" aria-current=true" if r["name"] == name else ""}>{_mark(r["icon"], "bad" if state == "down" else "")}<span><b>{e(r["label"])}</b><small>{small}</small></span></a>'
                f'<div class=track><i class=cur role=img aria-label="{e(sr)}"></i>{_log_bars(r, top, t0, t1, step, keep)}<i class=wr></i></div>'
                f'<span class=say><b>{"<i class=lv></i>" if state != "no" else ""}{words}</b><small>{more}</small></span></li>')
    calm = [r for r in rows if r not in show]
    more = f'<li class=calm><details{" open" if any(r["name"] == name for r in calm) else ""}><summary>{_ico("chevron", "chev")}{_n(len(calm), "more log")}, {"no error in what was read" if any(r["short"] for r in calm) else "without an error"}</summary><ul class=tls>{"".join(row(r) for r in calm)}</ul></details></li>' if calm else ""
    seg = "<nav class=segs aria-label='How far back'>" + "".join(
        f'<a href="{e(_log_url(name, **{**keep, "h": h, "from": 0, "to": 0}))}"{" aria-current=true" if h == hours else ""}>{w}</a>' for h, (w, _) in _LOG_RANGES.items()) + "</nav>"
    pick = f' chosen" style="--span:{span};--a:{(t1 - max(t0, chosen[0])) / 3600:.3f};--b:{(t1 - min(t1, chosen[1])) / 3600:.3f}' if chosen else f'" style="--span:{span}'
    empty = "" if rows or rest else f'<li class=none>No log has a new line in the last {_LOG_RANGES[hours][0]}.</li>'
    return f"""<section class="box tlbox{pick}" id=lg-strips data-t0={t0} data-t1={t1} data-step={step} data-rest={len(rest)}>
<header><h2><span class=chip>{_ico("pulse")}</span>Every log, through time</h2>{seg}</header>
<ul class=tls><li class=axis><span class=asof></span><div class=track>{ticks}<b class=nowl>now</b></div></li>{"".join(row(r) for r in show)}{empty}{more}</ul>
<p class="small hint"><i class=ku></i>lines <i class=kd></i>errors. Choose a bar, or drag over a part, to read what was written then.{f" {_n(len(rest), 'log')} not read yet: there was no time." if rest else ""}</p></section>"""


def _log_line_html(x, name, keep, opened=None):
    at = f'{x["name"]}:{x["off"]}'
    level = {2: ("bad", "error"), 1: ("warn", "warning")}.get(x["level"], ("", ""))
    text = x["show"]
    stamp = f'<time data-t={x["ts"]}>{time.strftime("%H:%M:%S", time.gmtime(x["ts"]))}</time>' if x["ts"] is not None else f'<span class=nt title="This line has no time of its own. It stands after one that has">{"no time" if x["near"] is None else "then"}</span>'
    many = f'<span class=lx data-t={x["until"]}>{x["n"]} times since <time data-t={x["until"]}>{time.strftime("%H:%M", time.gmtime(x["until"]))}</time></span>' if x["n"] > 1 else ""
    who = "" if name else f'<span class=ls>{e(_log_label(x["name"])[0])}</span>'
    return (f'<li class="ln{" open" if opened else ""}" data-id="{e(at)}" data-l="{level[0]}" data-near="{x["near"] or ""}"><a class=lh href="{e(_log_url(name, **{**keep, "at": at}))}#lg-open">{stamp}{who}'
            f'<span class=lt>{f"<i class=lv></i><span class=sr>{level[1]}: </span>" if level[0] else ""}{e(text[:400])}{"…" if len(text) > 400 else ""}</span>{many}</a>{opened or ""}</li>')


def _log_open_html(a, name, keep):
    """A line with its neighbours, as they stand in the file."""
    own = _when_ts(a["ts"]) if a["ts"] is not None else "It has no time of its own" + (f". The last one before it: {_when_ts(a['near'])}" if a["near"] is not None else "")
    lines = "".join(f'<li{" class=it aria-current=true" if it else ""}>{e(t)}</li>' for it, t in a["lines"])
    around = _log_url(a["name"], h=keep.get("h"), **{"from": a["near"] - 600, "to": a["near"] + 600}) if a["near"] is not None else _log_url(a["name"])
    return (f'<div class=around id=lg-open tabindex=-1><header><b>{e(_log_label(a["name"])[0])}</b><span>{own}</span><a class="btn small st shutb" href="{e(_log_url(name, **{**keep, "at": ""}))}" aria-label="Close">{_ico("cross")}</a></header>'
            f'<ol>{lines}</ol><p class=small><a href="{e(around)}">Only this log{", ten minutes before and after" if a["near"] is not None else ""}</a><a href="{e(_log_url(a["name"], plain=1))}">Its last lines as plain text</a></p></div>')


def _logs_list_html(found, notes, cut, files, rows, name, hours, chosen, level, words, want, opened, keep):
    lines, day = "", None
    for x in found:
        d = x["near"] // 86400 if x["near"] is not None else None
        if d != day and d is not None:
            lines += f'<li class=dd data-day={d}>{time.strftime("%d %B", time.gmtime(d * 86400)).lstrip("0")}, UTC</li>'
        day = d if d is not None else day
        lines += _log_line_html(x, name, keep, _log_open_html(opened, name, keep) if opened and (opened["name"], opened["off"]) == (x["name"], x["off"]) else None)
    alone = _log_open_html(opened, name, keep) if opened and not any((opened["name"], opened["off"]) == (x["name"], x["off"]) for x in found) else ""
    names = [f[0] for f in files if _LOG_NAME.fullmatch(f[0])]
    names += [name] if name and name not in names else []
    options = "".join(f'<option value="{e(n)}"{" selected" if n == name else ""}>{e(_log_label(n)[0])}</option>' for n in sorted(names, key=lambda n: (n.startswith("site-deploy-"), _log_label(n)[0].lower())))
    segs = "".join(f'<a href="{e(_log_url(name, **{**keep, "level": v}))}" data-v="{v}"{" aria-current=true" if v == level else ""}>{w}</a>' for v, w in (("", "Everything"), ("warn", "Warnings"), ("bad", "Errors")))
    part = (f'<a class="pill ok part" href="{e(_log_url(name, **{**keep, "from": 0, "to": 0}))}" title="Show every time again">{_when_ts(chosen[0])} to {_when_ts(chosen[1])}{_ico("cross")}</a>' if chosen else "")
    hidden = "".join(f'<input type=hidden name={k} value="{e(str(keep[k]))}">' for k in ("h", "level", "from", "to") if keep.get(k))
    nothing = ("" if found else '<li class=none>' + ("Nothing fits. Take away the text, the level or the time you chose." if words or level or chosen else "Nothing is written here yet." if files else "No service has written a log so far.") + "</li>")
    older = f'<a class="btn small older" href="{e(_log_url(name, **{**keep, "n": min(2000, want + 200)}))}">Show older lines</a>' if cut and want < 2000 else '<p class=small>These are the last 2000 lines that fit. For older ones choose a time above.</p>' if cut else ""
    title = f"{e(_log_label(name)[0])}, newest first" if name else "All of them, newest first"
    apart = [r["label"] for r in rows if r["name"] in _LOG_APART] if not name else []
    if apart:
        notes = notes + [f"Without {', '.join(apart)}: choose one above to see it."]
    return f"""<section class=box id=lg-list><header><h2><span class=chip>{_ico("terminal")}</span>{title}</h2><button type=button class=small id=lg-follow aria-pressed=false hidden><i class=dot></i><span>Follow</span></button></header>
<form method=get action=/logs class=lf><label class=sr for=lg-q>Text to look for</label><input type=search id=lg-q name=q value="{e(words)}" placeholder="Look for a text" autocomplete=off spellcheck=false>
<label class=sr for=lg-s>Which log</label><select id=lg-s name=s><option value="">All logs</option>{options}</select>{hidden}<button type=submit class=small>Show</button><nav class=segs aria-label="How bad">{segs}</nav>{part}</form>
{alone}<ol class=lines>{lines}{nothing}</ol>{older}{"".join(f"<p class=small>{e(t)}</p>" for t in notes)}</section>"""


def _logs_files_html(files):
    rows = "".join(f'<tr><td>{f"<a href={chr(34)}{e(_log_url(n))}{chr(34)}>{e(n)}</a>" if _LOG_NAME.fullmatch(n) else e(n)}</td><td>{e(_log_label(n)[0]) if _log_label(n)[0] != n else ""}</td><td>{human_bytes(st.st_size)}</td><td>{_when_ts(int(st.st_mtime))}</td>'
                   f'<td>{f"<a href={chr(34)}{e(_log_url(n, plain=1))}{chr(34)}>plain text</a>" if _LOG_NAME.fullmatch(n) else ""}</td></tr>' for n, _, st in sorted(files)) or "<tr><td colspan=5>no logs</td></tr>"
    return f"""<details class="box fold" id=lg-files><summary>{_ico("chevron", "chev")}All files as a table<small>{_n(len(files), "file")}</small></summary>
<div class=tablewrap><table><thead><tr><th>file</th><th>what it is</th><th>size</th><th>last change</th><th></th></tr></thead><tbody>{rows}</tbody></table></div>
<p class=small>In <code>{e(LOGS)}</code>. Passwords, tokens and keys are masked on this page, also in what you search.</p></details>"""


def _logs_number(key, low=0, high=1 << 33, default=0):
    try:
        return max(low, min(high, int(request.args.get(key, ""))))
    except ValueError:
        return default


def _logs_page(name):
    arg, deadline = request.args.get, time.monotonic() + LOG_LOOK_S
    files = _log_files()
    if name and not any(f[0] == name for f in files) and not _log_known(name):
        abort(404)
    hours, want = _logs_number("h", default=24), _logs_number("n", 20, 2000, 100)
    hours = hours if hours in _LOG_RANGES else 24
    words, level = (arg("q") or arg("grep") or "").strip()[:200], arg("level", "") if arg("level") in ("warn", "bad") else ""
    t0, t1 = _logs_number("from"), _logs_number("to")
    chosen = (t0, t1) if t0 and t1 > t0 else None
    keep = {"h": hours if hours != 24 else 0, "level": level, "q": words, "from": chosen[0] if chosen else 0, "to": chosen[1] if chosen else 0}
    sig = hashlib.sha256(repr([(n, st.st_size, st.st_ino) for n, _, st in sorted(files)]).encode()).hexdigest()[:16]
    if arg("sig") == sig:
        return "", 204
    vals = _secret_values()
    around = _log_around(files, arg("at", ""), vals) if arg("at") else None
    if arg("part") == "around":                             # the page's own script asks for the neighbours of one line
        return _log_open_html(around, name, keep) if around else ("", 404)
    rows, a, b, step, rest, shut = _log_rows(files, hours, deadline)
    found, notes, cut = _log_list(files, name, want, *(chosen or (0, 0)), {"warn": 1, "bad": 2}.get(level, 0), words, max(deadline, time.monotonic() + 1))
    cls, answer, why, points = _logs_answer(rows, hours, files, vals, rest, shut)
    kind = {"ok": "", "no": "", "warn": "warn", "down": "bad"}[cls]
    points = "".join(f"<li data-s={s}>{_ico(icon)}<span>{t}</span></li>" for s, icon, t in points)
    last = max((r["wrote"] for r in rows if r["size"]), default=None)
    ours = [r for r in rows if r["name"] not in _LOG_APART]
    facts = (f'<div><dt>Last line</dt><dd>{_ago(last)}</dd></div>' if last else "") + f'<div><dt>Errors</dt><dd>{sum(r["bad"] + sum(x["n"] for x in r["undated"]) for r in ours)}</dd></div><div><dt>Lines</dt><dd>{sum(r["lines"] for r in ours)}</dd></div>'
    body = f"""<section class="box answer" id=lg-answer data-s={cls} data-sig={sig}><div class=q><span class="chip big {kind}">{_ico("terminal")}</span>
<div><h2>What happened, and when?</h2><p class=ans>{answer}</p>{f"<p>{why}</p>" if why else ""}</div></div>
{f"<ul class=pts>{points}</ul>" if points else ""}<dl class=nums>{facts}</dl></section>
{_logs_strips_html(rows, name, hours, a, b, step, rest, chosen, keep)}
{_logs_list_html(found, notes, cut, files, rows, name, hours, chosen, level, words, want, around, keep)}
{_logs_files_html(files)}"""
    if arg("part"):
        return body
    return render(f"{'log ' + name if name else 'logs'} — {BRAND} admin", _page_assets() + body)


@app.route("/logs")
@login_required
def logs_index():
    name = request.args.get("s", "")
    if name:                                                # the choice in the list, without the script
        return redirect(_log_url(name, **{k: request.args.get(k) for k in ("q", "h", "level", "from", "to", "n")})) if _LOG_NAME.fullmatch(name) else abort(400)
    return _logs_page("")


@app.route("/logs/<name>")
@login_required
def logs_view(name):
    if not _LOG_NAME.fullmatch(name) or ".." in name:
        abort(400)
    return _logs_plain(name) if request.args.get("plain") else _logs_page(name)


def _logs_plain(name):
    """The last lines as they stand in the file, to read or copy: 20 to 2000 of them, with a filter by text."""
    path = os.path.join(LOGS, name + ".log")
    there = os.path.isfile(path)
    if not there and not _log_known(name):
        abort(404)
    n = _logs_number("n", 20, 2000, 200)
    # A plain substring, not a pattern: nothing to compile and no shell.
    grep = (request.args.get("grep", "") or "").strip()
    lines = _LOG_CONTROL.sub(" ", _LOG_ANSI.sub("", _tail(path, LOG_DEEP))).splitlines(keepends=True)
    total, some = len(lines), [ln for ln in lines if grep.lower() in ln.lower()] if grep else lines
    whole = not there or os.path.getsize(path) <= LOG_DEEP
    # Masked before a line is cut, or the beginning of a password could stand at the end.
    shown = "".join(ln if len(ln) <= 8192 else ln[:8192] + "…\n" for ln in redact_secrets("".join(ln[:16384].rstrip("\n") + "\n" for ln in some[-n:])).splitlines(keepends=True))
    filt = f"{len(some)} of {_n(total, 'line')} fit <code>{e(grep)}</code>" if grep else _n(total, "line")
    body = f"""{_page_assets()}
<div class=box>
<h2><span class=chip>{_ico("terminal")}</span>{e(_log_label(name)[0])}, as plain text</h2>
<form method=get class=lf><input type=hidden name=plain value=1>
<label class=sr for=grep>Text to look for</label><input type=search id=grep name=grep value="{e(grep)}" placeholder="Look for a text" autocomplete=off>
<label class=sr for=n>How many lines</label><input type=text id=n name=n value="{n}" inputmode=numeric pattern="[0-9]*" title="How many lines, 20 to 2000"><button type=submit class=small>Show</button></form>
<p class=small>The last {n} lines, oldest first. {filt}{"" if whole else f" in the last {human_bytes(LOG_DEEP)}"}. <a href="{e(_log_url(name))}">Back to the log with its times</a></p>
<pre tabindex=0>{e(shown) or ('(no matching lines)' if total else '(nothing written yet)')}</pre>
</div>"""
    return render(f"log {name} — {BRAND} admin", body)


_PAGES_CSS_PARTS.append(r"""
/* ----- Logs: the strips. Same lines and measures as the backups: --x hours before now, --span hours from the left edge to now. ----- */
#lg-strips :is(.tl,.axis) { grid-template-columns:minmax(9.5rem,13.5rem) minmax(0,1fr) minmax(7.5rem,10.5rem) } #lg-strips .tl { min-height:56px; border-radius:var(--r-sm) } #lg-strips .tl.on { background:color-mix(in srgb,var(--accent) 9%,transparent) } #lg-strips { transition:none }
#lg-strips .tl .say b { color:var(--text-dim) } #lg-strips .tl[data-b=down] .say b { color:var(--danger) } .say .lv { width:7px; height:7px } [data-b=over] .say .lv { background:none; box-shadow:inset 0 0 0 1.5px var(--danger) }
#lg-strips .who { color:inherit } #lg-strips .who:hover { text-decoration:none } #lg-strips .who:hover b { color:var(--accent-bright) } #lg-strips .track { cursor:crosshair; touch-action:pan-y; -webkit-user-select:none; user-select:none; -webkit-tap-highlight-color:transparent } #lg-strips .axis .track { cursor:default } .cur { inset:-2px 4px } .cur:focus-visible { z-index:3; border-radius:var(--r-sm); outline-offset:0 }
.bars3 { left:14px; top:0; width:calc(100% - 28px); height:100%; overflow:visible } .bars3 .u { fill:color-mix(in srgb,var(--mark) 72%,var(--surface)) } .bars3 .d { fill:var(--danger) } .tl .track::after { content:""; position:absolute; left:14px; right:14px; top:64.5%; height:1px; background:var(--border) } #bk-lines .tl:not(.live) .track::after { display:none }
.unread { left:14px; top:0; bottom:0; width:calc((100% - 28px)*var(--w)/var(--span)); background:repeating-linear-gradient(115deg,transparent 0 6px,color-mix(in srgb,var(--text-muted) 16%,transparent) 6px 7px) }
.track>.rs { z-index:2; top:-5px; left:calc(14px + (100% - 28px)*(1 - var(--x)/var(--span))); display:grid; place-items:center; width:20px; height:20px; margin-left:-10px; border-radius:50%; background:var(--surface); box-shadow:0 0 0 1px var(--border); color:var(--text-dim) } .rs .ic { width:13px; height:13px; stroke-width:2 } .rs::after { content:""; position:absolute; inset:-4px } .rs:hover,.rs:focus-visible { color:var(--accent-bright); box-shadow:0 0 0 1px var(--accent-dim) } .hint .ku,.hint .kd { display:inline-block; margin:0 .3em 0 .8em; vertical-align:-1px } .hint .ku { margin-left:0 }
.ku,.kd { width:5px; height:11px; border-radius:1px; background:color-mix(in srgb,var(--mark) 72%,var(--surface)) } .kd { background:var(--danger); height:7px }
/* the chosen part, on every strip */
.chosen .tl .track::before { content:""; position:absolute; z-index:0; top:0; bottom:0; left:calc(14px + (100% - 28px)*(1 - var(--a)/var(--span))); width:max(3px,calc((100% - 28px)*(var(--a) - var(--b))/var(--span))); border-inline:1px solid var(--accent-bright); background:color-mix(in srgb,var(--accent) 15%,transparent) } .pulling,.pulling * { cursor:col-resize!important }
#lg-strips.past .tk.is,#lg-strips.past .nowl { opacity:.25!important } #lg-strips.past .who { opacity:1 } #lg-strips a.tk:not(.is) { visibility:hidden } #lg-strips a.tk:hover { color:var(--accent-bright) } #lg-strips .beam { top:30px } .cell { z-index:1; top:0; bottom:0; border-radius:2px; background:color-mix(in srgb,var(--text) 11%,transparent); pointer-events:none }
/* a log that has just been written to */
.wr { right:3px; top:50%; width:8px; height:8px; margin-top:-4px; border-radius:50%; background:var(--accent-bright); opacity:0 } .wrote .wr { animation:wrote 1.8s var(--ease) } @keyframes wrote { 0% { opacity:1; transform:scale(.5); box-shadow:0 0 0 0 color-mix(in srgb,var(--accent) 60%,transparent) } 40% { opacity:1; transform:none } 100% { opacity:0; box-shadow:0 0 0 13px transparent } }
.begin .bars3 { animation:sweep .95s var(--ease-in-out) both } @keyframes sweep { from { clip-path:inset(-4px 100% -4px 0) } to { clip-path:inset(-4px -2px) } } .begin .track>.rs { animation:popin .4s .75s var(--ease) both }
.calm summary { display:flex; align-items:center; gap:var(--s-2); min-height:44px; padding:var(--s-2) 0; border-top:1px solid color-mix(in srgb,var(--border) 70%,transparent); color:var(--text-dim); font-size:var(--fs-xs); font-weight:600; cursor:pointer; list-style:none } .calm summary::-webkit-details-marker { display:none } .calm summary:hover { color:var(--text) } .calm summary .ic { width:15px; height:15px; transition:transform var(--dur) var(--ease) } .calm [open]>summary .ic { transform:rotate(180deg) } .calm .tls { margin:0 }
.none { padding:var(--s-4) 0; color:var(--text-dim) }
.pts li>span { min-width:0; overflow-wrap:anywhere } .said { margin-left:.35em; color:var(--text); font-weight:400; font-family:var(--font-mono); font-size:.9em } .said:hover { color:var(--accent-bright) } .pts small { margin-left:.7em; color:var(--text-muted); font-size:var(--fs-xs); white-space:nowrap }
/* ----- the lines ----- */
#lg-list>header { display:flex; align-items:center; justify-content:space-between; gap:var(--s-3); margin:0 } #lg-list>header h2 { margin:0 } #lg-follow { flex:none } #lg-follow[hidden] { display:none } #lg-follow .dot { width:8px; height:8px; margin:0; background:var(--text-muted); box-shadow:none } #lg-follow[aria-pressed=true] { color:var(--accent-bright); border-color:var(--accent-dim) } #lg-follow[aria-pressed=true] .dot { background:var(--accent-bright); animation:breathe 1.8s var(--ease-in-out) infinite } @keyframes breathe { 50% { box-shadow:0 0 0 5px color-mix(in srgb,var(--accent) 22%,transparent) } }
.box>.lf.lf { display:flex; flex-wrap:wrap; align-items:center; gap:var(--s-2) var(--s-3); margin:var(--s-4) 0 var(--s-3) } .lf.lf>:is(input,select) { margin:0 } .lf input[type=search] { flex:1 1 14rem; max-width:24rem } .lf select { flex:0 1 13rem } .lf input[type=text] { flex:0 0 6rem; width:6rem } .js .lf[action] button[type=submit] { display:none } .part .ic { width:13px; height:13px } .part:hover { text-decoration:none; border-color:var(--accent-bright) }
.lines { margin:0; padding:0; list-style:none; transition:opacity var(--dur-fast) } .wait .lines { opacity:.45 } .ln { position:relative; border-top:1px solid color-mix(in srgb,var(--border) 55%,transparent) } .dd { padding:var(--s-3) 0 var(--s-1); color:var(--text-dim); font-size:var(--fs-xs); font-weight:600 } .dd+.ln { border-top:0 }
.lh { display:grid; grid-template-columns:4.6rem 8.6rem minmax(0,1fr) auto; gap:0 var(--s-3); align-items:baseline; margin-inline:calc(-1*var(--s-2)); padding:6px var(--s-2); border-radius:var(--r-sm); color:var(--text-dim); font-size:var(--fs-xs); line-height:1.5 } .lh:hover { background:color-mix(in srgb,var(--surface-2) 60%,transparent); text-decoration:none } #lg-list[data-one] .lh { grid-template-columns:4.6rem minmax(0,1fr) auto }
.lh time,.nt { color:var(--text-muted); font-variant-numeric:tabular-nums } .ls { overflow:hidden; text-overflow:ellipsis; white-space:nowrap; color:var(--text); font-weight:600 } .lt { min-width:0; font-family:var(--font-mono); overflow-wrap:anywhere; display:-webkit-box; -webkit-box-orient:vertical; -webkit-line-clamp:2; overflow:hidden } .ln:is([data-l=bad],[data-l=warn],.open) .lt { color:var(--text) }
.lv { display:inline-block; width:8px; height:8px; margin-right:.75em; border-radius:2px; transform:rotate(45deg); background:var(--danger) } [data-l=warn] .lv { background:none; box-shadow:inset 0 0 0 2px var(--warning) } .lx { padding:.1em .7em; border-radius:var(--r-pill); background:var(--surface-2); color:var(--text-dim); white-space:nowrap } .lx time { color:inherit }
.ln.fresh { animation:arrive .7s var(--ease) both } @keyframes arrive { from { opacity:0; transform:translateY(-10px); background:color-mix(in srgb,var(--accent) 22%,transparent) } 60% { opacity:1; transform:none } } .older { margin-top:var(--s-3) } #lg-list>p.small { margin:var(--s-3) 0 0 }
.ow { display:grid; grid-template-rows:1fr } .ow.anim { transition:grid-template-rows .34s var(--ease) } .ow.shut { grid-template-rows:0fr } .ow>* { min-height:0; overflow:hidden }
.around { margin-inline:calc(-1*var(--s-2)); padding:0 var(--s-4); border-block:1px solid color-mix(in srgb,var(--accent-dim) 55%,transparent); background:color-mix(in srgb,var(--accent) 4%,var(--surface)); outline:0 } .around header { display:flex; align-items:center; gap:var(--s-3); padding:var(--s-3) 0 var(--s-2) } .around header span { flex:1; min-width:0; color:var(--text-dim); font-size:var(--fs-xs) } .around .st { width:36px; height:36px; min-height:0; padding:0; border-radius:var(--r-md) }
.around ol { margin:0; padding:0; list-style:none; font:400 var(--fs-xs)/1.55 var(--font-mono); color:var(--text-muted) } .around li { padding:3px var(--s-3); border-left:2px solid var(--border); overflow-wrap:anywhere; white-space:pre-wrap; max-height:24em; overflow-y:auto } .around .it { border-color:var(--accent-bright); background:color-mix(in srgb,var(--accent) 9%,transparent); color:var(--text) } .around p { display:flex; flex-wrap:wrap; gap:var(--s-1) var(--s-5); margin:0; padding:var(--s-3) 0 }
@media (max-width:980px) { #lg-strips .tl,#lg-strips .axis { grid-template-columns:minmax(0,1fr) auto } #lg-strips .tl { padding-block:var(--s-2) var(--s-3); row-gap:var(--s-1) } }
@media (max-width:720px) { .lh,#lg-list[data-one] .lh { grid-template-columns:auto minmax(0,1fr) auto; gap:2px var(--s-3); padding-block:9px } .lt { grid-column:1/-1; -webkit-line-clamp:3 } .lx { grid-area:1/3 } .lf>:is(input[type=search],select) { flex:1 1 100%; max-width:none } .around { padding-inline:var(--s-3) } .around .st { width:44px; height:44px } .around p a { padding-block:var(--s-2) } .pts small { white-space:normal } input[type=search] { min-height:44px; font-size:1rem } }
""")
_PAGES_JS_PARTS.append(r"""
/* ===== Logs ===== */
(function () {
if (!$("#lg-strips")) return;
H.classList.add("js");
var asked = 0, poll = 0, typing = 0, following = false, tries = 0, pull = null, at = null, told = null;
function strips() { return $("#lg-strips"); }
function T(i) { var s = strips().dataset; return +s.t0 + i * s.step; }
function many(n, w) { return n + " " + w + (n === 1 ? "" : "s"); }
function count() { var s = strips().dataset; return Math.round((s.t1 - s.t0) / s.step); }
function link(change, name) {              // the address of what is shown now, with something changed
  var u = new URL(location); u.hash = ""; if (name !== undefined) u.pathname = "/logs" + (name ? "/" + encodeURIComponent(name) : "");
  ["at", "n", "part", "sig", "s", "grep"].forEach(function (k) { u.searchParams.delete(k); });
  Object.keys(change).forEach(function (k) { if (change[k]) u.searchParams.set(k, change[k]); else u.searchParams.delete(k); });
  return u.pathname + u.search;
}
function short(a, b) { return when(new Date(a * 1000)) + " to " + clock(new Date(b * 1000)); }

/* ---- hours and days of this place, not UTC ---- */
function dress() {
  var s = strips(), span = parseFloat(s.style.getPropertyValue("--span")), every = {6: 3600, 24: 10800, 168: 86400}[span] || 10800, had = {};
  $$("a.tk", s).forEach(function (a) {
    var t = +a.dataset.t, off = -new Date(t * 1000).getTimezoneOffset() * 60; t = Math.floor((t + off) / every) * every - off; if (t < s.dataset.t0) t += Math.ceil((s.dataset.t0 - t) / every) * every;
    var x = (s.dataset.t1 - t) / 3600; a.style.setProperty("--x", x); a.classList.toggle("is", x > .05 * span && x < .965 * span && !had[t]); had[t] = 1; a.textContent = every === 86400 ? day(new Date(t * 1000)) : clock(new Date(t * 1000)); a.href = link({from: t, to: t + every});
  });
  room(s, span);
  $$(".track", s).forEach(function (t) { var c = $(".cur", t); if (!c) return; c.tabIndex = 0; c.setAttribute("role", "slider"); c.setAttribute("aria-valuemin", 0); c.setAttribute("aria-valuemax", count() - 1); point(t, count() - 1, true); });
  var list = $("#lg-list"), last = ""; list.toggleAttribute("data-one", !$(".ls", list) && !!$(".ln", list));
  $$(".dd", list).forEach(function (d) { d.remove(); });
  $$(".ln", list).forEach(function (l) { if (!l.dataset.near) return; var d = new Date(l.dataset.near * 1000).toDateString(); if (d !== last && (last || d !== new Date().toDateString())) l.insertAdjacentElement("beforebegin", make("li", "dd", d === new Date().toDateString() ? "Today" : new Date(l.dataset.near * 1000).toLocaleDateString([], {weekday: "long", day: "numeric", month: "long"}))); last = d; });
  $$("time[data-t]", list).forEach(function (t) { t.textContent = clock(new Date(t.dataset.t * 1000), !t.closest(".lx")); });
  var f = $("#lg-follow"); f.hidden = false; f.setAttribute("aria-pressed", following);
  localTimes($("#lg-answer")); $$(".sh time").forEach(function (t) { t.textContent = t.textContent.replace("today, ", ""); }); localTimes(s); localTimes(list); beams();
  $$(".part", list).forEach(function (a) { var t = $$("time", a), x = t.map(function (e) { return new Date(e.dateTime); }); if (x.length === 2 && x[0].toDateString() === x[1].toDateString()) t[1].textContent = clock(x[1]); });
}

/* ---- the moment under the pointer, through all strips ---- */
var beam, chip;
function beams() { beam = strips().querySelector(".tls").appendChild(make("i", "beam")); chip = beam.appendChild(make("b")); }
function data(track) { return track._v || (track._v = JSON.parse(track.closest(".tl").dataset.v).reduce(function (o, b) { o[b[0]] = b; return o; }, {})); }
function words(track, i) { var b = data(track)[i]; return b ? many(b[1], "line") + (b[3] ? ", " + many(b[3], "error") : "") + (b[2] ? ", " + many(b[2], "warning") : "") + (b[4] ? ", ended " + many(b[4], "time") : "") : "nothing written"; }
function point(track, i, quiet) { var c = $(".cur", track); track._i = i; c.setAttribute("aria-valuenow", i); c.setAttribute("aria-valuetext", short(T(i), T(i + 1)) + ": " + words(track, i)); if (!quiet) show(track, i); }
function show(track, i) {
  var s = strips(), r = track.getBoundingClientRect(), w = (r.width - 28) / count(), x = r.left + 14 + w * i, errors = 0, logs = 0, c = $(".cell", s) || make("i", "cell");
  beam.style.left = x + w / 2 - $(".tls", s).getBoundingClientRect().left + "px"; chip.textContent = when(new Date(T(i) * 1000)); s.classList.add("past");
  $$(".tl .track", s).forEach(function (t) { var b = data(t)[i]; if (b) { logs++; errors += b[3]; } });
  $(".asof", s).textContent = logs ? many(logs, "log") + (errors ? ", " + many(errors, "error") : "") : "nothing written";
  track.appendChild(c); c.style.left = 14 + w * i - 1 + "px"; c.style.width = w + 2 + "px";
  note({getBoundingClientRect: function () { return {left: x, width: w, top: r.top, bottom: r.bottom}; }}, words(track, i), $(".who b", track.closest(".tl")).textContent + ", " + short(T(i), T(i + 1)));
}
function ends(m) { note(m, m.getAttribute("aria-label"), short(+m.dataset.from, +m.dataset.to)); }
function gone() { at = null; strips().classList.remove("past"); $(".asof", strips()).textContent = ""; var c = $(".cell"); if (c) c.remove(); unnote(); }
function slot(track, x) { var r = track.getBoundingClientRect(); return Math.max(0, Math.min(count() - 1, Math.floor((x - r.left - 14) / (r.width - 28) * count()))); }
function part(a, b) { var s = strips(); s.classList.add("chosen"); s.style.setProperty("--a", (s.dataset.t1 - T(Math.min(a, b))) / 3600); s.style.setProperty("--b", (s.dataset.t1 - T(Math.max(a, b) + 1)) / 3600); }
D.addEventListener("pointermove", function (e) {
  if (pull) { var i = slot(pull.track, e.clientX); if (i !== pull.i || pull.far) { pull.far = true; pull.b = i; part(pull.i, i); strips().classList.add("pulling"); unnote(); chip.textContent = short(T(Math.min(pull.i, i)), T(Math.max(pull.i, i) + 1)); } return; }
  if (e.pointerType === "touch") return;
  var m = e.target.closest && e.target.closest("a.rs"); if (m) { if (at) gone(); return ends(m); }
  var t = e.target.closest && e.target.closest("#lg-strips .tl .track"); if (!t) { if (at) gone(); return; }
  var n = slot(t, e.clientX); if (at && at[0] === t && at[1] === n) return; at = [t, n]; show(t, n);
});
D.addEventListener("pointerdown", function (e) { var t = e.target.closest("#lg-strips .tl .track"); if (!t || e.button || e.target.closest(".rs")) return; pull = {track: t, i: slot(t, e.clientX), far: false, was: strips().getAttribute("style"), had: strips().classList.contains("chosen")}; pull.b = pull.i; });
D.addEventListener("pointerup", function () { if (!pull) return; var p = pull; pull = null; strips().classList.remove("pulling"); choose(p.track, p.i, p.b, p.far); });
function drop() { if (!pull) return; var s = strips(); s.setAttribute("style", pull.was); s.classList.toggle("chosen", pull.had); s.classList.remove("pulling"); pull = null; }
D.addEventListener("pointercancel", drop);
function choose(track, a, b, wide) {       // a part of the time; one bar alone also means its log
  part(a, b); unnote();
  go(link({from: T(Math.min(a, b)), to: T(Math.max(a, b) + 1)}, wide ? undefined : track.closest(".tl").dataset.k), true).then(function () { var l = $("#lg-list"); if (l.getBoundingClientRect().top > innerHeight * .6) l.scrollIntoView({block: "start", behavior: still() ? "auto" : "smooth"}); });
}
D.addEventListener("keydown", function (e) {
  if (e.key === "Escape") { if (pull) return drop(); var o = $("#lg-open"); if (o && o.contains(D.activeElement)) return shut(o.closest(".ln"), true); if (strips().classList.contains("chosen") && !e.target.closest("input")) go(link({from: 0, to: 0}), true); return; }
  var c = e.target.closest && e.target.closest("#lg-strips .cur"), t = c && c.parentNode; if (!t) return;
  var step = {ArrowLeft: -1, ArrowRight: 1, PageDown: -8, PageUp: 8}[e.key], i = t._i;
  if (e.key === "Enter" || e.key === " ") { e.preventDefault(); choose(t, t._a === undefined ? i : t._a, i, t._a !== undefined && t._a !== i); return; }
  if (e.key === "ArrowUp" || e.key === "ArrowDown") { e.preventDefault(); var all = $$(".tl .track", strips()).filter(function (x) { return x.checkVisibility ? x.checkVisibility() : true; }), to = all[all.indexOf(t) + (e.key === "ArrowUp" ? -1 : 1)]; if (to) { $(".cur", to).focus(); point(to, i); } return; }
  if (e.key === "Home") step = -i; if (e.key === "End") step = count() - 1 - i; if (!step) return;
  e.preventDefault(); var n = Math.max(0, Math.min(count() - 1, i + step)); if (e.shiftKey) { if (t._a === undefined) t._a = i; part(t._a, n); } else t._a = undefined; point(t, n);
});
D.addEventListener("pointerout", function (e) { if (e.target.closest && e.target.closest("a.rs") && e.pointerType !== "touch") unnote(); });
D.addEventListener("focusin", function (e) { if (e.target.matches && e.target.matches("a.rs:focus-visible")) ends(e.target); if (e.target.matches && e.target.matches("#lg-strips .cur:focus-visible")) show(e.target.parentNode, e.target.parentNode._i); });
D.addEventListener("focusout", function (e) { if (e.target.matches && e.target.matches("a.rs")) unnote(); if (e.target.matches && e.target.matches("#lg-strips .cur")) gone(); });

/* ---- the page again, and only what is new in it ---- */
function put(d, quiet) {
  var a = $("#lg-answer"), b = $("#lg-answer", d), s = strips(), t = $("#lg-strips", d), l = $("#lg-list"), m = $("#lg-list", d), sizes = {}, ids = {}, focus = D.activeElement;
  if (a._was === undefined || a._was !== b.innerHTML) { var w = b.innerHTML; b = D.importNode(b, true); b._was = w; a.replaceWith(b); } else a.dataset.sig = b.dataset.sig;
  if (!pull) {
    $$(".tl", s).forEach(function (r) { sizes[r.dataset.k] = +r.dataset.n; });
    t = D.importNode(t, true); if ($(".calm details", s) && $(".calm details", t)) $(".calm details", t).open = $(".calm details", s).open;
    if (quiet && !still()) $$(".tl", t).forEach(function (r) { if (+r.dataset.n > sizes[r.dataset.k]) r.classList.add("wrote"); });
    var k = focus && focus.closest && focus.matches("#lg-strips .cur") && focus.closest(".tl"), i = k && T(focus.parentNode._i), past = s.classList.contains("past"); at = null; s.replaceWith(t);
  }
  $$(".ln", l).forEach(function (x) { ids[x.dataset.id] = x; });
  m = D.importNode(m, true); var open = $(".ln.open", l), q = $("#lg-q", l), nq = $("#lg-q", m), typed = focus === q, from = typed && q.selectionStart, top, mark;
  if (quiet) { mark = $$(".ln", l).filter(function (x) { return x.getBoundingClientRect().bottom > 70; })[0]; if (mark && l.getBoundingClientRect().top < 40) top = mark.getBoundingClientRect().top; }
  if (typed) nq.value = q.value;
  if (quiet && open) { var same = $('.ln[data-id="' + CSS.escape(open.dataset.id) + '"]', m); if (same && !$(".around", same)) { same.classList.add("open"); same.appendChild(open.lastElementChild); } }
  l.replaceWith(m); dress();
  if (quiet && !still()) $$(".ln", m).forEach(function (x) { if (!ids[x.dataset.id]) x.classList.add("fresh"); });
  if (typed) { nq.focus({preventScroll: true}); try { nq.setSelectionRange(from, from); } catch (_) {} }
  if (k && !typed) { var row = D.getElementById(k.id); if (row) { $(".cur", row).focus({preventScroll: true}); i = Math.floor((i - t.dataset.t0) / t.dataset.step); if (past && i >= 0 && i < count()) point($(".track", row), i); else gone(); } }
  if (focus && focus.id === "lg-follow") $("#lg-follow").focus({preventScroll: true});
  if (top !== undefined) { var now = $('.ln[data-id="' + CSS.escape(mark.dataset.id) + '"]'); if (now) scrollBy(0, now.getBoundingClientRect().top - top); }
  var fold = $("#lg-files"), nf = $("#lg-files", d); if (fold && nf && !fold.open) { nf = D.importNode(nf, true); fold.replaceWith(nf); localTimes(nf); }
}
function piece(url, more) { var u = new URL(url, location); u.hash = ""; u.searchParams.set("part", "1"); if (more) u.searchParams.set("sig", more); return get(u.pathname + u.search); }
function out(r, url) { if (r && r.type === "opaqueredirect") location.reload(); else if (url) location.href = url; }
function go(url, push) {
  var mine = ++asked; $("#lg-list").classList.add("wait"); clearTimeout(poll);
  return piece(url).then(function (html) {
    if (mine !== asked) return; var u = new URL(url, location);
    if (push !== undefined) history[push ? "pushState" : "replaceState"](null, "", u.pathname + u.search); put(parse(html)); again();
    if (u.hash === "#lg-open" && $("#lg-open")) { $("#lg-open").scrollIntoView({block: "center", behavior: still() ? "auto" : "smooth"}); $("#lg-open").focus({preventScroll: true}); }
  }).catch(function (r) { if (mine === asked) out(r, url); });
}
addEventListener("popstate", function () { go(location.href); });
function again() {                         // follow, and the logs that there was no time for
  clearTimeout(poll); var rest = +strips().dataset.rest && tries < 12; if (!following && !rest) return;
  poll = setTimeout(function () {
    if (D.hidden || pull) return again(); if (rest) tries++; var mine = asked;
    piece(location.href, rest ? "" : $("#lg-answer").dataset.sig).then(function (html) { if (mine === asked && html) put(parse(html), true); again(); }).catch(function (r) { if (r && r.type === "opaqueredirect") return location.reload(); poll = setTimeout(again, 6000); });
  }, rest ? 300 : 2500);
}

/* ---- a line opens with its neighbours ---- */
function shut(line, back) { var o = $(".ow", line) || $(".around", line); line.classList.remove("open"); if (!o) return; if (o.classList.contains("ow")) { o.classList.add("anim"); void o.offsetHeight; o.classList.add("shut"); } setTimeout(function () { o.remove(); }, still() || !o.classList.contains("ow") ? 0 : 340); if (back) $(".lh", line).focus({preventScroll: true}); history.replaceState(null, "", link({})); }
function open(line, focus) {
  $$(".ln.open").forEach(function (x) { shut(x); }); line.classList.add("open"); var u = new URL($(".lh", line).href); u.searchParams.set("part", "around"); u.hash = "";
  get(u.pathname + u.search).then(function (html) {
    if (!line.classList.contains("open")) return; var w = make("div", "ow shut"); w.appendChild(D.importNode(parse(html).body.firstElementChild, true)); line.appendChild(w); localTimes(w); void w.offsetHeight; w.classList.add("anim"); w.classList.remove("shut");
    history.replaceState(null, "", link({at: line.dataset.id})); if (focus) $("#lg-open").focus({preventScroll: true});
    setTimeout(function () { var r = w.getBoundingClientRect(); if (r.bottom > innerHeight - 20) w.scrollIntoView({block: "nearest", behavior: still() ? "auto" : "smooth"}); }, still() ? 0 : 360);
  }).catch(function (r) { out(r, $(".lh", line).href); });
}
D.addEventListener("click", function (e) {
  if (e.ctrlKey || e.metaKey || e.shiftKey || e.button) return;
  var f = e.target.closest("#lg-follow"); if (f) { following = !following; f.setAttribute("aria-pressed", following); again(); return; }
  var a = e.target.closest(":is(#lg-answer,#lg-strips,#lg-list) a"); if (!a || a.origin !== location.origin || !/^\/logs(\/|$)/.test(a.pathname) || /[?&]plain=/.test(a.search)) return;
  e.preventDefault(); var line = a.closest(".ln");
  if (a.matches(".rs") && e.pointerType === "touch" && told !== a) { told = a; return ends(a); }           // the first tap says what it is, the second one shows the lines
  if (a.matches(".lh")) { if (String(getSelection())) return; if (line.classList.contains("open")) shut(line); else open(line, e.detail === 0); }
  else if (a.matches(".shutb") && line) shut(line, true);
  else if (a.matches(".older")) go(a.href, false); else go(a.href, true);
});
function ask(push) { var f = $(".lf"); return go(link({q: $("#lg-q").value.trim()}, $("#lg-s").value), push); }
D.addEventListener("input", function (e) { if (e.target.id !== "lg-q") return; clearTimeout(typing); typing = setTimeout(function () { ask(false); }, 350); });
D.addEventListener("change", function (e) { if (e.target.id === "lg-s") ask(true); });
D.addEventListener("submit", function (e) { if (!e.target.matches("form.lf[action]")) return; e.preventDefault(); clearTimeout(typing); ask(true); });

$("#lg-answer")._was = undefined; dress(); again();
var wide = 0; addEventListener("resize", function () { clearTimeout(wide); wide = setTimeout(function () { room(strips(), parseFloat(strips().style.getPropertyValue("--span"))); }, 150); });
if (location.hash === "#lg-open" && $("#lg-open")) $("#lg-open").scrollIntoView({block: "center"});
var first = true; try { first = !sessionStorage.lg; sessionStorage.lg = 1; } catch (_) {}
if (first && !still()) { var box = strips(); box.classList.add("begin"); setTimeout(function () { box.classList.remove("begin"); }, 1400); }
})();
""")


# ---------- app catalog (in-panel module manager) ----------
# Both answer at files.<domain>, so their installers refuse to run while the other one is switched on.
_ONE_OF = {"dufs": "filebrowser", "filebrowser": "dufs"}


def _catalog_card(key, csrf):
    _label, var, _script = APP_CATALOG[key]
    service = {"tailscale": "tailscaled"}.get(key, key)
    name, icon, sub, _kind, about = SERVICES[service]
    on = _switch(var) == "true"
    waiting = on and service not in _STATIC_APPS and _never_started(service)
    crashing = on and _degraded_marker(service)
    cls, word = (("", "off") if not on else (" warn", "not started yet") if waiting else
                 (" down", "keeps crashing") if crashing else (" ok", "on"))
    state = f'<span class="pill{cls}" title="{e(var)} in the .env file">{word}</span>'
    adr = _host_link(f"{sub}.{DOMAIN}") if sub and on and not waiting else e(f"{sub}.{DOMAIN}") if sub else (
        '<a href="/sites">your sites</a>' if key == "sites" and on else "<i>no public address</i>")
    rival = _ONE_OF.get(key)
    fine = ""
    if key == "audiobookshelf" and not on:
        fine = "<p class=fine>Is built on the phone, which takes 15 to 40 minutes or more.</p>"
    if waiting:
        fine = '<p class=fine>Still installing, or its installer failed: <a href="/logs/adminweb-async">read the log</a>.</p>'
    if not on and rival and _switch(APP_CATALOG[rival][1]) == "true":
        name2 = e(SERVICES[rival][0])
        ask, fine = "", f"<p class=fine>{name2} uses the same address, and only one of the two can be on.</p>"
    else:
        do = "Install again" if on else "Install"
        ask = f"""<details class=ask name=ask><summary class="btn small" aria-label="{do} {e(name)}"><span class=go>{do}</span>{_ico("cross", "x")}</summary>
<form method=post action=/catalog/install><input type=hidden name=_csrf value="{e(csrf)}"><input type=hidden name=module value="{e(key)}">
<input type=password name=password placeholder="Admin password" aria-label="Admin password, to install {e(name)}" autocomplete=current-password required>
<button class="small primary" type=submit>{do}</button></form></details>"""
    return f"""<li class="app glass settle" id="app-{e(key)}"><div class=hd><span class="chip big">{_ico(icon)}</span>
<div><h3>{e(name)}</h3><span class=adr>{adr}</span></div>{state}</div>
<p>{e(about)}</p>{fine}
<div class=end>{ask}</div></li>"""


@app.route("/catalog")
@login_required
def catalog():
    if not ENABLE.get("app-catalog"):
        abort(404)
    csrf = new_csrf()
    on = [k for k, (_l, var, _s) in APP_CATALOG.items() if _switch(var) == "true"]
    off = [k for k in APP_CATALOG if k not in on]

    def cluster(keys, title, note):
        return (f'<h2 class=cluster>{title}<small>{_n(len(keys), "app")}, {note}</small></h2>'
                f'<ul class=apps>{"".join(_catalog_card(k, csrf) for k in keys)}</ul>') if keys else ""
    body = f"""
<header class=phead><h1>Apps</h1>
<p class=lede>An install keeps going if you close this page: <a href="/logs/adminweb-async">read the install log</a>.
When the log says that it is done, restart the <strong>web server</strong> (caddy) on the <a href="/">dashboard</a>.
Until then the new address shows an empty page.</p></header>
{cluster(off, "Not installed", "installing asks for your admin password")}
{cluster(on, "On your server", "installing again is safe")}
<p class=small style="margin-top:var(--s-6)">To switch an app off, set its <code>ENABLE_…</code> line in <code>.env</code> to <code>false</code> and run
<code>scripts/start-stack.sh --restart</code> in Termux. That, and deleting its data, can't be done from the web on purpose.</p>"""
    return render(f"apps — {BRAND} admin", body)


@app.route("/catalog/install", methods=["POST"])
@login_required
def catalog_install():
    if not ENABLE.get("app-catalog"):
        abort(404)
    if not csrf_ok():
        abort(403)
    # The module key is ONLY ever validated against the fixed in-code allowlist
    # (APP_CATALOG) — it never reaches a command line. An unknown key is a hard 400.
    module = (request.form.get("module") or "").strip()
    if module not in APP_CATALOG:
        abort(400, description="unknown module")
    # Password re-auth (danger-confirm): a catalog install runs a script + edits .env,
    # so require the admin password again even within an authenticated session.
    pw = request.form.get("password", "")
    if not pw or not confirm_password(pw):
        log_audit("catalog-install", module=module, ok=False, reason="bad-password")
        flash_msg("admin password incorrect — install not started", "err")
        return redirect(url_for("catalog"))
    label, var, _script = APP_CATALOG[module]
    # 1) persist the ENABLE_ flag (atomic, 0600; env_set restricts the key to ENABLE_*).
    wrote = env_set(var, True)
    # 2) run the installer DETACHED via the derived, allowlisted SCRIPTS_OK key
    #    (install-<module>) — run_script_detached only ever runs an allowlisted key.
    ok2, _logname = run_script_detached(f"install-{module}")
    log_audit("catalog-install", module=module, enable_written=wrote, started=ok2)
    if ok2:
        flash_msg(
            f"installing {label} (detached) — watch the install log at "
            f"/logs/adminweb-async (secrets redacted). "
            f"{'Enabled in .env. ' if wrote else 'WARNING: could not write the .env flag — set it manually. '}"
            f"The health page shows it as not started until the installer has started it.",
            "ok" if wrote else "warn")
    else:
        flash_msg(f"could not start the {label} installer (see /logs/adminweb-async)", "err")
    return redirect(url_for("catalog"))


# ---------- Pocket Pages (Sites) — deploy/rollback/delete/QR/health ----------
# SPEC-SITES-PANEL.md is the authoritative design; this comment only orients
# you. Every route below opens with the same ENABLE.get("sites") gate /dav
# uses for radicale. The pipeline itself (scripts/sites/*.sh + lib-sites.sh)
# is SPEC-SITES-PIPELINE.md's M1 — already shipped, unmodified by this panel.

# §7/AD-2 — name validation MUST equal scripts/sites/lib-sites.sh's SUB_RE and
# scripts/sites/reserved-subs.sh's RESERVED_SUBS (duplication contract; tests/
# asserts parity — SPEC-SITES-PANEL §17: change one, change both).
SITE_SUB_RE = re.compile(r"^[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?$")
SITE_RESERVED = frozenset(
    "chat admin files music books audiobooks read dav wiki vault links share rss notes "
    "tasks search tools status stickers webmail ai mcp git dns "
    "www mail mta smtp imap pop autoconfig autodiscover matrix sites api cdn ns1 ns2 preview".split()
)
# Same shape as the pipeline's RELEASE_ID_RE (lib-sites.sh:49): {4,6} tolerates
# both HHMM and the HHMMSS form new_job_id()/new_release_id() actually mint —
# the panel must accept pipeline-minted ids everywhere a job/release id appears.
_SITE_JOB_RE = re.compile(r"^[0-9]{8}T[0-9]{4,6}Z-[0-9a-f]{4}$")

# Git-push-to-deploy payload validation (SPEC-DIFFERENTIATORS §6.4) — mirrors
# webhook-stage.sh's OWNER_REPO_RE/SHA_RE exactly. This route only regex-gates
# repository.full_name; webhook-stage.sh is what re-validates it with
# realpath-containment + existence under the Forgejo repos root — a second,
# independent layer, same three-layer discipline as validate_release_id().
_WEBHOOK_OWNER_REPO_RE = re.compile(
    # The lookaheads reject an all-dots segment ("." / ".." / "...") on either
    # side — "../.." is inside the plain char class and would otherwise pass
    # this first layer and lean entirely on webhook-stage.sh's realpath
    # containment (which does catch it; this just refuses it one layer sooner,
    # and no real Forgejo owner/repo is ever named only-dots).
    r"^(?!\.+/)[A-Za-z0-9._-]{1,100}/(?!\.+$)[A-Za-z0-9._-]{1,100}$")
_WEBHOOK_SHA_RE = re.compile(r"^[0-9a-f]{40}$")

# AD-4 — hardcoded, NEVER taken from request data. The two Sites scripts the
# panel launches with a dynamic argv tail: SITES_DEPLOY_SCRIPT via
# run_script_detached_argv (deploy, §8), SITES_ROLLBACK_SCRIPT via
# run_script_argv (rollback, §11). SITES_DELETE_SCRIPT is a third, used ONLY by
# run_script_argv — delete is fast (unlink a dir tree + rewrite the registry,
# no build), so it runs synchronously, never through the detached helper
# (§12/AD-6).
SITES_DEPLOY_SCRIPT   = "sites/site-deploy.sh"
SITES_ROLLBACK_SCRIPT = "sites/site-rollback.sh"
SITES_DELETE_SCRIPT   = "sites/site-delete.sh"
# Git-push-to-deploy (SPEC-DIFFERENTIATORS §6.4) — used ONLY by
# run_script_argv, both synchronously: staging is a bounded, quick
# subprocess (git archive under a timeout) and secret mint/rotate is a
# handful of filesystem ops, neither warrants the detached-launch machinery.
SITES_WEBHOOK_STAGE_SCRIPT  = "sites/webhook-stage.sh"
SITES_WEBHOOK_SECRET_SCRIPT = "sites/site-webhook-secret.sh"


def csrf_ok_header():
    """Double-submit CSRF check for the one route that can't carry a form field —
    POST /sites/upload's body IS the raw zip stream, so CSRF rides a header
    instead (AD-3). Every other Sites POST uses the standard csrf_ok() field."""
    tok = request.headers.get("X-CSRF-Token", "")
    return bool(tok) and hmac.compare_digest(tok, session.get("csrf", ""))


def json_response(obj, status=200):
    r = make_response(json.dumps(obj), status)
    r.headers["Content-Type"] = "application/json"
    return r


def run_script_argv(base_script, extra_argv, timeout=60):
    """run_script(), but takes an explicit script path + a server-validated argv
    tail instead of a SCRIPTS_OK key — used by rollback (§11), delete (§12),
    and the git-push-to-deploy webhook receiver's synchronous staging step +
    its secret mint/rotate action (SPEC-DIFFERENTIATORS §6.4), all with argv
    the caller already validated (name regex + existence checked against the
    registry, or webhook-stage.sh's own regex/containment/existence checks).
    Same (rc, out) shape as run_script(); always synchronous — AD-4's detached
    counterpart is run_script_detached_argv, below, for the one caller
    (deploy) that must survive past the request."""
    cmd = ["bash", os.path.join(SCRIPTS, base_script)] + list(extra_argv)
    try:
        p = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
        return p.returncode, p.stdout + p.stderr
    except subprocess.TimeoutExpired:
        return -1, f"timed out after {timeout}s"
    except Exception as ex:
        return -2, str(ex)


def run_script_detached_argv(base_script, extra_argv, logname):
    """run_script_detached(), but appends a caller-supplied argv tail instead of
    a fixed SCRIPTS_OK entry (AD-4) — deploy needs a per-request staged path +
    job id, which SCRIPTS_OK's fixed-argv contract can't carry. Every element of
    extra_argv MUST already be server-validated/allocated by the CALLER (name
    regex + reserved-list checked; staged path/job id are ours) — this helper
    interprets nothing, it just launches. base_script is always one of the
    module-level constants above, never request.* directly."""
    cmd = ["bash", os.path.join(SCRIPTS, base_script)] + list(extra_argv)
    try:
        with _async_log(base_script) as lf:
            subprocess.Popen(cmd, stdin=subprocess.DEVNULL, stdout=lf, stderr=lf,
                              start_new_session=True, close_fds=True)
        return True, logname
    except Exception:
        return False, logname


def _read_sites_registry():
    """Direct file read of .registry.json (AD-2) — no subprocess, no proot
    round-trip. A missing/corrupt registry degrades to an empty site list
    rather than raising; the 'rebuild registry' button (site-list.sh
    --rebuild) is the self-healing escape hatch when the panel and the tree
    disagree."""
    try:
        with open(SITES_REGISTRY) as f:
            reg = json.load(f)
        sites = reg["sites"]
        assert isinstance(sites, dict)
    except Exception:
        reg = {"version": 1, "sites": {}}
        sites = reg["sites"]
    # Online is what `current` points to. If Android killed a run between that and the list, the list is behind.
    for name in filter(SITE_SUB_RE.fullmatch, _listdir(SITES_ROOT)):
        try:
            on = os.path.basename(os.readlink(os.path.join(SITES_ROOT, name, "current")))
        except OSError:
            continue
        s = sites.get(name) if isinstance(sites.get(name), dict) else {}
        if s.get("active_release") != on:
            sites[name] = {**s, "active_release": on, "releases": sorted(d for d in _listdir(os.path.join(SITES_ROOT, name, "releases")) if ".tmp" not in d)}
    return reg


def _route_collision(name):
    """True if <name> is already claimed by a BYO proxy route — mirrors
    lib-sites.sh's validate_site_name() §7 check. byo-<name>.caddy is the
    filename proxy-routes.sh:206 actually writes; route-<name>.caddy never
    existed but stays checked as a belt against a future rename. Skipped
    (False) when the userland doesn't exist at all — never a false pass on a
    real phone, only inapplicable off-phone."""
    if not os.path.isdir(DEBIAN_ROOTFS):
        return False
    apps_dir = os.path.join(DEBIAN_ROOTFS, "etc/caddy/apps")
    return (os.path.exists(os.path.join(apps_dir, f"byo-{name}.caddy")) or
            os.path.exists(os.path.join(apps_dir, f"route-{name}.caddy")))


def _site_updated_ago(ts_iso):
    """A registry 'updated' timestamp (%Y-%m-%dT%H:%M:%SZ) -> a human 'N ago'
    string. calendar.timegm (not time.mktime) reads the parsed fields as UTC
    regardless of the process TZ setting. Never raises — falls back to the raw
    string on any parse failure, since a page render must survive a
    hand-edited or half-written registry value."""
    try:
        t = calendar.timegm(time.strptime(ts_iso, "%Y-%m-%dT%H:%M:%SZ"))
        secs = max(0, int(time.time() - t))
        return f"{human_seconds(secs)} ago" if secs >= 60 else "just now"
    except Exception:
        return ts_iso or "?"


def _site_release_created(release_id):
    """Parse the UTC timestamp out of a self-describing release id
    (<UTC-ts>-<4hex>, e.g. '20260717T120003Z-a1b2') into a readable string —
    SPEC-SITES-PANEL §6: 'no extra registry field needed'. Falls back to the
    raw id on any parse failure."""
    try:
        ts = release_id.split("-", 1)[0]
        return time.strftime("%Y-%m-%d %H:%M:%S UTC", time.strptime(ts, "%Y%m%dT%H%M%SZ"))
    except Exception:
        return release_id


# -- what the page Sites shows --
_SITE_TREES = {}                # (site, version, the one before) -> what changed; a version never changes
_SITE_VISITS = {}               # zone -> (when, visits per day)
_SITE_VISITS_LOCK = threading.Lock()
SITES_VISITS_BYTES = 8 * 1024 * 1024        # of the web server's log for the visits per day
SITES_LOOK_S = 2.0              # for that, and for comparing two versions


def _release_ts(rel):
    """The moment a version was made, from its name, or None."""
    m = re.match(r"(\d{8}T(\d{4}|\d{6}))Z-", rel)
    try:
        return calendar.timegm(time.strptime(m[1], "%Y%m%dT%H%M%S" if len(m[2]) == 6 else "%Y%m%dT%H%M")) if m else None
    except ValueError:
        return None


def _release_made(name, rel):
    """When the folder of a version was made: for two versions of the same second, as in scripts/sites/lib-sites.sh."""
    try:
        return os.stat(os.path.join(SITES_ROOT, name, "releases", rel)).st_mtime if _SITE_JOB_RE.fullmatch(rel) else 0
    except OSError:
        return 0


def _sites_known():
    """The registry in the shape the page needs. What doesn't look like a site is left out."""
    reg, out = _read_sites_registry(), []
    some = reg.get("sites") if isinstance(reg, dict) else None
    for name, s in sorted(some.items()) if isinstance(some, dict) else ():
        if not SITE_SUB_RE.fullmatch(name) or not isinstance(s, dict):
            continue
        url = str(s.get("url") or "")
        active = str(s.get("active_release") or "")
        versions = [{"id": r, "ts": _release_ts(r), "on": r == active} for r in map(str, s["releases"] if isinstance(s.get("releases"), list) else []) if _release_ts(r)]
        out.append({"name": name, "url": url if re.fullmatch(r"https://[a-z0-9.:-]+/?", url) else f"https://{name}.{DOMAIN}", "active": active, "versions": sorted(versions, key=lambda v: (-v["ts"], -_release_made(name, v["id"]))),
                    "build": str(s.get("build") or "none"), "bytes": s["bytes"] if isinstance(s.get("bytes"), int) else 0})
    return out


def _site_jobs():
    """{site: its newest job}, from the state files of the last days."""
    out, first = {}, {}
    for fn in sorted((f for f in _listdir(STATE) if f.startswith("site-job-") and f.endswith(".json")), reverse=True)[:200]:
        ident = fn[9:-5]
        try:
            with open(os.path.join(STATE, fn)) as f:
                j = json.load(f)
        except (OSError, ValueError):
            continue
        if not (isinstance(j, dict) and _SITE_JOB_RE.fullmatch(ident) and SITE_SUB_RE.fullmatch(str(j.get("site")))):
            continue
        order = (ident[:16], j["began"] if isinstance(j.get("began"), int) else 0)      # two of the same second
        if j["site"] not in out or order > first[j["site"]]:
            out[j["site"]], first[j["site"]] = _site_job(ident, j), order
    return out


def _site_job(ident, j=None):
    """One job in the words of the page. A job that says "running" without a program is one that Android or a restart ended."""
    if j is None:
        try:
            with open(os.path.join(STATE, f"site-job-{ident}.json")) as f:
                j = json.load(f)
            assert isinstance(j, dict)
        except (OSError, ValueError, AssertionError):       # not begun yet, or it ended before it could write this file
            j = {"state": "running", "started": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(_release_ts(ident) or 0))}
    state = j.get("state") if j.get("state") in ("running", "done", "failed") else "failed"
    site = str(j.get("site") or "")
    age = _age(j.get("started"))
    if state == "running" and age is not None and age > 10 and not _proc_alive(rf"site-(deploy|rollback|delete)\.sh {re.escape(site)}( |$)" if site else rf"--job {ident}( |$)")[0]:
        state = "stopped"
    text = _LOG_CONTROL.sub(" ", _LOG_ANSI.sub("", _tail(os.path.join(LOGS, f"site-deploy-{ident}.log"), 1 << 16)).replace("\r", ""))
    said = lambda *some: any(s in text for s in some)  # noqa: E731
    steps = [("Unpacked", said("] build: ")), ("Built", said("sanity check passed")), ("Checked", said("sanity check passed")), ("Online", said("(site is live)")), ("Old versions tidied up", said("deploy done"))]
    if not said("build: hugo", "build: node"):
        del steps[1]
    view, now = [], True
    for word, done in steps:
        done = done or state == "done"
        view.append({"word": word, "state": "ok" if done else {"running": "run", "done": "ok"}.get(state, "bad") if now else "wait"})
        now = now and done
    error = str(j.get("error") or "")
    error = ("There is no index.html at the top of the zip file. Pack the content of the folder, not the folder itself" if "has no index.html" in error else
             "The zip file is damaged, too large when unpacked, or something in it isn't safe. The log says what" if "zip extraction failed" in error else error)
    return {"id": ident, "site": site, "kind": str(j.get("kind") or "deploy"), "state": state, "error": redact_secrets(_LOG_CONTROL.sub(" ", error))[:300], "started": str(j.get("started") or ""),
            "ended": str(j.get("ended") or ""), "release": str(j.get("release") or ""), "steps": view if j.get("kind", "deploy") == "deploy" else [], "seconds": int(age or 0), "text": text}


def _site_job_html(job):
    if not job:
        return '<div id=st-job data-state="" hidden></div>'
    run, online = job["state"] == "running", "online all the same" in job["error"]
    what = {"rollback": "Going back", "delete": "Deleting"}.get(job["kind"], "Publishing")
    word = {"running": what + (f' {job["site"]}' if job["site"] else ""), "done": f'{job["site"]} {"was deleted" if job["kind"] == "delete" else "is online"}', "failed": f'{job["site"]} was not published' if job["kind"] == "deploy" else f'{job["site"]}: {"deleting" if job["kind"] == "delete" else "going back"} did not work', "stopped": f'{job["site"] or "The new version"}: cut off before the end'}[job["state"]]
    cls = {"running": "", "done": "ok", "failed": "down", "stopped": "warn"}[job["state"]]
    steps = "".join(f'<li data-s={s["state"]}><i class=sm></i>{e(s["word"])}</li>' for s in job["steps"])
    when = f'<span class=jt data-from="{e(job["started"])}">{human_seconds(job["seconds"])}</span>' if run else _when(job["ended"] or job["started"]) or "ended"
    more = (f'<p class="small err">{e(job["error"])}{"" if job["error"].endswith(".") else "."}</p>{"" if online else "<p class=small>Nothing that was online has changed.</p>"}' if job["state"] == "failed" else
            "<p class=small>Android or a restart ended it. Look below which version is online, and publish it again if it isn't the new one.</p>" if job["state"] == "stopped" else "")
    log = redact_secrets("\n".join(job["text"].strip().splitlines()[-40:])[-6000:])
    return (f'<div id=st-job class=jobbox data-state={job["state"]} data-job="{e(job["id"])}" data-site="{e(job["site"])}"><header><b class=jw>{e(word)}</b><span class="pill {cls}">{when}</span><ol>{steps}</ol></header>{more}'
            f'<details class=jlog{" open" if job["state"] == "failed" else ""}><summary>What it wrote</summary><pre tabindex=0>{e(log) or "nothing yet"}</pre></details>'
            + (f'<noscript><meta http-equiv=refresh content="5;url=/sites?job={e(job["id"])}"></noscript>' if run else "") + "</div>")


def _site_visits(zone):
    """{"days": {site: {day: [requests, visitors]}}, "since": the first moment it knows about}. A day begins at midnight of
    the browser (zone: minutes to add to UTC). Read from the end of the web server's log, with a limit for bytes and time."""
    if not ENABLE.get("sites-analytics"):
        return None
    with _SITE_VISITS_LOCK:
        had = _SITE_VISITS.get(zone)
        if had and time.time() - had[0] < 60:
            return had[1]
        try:
            found = _analytics_mod().daily(LOGS, DOMAIN, SITES_ANALYTICS_RETENTION_DAYS, zone * 60, SITES_VISITS_BYTES, time.monotonic() + SITES_LOOK_S)
        except Exception:
            log_audit("sites-analytics", ok=False, reason="daily-failed")
            return None
        if len(_SITE_VISITS) > 8:
            _SITE_VISITS.clear()
        _SITE_VISITS[zone] = time.time(), found
        return found


def _site_change(name, new, old):
    """What is different in version `new` from version `old`: names of files that came, went and changed."""
    if (name, new, old) in _SITE_TREES:
        return _SITE_TREES[name, new, old]
    until = time.monotonic() + SITES_LOOK_S

    def tree(rel):
        top, out = os.path.join(SITES_ROOT, name, "releases", rel), {}
        for d, _, files in os.walk(top):
            for fn in files:
                p = os.path.join(d, fn)
                try:
                    st = os.lstat(p)
                except OSError:
                    continue
                out[os.path.relpath(p, top)] = (st.st_size, st.st_ino, p)
            if len(out) > 5000 or time.monotonic() > until:
                return out, False
        return out, True
    if not all(_SITE_JOB_RE.fullmatch(r) for r in (new, old or new)):
        return None
    now, whole = tree(new)
    if not now:
        return None
    was, all_ = tree(old) if old else ({}, True)
    out = {"files": len(now), "size": sum(v[0] for v in now.values()), "whole": whole and all_, "first": not old, "new": sorted(set(now) - set(was)), "gone": sorted(set(was) - set(now)), "changed": [], "unsure": 0}
    left = 24 << 20
    for p in sorted(set(now) & set(was)):
        a, b = now[p], was[p]
        if a[1] == b[1]:                                    # the same file: site-deploy.sh links what didn't change
            continue
        if a[0] != b[0]:
            out["changed"].append(p)
        elif a[0] > left or time.monotonic() > until:
            out["unsure"] += 1
        else:
            left -= a[0]
            try:
                same = filecmp.cmp(a[2], b[2], shallow=False)
            except OSError:
                out["unsure"] += 1
                continue
            if not same:
                out["changed"].append(p)
    if out["whole"] and not out["unsure"]:
        if len(_SITE_TREES) > 60:
            _SITE_TREES.clear()
        _SITE_TREES[name, new, old] = out
    return out


def _site_answer(sites, probes, jobs):
    """"Are your pages online?" as (state, answer, what it rests on, points). probes: None while nobody has asked them."""
    points, mode = [], panic_mode()
    row = lambda n: f'<a href="/sites?site={e(n)}#st-more">{e(n)}</a>'  # noqa: E731
    for s in sites:
        j = jobs.get(s["name"])
        if j and j["state"] in ("failed", "stopped") and j["kind"] == "deploy":
            why = e(j["error"]) if j["state"] == "failed" else "Android or a restart ended it"
            points.append(("warn", f'{row(s["name"])}: the last new version was not published, {_when(j["ended"] or j["started"]) or "lately"}. {why}{"" if why.endswith(".") else "."}{"" if j["state"] == "stopped" or "online all the same" in why else " The one before is still online."}'))
    if not sites:
        return "no", "Nothing is published yet.", "A site is a zip file with an index.html. You drop it here, and it gets an address of its own.", []
    if mode == "hard":
        return "warn", "No.", 'Everything is stopped on purpose. It stays that way until you <a href="/confirm/end-panic">end the emergency stop</a>.', points
    if probes is None:
        return "ask", "Asking them…", "", points
    bad = [(s["name"], probes[s["name"]]) for s in sites if s["name"] in probes and not probes[s["name"]].get("ok")]
    fine = len([s for s in sites if s["name"] in probes]) - len(bad)
    for name, p in bad[:6]:
        code = p.get("code") or 0
        say = (e(p["error"]) + "." if p.get("error") and code else f"the web server doesn't answer: {e(p.get('error') or 'no reason given')}." if not code else
               "there is no page at its address (404). Go back to a version that worked, or publish it again." if code == 404 else f"it answers with {code} instead of a page.")
        points.insert(0, ("down", f"{row(name)}: {say}"))
    if len(bad) > 6:
        points.insert(6, ("down", f"and {len(bad) - 6} more."))
    if len(sites) > _SITE_HEALTH_MAX:
        points.append(("no", f"Only the first {_SITE_HEALTH_MAX} were asked."))
    up, words = tunnel_status()
    if bad:
        return "down", "No." if not fine else f"Not all: {fine} of {fine + len(bad)}.", "Each one was asked just now, on this phone.", points
    if not up:
        why = "was stopped on purpose" if mode == "soft" else f"is {e(words)}"
        return ("warn" if mode == "soft" or "doesn't say" in words else "down"), "Not from outside." if "doesn't say" not in words else "Probably.", f"They answer on this phone. The tunnel {why}.", points
    return "ok", "Yes." if len(sites) == 1 else f"Yes, all {fine}.", "Asked just now on this phone, and the tunnel to Cloudflare is connected. Nobody has looked from outside.", points


def _site_row_html(s, probes, visits, job, chosen, days, zone):
    now, name = time.time(), s["name"]
    hours = lambda ts: (now - ts) / 3600  # noqa: E731
    out, week = "", None
    if visits is not None:
        mine = visits["days"].get(name, {})
        top = max([v[1] for d in visits["days"].values() for v in d.values()] or [1])
        today = int((now + zone * 60) // 86400)
        week = sum(v[1] for d, v in mine.items() if d > today - 7)
        if visits["since"] is None or hours(visits["since"]) > 0:
            since = visits["since"] or now
            out += f'<span class=unread style="--x:{hours(since):.2f}"></span>'
        for d, (n, who) in sorted(mine.items()):
            x = hours(d * 86400 - zone * 60)
            out += f'<i class=vb style="--x:{x:.2f};--w:{min(24, x):.2f};--h:{max(.1, math.sqrt(who / top)):.3f}" data-d={d * 86400 - zone * 60} data-w="{_n(who, "visitor")}" data-m="{_n(n, "request")}"></i>'
    vs = s["versions"]
    for newer, older in zip(vs, vs[1:]):
        out += f'<i class=seg style="--x:{hours(older["ts"]):.2f};--w:{hours(older["ts"]) - hours(newer["ts"]):.2f}"></i>'
    if vs:
        out += f'<i class="seg tail" style="--x:{hours(vs[0]["ts"]):.2f};--w:{hours(vs[0]["ts"]):.2f}"></i>'
        early = [v for v in vs if hours(v["ts"]) > days * 24]
        out += f'<a class=early href="/sites?days=3650#w-{e(name)}"{"" if early else " hidden"}>{_ico("chevron")}{len(early)} older</a>'
    for v in reversed(vs):
        word = "online now" if v["on"] else "an older version"
        out += (f'<a class="bp{" on" if chosen == (name, v["id"]) else ""}{" out" if hours(v["ts"]) > days * 24 else ""}{"" if v["on"] else " go"}" data-s="{"ok" if v["on"] else ""}" data-v="{e(v["id"])}" data-t={v["ts"]} data-w="{word}" style="--x:{hours(v["ts"]):.2f}" '
                f'href="/sites?site={e(name)}&amp;v={e(v["id"])}#st-more" aria-label="{e(name)}, version of {time.strftime("%Y-%m-%d %H:%M", time.gmtime(v["ts"]))} UTC, {word}">{_ico("check") if v["on"] else ""}</a>')
    p = (probes or {}).get(name)
    state, says = ("run", "asking…") if probes is None else ("", "not asked") if p is None else ("ok", f"answers in {p['latency_ms']} ms") if p.get("ok") else ("down", f"answers with {p['code']}" if p.get("code") and not p.get("error") else "doesn't answer")
    if state == "down" and panic_mode() == "hard":
        state, says = "", "stopped on purpose"
    if job and job["state"] == "running":
        state, says = "run", "is being published"
    small = "" if week is None else f"{_n(week, 'visitor')} in 7 days"
    return (f'<li class="tl{" live" if job and job["state"] == "running" else ""}" id="w-{e(name)}" data-k="{e(name)}" data-b="{state}"><a class=who href="/sites?site={e(name)}#st-more">{_mark("globe", "bad" if state == "down" else "")}<span><b>{e(name)}</b><small>{e(s["url"].removeprefix("https://"))}</small></span></a>'
            f'<div class=track>{out}</div><span class=say><b>{says}</b><small>{small}</small></span>'
            f'<a class="btn quiet go2" href="{e(s["url"])}" target=_blank rel=noopener aria-label="Open {e(name)} in a new tab" title="Open it">{_ico("open")}</a></li>')


def _site_more_html(s, rel, job):
    """The details of one site and one of its versions, with everything that can be done."""
    name, vs = s["name"], s["versions"]
    i = next((k for k, v in enumerate(vs) if v["id"] == rel), next((k for k, v in enumerate(vs) if v["on"]), 0))
    v = vs[i] if vs else None
    left = ""
    if v:
        old = vs[i + 1]["id"] if i + 1 < len(vs) else ""
        c = _site_change(name, v["id"], old)
        if not c:
            told = "Its files can't be read, so what changed is unknown."
        elif c["first"]:
            told = "The oldest version that is still kept, so there is nothing to compare it with."
        else:
            parts = [f"{len(c[k])} {w}" for k, w in (("changed", "changed"), ("new", "new"), ("gone", "gone")) if c[k]]
            told = (", ".join(parts) if parts else "no file is different") + (f". {_n(c['unsure'], 'file')} of the same size {'was' if c['unsure'] == 1 else 'were'} not compared" if c["unsure"] else "") + ("" if c["whole"] else ". There was no time to look at all of them")
        names = "" if not c or c["first"] else "".join(f"<li data-c={k}>{e(_LOG_CONTROL.sub(' ', p))}</li>" for k in ("changed", "new", "gone") for p in c[k][:8])
        rest = 0 if not c or c["first"] else sum(max(0, len(c[k]) - 8) for k in ("changed", "new", "gone"))
        step = "".join(f'<a class="btn small st" href="/sites?site={e(name)}&amp;v={e(vs[n]["id"])}#st-more" data-v="{e(vs[n]["id"])}" aria-label="{w}">{_ico("chevron", x)}</a>' if 0 <= n < len(vs) else
                       f'<span class="btn small st" aria-hidden=true>{_ico("chevron", x)}</span>' for n, w, x in ((i + 1, "the version before", "l"), (i - 1, "the version after", "r")))
        back = ('<p class="small keepit">' + _ico("check") + "This is what visitors see.</p>" if v["on"] else
                f'<form method=post action="/sites/{e(name)}/rollback"><input type=hidden name=_csrf value="{e(new_csrf())}"><input type=hidden name=release value="{e(v["id"])}"><button class="small primary" type=submit>{_ico("back")}<span>Put this version online</span></button></form>')
        left = f"""<dl class=facts><div><dt>Made</dt><dd>{_when_ts(v["ts"])}</dd></div>
<div><dt>Size</dt><dd>{human_bytes(c["size"]) + ", " + _n(c["files"], "file") if c else human_bytes(s["bytes"]) if v["on"] else "unknown"}</dd></div>
<div><dt>Built</dt><dd>{"no, published as it was" if s["build"] == "none" else "on this phone with " + e(s["build"])}</dd></div>
<div><dt>Against the one before</dt><dd>{told}</dd></div></dl>
{f"<ul class=diff>{names}</ul>" if names else ""}{f"<p class=small>and {_n(rest, 'more file')}</p>" if rest else ""}<div class=does>{back}</div>"""
    else:
        step, left = "", "<p>No version is kept. Publish one.</p>"
    links = ""
    if ENABLE.get("sites-analytics"):
        links += f'<li><a href="/sites/{e(name)}/analytics">{_ico("chart")}Who came by</a><small>visits, and the pages most looked at</small></li>'
    if ENABLE.get("sites-forms"):
        links += f'<li><a href="/sites/{e(name)}/forms">{_ico("mail")}Messages from forms</a><small>{_site_messages(name)}</small></li>'
    if ENABLE.get("sites-webhooks"):
        links += f'<li><a href="/sites/{e(name)}/webhook">{_ico("branch")}Publish with git push</a><small>{"set up" if _site_webhook_read_secret(name) else "not set up"}</small></li>'
    qr = f'<img class=qr src="/sites/{e(name)}/qr.svg" width=148 height=148 loading=lazy alt="QR code with the address of {e(name)}">' if _has_segno() else ""
    last = ""
    if job and job["state"] != "running" and job["kind"] == "deploy":
        last = f'<h3>The last time something was published</h3><p>{_when(job["ended"] or job["started"])}: {"it worked" if job["state"] == "done" else "it did not work. " + e(job["error"]) if job["state"] == "failed" else "it was cut off"}. <a href="/logs/site-deploy-{e(job["id"])}">What it wrote</a></p>'
    return f"""<article id=st-more class=more-in data-k="{e(name)}" data-v="{e(v["id"]) if v else ""}" tabindex=-1>
<header><h3 class=tt>{e(name)}{", version of " + _when_ts(v["ts"]) if v else ""}</h3><span class=steps>{step}<a class="btn small st shutb" href="/sites" aria-label="Close">{_ico("cross")}</a></span></header>
<div class=mcols><div>{left}</div>
<div><div class=share>{qr}<div><h3>Its address</h3><div class=cmd><pre>{e(s["url"])}</pre></div>
<div class=does><a class="btn small" href="{e(s["url"])}" target=_blank rel=noopener>{_ico("open")}<span>Open it</span></a><a class="btn small anew" href="/sites?new={e(name)}#st-new" data-k="{e(name)}">{_ico("plus")}<span>New version</span></a></div></div></div>
{f"<ul class=ways>{links}</ul>" if links else ""}{last}
<p class=small><a class=err href="/sites/{e(name)}/delete">Delete this site…</a></p></div></div></article>"""


def _site_messages(name):
    """How many messages the forms of a site have brought, in words."""
    if not os.path.exists(SITES_FORMS_DB):
        return "none yet"
    try:
        db = _forms_db()
        conn = db.connect(SITES_FORMS_DB)
        try:
            rows, total = db.query(conn, name, limit=1)
        finally:
            conn.close()
    except Exception:
        return "can't be read"
    return f"{_n(total, 'message')}, the last one {_when(rows[0]['ts'])}" if total else "none yet"


@lru_cache(1)
def _has_segno():
    import importlib.util
    return importlib.util.find_spec("segno") is not None


def _site_new_html(sites, name, open_):
    """The form for a new site or a new version. It works without the script too."""
    csrf = e(new_csrf())
    names = " ".join(s["name"] for s in sites)
    host = DOMAIN
    return f"""<details class="box fold" id=st-new{" open" if open_ else ""}><summary>{_ico("chevron", "chev")}<span class=nt1>{"New version of " + e(name) if name else "New site"}</span><small>a zip file with an index.html</small></summary>
<form method=post action=/sites/new enctype="multipart/form-data" class=up data-csrf="{csrf}" data-max={SITES_MAX_UPLOAD_MB} data-names="{e(names)}" data-taken="{e(" ".join(sorted(SITE_RESERVED)))}"><input type=hidden name=_csrf value="{csrf}">
<div class=f1><label for=st-name>Name</label><input id=st-name name=name type=text value="{e(name)}" required maxlength=63 pattern="[a-z0-9]([a-z0-9\\-]{{0,61}}[a-z0-9])?" autocomplete=off autocapitalize=none spellcheck=false aria-describedby=st-adr title="Small letters, digits and hyphens"><p class=small id=st-adr>Its address: https://<b>{e(name) or "name"}</b>.{e(host)}</p></div>
<div class=f2><label for=st-file>File</label><div class=zone><input id=st-file name=file type=file accept=".zip,application/zip" required aria-describedby=st-what><p id=st-what><b>Choose a zip file</b><span>or drop it here. At most {SITES_MAX_UPLOAD_MB} MB.</span></p></div></div>
<div class=f3><label for=st-pw>Your admin password</label><input id=st-pw name=password type=password autocomplete=current-password required><button class=primary type=submit>{_ico("share")}<span>Publish</span></button></div>
<div class=upbar hidden><div class=bar><span style="width:0"></span></div><p class=small role=status></p><button type=button class=small>Stop</button></div></form>
<p class=small>Published is what is in the file, nothing is built. For Hugo or npm, and for a folder instead of a file, use <code>scripts/sites/site-deploy.sh</code> in Termux: docs/SITES.md.</p></details>"""


def _site_care_html():
    csrf = e(new_csrf())
    return f"""<details class="box fold" id=st-care><summary>{_ico("chevron", "chev")}If something doesn't fit together<small>two repairs</small></summary>
<ul class=doing><li><p><b>Read the list of sites again</b><small>If this page shows other sites or versions than there are in <code>{e(SITES_ROOT)}</code>, for example after a restore.</small></p>
<form method=post action="/sites/rebuild-registry"><input type=hidden name=_csrf value="{csrf}"><button class=small type=submit>Read it again</button></form></li>
<li><p><b>Set up the web server for sites again</b><small>After you changed <code>SITES_SPA_MODE</code> or another <code>SITES_</code> setting in <code>.env</code>. It checks the new configuration first.</small></p>
<form method=post action="/sites/apply-vhost"><input type=hidden name=_csrf value="{csrf}"><button class=small type=submit>Set it up again</button></form></li></ul></details>"""


# AD-7 — deploy-log SSE gets its OWN session cap, separate from the
# dashboard's _SSE_SESSIONS: gunicorn is 1 worker x 4 gthreads, so sharing the
# dashboard's cap would reject a deploy-log tab the instant the dashboard tab
# is also open. Self-terminating (closes on job done/failed) + duration-capped,
# unlike the open-ended dashboard stream.
_SITE_SSE_SESSIONS = {}
_SITE_SSE_SESSIONS_LOCK = threading.Lock()
_SITE_SSE_MAX_PER_SESSION = 1
_SITE_SSE_MAX_DURATION_S = int(_env("SITES_BUILD_TIMEOUT", "900") or "900") + 120

# AD-8 — lazy, short-TTL, capped-count/per-probe-timeout health, NOT baked into
# the static HEALTH_HTTP_PROBES list: that list is built once at import time,
# but sites are added/removed/redeployed without a panel restart.
_SITE_HEALTH_CACHE = {"data": None, "ts": 0.0}
_SITE_HEALTH_LOCK = threading.Lock()
_SITE_HEALTH_TTL = 10.0
_SITE_HEALTH_MAX = 30        # mirrors the backups page's files[:30] cap
_SITE_HEALTH_TIMEOUT = 2     # vs the 5s default for fixed infra probes


def _site_probes():
    # Holds the lock across the whole recompute — the same coarse-grained shape
    # as gather_stats_cached() above. The worst case (a slow probe run
    # serializing concurrent /sites/health.json callers for a couple seconds)
    # is harmless for an endpoint fetched once per page load.
    now = time.time()
    with _SITE_HEALTH_LOCK:
        if _SITE_HEALTH_CACHE["data"] is not None and (now - _SITE_HEALTH_CACHE["ts"]) < _SITE_HEALTH_TTL:
            return _SITE_HEALTH_CACHE["data"]
        names = [s["name"] for s in _sites_known()][:_SITE_HEALTH_MAX]
        with ThreadPoolExecutor(max_workers=6) as pool:
            out = dict(zip(names, pool.map(lambda name: _probe_http(
                {"name": name, "host": f"{name}.{DOMAIN}", "path": "/", "expect": 200, "scheme": "loopback"}, timeout=_SITE_HEALTH_TIMEOUT), names)))
        _SITE_HEALTH_CACHE["data"] = out
        _SITE_HEALTH_CACHE["ts"] = time.time()
        return out


@app.route("/sites")
@login_required
def sites_page():
    if not ENABLE.get("sites"):
        abort(404)
    arg = request.args.get

    def number(key, low, high, default):
        try:
            return max(low, min(high, int(arg(key, ""))))
        except ValueError:
            return default
    sites, jobs, zone = _sites_known(), _site_jobs(), number("zone", -840, 840, 0)
    by = {s["name"]: s for s in sites}
    s = by.get(arg("site", ""))
    if arg("part") == "more":                               # the page's own script asks for the details of one site
        return _site_more_html(s, arg("v", ""), jobs.get(s["name"])) if s else ("", 404)
    # Asking every site takes a moment, so the page stands first and its script asks. Without the script there is a link for it.
    asked, fresh = arg("ask") == "1", time.time() - _SITE_HEALTH_CACHE["ts"] < _SITE_HEALTH_TTL
    probes = _site_probes() if sites and (asked or fresh) else None
    visits = _site_visits(zone) if asked else _SITE_VISITS.get(zone, (0, None))[1] if ENABLE.get("sites-analytics") else None
    newest = max(jobs.values(), key=lambda j: j["id"], default=None)
    want = arg("job", "")
    job = _site_job(want) if _SITE_JOB_RE.fullmatch(want) else newest if newest and (newest["state"] == "running" or (_age(newest["ended"] or newest["started"]) or 1e9) < 900) else None
    cls, answer, why, points = _site_answer(sites, probes, jobs)
    kind = {"ok": "", "no": "", "ask": "", "warn": "warn", "down": "bad"}[cls]
    marks = {"down": "cross", "warn": "alert", "no": "globe"}
    list_ = "".join(f"<li data-s={k}>{_ico(marks[k])}<span>{t}</span></li>" for k, t in points)
    ages = [(time.time() - v["ts"]) / 86400 for x in sites for v in x["versions"]]
    ranges = [7, 30, 90] + ([int(max(ages) * 1.04) + 1] if ages and max(ages) > 90 else [])
    days = next((r for r in ranges if r >= number("days", 7, 99999, 30)), ranges[-1])
    v = next((x for x in s["versions"] if x["id"] == arg("v")), next((x for x in s["versions"] if x["on"]), None)) if s else None
    if v and (time.time() - v["ts"]) / 86400 > days:
        days = next(r for r in ranges if r >= (time.time() - v["ts"]) / 86400)
    week = None
    if visits:
        today = int((time.time() + zone * 60) // 86400)
        week = sum(n[1] for x in by for d, n in visits["days"].get(x, {}).items() if d > today - 7)
    facts = (f"<div><dt>Sites</dt><dd>{len(sites)}</dd></div>" + (f"<div><dt>Visitors in 7 days</dt><dd>{week}</dd></div>" if week is not None else "") + f'<div><dt>In total</dt><dd>{human_bytes(sum(x["bytes"] for x in sites))}</dd></div>') if sites else ""
    new = arg("new", "") if SITE_SUB_RE.fullmatch(arg("new", "")) else ""
    rows = ""
    for x in sites:
        rows += _site_row_html(x, probes, visits, jobs.get(x["name"]), (s["name"], v["id"]) if s and v else None, days, zone)
        if x is s:
            rows += f"<li class=morebox>{_site_more_html(s, v['id'] if v else '', jobs.get(s['name']))}</li>"
    names = {7: "1 week", 30: "1 month", 90: "3 months"}
    seg = "<nav class=segs aria-label='How far back'>" + "".join(f'<a href="/sites?days={d}" data-d={d}{" aria-current=true" if d == days else ""}>{names.get(d, "all")}</a>' for d in ranges) + "</nav>"
    look = '<a class="btn" id=st-again href="/sites?ask=1">' + _ico("restart") + "<span>Ask again</span></a>" if sites else ""
    legend = "<i class=ku></i>visitors a day, " if ENABLE.get("sites-analytics") else ""
    lines = f"""<section class="box tlbox" id=st-lines style="--span:{days * 24}" data-days={days} data-now={int(time.time())}>
<header><h2><span class=chip>{_ico("globe")}</span>Every site, through time</h2>{seg}</header>
<ul class=tls><li class=axis aria-hidden=true><span class=asof></span><div class=track>{_backup_ticks(days, ranges)}<b class=nowl>now</b></div></li>{rows}</ul>
<p class="small hint">{legend}each point is a version, the check mark is on the one that is online. Choose a point to see what it changed, or to go back to it.</p></section>""" if sites else ""
    body = f"""<section class="box answer" id=st-answer data-s={cls}><div class=q><span class="chip big {kind}">{_ico("globe")}</span>
<div><h2>Are your pages online?</h2><p class=ans>{answer}</p>{f"<p>{why}</p>" if why else ""}{'<noscript><p><a href="/sites?ask=1">Ask them now</a></p></noscript>' if cls == "ask" else ""}</div></div>
{f"<ul class=pts>{list_}</ul>" if list_ else ""}{f"<dl class=nums>{facts}</dl>" if facts else ""}
<div class=does><a class="btn primary" id=st-open href="/sites?new=.#st-new">{_ico("plus")}<span>New site</span></a>{look}</div>
{_site_job_html(job)}</section>
{_site_new_html(sites, new, bool(arg("new")) or not sites)}
{lines}
{_site_care_html()}"""
    if arg("part"):
        return body
    return render(f"sites — {BRAND} admin", _page_assets() + body)


def _site_refused(name):
    """Why nothing can be published under this name, or ""."""
    if not SITE_SUB_RE.fullmatch(name):
        return "invalid site name"
    if name in SITE_RESERVED:
        return "that name is reserved for the server itself"
    if _route_collision(name):
        return "that name belongs to one of your own routes"
    j = _site_jobs().get(name)
    return "this site is being published right now" if j and j["state"] == "running" else ""


_SITE_START_LOCK = threading.Lock()


def _site_overtaken(name, began):
    """As site_overtaken in scripts/sites/lib-sites.sh, which looks once more: has something that began later than `began`
    (microseconds) been done with this site?"""
    for fn in _listdir(STATE):
        if fn.startswith("site-job-") and fn.endswith(".json"):
            try:
                j = json.loads(read_file(os.path.join(STATE, fn), "{}"))
            except ValueError:
                continue
            if isinstance(j, dict) and j.get("site") == name and j.get("state") == "done" and isinstance(j.get("began"), int) and began < j["began"] <= time.time_ns() // 1000:
                return True
    return False


def _site_start(name, staged, job, began, *build, queue=False):
    """Publish what has arrived. Returns "" or why not. A body can take minutes to arrive, so the questions from its beginning
    are asked again, and the job has its file before anybody else can ask. queue: behind one that is running (a push
    can't be repeated by hand); the script lets the newest win."""
    path = os.path.join(STATE, f"site-job-{job}.json")
    with _SITE_START_LOCK:
        why = "" if queue else _site_refused(name)
        if why:
            return why
        if _site_overtaken(name, began):
            return "while this version was on its way, a newer one went online, or the site was set back or deleted"
        try:
            _folder(STATE)
            with open(path + ".tmp", "w") as f:
                json.dump({"job": job, "kind": "deploy", "site": name, "state": "running", "release": None, "started": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()), "ended": None, "error": None, "began": began}, f)
            os.replace(path + ".tmp", path)
        except OSError:
            return "the storage is full or can't be written"
        if not run_script_detached_argv(SITES_DEPLOY_SCRIPT, [name, staged, *build, "--job", job], f"site-deploy-{job}.log")[0]:
            os.unlink(path)
            return "it could not be started"
    return ""


@app.route("/sites/new", methods=["POST"])
@login_required
def sites_new():
    """What /sites/upload does, for the form without the page's script: one body with all fields. The file goes straight
    into the staging folder, not into memory and not into another folder first."""
    if not ENABLE.get("sites"):
        abort(404)
    cap = SITES_MAX_UPLOAD_MB * 1024 * 1024
    if request.content_length is None:
        abort(411)
    if request.content_length > cap + 65536:
        flash_msg(f"The file is larger than {SITES_MAX_UPLOAD_MB} MB. Nothing was published.", "err")
        return redirect(url_for("sites_page", new=".") + "#st-new")
    job, began = time.strftime("%Y%m%dT%H%M%SZ", time.gmtime()) + "-" + secrets.token_hex(2), time.time_ns() // 1000
    staged, opened = os.path.join(SITES_STAGING, f"upload-{job}.zip"), []

    def stream(total_content_length=None, content_type=None, filename=None, content_length=None):
        opened.append(open(staged if not opened else os.devnull, "w+b"))
        return opened[-1]

    def no(text, name=""):
        log_audit("sites-upload", name=name, ok=False, reason=text, way="form")
        flash_msg(f"Nothing was published: {text}.", "err")
        return redirect(url_for("sites_page", new=name if SITE_SUB_RE.fullmatch(name) else ".") + "#st-new")
    started = False
    try:
        os.makedirs(SITES_STAGING, exist_ok=True)
        try:
            _, form, files = parse_form_data(request.environ, stream_factory=stream, max_form_memory_size=100_000, max_content_length=cap + 65536, silent=False, max_form_parts=20)
        except (RequestEntityTooLarge, ValueError, OSError):
            return no("the file did not arrive whole")
        if not hmac.compare_digest(form.get("_csrf", ""), session.get("csrf", "") or "-"):
            abort(403)
        name, up = form.get("name", "").strip(), files.get("file")
        if not form.get("password") or not confirm_password(form["password"]):
            return no("the password is wrong", name)
        why = _site_refused(name)
        if why:
            return no(why, name)
        for f in opened:
            f.close()
        size = os.path.getsize(staged) if up and opened else 0
        if not size or not up.filename.lower().endswith(".zip"):
            return no("choose a zip file", name)
        why = _site_start(name, staged, job, began)
        started = not why
        log_audit("sites-upload", name=name, job=job, bytes=size, started=started, way="form")
        if why:
            return no(why, name)
        return redirect(url_for("sites_page", job=job) + "#st-job")
    finally:
        for f in opened:
            f.close()
        if not started and os.path.exists(staged):
            os.unlink(staged)


_PAGES_CSS_PARTS.append(r"""
/* ----- Sites: visitors as bars, versions as points on the line below them ----- */
#st-lines .tl { min-height:72px } #st-lines .tl .track { min-height:58px } #st-lines :is(.bp,.seg) { top:46px } #st-lines .tl .track::after { display:none } #st-lines .early { top:13px } #st-lines .bp::after { inset:-2px -3px -16px } #st-lines.live .track::after,#st-lines .tl.live .track::after { display:block; left:auto; background:linear-gradient(90deg,transparent,var(--accent-bright)) no-repeat; background-size:32% 100%; top:46px; height:2px } #st-lines .tl.live .track::before { top:46px }
#st-lines .who { color:inherit } #st-lines .who:hover { text-decoration:none } #st-lines .who:hover b { color:var(--accent-bright) } #st-lines .tl[data-b=down] .say b { color:var(--danger) } #st-lines .tl[data-b=ok] .say b { color:var(--text-dim) } .go2 { width:36px; height:36px; min-height:0; padding:0; border-color:transparent; background:none; color:var(--text-dim) }
.vb { bottom:calc(100% - 36px); left:calc(14px + (100% - 28px)*(1 - var(--x)/var(--span))); width:calc((100% - 28px)*var(--w)/var(--span) - 2px); height:calc(34px*var(--h)); min-height:3px; border-radius:3px 3px 0 0; background:color-mix(in srgb,var(--mark) 45%,var(--surface)); transform-origin:50% 100%; transition:background-color var(--dur-fast) } .vb::after { content:""; position:absolute; inset:auto -1px 0; height:36px } .vb:hover,.vb.at { background:var(--mark) } .vb.out { visibility:hidden } .tl .vb { max-width:none }
#st-lines .unread { left:14px; top:0; bottom:auto; height:36px; width:calc((100% - 28px)*max(0,1 - var(--x)/var(--span))) } .begin .vb { animation:upgrow .6s var(--ease) both; animation-delay:calc(.15s + .5s*(1 - var(--x)/var(--span))) } @keyframes upgrow { from { transform:scaleY(0) } }
#st-answer[data-s=ask] .chip.big .ic { animation:asking 1.6s var(--ease-in-out) infinite } @keyframes asking { 50% { opacity:.35; transform:scale(.88) } } [data-b=run] .say b { color:var(--text-muted)!important }
.share { display:flex; gap:var(--s-4); align-items:flex-start } .share>div { flex:1; min-width:0 } .share h3 { margin-top:0!important } .qr { flex:none; width:116px; height:116px; padding:6px; border-radius:var(--r-md); background:#fff }
.ways { display:grid; gap:0; margin:var(--s-3) 0 0; padding:0; list-style:none } .ways li { display:flex; align-items:center; justify-content:space-between; gap:var(--s-3); border-top:1px solid color-mix(in srgb,var(--border) 70%,transparent) } .ways a { display:inline-flex; align-items:center; gap:var(--s-2); min-height:40px; font-weight:600 } .ways small { color:var(--text-muted); font-size:var(--fs-xs); text-align:right }
.diff { display:grid; gap:2px; margin:var(--s-2) 0; padding:0; list-style:none; font:400 var(--fs-xs)/1.5 var(--font-mono); color:var(--text-dim) } .diff li { display:grid; grid-template-columns:4.4rem minmax(0,1fr); gap:var(--s-2); overflow-wrap:anywhere } .diff li::before { color:var(--text-muted); font-family:var(--font-sans) } .diff [data-c=new]::before { content:"new"; color:var(--accent-bright) } .diff [data-c=gone]::before { content:"gone" } .diff [data-c=changed]::before { content:"changed" }
#st-lines .mcols .does form { margin:0 }
/* the form for a new site: only there when it is open, the button on top opens it */
#st-new:not([open]) { display:none }
#st-new>.up { display:grid; grid-template-columns:minmax(0,1fr) minmax(0,1.35fr) minmax(0,1fr); gap:var(--s-4) var(--s-5); max-width:none } .up label { display:block; margin-bottom:var(--s-2); color:var(--text-dim); font-size:var(--fs-xs); font-weight:600 } .up :is(#st-name,#st-pw) { width:100%; margin:0 } .up p.small { margin:var(--s-2) 0 0; overflow-wrap:anywhere } .f3 button { width:100%; margin-top:var(--s-3) } .up .bad { color:var(--danger) }
.zone { position:relative; display:grid; place-items:center; min-height:104px; padding:var(--s-4); border:2px dashed var(--border); border-radius:var(--r-lg); text-align:center; transition:border-color var(--dur-fast),background-color var(--dur-fast) } .zone input { position:absolute; inset:0; z-index:1; width:100%; height:100%; opacity:0; cursor:pointer } .zone p { margin:0; line-height:1.45 } .zone b { display:block; overflow-wrap:anywhere } .zone span { color:var(--text-dim); font-size:var(--fs-xs) } .zone:hover,.zone.drag,.zone:focus-within { border-color:var(--accent-dim); background:color-mix(in srgb,var(--accent) 5%,transparent) } .zone:focus-within { outline:2px solid var(--accent-bright); outline-offset:2px } .zone.has { border-style:solid; border-color:var(--accent-dim) } .zone.drag { background:color-mix(in srgb,var(--accent) 12%,transparent) }
@media (scripting:none) { .zone { gap:var(--s-2) } .zone input { position:static; height:auto; opacity:1 } .zone b { display:none } }
.upbar { grid-column:1/-1; display:grid; grid-template-columns:minmax(0,1fr) auto; align-items:center; gap:var(--s-1) var(--s-4) } .upbar[hidden] { display:none } .upbar .bar { grid-column:1/-1; margin:0 } .upbar .bar>span { transition:width .25s linear } .upbar p { margin:0 } .dropping #st-new .zone { border-color:var(--accent-bright) }
/* the pages below: visits, messages, git push */
.days { position:relative; display:grid; grid-auto-flow:column; grid-auto-columns:minmax(0,1fr); gap:2px; align-items:end; height:120px; margin-top:var(--s-4); border-bottom:1px solid var(--border) } .days i { position:relative; display:block; max-width:24px; width:100%; justify-self:center; min-height:0; height:calc(100%*var(--h)); border-radius:4px 4px 0 0; background:var(--mark) } .days i[data-w^="0 "] { height:0 } .days span { position:relative; display:flex; align-items:flex-end; height:100%; outline-offset:0 } .days span:hover i,.days span:focus-visible i { background:var(--accent-bright) } .cap2 { display:flex; justify-content:space-between; margin:var(--s-2) 0 0; color:var(--text-muted); font-size:var(--fs-xs) }
.msgs { display:grid; gap:0; margin:var(--s-3) 0; padding:0; list-style:none } .msgs>li { display:grid; grid-template-columns:28px minmax(0,1fr); gap:0 var(--s-3); padding:var(--s-3) 0; border-top:1px solid color-mix(in srgb,var(--border) 70%,transparent) } .msgs input { width:20px; height:20px; margin:2px 0 0; accent-color:var(--accent) } .msgs header { display:flex; flex-wrap:wrap; gap:2px var(--s-3); color:var(--text-muted); font-size:var(--fs-xs) } .msgs header b { color:var(--text); font-size:var(--fs-sm) } .msgs dl { display:grid; grid-template-columns:minmax(5rem,max-content) minmax(0,1fr); gap:2px var(--s-4); margin:var(--s-2) 0 0 } .msgs dt { color:var(--text-muted); overflow-wrap:anywhere; max-width:12rem } .msgs dd { margin:0; overflow-wrap:anywhere; white-space:pre-wrap; max-height:15em; overflow-y:auto } .msgs li:has(input:checked) { background:color-mix(in srgb,var(--accent) 7%,transparent) }
.whole:not([hidden]) { display:inline-flex; align-items:center; gap:var(--s-3); min-height:44px; cursor:pointer } .whole input { width:20px; height:20px; margin:0; accent-color:var(--accent) } .setup { display:grid; gap:var(--s-3); margin:var(--s-3) 0; padding:0; list-style:none } .setup li>small { color:var(--text-muted); font-size:var(--fs-xs) } .pager { display:flex; gap:var(--s-3); margin:var(--s-3) 0 0 }
@media (max-width:980px) { #st-new>.up { grid-template-columns:minmax(0,1fr) } .zone { min-height:92px } #st-lines .tl { grid-template-columns:minmax(0,1fr) auto 40px } }
@media (max-width:720px) { .go2 { width:44px; height:44px } .ways a { min-height:46px } .share { flex-direction:column } .share>div { width:100% } :is(.msgs,.whole) input { width:24px; height:24px } .msgs dl { grid-template-columns:minmax(0,1fr); gap:0 } .msgs dd { margin-bottom:var(--s-2) } .more-in a.err { display:inline-block; padding-block:12px } .days { height:96px } .hint { line-height:1.6 } }
""")
_PAGES_JS_PARTS.append(r"""
/* ===== Sites ===== */
(function () {
$$(".days span").forEach(function (s) { s.addEventListener("pointerenter", function () { tell(s); }); s.addEventListener("pointerleave", unnote); s.addEventListener("focus", function () { tell(s); }); s.addEventListener("blur", unnote); s.tabIndex = 0; });
function tell(s) { var i = $("i", s); note(s, i.dataset.w, day(new Date(+i.dataset.d * 1000)) + ", " + i.dataset.m); }
var all = $("#fm-all"); if (all) { all.closest("label").hidden = false; all.onchange = function () { $$(".msgs input").forEach(function (c) { c.checked = all.checked; }); }; }
if (!$("#st-answer")) return;
var ZONE = -new Date().getTimezoneOffset(), turn = 0, poll = 0, sending = null, asking = 0;
function box() { return $("#st-lines"); }
function hours(p) { return parseFloat(p.style.getPropertyValue("--x")); }
function span() { return +box().dataset.days * 24; }

/* ---- the lines ---- */
function dress() {
  var b = box(); localTimes($("#st-answer")); if (!b) return; localTimes($(".morebox", b) || make("i"));
  $$(".tk", b).forEach(function (t) { var u = new Date(t.dateTime), l = new Date(u.getUTCFullYear(), u.getUTCMonth(), u.getUTCDate()), x = (b.dataset.now * 1000 - l) / 36e5; t.textContent = day(l); t.style.setProperty("--x", x); t.classList.toggle("is", t.dataset.r === b.dataset.days && x > .06 * span() && x < .97 * span()); });
  room(b, span());
  $$(".tl", b).forEach(function (row) {
    var ps = $$(".bp", row), stop = $(".bp.on", row) || ps[ps.length - 1], n = 0, a = $(".early", row);
    ps.forEach(function (p) { var out = hours(p) > span(); n += out; p.classList.toggle("out", out); p.tabIndex = p === stop && !out ? 0 : -1; });
    var w = $(".track", row).clientWidth - 28, edge = Infinity; ps.slice().reverse().forEach(function (p) { var x = w * (1 - hours(p) / span()), wide = p.dataset.s ? 13 : 9, to = Math.min(x, edge - wide); p.style.setProperty("--dx", Math.round(to - x) + "px"); edge = to - wide; });
    if (a) { a.hidden = !n; a.lastChild.data = n + " older"; }
    $$(".vb", row).forEach(function (v) { v.classList.toggle("out", hours(v) > span() + .01); });
  });
  copies(b); $$(".qr", b).forEach(function (q) { q.onerror = function () { q.remove(); }; });
}
function range(d) {
  var b = box(); if (b.dataset.days === String(d)) return; b.dataset.days = d; b.style.setProperty("--span", d * 24);
  $$(".segs a", b).forEach(function (a) { if (+a.dataset.d === +d) a.setAttribute("aria-current", "true"); else a.removeAttribute("aria-current"); });
  $$(".bp,.vb", b).forEach(function (p) { if (hours(p) <= span()) p.classList.remove("out"); }); $$(".early,.tk", b).forEach(function (a) { if (a.matches(".tk")) a.classList.remove("is"); else a.hidden = true; }); setTimeout(dress, still() ? 0 : 760);
}
function say2(e) { var v = e.target.closest && e.target.closest("#st-lines .vb"), p = e.target.closest && e.target.closest("#st-lines .bp"); if (e.pointerType === "touch") return; if (v) note(v, v.dataset.w, day(new Date(v.dataset.d * 1000)) + ", " + v.dataset.m); else if (p) told(p); }
function told(p) { note(p, when(new Date(p.dataset.t * 1000)), p.dataset.w); }
D.addEventListener("pointerover", say2); D.addEventListener("pointerout", function (e) { if (e.target.closest && e.target.closest("#st-lines :is(.vb,.bp)")) unnote(); });
D.addEventListener("focusin", function (e) { if (e.target.matches && e.target.matches("#st-lines .bp:focus-visible")) told(e.target); }); D.addEventListener("focusout", function (e) { if (e.target.matches && e.target.matches("#st-lines .bp")) unnote(); });

/* ---- the details of a site ---- */
function shut(back) {
  var b = box(), m = $(".morebox", b), on = $(".bp.on", b), k = m && $("#st-more", m).dataset.k; turn++; if (on) on.classList.remove("on");
  if (m) { m.classList.add("anim"); void m.offsetHeight; m.classList.add("shut"); setTimeout(function () { m.remove(); }, still() ? 0 : 380); }
  if (back) { var to = on && on.tabIndex === 0 ? on : k && $("#w-" + CSS.escape(k) + " .who"); if (to) to.focus({preventScroll: true}); } history.replaceState(null, "", "/sites");
}
function choose(name, v, focus) {
  var b = box(), row = D.getElementById("w-" + name), m = $(".morebox", b), mine = ++turn; if (!row) return; unnote();
  if (m && m.previousElementSibling !== row) { m.remove(); m = null; } if (m) m.classList.add("wait");
  get("/sites?part=more&site=" + encodeURIComponent(name) + (v ? "&v=" + encodeURIComponent(v) : "")).then(function (html) {
    if (mine !== turn) return; var n = D.importNode(parse(html).body.firstElementChild, true), had = !!m, old = had && $("#st-more", m);
    if (!had) { m = make("li", "morebox shut"); row.insertAdjacentElement("afterend", m); } m.textContent = ""; m.appendChild(n); m.classList.remove("wait");
    $$(".bp.on", b).forEach(function (x) { x.classList.remove("on"); }); var p = $$(".bp", row).filter(function (x) { return x.dataset.v === n.dataset.v; })[0]; if (p) { p.classList.add("on"); if (hours(p) > span()) range($$(".segs a", b).map(function (a) { return +a.dataset.d; }).filter(function (d) { return d * 24 >= hours(p); })[0]); }
    dress(); if (!had) { void m.offsetHeight; m.classList.add("anim"); m.classList.remove("shut"); }
    history.replaceState(null, "", "/sites?site=" + encodeURIComponent(name) + (v ? "&v=" + encodeURIComponent(v) : "")); if (focus) $("#st-more").focus({preventScroll: true});
    setTimeout(function () { var r = m.getBoundingClientRect(); if (r.bottom > innerHeight || r.top < 70) m.scrollIntoView({block: "nearest", behavior: still() ? "auto" : "smooth"}); }, had ? 0 : 400);
  }).catch(function (r) { if (r && r.type === "opaqueredirect") location.reload(); else if (mine === turn) location.href = "/sites?site=" + encodeURIComponent(name); });
}
D.addEventListener("click", function (e) {
  if (e.ctrlKey || e.metaKey || e.shiftKey || e.button) return; var t = e.target, a = t.closest("a,button"); if (!a) return;
  if (a.id === "st-open") { e.preventDefault(); form(""); }
  else if (a.id === "st-again") { e.preventDefault(); ask(true); }
  else if (!a.closest("#st-lines")) return;
  else if (a.matches(".anew")) { e.preventDefault(); form(a.dataset.k); }
  else if (a.matches(".early")) { e.preventDefault(); range(Math.max.apply(null, $$(".segs a", box()).map(function (x) { return +x.dataset.d; }))); }
  else if (a.dataset.d) { e.preventDefault(); range(a.dataset.d); }
  else if (a.matches(".who,.bp")) { e.preventDefault(); var row = a.closest(".tl"), m = $(".morebox", box()), open = m && m.previousElementSibling === row; if (open && (a.matches(".who") || a.matches(".on"))) shut(true); else choose(row.dataset.k, a.dataset.v, e.detail === 0); }
  else if (a.matches(".shutb")) { e.preventDefault(); shut(true); }
  else if (a.matches(".st[data-v]")) { e.preventDefault(); choose($("#st-more").dataset.k, a.dataset.v, true); }
});
D.addEventListener("keydown", function (e) {
  if (!box() || !e.target.closest) return; if (e.key === "Escape" && $(".morebox", box()) && e.target.closest("#st-lines")) return shut(true);
  var p = e.target.closest("#st-lines .bp"), step = {ArrowLeft: -1, ArrowRight: 1, ArrowUp: -2, ArrowDown: 2}[e.key]; if (!p || !step) return; e.preventDefault();
  var row = p.closest(".tl"), ps = $$(".bp:not(.out)", row), to; if (Math.abs(step) === 1) to = ps[ps.indexOf(p) + step]; else { var rows = $$(".tl", box()).filter(function (r) { return $(".bp:not(.out)", r); }), next = rows[rows.indexOf(row) + step / 2]; if (next) to = $$(".bp:not(.out)", next).sort(function (x, y) { return Math.abs(hours(x) - hours(p)) - Math.abs(hours(y) - hours(p)); })[0]; }
  if (to) { p.tabIndex = -1; to.tabIndex = 0; to.focus(); }
});

/* ---- ask the pages, and put what is new into this one ---- */
function put(d) {
  ["#st-answer .q", "#st-answer .nums"].forEach(function (s) { var a = $(s), b = $(s, d); if (a && b && a.innerHTML !== b.innerHTML) a.replaceWith(D.importNode(b, true)); else if (!a && b) $("#st-answer .does").insertAdjacentElement("beforebegin", D.importNode(b, true)); });
  var o = $("#st-answer .pts"), n = $("#st-answer .pts", d); if (o) o.remove(); if (n) $("#st-answer .q").insertAdjacentElement("afterend", D.importNode(n, true)); $("#st-answer").dataset.s = $("#st-answer", d).dataset.s;
  var b = box(), c = $("#st-lines", d); if (c && !b) { $("#st-new").insertAdjacentElement("afterend", D.importNode(c, true)); $("#st-again") || $("#st-answer .does").appendChild(D.importNode($("#st-again", d), true)); return dress(); } if (!c) { if (b) b.remove(); return; }
  b.dataset.now = c.dataset.now; var names = {};
  $$(".tl", c).forEach(function (row) {
    names[row.id] = 1; var old = D.getElementById(row.id), was = {}; row = D.importNode(row, true); if (!old) { var after = $$(".tl", b).filter(function (x) { return x.dataset.k < row.dataset.k; }).pop(); if (after) { if (after.nextElementSibling && after.nextElementSibling.matches(".morebox")) after = after.nextElementSibling; after.insertAdjacentElement("afterend", row); } else $(".axis", b).insertAdjacentElement("afterend", row); if (!still()) $$(".bp", row).forEach(function (p) { p.classList.add("new"); }); return; }
    $$(".bp", old).forEach(function (p) { was[p.dataset.v] = p; }); $$(".bp", row).forEach(function (p) { var w = was[p.dataset.v]; if (w && w.classList.contains("on")) p.classList.add("on"); if (still()) return; if (!w) p.classList.add("new"); else if (w.dataset.s !== p.dataset.s && p.dataset.s) p.classList.add("passed"); });
    if (!$(".vb", old) && $(".vb", row) && !still()) { b.classList.add("begin"); $$(".bp,.seg", row).forEach(function (x) { x.style.animation = "none"; }); setTimeout(function () { b.classList.remove("begin"); $$(".bp,.seg", b).forEach(function (x) { x.style.animation = ""; }); }, 1400); }
    if (old.contains(D.activeElement)) { var f = D.activeElement, sel = f.matches(".bp") ? '.bp[data-v="' + f.dataset.v + '"]' : "." + f.classList[0]; old.replaceWith(row); f = $(sel, row); if (f) f.focus({preventScroll: true}); } else old.replaceWith(row);
  });
  $$(".tl", b).forEach(function (r) { if (!names[r.id]) { if (r.nextElementSibling && r.nextElementSibling.matches(".morebox")) r.nextElementSibling.remove(); r.remove(); } });
  var up = $("form.up"), nu = $("form.up", d); if (up && nu) up.dataset.names = nu.dataset.names; dress();
}
function ask(loud) {
  if (asking) return; asking = 1; var b = $("#st-again"); if (b) b.classList.add("busy"); if (loud) { $("#st-answer").dataset.s = "ask"; }
  return get("/sites?part=1&ask=1&zone=" + ZONE + (box() ? "&days=" + box().dataset.days : "")).then(function (html) { put(parse(html)); }).catch(function (r) { if (r && r.type === "opaqueredirect") location.reload(); else if (loud) say("The panel didn't answer. Try it again.", true, $("#st-answer")); }).then(function () { asking = 0; if (b) b.classList.remove("busy"); });
}

/* ---- a job: started here or found running ---- */
function show(j) {
  var o = $("#st-job"), n = D.importNode(parse(j.html).body.firstElementChild, true), was = o.dataset.state, det = $("details", o); if (det && $("details", n) && j.state === "running") $("details", n).open = det.open; if (was === "running") n.style.animation = "none";
  o.replaceWith(n); localTimes(n); var pre = $("pre", n); if (pre) pre.scrollTop = 1e6; clearTimeout(poll); if (j.state === "running") poll = setTimeout(follow, 1500); else if (was === "running") { ask(); if ($("#st-more") && $("#st-more").dataset.k === n.dataset.site) choose(n.dataset.site, ""); }
}
function follow() { var id = $("#st-job").dataset.job; if (!id) return; if (D.hidden) { poll = setTimeout(follow, 1500); return; } get("/sites/job/" + id + "?html=1", true).then(show).catch(function (r) { if (r && r.type === "opaqueredirect") location.reload(); else poll = setTimeout(follow, 5000); }); }
setInterval(function () { var t = $("#st-job .jt"); if (!t || D.hidden || !t.dataset.from) return; var s = Math.max(0, Math.round((Date.now() - new Date(t.dataset.from)) / 1000)), m = Math.floor(s / 60); t.textContent = m ? m + " min " + s % 60 + " s" : s + " s"; }, 1000);

/* ---- a new site, a new version ---- */
var up = $("form.up"), nameEl = $("#st-name"), fileEl = $("#st-file"), pwEl = $("#st-pw"), zone = $(".zone", up), bar = $(".upbar", up), file = null;
function form(name) { var d = $("#st-new"); d.open = true; if (name) nameEl.value = name; named(); d.scrollIntoView({block: "start", behavior: still() ? "auto" : "smooth"}); (name ? fileEl : nameEl).focus({preventScroll: true}); }
function named() {
  var v = nameEl.value.trim(), p = $("#st-adr"), known = !!v && up.dataset.names.split(" ").indexOf(v) >= 0, taken = up.dataset.taken.split(" ").indexOf(v) >= 0, wrong = v && !/^[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?$/.test(v);
  $("b", p).textContent = v || "name"; p.classList.toggle("bad", !!(wrong || taken)); var x = $("span", p) || p.appendChild(make("span")); x.textContent = wrong ? ". Only small letters, digits and hyphens, not at the ends" : taken ? ". This name is reserved for the server itself" : known ? ". You have this site already: this becomes its new version" : "";
  $(".nt1").textContent = known ? "New version of " + v : "New site"; nameEl.setCustomValidity(wrong ? "Only small letters, digits and hyphens" : taken ? "This name is reserved" : ""); return !wrong && !taken && !!v;
}
function size(n) { return n > 1048576 ? (n / 1048576).toFixed(1) + " MB" : Math.max(1, Math.round(n / 1024)) + " KB"; }
function pick(f) {
  var p = $("#st-what"), why = !f ? "" : !/\.zip$/i.test(f.name) ? "Only a zip file can be published" : f.size > up.dataset.max * 1048576 ? "It is larger than " + up.dataset.max + " MB" : ""; file = why ? null : f; zone.classList.toggle("has", !!file); p.classList.toggle("bad", !!why);
  $("b", p).textContent = f ? f.name : "Choose a zip file"; $("span", p).textContent = why || (f ? size(f.size) + ". Choose another one or drop it here." : "or drop it here. At most " + up.dataset.max + " MB."); fileEl.setCustomValidity(why);
  if (file && !nameEl.value) { nameEl.value = f.name.replace(/\.zip$/i, "").toLowerCase().replace(/[^a-z0-9]+/g, "-").replace(/^-+|-+$/g, "").slice(0, 63).replace(/-+$/, ""); named(); }
}
nameEl.addEventListener("input", named); fileEl.addEventListener("change", function () { pick(fileEl.files[0]); });
["dragenter", "dragover"].forEach(function (k) { D.addEventListener(k, function (e) { if (!e.dataTransfer || Array.prototype.indexOf.call(e.dataTransfer.types, "Files") < 0) return; e.preventDefault(); $("#st-new").open = true; zone.classList.add("drag"); }); });
["dragleave", "drop"].forEach(function (k) { D.addEventListener(k, function (e) { if (k === "dragleave" && e.relatedTarget) return; zone.classList.remove("drag"); if (k === "drop" && e.dataTransfer && e.dataTransfer.files[0]) { e.preventDefault(); fileEl.required = false; pick(e.dataTransfer.files[0]); } }); });
function done(text, bad) { sending = null; bar.hidden = true; $$("input,button.primary", up).forEach(function (x) { x.disabled = false; }); if (text) say(text, bad, $("#st-new")); }
up.addEventListener("submit", function (e) {
  e.preventDefault(); $$(".flash.err").forEach(function (f) { f.hidden = true; }); if (sending || !file || !named()) { if (!file) { $("#st-what").classList.add("bad"); $("#st-what b").textContent = "Choose a zip file first"; fileEl.focus(); } return; }
  var x = sending = new XMLHttpRequest(), name = nameEl.value.trim(), pw = pwEl.value, began = Date.now(), line = $("p", bar); pwEl.value = ""; bar.hidden = false; $(".bar span", bar).style.width = "0"; line.textContent = "Sending " + size(file.size); $$("input,button.primary", up).forEach(function (i) { i.disabled = true; });
  x.open("POST", "/sites/upload?name=" + encodeURIComponent(name)); x.setRequestHeader("Content-Type", "application/octet-stream"); x.setRequestHeader("X-CSRF-Token", up.dataset.csrf); x.setRequestHeader("X-Password-Encoded", "1"); x.setRequestHeader("X-Admin-Password", encodeURIComponent(pw)); pw = "";
  x.upload.onprogress = function (v) { if (!v.lengthComputable) return; var part = v.loaded / v.total, left = (Date.now() - began) / part * (1 - part) / 1000; $(".bar span", bar).style.width = 100 * part + "%"; line.textContent = part < 1 ? size(v.loaded) + " of " + size(v.total) + (Date.now() - began > 1500 ? ", about " + (left > 90 ? Math.round(left / 60) + " min" : Math.ceil(left) + " s") + " left" : "") : "It has arrived"; };
  x.onload = function () {
    var r = {}; try { r = JSON.parse(x.responseText); } catch (_) {}
    if (x.status === 200 && r.job) { done(); pick(null); fileEl.value = ""; fileEl.required = true; $("#st-new").open = false; var o = $("#st-job"); o.dataset.job = r.job; o.dataset.state = "running"; follow(); $("#st-answer").scrollIntoView({block: "nearest", behavior: still() ? "auto" : "smooth"}); return; }
    if (x.responseURL && /\/login/.test(x.responseURL)) return location.reload();
    done("Nothing was published. " + ({401: "The password is wrong.", 403: "This page is too old. Reload it and try again.", 413: "The file is larger than " + up.dataset.max + " MB.", 429: "Too many wrong passwords. Try again later."}[x.status] || (r.error ? r.error.charAt(0).toUpperCase() + r.error.slice(1) + "." : "The panel answered with " + x.status + ".")), true); if (x.status === 401) pwEl.focus();
  };
  x.onerror = function () { done("Nothing was published. The connection broke off.", true); }; x.onabort = function () { done("Stopped. Nothing was published.", false); }; x.send(file);
});
$("button", bar).onclick = function () { if (sending) sending.abort(); };

named(); dress(); if (fileEl.files[0]) pick(fileEl.files[0]);
if ($("#st-job").dataset.state === "running") poll = setTimeout(follow, 800);
var first = true; try { first = !sessionStorage.st; sessionStorage.st = 1; } catch (_) {}
var wide = 0; addEventListener("resize", function () { clearTimeout(wide); wide = setTimeout(dress, 150); });
if (first && box() && !still()) { box().classList.add("begin"); setTimeout(function () { if (box()) box().classList.remove("begin"); }, 1500); }
if (box()) ask();
})();
""")


@app.route("/sites/upload", methods=["POST"])
@login_required
def sites_upload():
    began = time.time_ns() // 1000
    if not ENABLE.get("sites"):
        abort(404)
    if not csrf_ok_header():
        return json_response({"ok": False, "error": "bad csrf"}, 403)
    pw = request.headers.get("X-Admin-Password", "")
    if request.headers.get("X-Password-Encoded"):           # a header only carries Latin letters, a password may have others
        pw = urllib.parse.unquote(pw)
    if not pw or not confirm_password(pw):
        log_audit("sites-upload", ok=False, reason="bad-password")
        return json_response({"ok": False, "error": "bad password"}, 401)

    name = (request.args.get("name") or "").strip()
    if not SITE_SUB_RE.fullmatch(name) or name in SITE_RESERVED:
        return json_response({"ok": False, "error": "invalid or reserved site name"}, 400)
    if _route_collision(name):
        return json_response({"ok": False, "error": "that name belongs to one of your own routes"}, 400)
    if _site_refused(name):
        return json_response({"ok": False, "error": _site_refused(name)}, 409)

    length = request.content_length
    if length is None:
        return json_response({"ok": False, "error": "Content-Length required"}, 411)
    cap = SITES_MAX_UPLOAD_MB * 1024 * 1024
    if length > cap:
        return json_response({"ok": False, "error": f"upload exceeds {SITES_MAX_UPLOAD_MB} MB"}, 413)

    # HHMMSS — identical shape to the pipeline's new_job_id() (lib-sites.sh:141);
    # the panel must never mint an id shape the pipeline itself wouldn't produce.
    job = time.strftime("%Y%m%dT%H%M%SZ", time.gmtime()) + "-" + secrets.token_hex(2)
    staged = os.path.join(SITES_STAGING, f"upload-{job}.zip")
    written = 0
    try:
        os.makedirs(SITES_STAGING, exist_ok=True)
        with open(staged, "wb") as f:
            stream = request.stream
            while True:
                chunk = stream.read(1 << 20)          # 1 MiB reads
                if not chunk:
                    break
                written += len(chunk)
                if written > cap:                      # belt-over-suspenders vs a lying Content-Length
                    raise ValueError("cap exceeded mid-stream")
                f.write(chunk)
        if written != length:
            raise ValueError("truncated upload")
    except Exception as ex:
        try:
            os.unlink(staged)
        except OSError:
            pass
        log_audit("sites-upload", name=name, ok=False, reason=str(ex))
        return json_response({"ok": False, "error": "upload incomplete or oversized"}, 400)

    why = _site_start(name, staged, job, began)
    log_audit("sites-upload", name=name, job=job, bytes=written, started=not why, **({"reason": why} if why else {}))
    if why:
        try:
            os.unlink(staged)
        except OSError:
            pass
        return json_response({"ok": False, "error": why}, 500 if "could not be started" in why else 409)
    return json_response({"ok": True, "job": job}, 200)


# ── Git-push-to-deploy (Forgejo webhooks, SPEC-DIFFERENTIATORS §6) ──────────
# Per-site cooldown: {name: last_dispatch_epoch} + lock — same shape as
# _SITE_HEALTH_CACHE/_STATS_CACHE (module-level dict + lock) — cheap
# back-pressure against a misbehaving CI loop or a replayed delivery,
# independent of the HMAC check (§6.4).
_SITE_WEBHOOK_COOLDOWN = {}
_SITE_WEBHOOK_COOLDOWN_LOCK = threading.Lock()


def _site_webhook_secret_path(name):
    return os.path.join(SITES_WEBHOOK_SECRET_DIR, f"{name}.secret")


def _site_webhook_read_secret(name):
    """The site's webhook secret text (stripped), or None if none has been
    provisioned yet — the panel's "generate webhook secret" action (below) is
    the only thing that ever creates this file. Never raises."""
    try:
        with open(_site_webhook_secret_path(name)) as f:
            secret = f.read().strip()
        return secret or None
    except OSError:
        return None


def _site_webhook_verify_signature(secret, raw_body):
    """hmac.compare_digest over hex HMAC-SHA256(raw_body), checked against
    EITHER X-Forgejo-Signature or its Gitea-compatibility fallback
    X-Gitea-Signature (Forgejo's own docs, §16-EXT-1b) — same
    constant-time-compare idiom as csrf_ok_header() above. True on a match
    against either header."""
    expected = hmac.new(secret.encode(), raw_body, hashlib.sha256).hexdigest()
    for hdr in ("X-Forgejo-Signature", "X-Gitea-Signature"):
        got = request.headers.get(hdr, "")
        if got and hmac.compare_digest(expected, got):
            return True
    return False


@app.route("/sites/<name>/webhook/forgejo", methods=["POST"])
def sites_webhook_forgejo(name):
    """Machine-called receiver for the bundled Forgejo's push-event webhook —
    NO @login_required, NO CSRF (both are browser-session concepts; the
    caller here is Forgejo, not the operator's browser, exactly like
    sites_upload() above is gated by a DIFFERENT mechanism than the rest of
    the panel, admin/app.py:3109-3114 — except this route has no
    session/password concept at all). Authenticated purely by a per-site HMAC
    secret (§6.6 — loopback is not a trust boundary on Android/Termux, the
    exact reasoning maddy.conf.tmpl:54-55 already documents for its own
    loopback-only inject endpoint)."""
    if not (ENABLE.get("sites") and ENABLE.get("sites-webhooks")):
        abort(404)
    if not SITE_SUB_RE.fullmatch(name):
        abort(400)

    raw_body = request.get_data(cache=False)

    secret = _site_webhook_read_secret(name)
    if secret is None:
        # Generic 404 — the SAME shared error page as an unknown-site request
        # anywhere else in the panel (@app.errorhandler(404) below) — no "site
        # exists but has no secret yet" vs "no such site" oracle (§6.6).
        log_audit("sites-webhook", name=name, ok=False, reason="no-secret")
        abort(404)

    if not _site_webhook_verify_signature(secret, raw_body):
        # Generic 401 — a missing header and a wrong signature look identical
        # to the caller (§6.6's "no probing oracle" rule).
        log_audit("sites-webhook", name=name, ok=False, reason="bad-signature")
        abort(401)

    try:
        payload = json.loads(raw_body)
        if not isinstance(payload, dict):
            raise ValueError("payload is not a JSON object")
    except (ValueError, UnicodeDecodeError):
        log_audit("sites-webhook", name=name, ok=False, reason="bad-json")
        abort(400)

    ref = payload.get("ref") or ""
    if ref != f"refs/heads/{SITES_WEBHOOK_BRANCH}":
        # A push to a non-deploy branch (or a tag, or any other ref shape) is
        # NOT a delivery failure — Forgejo must not see this as an error and
        # retry/alert (§6.4/§6.7).
        log_audit("sites-webhook", name=name, ok=True, skipped=True, ref=ref)
        return json_response({"skipped": "not the configured branch"}, 200)

    full_name = (payload.get("repository") or {}).get("full_name") or ""
    after = payload.get("after") or ""
    if not (isinstance(full_name, str) and _WEBHOOK_OWNER_REPO_RE.fullmatch(full_name)
            and isinstance(after, str) and _WEBHOOK_SHA_RE.fullmatch(after)):
        log_audit("sites-webhook", name=name, ok=False, reason="bad-payload")
        return json_response({"ok": False, "error": "invalid repository/after in payload"}, 400)

    now, began = time.time(), time.time_ns() // 1000
    with _SITE_WEBHOOK_COOLDOWN_LOCK:
        last = _SITE_WEBHOOK_COOLDOWN.get(name, 0.0)
        if now - last < SITES_WEBHOOK_COOLDOWN_S:
            log_audit("sites-webhook", name=name, ok=False, reason="cooldown")
            return json_response({"ok": False, "error": "cooldown — try again shortly"}, 429)
        _SITE_WEBHOOK_COOLDOWN[name] = now

    # HHMMSS — identical shape to sites_upload()'s own job minting (above) so
    # this synchronous stage step and the eventual detached site-deploy.sh
    # launch share ONE job id end to end.
    job = time.strftime("%Y%m%dT%H%M%SZ", time.gmtime()) + "-" + secrets.token_hex(2)
    rc, out = run_script_argv(
        SITES_WEBHOOK_STAGE_SCRIPT, [name, full_name, after, "--job", job],
        timeout=SITES_WEBHOOK_STAGE_TIMEOUT + 15)
    if rc != 0:
        log_audit("sites-webhook", name=name, job=job, ok=False, reason="stage-failed", rc=rc)
        return json_response({"ok": False, "error": "staging failed"}, 502)
    # webhook-stage.sh's ONLY stdout output on success is the staged path
    # (nothing on stderr on that path either — see its own header) — so the
    # combined (rc, out) run_script_argv() shape is safe to read as-is here.
    staged = out.strip()

    reg = _read_sites_registry()
    tier = reg.get("sites", {}).get(name, {}).get("build", "none")
    why = _site_start(name, staged, job, began, "--build", tier, queue=True)
    log_audit("sites-webhook", name=name, job=job, ok=not why, ref=ref, sha=after, **({"reason": why} if why else {}))
    if why:
        return json_response({"ok": False, "error": why}, 500 if "could not be started" in why else 409)
    return json_response({"ok": True, "job": job}, 200)


def _site_webhook_setup_html(name, webhook_url, provisioned):
    return f"""<section class=box><h2><span class=chip>{_ico("branch")}</span>What to enter in Forgejo</h2>
<p>Your repository, then Settings, Webhooks, Add Webhook, Forgejo:</p><ul class=setup>
<li><small>Target URL</small><div class=cmd><pre>{e(webhook_url)}</pre></div></li>
<li><small>HTTP Method, POST Content Type</small><p><code>POST</code>, <code>application/json</code></p></li>
<li><small>Secret</small><p>{"the one you saw when you made it. It isn't shown again: if it is lost, make a new one" if provisioned else "make it above, then paste it"}</p></li>
<li><small>Trigger On</small><p>Push Events</p></li></ul>
<p class=small>A push to the branch <code>{e(SITES_WEBHOOK_BRANCH)}</code> publishes. A push to another branch does nothing, and that is no error.</p></section>"""


@app.route("/sites/<name>/webhook", methods=["GET", "POST"])
@login_required
def sites_webhook_admin(name):
    if not (ENABLE.get("sites") and ENABLE.get("sites-webhooks")):
        abort(404)
    if not SITE_SUB_RE.fullmatch(name) or name in SITE_RESERVED:
        abort(400)
    webhook_url = f"http://127.0.0.1:{BIND_PORT}/sites/{e(name)}/webhook/forgejo"

    if request.method == "POST":
        if not csrf_ok():
            abort(403)
        rotate = request.form.get("rotate") == "1"
        argv = [name] + (["--rotate"] if rotate else [])
        rc, out = run_script_argv(SITES_WEBHOOK_SECRET_SCRIPT, argv, timeout=30)
        log_audit("sites-webhook-secret", name=name, rotate=rotate, ok=(rc == 0))
        if rc != 0:
            flash_msg(f"could not generate the webhook secret: {redact_secrets(out)[:300]}", "err")
            return redirect(url_for("sites_webhook_admin", name=name))
        secret = out.strip()
        # Shown ONCE on this result page — mirrors rotate-admin-pass
        # (admin/app.py:265, confirm_action()'s POST branch above).
        body = f"""{_page_assets()}
<section class="box answer"><div class=q><span class="chip big">{_ico("key")}</span><div><h2>Publish {e(name)} with git push</h2><p class=ans>The {"new " if rotate else ""}secret</p>
<p><strong>Shown ONCE. Copy it now, it will not be shown again.</strong></p></div></div>
<div class=cmd style="grid-column:1/-1"><pre>{e(redact_secrets(secret))}</pre></div>
<div class=does><a class="btn small" href="/sites/{e(name)}/webhook">I have it</a><a class="btn small" href="/sites?site={e(name)}#st-more">Back to {e(name)}</a></div></section>
{_site_webhook_setup_html(name, webhook_url, provisioned=True)}"""
        return render(f"webhook secret — {name}", body)

    has_secret = _site_webhook_read_secret(name) is not None
    csrf = e(new_csrf())
    body = f"""{_page_assets()}
<section class="box answer"><div class=q><span class="chip big">{_ico("branch")}</span><div><h2>Does a git push publish {e(name)}?</h2><p class=ans>{"It can." if has_secret else "Not yet."}</p>
<p>{"The secret is there. Whether Forgejo uses it, you see after the next push: the new version appears on the page Sites." if has_secret else "The secret is <em>not configured yet</em>. Make it, then enter it in Forgejo."}</p></div></div>
<div class=does><form method=post><input type=hidden name=_csrf value="{csrf}"><input type=hidden name=rotate value="{'1' if has_secret else '0'}">
<button class="{'small' if has_secret else 'primary'}" type=submit>{"Make a new secret, the old one stops working" if has_secret else "Make the secret"}</button></form><a class="btn small" href="/sites?site={e(name)}#st-more">Back to {e(name)}</a></div></section>
{_site_webhook_setup_html(name, webhook_url, provisioned=has_secret)}"""
    return render(f"webhook — {name} — {BRAND} admin", body)


# ── Forms (Netlify-Forms clone, SPEC-DIFFERENTIATORS §8 + C-2/C-3) ───────────
# The submit route is PUBLIC by design (Netlify's own model: no secret at all
# on the wire from the visitor's side) — the structural mitigations are the
# render-time gate token (C-2: proves the request came through the sites
# wildcard vhost, whose header strip-then-set is the ONLY thing allowed to
# attribute a site), body/field caps, the honeypot field, and the per-
# (site, form, truncated-ip) rate limit. Field VALUES are attacker text and
# only ever become HTML through e() in the inbox below.
_FORM_NAME_RE = re.compile(r"^[A-Za-z0-9._-]{1,64}$")
_FORMS_HP_FIELD = "_pocket_hp"

_FORMS_RATE = {}
_FORMS_RATE_LOCK = threading.Lock()

_FORMS_DB_MOD = None


def _forms_db():
    """Lazy-load scripts/sites/forms_db.py by absolute path — the panel runs
    as an out-of-tree copy (70-install-admin.sh), so a package import can't
    reach it; SCRIPTS is already how every run_script* call finds the repo."""
    global _FORMS_DB_MOD
    if _FORMS_DB_MOD is None:
        import importlib.util
        p = os.path.join(SCRIPTS, "sites", "forms_db.py")
        spec = importlib.util.spec_from_file_location("pocket_forms_db", p)
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        _FORMS_DB_MOD = mod
    return _FORMS_DB_MOD


def _forms_gate_token():
    """The render-time-minted gate value apps/sites.sh wrote 0600 into
    POCKET_STATE_DIR (C-2) and baked into the sites vhost's header_up. None
    until the forms feature has actually been rendered into the vhost."""
    try:
        with open(SITES_FORMS_GATE_FILE) as f:
            return f.read().strip() or None
    except OSError:
        return None


def _forms_client_ip():
    """C-3: behind the default CF Tunnel ingress, Caddy's own client address
    for visitor traffic is the LOCAL tunnel daemon — the real visitor is in
    Cf-Connecting-IP (the exact preference chain honeypot-watcher.py's
    parse_line() already proves against this repo's production logs), falling
    back to remote_addr (ProxyFix has already consumed X-Forwarded-For)."""
    return (request.headers.get("Cf-Connecting-IP") or "").strip() \
        or (request.remote_addr or "")


def _forms_rate_ok(site, ip_truncated):
    """One-hour window, per visitor prefix and per site. The form name is not part
    of the key: the visitor chooses it, so a new name per request would mean a
    new allowance per request. Only accepted submissions are recorded, so the
    per-site cap also bounds the size of this dict."""
    now = time.time()
    limits = (((site, ip_truncated), SITES_FORMS_RATE_LIMIT_PER_HOUR),
              ((site, None), SITES_FORMS_SITE_LIMIT_PER_HOUR))
    with _FORMS_RATE_LOCK:
        for key in [k for k, ts in _FORMS_RATE.items() if now - ts[-1] > 3600]:
            del _FORMS_RATE[key]
        recent = {k: [t for t in _FORMS_RATE.get(k, ()) if now - t < 3600] for k, _ in limits}
        if any(len(recent[k]) >= cap for k, cap in limits):
            return False
        for k, _ in limits:
            _FORMS_RATE[k] = recent[k] + [now]
        return True


# Mail is sent from one background thread. A slow mail server would otherwise hold
# the visitor's request, and one of the panel's four request threads, for 10 s.
_FORMS_MAIL_QUEUE = queue.Queue(maxsize=100)
_FORMS_MAIL_LOCK = threading.Lock()
_FORMS_MAIL_THREAD = None


def _forms_mail_worker():
    while True:
        row_id, site, form, fields = _FORMS_MAIL_QUEUE.get()
        try:
            if _forms_relay_email(site, form, fields):
                db = _forms_db()
                conn = db.connect(SITES_FORMS_DB)
                try:
                    db.mark_emailed(conn, row_id)
                finally:
                    conn.close()
        except Exception as ex:
            print(f"[adminweb] form mail failed: {ex}", file=sys.stderr)
        finally:
            _FORMS_MAIL_QUEUE.task_done()


def _forms_queue_email(row_id, site, form, fields):
    """If the queue is full the row stays in the inbox, marked as not emailed."""
    global _FORMS_MAIL_THREAD
    with _FORMS_MAIL_LOCK:
        if _FORMS_MAIL_THREAD is None or not _FORMS_MAIL_THREAD.is_alive():
            _FORMS_MAIL_THREAD = threading.Thread(target=_forms_mail_worker, daemon=True)
            _FORMS_MAIL_THREAD.start()
    try:
        _FORMS_MAIL_QUEUE.put_nowait((row_id, site, form, fields))
    except queue.Full:
        pass


def _forms_relay_email(site, form, fields):
    """Best-effort relay through the bundled Maddy's loopback submission
    listener — the exact smtplib pattern mail-drain.py's inject() already
    runs in production (ehlo -> starttls if offered -> login -> send). Creds
    come from the email module's own 0600 mail-admin.env (ADMIN_USER/
    ADMIN_PASS); a missing file just means "email module not installed" and
    the relay quietly reports False. Never raises. Runs on the mail thread, after
    the row is stored."""
    import smtplib
    from email.message import EmailMessage
    creds = {}
    try:
        with open(os.path.join(SECRETS, "mail-admin.env")) as f:
            for line in f:
                line = line.strip()
                if "=" in line and not line.startswith("#"):
                    k, _, v = line.partition("=")
                    creds[k.strip()] = v.strip()
    except OSError:
        return False
    user, pw = creds.get("ADMIN_USER"), creds.get("ADMIN_PASS")
    if not (user and pw):
        return False
    msg = EmailMessage()
    msg["From"] = user
    msg["To"] = SITES_FORMS_EMAIL_TO or user
    msg["Subject"] = f"[{site}] form '{form}' submission"
    msg.set_content(
        "\n".join(f"{k}: {v}" for k, v in fields.items()) or "(no fields)")
    try:
        s = smtplib.SMTP("127.0.0.1", MAIL_SUBMISSION_PORT, timeout=10)
        try:
            s.ehlo()
            if s.has_extn("starttls"):
                s.starttls()
                s.ehlo()
            s.login(user, pw)
            s.send_message(msg)
        finally:
            try:
                s.quit()
            except Exception:
                pass
        return True
    except Exception:
        return False


@app.route("/__pocket-forms__/submit/<form>", methods=["POST"])
def sites_forms_submit(form):
    """Visitor-facing form receiver. Deliberately NO log_audit here (AD-8):
    audit entries carry full operator IPs by design, and a third-party
    visitor's full address must never be persisted anywhere — the only
    address-shaped thing stored is the /24 (v4) / /48 (v6) truncation."""
    if not (ENABLE.get("sites") and ENABLE.get("sites-forms")):
        abort(404)
    gate = _forms_gate_token()
    got = request.headers.get("X-Pocket-Forms-Gate", "")
    if not (gate and got and hmac.compare_digest(gate, got)):
        # C-2: no valid gate value = this did NOT come through the sites
        # vhost (direct loopback POST, or the admin vhost, which strips the
        # header) — generic 404, indistinguishable from the feature being off.
        abort(404)
    site = (request.headers.get("X-Pocket-Site") or "").strip().lower()
    if not SITE_SUB_RE.fullmatch(site):
        abort(404)
    # The wildcard vhost attributes any hostname, deployed or not. Without this,
    # made-up subdomains would each get their own rate limit and inbox.
    if site not in (_read_sites_registry().get("sites") or {}):
        abort(404)
    if not _FORM_NAME_RE.fullmatch(form):
        abort(400)
    cl = request.content_length
    if cl is None:
        abort(411)
    if cl > SITES_FORMS_MAX_BODY_KB * 1024:
        abort(413)
    items = list(request.form.items())
    if len(items) > SITES_FORMS_MAX_FIELDS:
        abort(413)
    hp_tripped = False
    fields = {}
    for k, v in items:
        if len(k) > 200 or len(v) > SITES_FORMS_MAX_FIELD_LEN:
            abort(413)
        if k == _FORMS_HP_FIELD:
            # AD-9: the trip is recorded as spam=1, the bait value itself is
            # never stored.
            hp_tripped = bool(v.strip())
            continue
        fields[k] = v
    db = _forms_db()
    ip_truncated = db.truncate_ip(_forms_client_ip())
    if not _forms_rate_ok(site, ip_truncated):
        abort(429)
    conn = db.connect(SITES_FORMS_DB)
    try:
        if db.used_bytes(conn) > SITES_FORMS_MAX_DB_MB * 1024 * 1024:
            abort(503, description="inbox full")
        row_id = db.insert(conn, site, form, fields, ip_truncated,
                           request.headers.get("User-Agent", ""), hp_tripped)
        if not hp_tripped and ENABLE.get("sites-forms-email"):
            _forms_queue_email(row_id, site, form, fields)
        if db.gc_due(SITES_FORMS_GC_STAMP):
            # OQ-5: automatic, at most daily — retention is a privacy bound,
            # so it must actually happen without operator memory or a cron.
            db.gc(conn, SITES_FORMS_RETENTION_DAYS, SITES_FORMS_GC_STAMP)
    finally:
        conn.close()
    # A honeypot trip gets the SAME response as success — no signal (AD-9).
    if "application/json" in (request.headers.get("Accept") or ""):
        return json_response({"ok": True}, 200)
    return make_response(
        "<!doctype html><meta charset=utf-8>"
        "<meta name=viewport content='width=device-width,initial-scale=1'>"
        "<title>Thanks</title>"
        "<body style='font-family:system-ui;margin:15vh auto;max-width:28rem;"
        "text-align:center'><h1>Thanks!</h1>"
        "<p>Your submission was received.</p>"
        "<p><a href='javascript:history.back()'>&larr; back</a></p>", 200)


@app.route("/sites/<name>/forms")
@login_required
def sites_forms_inbox(name):
    if not (ENABLE.get("sites") and ENABLE.get("sites-forms")):
        abort(404)
    if not SITE_SUB_RE.fullmatch(name) or name in SITE_RESERVED:
        abort(400)
    include_spam = request.args.get("spam") == "1"
    page, per = _logs_number("page"), 50
    db = _forms_db()
    conn = db.connect(SITES_FORMS_DB)
    try:
        rows, total = db.query(conn, name, include_spam=include_spam,
                               limit=per, offset=page * per)
    finally:
        conn.close()
    csrf = e(new_csrf())
    list_ = ""
    for r in rows:
        try:
            fields = json.loads(r["fields_json"])
        except ValueError:
            fields = {}
        told = "".join(f"<dt>{e(str(k))}</dt><dd>{e(str(v))}</dd>" for k, v in fields.items()) if isinstance(fields, dict) else ""
        marks = ('<span class="pill warn">spam</span>' if r["spam"] else "") + ('<span class=pill>sent by mail</span>' if r["emailed"] else "")
        list_ += (f'<li><input type=checkbox name=id value="{r["id"]}" aria-label="Choose the message of {e(r["ts"])}"><div><header><b>{_when(r["ts"]) or e(r["ts"])}</b><span>form {e(r["form"])}</span>'
                  f'{f"<span>from {e(r["ip_truncated"])}</span>" if r["ip_truncated"] else ""}{marks}</header>{f"<dl>{told}</dl>" if told else "<p class=small>without any field</p>"}</div></li>')
    more = "&spam=1" if include_spam else ""
    pager = (f'<a class="btn small" href="?page={page - 1}{more}">Newer ones</a>' if page > 0 else "") + (f'<a class="btn small" href="?page={page + 1}{more}">Older ones</a>' if (page + 1) * per < total else "")
    seg = f"<nav class=segs aria-label='Which messages'><a href='/sites/{e(name)}/forms'{'' if include_spam else ' aria-current=true'}>Messages</a><a href='/sites/{e(name)}/forms?spam=1'{' aria-current=true' if include_spam else ''}>With spam</a></nav>"
    body = f"""{_page_assets()}
<section class="box answer"><div class=q><span class="chip big">{_ico("mail")}</span><div><h2>What did visitors write on {e(name)}?</h2><p class=ans>{_n(total, "message")}{"" if total else " yet"}.</p>
<p class=small>Kept for {SITES_FORMS_RETENTION_DAYS} days. Of a visitor's address only the first part is stored, never all of it.</p></div></div>
<div class=does>{seg}<a class="btn small" href="/sites?site={e(name)}#st-more">Back to {e(name)}</a></div></section>
<section class=box><form method=post action="/sites/{e(name)}/forms/delete" class=block><input type=hidden name=_csrf value="{csrf}">
{'<label class="small whole" hidden><input type=checkbox id=fm-all> Choose all on this page</label>' if list_ else ""}<ul class=msgs>{list_ or "<li><span></span><p>Nothing here yet. How to put a form on a page: docs/SITES.md.</p></li>"}</ul>
{'<button class="small quietbad" type=submit name=mode value=selected>Delete the chosen ones</button>' if list_ else ""}<button class="small quietbad" type=submit name=mode value=spam>Delete all spam</button></form>
{f"<p class=pager>{pager}</p>" if pager else ""}</section>"""
    return render(f"forms — {name} — {BRAND} admin", body)


# ── Analytics-lite (SPEC-DIFFERENTIATORS §9, AD-10/11/12) ────────────────────
_ANALYTICS_MOD = None
_SITES_ANALYTICS_CACHE = {"ts": 0.0, "agg": None}
_SITES_ANALYTICS_LOCK = threading.Lock()


def _analytics_mod():
    """Lazy path-load of scripts/sites/analytics.py — same out-of-tree-copy
    reasoning as _forms_db() above."""
    global _ANALYTICS_MOD
    if _ANALYTICS_MOD is None:
        import importlib.util
        p = os.path.join(SCRIPTS, "sites", "analytics.py")
        spec = importlib.util.spec_from_file_location("pocket_sites_analytics", p)
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        _ANALYTICS_MOD = mod
    return _ANALYTICS_MOD


def _sites_analytics_cached():
    """The whole-registry aggregate, recomputed at most once per TTL — the
    identical module-level dict+lock shape as gather_stats_cached()/
    _site_probes(). One parse serves every site's page (the log is shared;
    per-site slicing is free)."""
    now = time.time()
    with _SITES_ANALYTICS_LOCK:
        if _SITES_ANALYTICS_CACHE["agg"] is not None \
                and now - _SITES_ANALYTICS_CACHE["ts"] < SITES_ANALYTICS_CACHE_TTL_S:
            return _SITES_ANALYTICS_CACHE["agg"]
    mod = _analytics_mod()
    cut = []                                            # of a long log the newest lines count, not the oldest
    agg = mod.aggregate(
        mod.iter_log_lines(LOGS, SITES_ANALYTICS_RETENTION_DAYS, SITES_ANALYTICS_MAX_LINES, cut),
        DOMAIN, max_lines=SITES_ANALYTICS_MAX_LINES)
    agg["truncated"] = agg["truncated"] or bool(cut)
    with _SITES_ANALYTICS_LOCK:
        _SITES_ANALYTICS_CACHE["ts"] = now
        _SITES_ANALYTICS_CACHE["agg"] = agg
    return agg


@app.route("/sites/<name>/analytics")
@login_required
def sites_analytics(name):
    if not (ENABLE.get("sites") and ENABLE.get("sites-analytics")):
        abort(404)
    if not SITE_SUB_RE.fullmatch(name) or name in SITE_RESERVED:
        abort(400)
    try:
        agg = _sites_analytics_cached()
    except Exception:
        # Isolated failure (unreadable log dir, etc.) — the rest of the panel
        # is unaffected, matching _read_sites_registry()'s degrade convention.
        log_audit("sites-analytics", name=name, ok=False, reason="aggregate-failed")
        abort(500)
    s = agg["sites"].get(name)
    visits = _site_visits(0)
    if s is None:
        answer, stats = "Nobody yet.", "<section class=box><p>No traffic recorded for this site yet, or the web server's log has begun anew since.</p></section>"
    else:
        mine = (visits or {"days": {}})["days"].get(name, {})
        today = int(time.time() // 86400)
        first = max(today - 29, min(mine) if mine else today)
        top = max([v[1] for v in mine.values()] or [1])
        bars = "".join(f'<span><i style="--h:{mine.get(d, [0, 0])[1] / top:.3f}" data-d={d * 86400} data-w="{_n(mine.get(d, [0, 0])[1], "visitor")}" data-m="{_n(mine.get(d, [0, 0])[0], "request")}"></i>'
                       f'<b class=sr>{time.strftime("%d %b", time.gmtime(d * 86400))}: {_n(mine.get(d, [0, 0])[1], "visitor")}</b></span>' for d in range(first, today + 1))
        many = s["top_paths"][0][1] if s["top_paths"] else 1
        pages_ = "".join(f"<li><span>{e(_LOG_CONTROL.sub(' ', path))}</span><b>{c}</b><i class=sb><i style='width:{max(1, 100 * c / many):.1f}%'></i></i></li>" for path, c in s["top_paths"])
        answer = f"About {_n(s['approx_unique_visitors'], 'visitor')}."
        stats = f"""{f'<section class=box><h2><span class=chip>{_ico("chart")}</span>Visitors, day by day</h2><div class=days>{bars}</div><p class=cap2><span>{time.strftime("%d %b", time.gmtime(first * 86400)).lstrip("0")}</span><span>today</span></p></section>' if mine else ""}
<div class=grid2><section class=box><h2><span class=chip>{_ico("page")}</span>Most looked at</h2><ul class=bars2>{pages_}</ul></section>
<section class=box><h2><span class=chip>{_ico("server")}</span>What the web server answered</h2><dl class=facts>
<div><dt>With a page</dt><dd>{s["status_2xx"]}</dd></div><div><dt>Unchanged</dt><dd>{s["status_3xx"]}, or sent on to another address</dd></div><div><dt>Not there</dt><dd>{s["status_4xx"]}</dd></div><div><dt>Own errors</dt><dd>{s["status_5xx"]}</dd></div>
<div><dt>Sent</dt><dd>{human_bytes(s["bytes_hint"])}</dd></div></dl></section></div>"""
    body = f"""{_page_assets()}
<section class="box answer"><div class=q><span class="chip big">{_ico("chart")}</span><div><h2>Who came by {e(name)}?</h2><p class=ans>{answer}</p>
<p>{f"{_n(s['requests'], 'request')} for pages, pictures and other files, as far back as the web server's log goes, at most {SITES_ANALYTICS_RETENTION_DAYS} days." if s else ""}</p></div></div>
<p class=small style="grid-column:1/-1">Counted from the web server's log, without cookies and without a script on your pages. Visitors are told apart by the first part of their address, which is forgotten after counting: neighbours count as one, and robots count too.{f" The log is long: only its newest {SITES_ANALYTICS_MAX_LINES:,} lines were counted, back to <span class=sh>{_when_ts(agg['since'])}</span>." if agg.get("truncated") and agg.get("since") else ""}</p>
<div class=does><a class="btn small" href="/sites?site={e(name)}#st-more">Back to {e(name)}</a></div></section>
{stats}"""
    return render(f"analytics — {name} — {BRAND} admin", body)


@app.route("/sites/<name>/forms/delete", methods=["POST"])
@login_required
def sites_forms_delete(name):
    if not (ENABLE.get("sites") and ENABLE.get("sites-forms")):
        abort(404)
    if not SITE_SUB_RE.fullmatch(name) or name in SITE_RESERVED:
        abort(400)
    if not csrf_ok():
        abort(403)
    mode = request.form.get("mode", "selected")
    db = _forms_db()
    conn = db.connect(SITES_FORMS_DB)
    try:
        if mode == "spam":
            n = db.delete_spam(conn, name)
        else:
            try:
                ids = [int(i) for i in request.form.getlist("id")]
            except ValueError:
                abort(400)
            n = db.delete_ids(conn, name, ids)
    finally:
        conn.close()
    log_audit("sites-forms-delete", name=name, mode=mode, rows=n, ok=True)
    flash_msg(f"{_n(n, 'message')} deleted." if n else "Nothing was deleted: no message was chosen." if mode != "spam" else "There was no spam.", "ok" if n else "warn")
    return redirect(url_for("sites_forms_inbox", name=name))


@app.route("/sites/health.json")
@login_required
def sites_health_json():
    if not ENABLE.get("sites"):
        abort(404)
    return json_response(_site_probes(), 200)


@app.route("/sites/deploy-log/<job_id>")
@login_required
def sites_deploy_log(job_id):
    if not ENABLE.get("sites"):
        abort(404)
    if not _SITE_JOB_RE.fullmatch(job_id):
        abort(400)
    sid = session["csrf"]        # not the cookie: it is written again with each page

    def stream():
        with _SITE_SSE_SESSIONS_LOCK:
            full = _SITE_SSE_SESSIONS.get(sid, 0) >= _SITE_SSE_MAX_PER_SESSION
            if not full:
                _SITE_SSE_SESSIONS[sid] = _SITE_SSE_SESSIONS.get(sid, 0) + 1
        if full:
            yield "event: toomany\ndata: {}\n\n"
            return
        try:
            log_path = os.path.join(LOGS, f"site-deploy-{job_id}.log")
            state_path = os.path.join(STATE, f"site-job-{job_id}.json")
            pos, t0 = 0, time.time()
            while True:
                if time.time() - t0 > _SITE_SSE_MAX_DURATION_S:
                    yield 'data: {"state":"failed","error":"stream timeout"}\n\n'
                    return
                new_text = None
                try:
                    with open(log_path) as f:
                        f.seek(pos)
                        new_text = f.read()
                        pos = f.tell()
                except OSError:
                    pass
                state, error = "running", None
                try:
                    with open(state_path) as f:
                        j = json.load(f)
                    state, error = j.get("state", "running"), j.get("error")
                except Exception:
                    pass
                yield "data: " + json.dumps({
                    "line": new_text.rstrip("\n") if new_text else None,
                    "state": state, "error": error,
                }) + "\n\n"
                if state in ("done", "failed"):
                    return
                time.sleep(1)
        except GeneratorExit:
            return
        finally:
            with _SITE_SSE_SESSIONS_LOCK:
                n = _SITE_SSE_SESSIONS.get(sid, 1) - 1
                if n <= 0:
                    _SITE_SSE_SESSIONS.pop(sid, None)
                else:
                    _SITE_SSE_SESSIONS[sid] = n
    r = make_response(stream(), 200)
    r.headers["Content-Type"] = "text/event-stream"
    r.headers["Cache-Control"] = "no-cache"
    r.headers["X-Accel-Buffering"] = "no"
    r.headers["Connection"] = "keep-alive"
    return r


@app.route("/sites/job/<job_id>")
@login_required
def sites_job_status(job_id):
    # §10's own sketch omits this gate; added for consistency with §5's "every
    # route" rule (a disabled Sites module should 404 everywhere, not just on
    # the SSE route) — see the deviations note in the implementation report.
    if not ENABLE.get("sites"):
        abort(404)
    if not _SITE_JOB_RE.fullmatch(job_id):
        abort(400)
    if request.args.get("html"):                            # the page's own script shows it
        job = _site_job(job_id)
        return json_response({"state": job["state"], "html": _site_job_html(job)}, 200)
    try:
        with open(os.path.join(STATE, f"site-job-{job_id}.json")) as f:
            j = json.load(f)
    except Exception:
        j = {"state": "running"}
    return json_response(j, 200)


@app.route("/sites/<name>/rollback", methods=["POST"])
@login_required
def sites_rollback(name):
    if not ENABLE.get("sites"):
        abort(404)
    if not csrf_ok():
        abort(403)
    if not SITE_SUB_RE.fullmatch(name):
        abort(400)
    release = (request.form.get("release") or "").strip()
    reg = _read_sites_registry()
    site = reg.get("sites", {}).get(name)
    if not site:
        flash_msg(f"unknown site: {name}", "err")
        return redirect(url_for("sites_page"))
    if release and release not in site.get("releases", []):
        flash_msg("unknown release id", "err")
        return redirect(url_for("sites_page"))
    argv = [name] + ([release] if release else [])
    rc, out = run_script_argv(SITES_ROLLBACK_SCRIPT, argv, timeout=60)  # fast, synchronous (AD-5)
    log_audit("sites-rollback", name=name, release=release or "previous", rc=rc)
    flash_msg(f"{name}: the {'version you chose' if release else 'version before'} is online." if rc == 0 else
              f"{name}: going back did not work: {redact_secrets(out)[:300]}", "ok" if rc == 0 else "err")
    return redirect(url_for("sites_page", site=name) + "#st-more")


@app.route("/sites/<name>/delete", methods=["GET", "POST"])
@login_required
def sites_delete(name):
    if not ENABLE.get("sites"):
        abort(404)
    if not SITE_SUB_RE.fullmatch(name):
        abort(400)
    reg = _read_sites_registry()
    site = reg.get("sites", {}).get(name)
    if not site:
        abort(404)  # no probing for undeployed names via this route (AD-6)
    url = site.get("url") or f"https://{name}.{DOMAIN}"
    meta = DANGER_META["site-delete"]

    if request.method == "POST":
        if not csrf_ok():
            abort(403)
        typed_phrase = request.form.get("phrase", "").strip().lower()
        typed_yes    = request.form.get("yes", "").strip().lower()
        pw           = request.form.get("password", "")
        if typed_phrase != meta["phrase"]:
            flash_msg(f"phrase mismatch — type exactly: {meta['phrase']}", "err")
            return redirect(url_for("sites_delete", name=name, stage=2))
        if typed_yes != "yes":
            flash_msg("you must literally type 'yes' to confirm", "err")
            return redirect(url_for("sites_delete", name=name, stage=2))
        if not pw or not confirm_password(pw):
            log_audit("sites-delete", name=name, ok=False, reason="bad-password")
            flash_msg("password incorrect — re-auth required", "err")
            return redirect(url_for("sites_delete", name=name, stage=2))
        # Synchronous (AD-6): unlink a dir tree + rewrite the registry, no build.
        rc, out = run_script_argv(SITES_DELETE_SCRIPT, [name, "--yes"], timeout=60)
        log_audit("sites-delete", name=name, ok=(rc == 0), rc=rc)
        flash_msg(f"{name} was deleted." if rc == 0 else f"{name} could not be deleted: {redact_secrets(out)[:300]}",
                  "ok" if rc == 0 else "err")
        return redirect(url_for("sites_page"))

    impact_html = "\n".join(f"<li>{e(x)}</li>" for x in meta["impact"])
    stage = request.args.get("stage", "1")

    if stage == "1":
        body = f"""
<div class="box danger-zone">
<h2>{_mark("alert", "warn")}Delete site — review</h2>
<div class=warn-box>
<p><strong>Site:</strong> <code>{e(name)}</code> — <a href="{e(url)}" target=_blank rel=noopener>{e(url)}</a></p>
<strong>Impact:</strong>
<ul>{impact_html}</ul>
<p><strong>Reversibility:</strong> NOT reversible.</p>
</div>
<p class=small style="margin-top:1rem">If you really want to delete this site, click Continue. The next page asks for the typed phrase, the literal word <code>yes</code>, and your password.</p>
<form method=get action="{url_for('sites_delete', name=name)}">
<input type=hidden name=stage value="2">
<button type=submit class=danger>Continue →</button>
<a href="/sites" class="btn small">cancel</a>
</form>
</div>"""
        return render("review delete site", body)

    body = f"""
<div class="box danger-zone">
<h2>{_mark("alert", "warn")}Delete site — final confirm</h2>
<div class=warn-box>
<p><strong>Site:</strong> <code>{e(name)}</code> — {e(url)}</p>
<p class=small><a href="{url_for('sites_delete', name=name)}">← back to impact summary</a></p>
</div>
<form method=post>
<input type=hidden name=_csrf value="{e(new_csrf())}">
<p>1. Type exactly <code>{e(meta['phrase'])}</code>:</p>
<input name=phrase type=text autocomplete=off required placeholder="{e(meta['phrase'])}">
<p>2. Type literally <code>yes</code>:</p>
<input name=yes type=text autocomplete=off required placeholder="yes" pattern="[Yy][Ee][Ss]" maxlength=3>
<p>3. Re-enter your admin password:</p>
<input name=password type=password autocomplete=current-password required>
<button type=submit class=danger>delete site</button>
<a href="/sites" class="btn small">cancel</a>
</form>
</div>"""
    return render("confirm delete site", body)


@app.route("/sites/<name>/qr.svg")
@login_required
def sites_qr(name):
    if not ENABLE.get("sites"):
        abort(404)
    if not SITE_SUB_RE.fullmatch(name):
        abort(400)
    url = f"https://{name}.{DOMAIN}"
    # QR encodes ONLY the public URL (never a secret) — mirrors /dav's segno
    # usage. Unlike /dav (which embeds an <img> via a data: URI inside an HTML
    # page, so svg_inline()'s HTML5-fragment form is fine there), this route
    # SERVES the SVG as its own standalone image/svg+xml resource — that needs
    # a complete, namespaced SVG document, so save(..., kind="svg") is used
    # instead of svg_inline() (which deliberately omits the XML declaration
    # AND the xmlns attribute, and would not render as a standalone <img src>
    # target in most browsers).
    try:
        import io
        import segno  # type: ignore
        buf = io.BytesIO()
        segno.make(url, error="m").save(buf, kind="svg", scale=5, border=2)
        svg = buf.getvalue().decode("utf-8")
    except Exception:
        abort(404)  # the card's <details> just shows a broken-image icon; no extra UX beyond that
    r = make_response(svg, 200)
    r.headers["Content-Type"] = "image/svg+xml"
    r.headers["Cache-Control"] = "public, max-age=300"
    return r


@app.route("/sites/rebuild-registry", methods=["POST"])
@login_required
def sites_rebuild_registry():
    if not ENABLE.get("sites"):
        abort(404)
    if not csrf_ok():
        abort(403)
    rc, out = run_script("sites-rebuild-registry")
    log_audit("sites-rebuild-registry", rc=rc)
    flash_msg("The list of sites was read again." if rc == 0
              else f"The list of sites could not be read again: {redact_secrets(out)[:300]}", "ok" if rc == 0 else "err")
    return redirect(url_for("sites_page"))


@app.route("/sites/apply-vhost", methods=["POST"])
@login_required
def sites_apply_vhost():
    if not ENABLE.get("sites"):
        abort(404)
    if not csrf_ok():
        abort(403)
    ok2, logname = run_script_detached("sites-apply-vhost")
    log_audit("sites-apply-vhost", started=ok2)
    flash_msg("The web server is being set up again. What it says is in Logs, under Installs and updates." if ok2
              else "It could not be started. Look into Logs, under Installs and updates.", "ok" if ok2 else "err")
    return redirect(url_for("sites_page"))


# ---------- observability: metrics history + problems view ----------
def _read_metrics(limit=1500):
    """Tail the JSONL metrics ring (newest `limit` samples) as a list of dicts.
    Best-effort: a missing/half-written line is skipped, never raised."""
    try:
        with open(METRICS_LOG, errors="replace") as fh:
            lines = fh.readlines()[-limit:]
    except OSError:
        return []
    out = []
    for ln in lines:
        ln = ln.strip()
        if not ln:
            continue
        try:
            out.append(json.loads(ln))
        except ValueError:
            continue
    return out


def _svg_spark(vals, w=260, h=46, pad=3):
    """Inline SVG sparkline from a series (None entries skipped). Reuses the
    existing svg.spark .ln/.ar CSS so it inherits the theme's accent colour."""
    pts_vals = [v for v in vals if isinstance(v, (int, float))]
    if len(pts_vals) < 2:
        return '<p class=small>not enough data yet</p>'
    mn, mx = min(pts_vals), max(pts_vals)
    rng = (mx - mn) or 1.0
    n = len(pts_vals)
    coords = []
    for i, v in enumerate(pts_vals):
        x = (i / (n - 1)) * (w - 2 * pad) + pad
        y = (h - pad) - ((v - mn) / rng) * (h - 2 * pad)
        coords.append(f"{x:.1f},{y:.1f}")
    d = "M" + " ".join(coords)
    ar = d + f" {w - pad:.1f},{h - pad:.1f} {pad:.1f},{h - pad:.1f}Z"
    return (f'<svg class=spark width="{w}" height="{h}" viewBox="0 0 {w} {h}" '
            f'preserveAspectRatio=none style="width:100%"><path class=ar d="{ar}">'
            f'</path><path class=ln d="{d}"></path></svg>')


def _svg_health_strip(samples, cols=96, w=576, h=22):
    """A 24h health strip: one column per ~15min bucket, green when no service was
    DEGRADED in that window, red when one was, grey when there is no sample."""
    now = int(time.time())
    span = 24 * 3600
    start = now - span
    buckets = [None] * cols  # None=no data, 0=ok, 1=problem
    for s in samples:
        ts = s.get("ts")
        if not isinstance(ts, (int, float)) or ts < start:
            continue
        idx = int((ts - start) / span * cols)
        idx = max(0, min(cols - 1, idx))
        deg = s.get("deg")
        prob = 1 if (isinstance(deg, (int, float)) and deg > 0) else 0
        buckets[idx] = prob if buckets[idx] is None else max(buckets[idx], prob)
    cw = w / cols
    rects = []
    for i, b in enumerate(buckets):
        fill = ("var(--border)" if b is None
                else "var(--danger)" if b == 1 else "var(--accent)")
        rects.append(f'<rect x="{i * cw:.1f}" y="0" width="{cw + 0.6:.1f}" '
                     f'height="{h}" style="fill:{fill}"></rect>')
    return (f'<svg width="{w}" height="{h}" viewBox="0 0 {w} {h}" '
            f'preserveAspectRatio=none style="width:100%;border-radius:6px;display:block">'
            f'{"".join(rects)}</svg>')


@app.route("/metrics")
@login_required
def metrics_page():
    if not ENABLE.get("metrics"):
        body = """
<div class=box>
<h2>Metrics</h2>
<p>The metrics sampler is not enabled. Set <code>ENABLE_METRICS=true</code> in
<code>.env</code> and re-run <code>scripts/install.sh --force</code> (or pick it in
<code>./setup.sh</code>). It records CPU/memory/disk/temperature/load once a minute
into a tiny capped file the panel charts here. See docs/OBSERVABILITY.md.</p>
</div>"""
        return render(f"metrics — {BRAND} admin", body)

    samples = _read_metrics(1500)
    if not samples:
        body = f"""
<div class=box>
<h2>Metrics</h2>
<p>No samples yet — the sampler may have just started (it writes one sample every
~minute to <code>{e(METRICS_LOG)}</code>). Refresh shortly.</p>
</div>"""
        return render(f"metrics — {BRAND} admin", body)

    last = samples[-1]

    def card(key, label, unit, fmt="{:.0f}"):
        vals = [s.get(key) for s in samples]
        present = [v for v in vals if isinstance(v, (int, float))]
        cur = last.get(key)
        cur_s = (fmt.format(cur) if isinstance(cur, (int, float)) else "—") + unit
        if present:
            stat = (f"min {min(present):.0f}{unit} · "
                    f"avg {sum(present) / len(present):.0f}{unit} · "
                    f"max {max(present):.0f}{unit}")
        else:
            stat = "no data for this metric"
        return f"""
<div class=box>
<h3>{e(label)}</h3>
<div class=val style="font-size:1.6rem;font-weight:700;line-height:1">{e(cur_s)}</div>
{_svg_spark(vals)}
<p class=small>{e(stat)} · {len(present)} samples</p>
</div>"""

    cards = (card("cpu", "CPU busy", "%") + card("mem", "memory used", "%")
             + card("l1", "load (1m)", "", "{:.2f}") + card("temp", "temperature", "°C")
             + card("disk", "disk used", "%") + card("batt", "battery", "%"))

    health = _svg_health_strip(samples)
    span_h = (last.get("ts", 0) - samples[0].get("ts", 0)) / 3600.0
    body = f"""
<div class=box>
<h2><span class=chip>{_ico("chart")}</span>24h service health</h2>
<p class=small>green = all services healthy · red = a service was crash-looping (DEGRADED) · grey = no sample</p>
{health}
</div>
<div class=cardgrid>{cards}</div>
<p class=small>Sampled by scripts/ops/metrics-sampler.py into <code>{e(METRICS_LOG)}</code>
(~{span_h:.1f}h shown, {len(samples)} samples). See docs/OBSERVABILITY.md.</p>
"""
    return render(f"metrics — {BRAND} admin", body)


# ---------- Radicale "connect device" card (optional — ENABLE_RADICALE) ----------
# A READ-ONLY onboarding helper for the CalDAV/CardDAV server: it renders the
# base URL + a scannable QR so a phone (DAVx5) or desktop (Thunderbird/iOS/Apple)
# can be pointed at dav.<domain> without typing the URL by hand. The PASSWORD is
# NEVER embedded — the QR carries only the public service URL + username; the user
# still types their own password in the client. The QR is built server-side with
# the pure-Python `segno` lib (lazy import → graceful degrade to the plain URL card
# if it is not installed).
_DAV_USER_RE = re.compile(r"^[A-Za-z0-9._-]{1,64}$")


@app.route("/dav")
@login_required
def dav_connect_page():
    if not ENABLE.get("radicale"):
        body = """
<div class=box>
<h2>Calendar &amp; contacts</h2>
<p>Radicale (CalDAV/CardDAV) is not enabled. Set <code>ENABLE_RADICALE=true</code>
in <code>.env</code> and re-run <code>scripts/install.sh --force</code> (or pick it
in <code>./setup.sh</code>). See docs/DAV.md.</p>
</div>"""
        return render(f"calendar — {BRAND} admin", body)

    # Username: from ?user= (validated) else the configured admin user. NOT a secret.
    user = request.args.get("user", "").strip() or ADMIN_USER
    if not _DAV_USER_RE.match(user):
        user = ADMIN_USER

    base_url = f"https://dav.{DOMAIN}/{user}/"
    discovery = f"https://dav.{DOMAIN}/"

    # QR encodes ONLY the public base URL (no password). Lazy import so a missing
    # segno never breaks the panel — we just show the URL card instead.
    qr_html = ""
    try:
        import segno  # type: ignore
        src = segno.make(base_url, error="m").svg_data_uri(scale=5, border=2)
        qr_html = (
            f'<div style="text-align:center;margin:.6rem 0">'
            f'<img src="{src}" alt="CalDAV/CardDAV QR for {e(user)}" '
            f'style="width:220px;height:220px;background:#fff;padding:8px;border-radius:10px">'
            f'</div>'
        )
    except Exception:
        qr_html = (
            '<div class=warn-box>QR rendering needs the <code>segno</code> Python '
            'package (it is installed with the admin panel by default). Use the URL '
            'below to set up your client manually.</div>'
        )

    body = f"""
<div class=box>
<h2><span class=chip>{_ico("calendar")}</span>Connect a calendar / contacts client</h2>
<p class=small>For DAVx5 (Android), Thunderbird, iOS/macOS Calendar &amp; Contacts.
The QR and URL carry only the public service address and your username —
<strong>never your password</strong>. You still type your password in the client.</p>
{qr_html}
<table>
<tr><td>Username</td><td><code>{e(user)}</code></td></tr>
<tr><td>CalDAV / CardDAV URL</td><td><code>{e(base_url)}</code></td></tr>
<tr><td>Auto-discovery (DAVx5)</td><td><code>{e(discovery)}</code></td></tr>
</table>
<p class=small><strong>DAVx5 (Android):</strong> Add account → "Login with URL and user
name" → scan this QR (or paste the auto-discovery URL) → enter your password.
<br><strong>iOS / macOS / Thunderbird:</strong> add a CalDAV (and a CardDAV) account
using the CalDAV/CardDAV URL above, username <code>{e(user)}</code>, and your password.</p>
<p class=small>Show the card for another user: <code>/dav?user=&lt;name&gt;</code>.
Reminder: Cloudflare Access must allow native clients on <code>dav.{e(DOMAIN)}</code>
via a SERVICE-TOKEN exemption (DAV clients cannot complete an interactive login).
See docs/DAV.md.</p>
</div>"""
    return render(f"calendar — {BRAND} admin", body)


def _watch_html():
    """The page Problems: what the rounds found besides services, how old that is, open addresses, and the two buttons."""
    if not _script_present("alerts-check"):
        return ""
    watch = _watch()
    hosts, opened = watch["addresses"], {str(p.get("name")): _when(p["since"]) for p in watch["problems"] if p["kind"] == "exposed"}
    found = [p for p in _watch_problems() if not (p["kind"] == "exposed" and str(p.get("name")) in hosts)]      # these are in the second box
    on = watch["fresh"] or ENABLE.get("alerts") or _switch("ENABLE_ASSISTANT") == "true"
    rows, buttons = "", ""
    for p in found:
        page_ = {"backup": '<a href="/backups">Backups</a>', "lost": '<a href="/backups">Backups</a>', "smaller": '<a href="/backups">Backups</a>', "restore": '<a href="/backups">Backups</a>'}.get(p["kind"], '<a href="/stats">Stats</a>')
        muted = ". You get no message about it: ALERT_SKIP in .env" if p.get("muted") else ""
        rows += f'<li><p><b>{e(p["text"])}</b><small>since {_when(p["since"]) or "?"}{muted}</small></p>{page_}</li>'
    if watch["fresh"]:
        pill = f'<span class="pill {"down" if found else "ok"}">checked {human_seconds(max(0, watch["age"])) + " ago" if watch["age"] >= 60 else "just now"}</span>'
        mute = watch["phone"] and watch["phone"].get("battery") is None and watch["phone"].get("plugged") is None
        rows = rows or f"<li><p>Nothing is wrong.<small>{'Storage and the age of your backups. Power and battery could not be read: that needs the Termux:API app' if mute else 'Power, battery, storage and the age of your backups'}</small></p></li>"
    elif on:
        pill = f'<span class="pill warn">{"not checked for " + human_seconds(watch["age"]) if watch["age"] is not None else "not checked yet"}</span>'
        rows = ("<li><p><b>The checks don't run</b><small>They need the watchdog, which looks every 15 minutes. Install the Termux:API app, open it once, then run "
                "<code>bash scripts/steps/75-install-boot.sh</code> in Termux</small></p></li>")
    else:
        pill = "<span class=pill>off</span>"
        rows = ("<li><p>The phone can look every 15 minutes at its power, battery, storage, services and backups, and send you a message when something is wrong."
                "<small>Switch it on with <code>./setup.sh</code> in Termux. See docs/ALERTS.md</small></p></li>")
    if on:
        buttons = f'<hr>{action_btn("alerts-check", "Check now")} {action_btn("alerts-test", "Send a test message")}'
    asked = _when(str(watch["asked"]))
    gone = lambda a: f"It was open to everybody when it last answered, {_when(str(a.get('seen'))) or 'some time ago'}. Since then nobody knows. " if a.get("unanswered") else ""  # noqa: E731
    who = "".join(f'<li><p><b>{e(h)}</b><small>{f"since {opened[h]}. " if opened.get(h) else ""}{gone(a)}{say}</small></p><span class="pill {cls}">{"was open" if gone(a) else word}</span></li>'
                  for result, cls, word, say in (("open", "down", "open to everybody", "It has no login. Put Cloudflare Access or the sign-in gateway in front: docs/APP_AUTH.md"),
                                                 ("unsure", "warn", "can't tell", "It shows a page without a sign-in. Has it a login of its own?"))
                  for h, a in sorted(hosts.items()) if a.get("result") == result)
    # No answer is no all-clear: ops/exposure-check.py keeps an open one until it was seen closed, and here stands how many answered.
    silent = sorted(h for h, a in hosts.items() if a.get("result") == "no answer")
    n = len(hosts) - len(silent)
    if hosts and not n:
        who = f'<li><p><b>Nobody knows.</b> Not one of {len(hosts)} address{"" if len(hosts) == 1 else "es"} answered.<small>Is the phone offline, or the tunnel down?</small></p><span class="pill warn">no answer</span></li>'
    elif hosts:
        none = (f'None of {n} address{"" if n == 1 else "es"} is open to everybody.' if not silent else
                f"None of the {n} addresses that answered is open to everybody." if n > 1 else "The 1 address that answered is not open to everybody.")
        who = ("" if any(a.get("result") == "open" for a in hosts.values()) else f"<li><p>{none}</p></li>") + who + (
            f'<li><p>No answer from {e(_names(silent))}.<small>So nobody knows who can reach {"it" if len(silent) == 1 else "them"}</small></p><span class="pill warn">no answer</span></li>' if silent else "")
    who = who or "<li><p>Never asked. <small>In Termux: <code>bash scripts/ops/exposure-check.sh</code></small></p></li>"
    return f"""<div class=grid2 style="margin-top:var(--s-4)"><section class=box><h2><span class=chip>{_ico("phone")}</span>Phone and backups {pill}</h2>
<ul class=doing>{rows}</ul>{buttons}</section>
<section class=box><h2><span class=chip>{_ico("shield")}</span>Who can reach your apps?</h2>
<ul class=doing>{who}</ul>{f"<p class=small>Asked at {asked}, over the internet and without a sign-in.</p>" if asked else ""}</section></div>"""


@app.route("/problems")
@login_required
def problems_page():
    h = gather_health()
    degraded = [p for p in h["procs"] if p.get("degraded")]
    down = [p for p in h["procs"] if not (p["alive"] or p["degraded"] or p["stopped"] or p["pending"])]
    survived = [p for p in h["procs"] if p["survived"]]
    http_fail = [r for r in h["http"] if not (r["ok"] or r["stopped"] or r["pending"])]

    if not (degraded or down or survived or http_fail):
        rest = " that the panic left on" if panic_mode() else ""
        every = lambda n, what: f"All {n} {what}s{rest} are" if n != 1 else f"The only {what}{rest} is"  # noqa: E731
        body = f"""
{_panic_banner()}<div class=box>
<h2>{_mark("check")}{"All services run" if _watch_problems() else "No problems"}</h2>
<p>{every(h['summary']['proc_total'], "service")} running. {every(h['summary']['http_total'], "endpoint probe")} green.</p>
<p>{action_btn("run-doctor", "run doctor", "small")}<span class=small> &nbsp;read-only preflight check</span></p>
<a href="/">← dashboard</a> &nbsp; <a href="/health">full health →</a>
</div>
{_watch_html()}"""
        return render(f"problems — {BRAND} admin", body)

    def _restart_for(name):
        key = f"restart-{name}"
        return action_btn(key, f"restart {name}", "small danger") if key in SCRIPTS_OK else ""

    rows = []
    for p in degraded:
        info = e(p["degraded"] or "")
        hint = ("DB may be corrupt — see scripts/ops/restore.sh"
                if p["name"] == "matrix" else "check this service's log")
        rows.append(
            f'<div class=box><h3><span class="dot degraded"></span>{e(p["name"])} '
            f'— crash-looping</h3><pre>{info}</pre>'
            f'<p class=small>{hint}</p>'
            f'<p>{_restart_for(p["name"])} '
            f'<a href="/logs/{e(p["name"])}" class="btn small">view log</a></p></div>')
    for p in down:
        rows.append(
            f'<div class=box><h3><span class="dot down"></span>{e(p["name"])} '
            f'— not running{_since(p["name"])}</h3>'
            f'<p>{_restart_for(p["name"])} '
            f'<a href="/logs/{e(p["name"])}" class="btn small">view log</a></p></div>')
    for p in survived:
        rows.append(
            f'<div class=box><h3><span class="dot degraded"></span>{e(p["name"])} — still running</h3>'
            f'<p>The panic should have stopped it (pid {p["pid"]}). Run <code>scripts/ops/panic-'
            f'{e(panic_mode())}.sh</code> again, or stop that process in Termux.</p></div>')
    http_html = ""
    if http_fail:
        items = "".join(
            f'<li>{e(r["name"])}: '
            f'{("HTTP " + str(r["code"])) if r["code"] else "unreachable"}'
            f'{(" — " + e(r["error"])) if r.get("error") else ""}{_since(r["service"])}</li>'
            for r in http_fail)
        http_html = (f'<div class=box><h3>endpoint probes failing</h3>'
                     f'<ul>{items}</ul>'
                     f'<p class=small>An app behind Cloudflare Access may answer 302 '
                     f'to its login — that is expected, not an outage.</p></div>')

    body = f"""
{_panic_banner()}<div class="flash err">{len(degraded)} crash-looping · {len(down)} down · {len(http_fail)} probe failure(s)</div>
<p>{action_btn("run-doctor", "run doctor", "small")}
{'' if panic_mode() else '<a href="/confirm/restart-stack" class="btn danger small">full-stack restart…</a>'}
<a href="/health" class="btn small">full health →</a></p>
<div class=cardgrid>{''.join(rows)}</div>
{http_html}
{_watch_html()}
"""
    return render(f"problems — {BRAND} admin", body)


# ---------- Matrix user management (optional — ENABLE_USER_ADMIN) ----------
# These drive continuwuity's admin command room through fixed-argv ops/user-*.sh
# (no shell, validated input). Every write op requires a CSRF token + a password
# re-auth + an audit-log entry; deactivation additionally requires retyping the
# exact user id. continuwuity returns generated passwords in its room reply, so
# those land in the admin room history — see docs/USERS.md.
_VALID_LOCALPART = re.compile(r"^[a-z0-9][a-z0-9._=-]{0,63}$")
_VALID_MXID = re.compile(r"^@[a-z0-9._=/+-]+:[A-Za-z0-9.:-]+$")
# op -> (script, value-kind, needs_typed_confirm)
_USER_OPS = {
    "create":     ("user-create.sh",         "localpart", False),
    "reset":      ("user-reset-password.sh",  "localpart", False),
    "suspend":    ("user-suspend.sh",         "user",      False),
    "unsuspend":  ("user-unsuspend.sh",       "user",      False),
    "deactivate": ("user-deactivate.sh",      "user",      True),
    "invite":     ("user-invite.sh",          "count",     False),
}


def run_user_op(script, *args, timeout=90):
    """Run an ops/user-*.sh with FIXED, pre-validated argv (no shell)."""
    cmd = ["bash", os.path.join(SCRIPTS, "ops", script), *args]
    try:
        p = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
        return p.returncode, (p.stdout + p.stderr)
    except subprocess.TimeoutExpired:
        return -1, f"timed out after {timeout}s"
    except Exception as ex:
        return -2, str(ex)


@app.route("/users")
@login_required
def users_page():
    if not ENABLE.get("user-admin"):
        body = """
<div class=box>
<h2>Users</h2>
<p>Matrix user management is not enabled. Set <code>ENABLE_USER_ADMIN=true</code>
in <code>.env</code> and re-run <code>scripts/install.sh --force</code> (or pick it
in <code>./setup.sh</code>). It drives the homeserver's admin command room. See
docs/USERS.md.</p>
</div>"""
        return render(f"users — {BRAND} admin", body)

    rc, out = run_user_op("user-list.sh")
    list_block = e(out.strip()) or "(no reply — open the admin room in Element)"
    csrf = e(new_csrf())

    def _form(op, label, placeholder, kind, danger=False, confirm=False):
        cls = "danger" if danger else "primary"
        extra = ""
        if confirm:
            extra = ('<input name=confirm type=text autocomplete=off '
                     'placeholder="retype to confirm" required>')
        return f"""
<form method=post action=/users/op class=block>
<input type=hidden name=_csrf value="{csrf}">
<input type=hidden name=op value="{e(op)}">
<input name=value type=text autocomplete=off placeholder="{e(placeholder)}" required>
{extra}
<input name=password type=password autocomplete=current-password placeholder="admin password" required>
<button type=submit class="{cls} small">{e(label)}</button>
</form>"""

    body = f"""
<div class=box>
<h2><span class=chip>{_ico("people")}</span>Users</h2>
<p class=small>Drives continuwuity's admin command room (<code>#admins:{e(DOMAIN)}</code>).
Generated passwords appear in that room's history — treat it as sensitive (docs/USERS.md).</p>
<pre>{list_block}</pre>
</div>

<div class=cardgrid>
<div class=box><h3>create user</h3>{_form("create", "create", "localpart e.g. alice", "localpart")}
<p class=small>The server generates the password and shows it in its reply.</p></div>
<div class=box><h3>reset password</h3>{_form("reset", "reset password", "localpart e.g. alice", "localpart")}</div>
<div class=box><h3>suspend / unsuspend</h3>
{_form("suspend", "suspend (read-only)", "localpart or @user:server", "user")}
{_form("unsuspend", "unsuspend", "localpart or @user:server", "user")}</div>
<div class=box><h3>invite tokens</h3>{_form("invite", "mint tokens", "count (1–99)", "count")}
<p class=small>Each lets one person make one chat account, once. Closing registration cancels unused ones.</p></div>
<div class=box><h3>deactivate (irreversible)</h3>
{_form("deactivate", "deactivate", "localpart or @user:server", "user", danger=True, confirm=True)}
<p class=small>Closes the account; retype the exact id to confirm.</p></div>
</div>
"""
    return render(f"users — {BRAND} admin", body)


@app.route("/users/op", methods=["POST"])
@login_required
def users_op():
    if not ENABLE.get("user-admin"):
        abort(404)
    if not csrf_ok():
        abort(403)
    op = request.form.get("op", "")
    spec = _USER_OPS.get(op)
    if not spec:
        abort(400, description="unknown user op")
    script, kind, needs_confirm = spec
    val = (request.form.get("value", "") or "").strip()
    pw = request.form.get("password", "")

    # Re-auth on every write op (second factor beyond the session).
    if not pw or not confirm_password(pw):
        log_audit("user-op", op=op, ok=False, reason="bad-password")
        flash_msg("password incorrect — re-auth required", "err")
        return redirect(url_for("users_page"))

    # Validate the value strictly per kind (this is what reaches the script argv).
    if kind == "localpart":
        if not _VALID_LOCALPART.fullmatch(val):
            flash_msg("invalid localpart (a-z 0-9 . _ = -, up to 64)", "err")
            return redirect(url_for("users_page"))
    elif kind == "user":
        if not (_VALID_LOCALPART.fullmatch(val) or _VALID_MXID.fullmatch(val)):
            flash_msg("invalid user (localpart or @user:server)", "err")
            return redirect(url_for("users_page"))
    elif kind == "count":
        if not re.fullmatch(r"[1-9][0-9]?", val or ""):
            flash_msg("invite count must be 1–99", "err")
            return redirect(url_for("users_page"))
    else:
        abort(400)

    if needs_confirm:
        if (request.form.get("confirm", "") or "").strip() != val:
            log_audit("user-op", op=op, ok=False, reason="confirm-mismatch")
            flash_msg("retype the exact user id to confirm", "err")
            return redirect(url_for("users_page"))

    log_audit("user-op-start", op=op, target=val)
    rc, out = run_user_op(script, val)
    log_audit("user-op-end", op=op, target=val, rc=rc)
    icon = _mark("check") if rc == 0 else _mark("cross", "bad")
    body = f"""
<div class=box>
<h2>{icon}{e(op)} {e(val)} → exit={rc}</h2>
<pre>{e(out)}</pre>
<p class=small>Generated passwords and invites are shown above and in the admin room history.</p>
<a href="/users">← users</a>
</div>"""
    return render(f"user {op} — {BRAND} admin", body)


# ---------- danger zone ----------
@app.route("/danger")
@login_required
def danger_page():
    panic = panic_mode()
    panic_keys = ("panic-soft", "panic-hard") if not panic else ("end-panic",) + (("panic-hard",) if panic == "soft" else ())
    other_keys = ("rotate-reg-token", "close-registration", "rotate-admin-pass", "restart-stack")

    def _card(key):
        meta = DANGER_META[key]
        imp_short = meta["impact"][0] if meta["impact"] else ""
        return f"""
<div class=box>
<h3>{e(meta['title'])}</h3>
<p class=small>{e(imp_short)}</p>
<a href="/confirm/{e(key)}" class="btn danger">{e(meta['title'].lower())}…</a>
</div>"""

    panic_html = "".join(_card(k) for k in panic_keys)
    other_html = "".join(_card(k) for k in other_keys if _script_present(k) and not (panic and k == "restart-stack"))     # refused during a panic

    _hdr = "color:var(--text-dim);text-transform:uppercase;letter-spacing:.06em;font-size:.82rem;margin:1.4rem 0 .5rem"
    body = f"""
<div class="box danger-zone">
<h2><span class=chip>{_ico("alert")}</span>Danger zone</h2>
<p>Every action below uses a <strong>two-page confirmation</strong>: an impact-review page first, then a final-confirm page that requires three independent inputs (typed phrase, the literal word <code>yes</code>, and your admin password). Designed to stop accidental clicks.</p>
<p class=small>Every attempt is audit-logged with timestamp + IP + UA to <code>{e(AUDIT_LOG)}</code>.</p>
</div>

<h3 style="{_hdr}">Panic buttons — kill switches</h3>
<p class=small>Soft panic stops only public access (the Cloudflare Tunnel) so you can keep working from loopback. Hard panic stops the whole stack except the admin panel, so you can recover from the loopback PWA at <code>http://127.0.0.1:{e(BIND_PORT)}/</code>.</p>
<div class=cardgrid>{panic_html}</div>

<h3 style="{_hdr}">Rotations + restarts</h3>
<div class=cardgrid>{other_html}</div>
"""
    return render(f"danger zone — {BRAND} admin", body)


# ---------- "check now": ask every app through the web server, once ----------
_ANSWERS = {}                # service -> [answered, ms, what went wrong, when]: what the last question brought
_CHECK_LOCK = threading.Lock()
_CHECKING = set()            # "all", "app": one of each at a time, because each holds one of the panel's few threads
_CHECK_PAUSE_S = 10          # between two full checks, whoever asks
_CHECK_LAST = 0.0
_CHECK_WAIT_S = 25           # how long a restarted app may take until it answers
_ASK_TIMEOUT_S = 8           # for one request


def _remember(service, ok, ms, problem=""):
    _ANSWERS[service] = [bool(ok), ms, problem, int(time.time())]
    return {"k": service, "ok": bool(ok), "ms": ms, "say": problem}


def _answers():
    """For the page. "It didn't answer" is no news any more after ten minutes."""
    return {k: a for k, a in list(_ANSWERS.items()) if a[0] or a[3] > time.time() - 600}


def _ask(row, pattern):
    """One request to the app's own address, through the web server on this phone. Any answer of the app
    counts, a login page too; 5xx is the web server saying that nobody is there."""
    key = row["key"]
    if not row["host"]:
        if key in _STATIC_APPS:
            return _remember(key, True, None)
        alive = _proc_alive(pattern)[0]
        return _remember(key, alive, None, "" if alive else "not running")
    service = "caddy" if key == "matrix" else key           # the probe that goes to the chat through Caddy
    probe = next((p for p in HEALTH_HTTP_PROBES if p["service"] == service and p["scheme"] == "loopback"),
                 {"name": key, "service": key, "scheme": "loopback", "host": row["host"], "path": "/", "expect": 200})
    r = _probe_http(probe, timeout=_ASK_TIMEOUT_S)
    ok = r["ok"] or (not r["error"] and 200 <= r["code"] < 500)
    return _remember(key, ok, r["latency_ms"], "" if ok else r["error"] or f"its page answers with error {r['code']}")


def _check_all():
    """Yields one result after the other, in the order in which the answers come in."""
    t0 = time.time()
    up, note = tunnel_status()
    yield _remember("cloudflared", up, int((time.time() - t0) * 1000), "" if up else note)
    r = _probe_http({"scheme": "loopback", "host": "localhost", "path": "/", "expect": 200}, timeout=_ASK_TIMEOUT_S)
    yield _remember("caddy", r["code"], r["latency_ms"], "" if r["code"] else r["error"])
    if not r["code"]:
        return
    rows = [r for r in service_list(gather_stats_cached()) if r["kind"] == "app" and r["state"] not in ("off", "new")]
    patterns = {p["name"]: p["pattern"] for p in HEALTH_PROCS}
    pool = ThreadPoolExecutor(max_workers=6)
    try:
        for job in as_completed([pool.submit(_ask, row, patterns.get(row["key"], "")) for row in rows]):
            yield job.result()
    finally:                 # the page was closed: don't ask the rest
        pool.shutdown(wait=False, cancel_futures=True)


def _check_one(key):
    """After a restart: ask this app once a second until it answers."""
    end, row = time.time() + _CHECK_WAIT_S, None
    pattern = next((p["pattern"] for p in HEALTH_PROCS if p["name"] == key), "")
    _label, _icon, sub, _kind, _about = SERVICES[key]
    row = {"key": key, "host": f"{sub}.{DOMAIN}" if sub else ""}
    while True:
        r = _ask(row, pattern)
        if r["ok"] or time.time() > end:
            yield r
            return
        time.sleep(1)


@app.route("/check", methods=["POST"])
@login_required
def check_now():
    if not csrf_ok(): abort(403)
    if request.headers.get("Accept") != "text/event-stream":     # without the panel's script
        return redirect(url_for("health_page"))
    key = request.form.get("app", "")
    if key and (key not in SERVICES or f"restart-{key}" not in SCRIPTS_OK):
        abort(400, description="unknown app")

    def stream():
        global _CHECK_LAST
        kind = "app" if key else "all"
        with _CHECK_LOCK:
            wait = 0 if key else max(0, round(_CHECK_LAST + _CHECK_PAUSE_S - time.time()))
            if not wait and kind in _CHECKING:
                wait = 3
            if not wait:
                _CHECKING.add(kind)
        if wait:
            yield f"data: {json.dumps({'wait': wait})}\n\n"
            return
        try:
            for r in (_check_one(key) if key else _check_all()):
                yield f"data: {json.dumps(r)}\n\n"
            yield f"data: {json.dumps({'end': 1, 'pause': _CHECK_PAUSE_S})}\n\n"
        finally:
            with _CHECK_LOCK:
                _CHECKING.discard(kind)
                if not key:
                    _CHECK_LAST = time.time()
    r = make_response(stream(), 200)
    r.headers.update({"Content-Type": "text/event-stream", "Cache-Control": "no-cache", "X-Accel-Buffering": "no"})
    return r


# ---------- live updates via SSE ----------
# A short-TTL global cache so concurrent SSE streams SHARE one probe instead of
# each forking; plus a per-session stream cap so one operator with several tabs
# can't multiply the loops.
_STATS_CACHE = {"data": None, "ts": 0.0}
_STATS_CACHE_LOCK = threading.Lock()
_STATS_TTL = 4.0
_SSE_SESSIONS = {}
_SSE_SESSIONS_LOCK = threading.Lock()
_SSE_MAX_PER_SESSION = 1
_CHECK_EVERY = 5             # seconds between two looks at the services


def gather_stats_cached(ttl=_STATS_TTL):
    now = time.time()
    with _STATS_CACHE_LOCK:
        if _STATS_CACHE["data"] is not None and (now - _STATS_CACHE["ts"]) < ttl:
            return _STATS_CACHE["data"]
        data = gather_stats()
        _STATS_CACHE["data"] = data
        _STATS_CACHE["ts"] = time.time()
        return data


def _quick_metrics():
    """Cheap stats safe to poll every second: uptime + load (sysinfo syscall) and
    RAM (/proc/meminfo). No subprocess forks — unlike gather_stats()."""
    q = {"uptime": "?", "load": "?", "load1": 0.0,
         "mem_used": 0, "mem_total": 0, "mem_pct": 0}
    si = _sysinfo()
    if si:
        q["uptime"] = human_seconds(si[0])
        q["load"] = " / ".join(f"{x:.2f}" for x in si[1])
        q["load1"] = round(si[1][0], 2)
    try:
        meminfo = {}
        for line in read_file("/proc/meminfo").splitlines():
            parts = line.split(":")
            if len(parts) == 2:
                meminfo[parts[0].strip()] = int(parts[1].strip().split()[0]) * 1024
        total = meminfo.get("MemTotal", 0)
        avail = meminfo.get("MemAvailable", meminfo.get("MemFree", 0))
        used = total - avail
        q["mem_used"] = used
        q["mem_total"] = total
        q["mem_pct"] = int(100 * used / total) if total else 0
    except Exception:
        pass
    return q


# ============================================================================
# Security / honeypot console (optional — shown only when ENABLE['honeypot']).
#
# The watcher (scripts/honeypot/honeypot-watcher.py, supervised by
# steps/77-install-honeypot.sh) tails the core Caddy access log and writes a JSONL
# ledger of high-confidence scanner probes. These routes render that ledger plus a
# per-IP drill-down, passive enrichment, and a confirm-gated, DEFENSIVE write
# console (Cloudflare IP Access Rules on the operator's OWN edge + the local
# safelist). Everything degrades gracefully when the optional modules
# (cf_actions.py / honeypot_db.py) are not deployed, so the panel never breaks.
#
# SAFETY BOUNDARY (designed-in):
#   * Write actions touch ONLY the operator's OWN Cloudflare IP-Access-Rules
#     (challenge/block/unblock a single source IP) and the local safelist — the
#     exact mechanism + blast radius the watcher itself uses. No traffic is ever
#     sent toward the source host.
#   * Enrichment is PASSIVE: registry RDAP (queries the RIR, not the source), a
#     single reverse-DNS PTR, offline geo from our own logs, and outbound *links*
#     to third-party threat-intel sites.
#   * CF edge actions go through the shared cf_actions module (re-asserts the
#     token scope + the 'honeypot-auto' note prefix before any delete) behind the
#     same three-input confirm flow as /danger (typed phrase + 'yes' + password).
# ============================================================================
HP_SCRIPTS_DIR = os.environ.get("HP_SCRIPTS_DIR",
                                os.path.join(POCKET_ROOT, "scripts", "honeypot"))
HP_LEDGER = os.path.join(LOGS, "honeypot.log")
HP_MODE_FILE = os.path.join(SECRETS, "honeypot.mode")
HP_IP_STATE = os.path.join(STATE, "honeypot-ip-state.json")
HP_CF_ENV = os.path.join(SECRETS, "cf-honeypot.env")
HP_SAFELIST = os.path.join(SECRETS, "honeypot-safelist.txt")
HP_GEO_DIR = os.path.join(HP_SCRIPTS_DIR, "geo")

_hp_mods = {}
_hp_lock = threading.Lock()
_hp_last_ingest = [0.0]


def _hp_load(name):
    """Lazily import scripts/honeypot/<name>.py from HP_SCRIPTS_DIR (cached, incl.
    negative cache). Returns the module or None — never raises to the handler."""
    if name in _hp_mods:
        return _hp_mods[name]
    mod = None
    try:
        import importlib.util
        path = os.path.join(HP_SCRIPTS_DIR, f"{name}.py")
        spec = importlib.util.spec_from_file_location(f"hp_{name}", path)
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
    except Exception as ex:
        sys.stderr.write(f"adminweb: honeypot module {name} unavailable: {ex}\n")
        mod = None
    _hp_mods[name] = mod
    return mod


def _hp_conn():
    """Open the honeypot DB and incrementally ingest the ledger (throttled across
    the gthread pool). Returns (db_module, connection) or (None, None). The caller
    MUST close the connection. The DB is an OPTIONAL accelerator — the /honeypot
    overview reads the JSONL ledger directly and works without it."""
    hdb = _hp_load("honeypot_db")
    if hdb is None:
        return None, None
    try:
        conn = hdb.connect()
    except Exception as ex:
        sys.stderr.write(f"adminweb: honeypot DB open failed: {ex}\n")
        return None, None
    try:
        with _hp_lock:
            if time.time() - _hp_last_ingest[0] > 2.0:
                hdb.ingest(conn)
                _hp_last_ingest[0] = time.time()
    except Exception as ex:
        sys.stderr.write(f"adminweb: honeypot ingest failed: {ex}\n")
    return hdb, conn


def _hp_unavailable(msg="honeypot DB module not deployed"):
    body = (f'<div class=box><h2><span class=chip>{_ico("shield")}</span>Honeypot</h2>'
            f'<p class=small>{e(msg)}. The <a href="/honeypot">ledger view</a> '
            f'still works. Deploy <code>cf_actions.py</code> + '
            f'<code>honeypot_db.py</code> to <code>{e(HP_SCRIPTS_DIR)}</code> and '
            f'reload.</p></div>')
    return render("security — honeypot", body)


def _hp_action_pill(act):
    a = str(act or "").strip().lower()
    if not a or a in ("-", "none"):
        return '<span class=small>—</span>'
    if "block" in a:
        return f'<span class="pill down" title="{e(str(act))}">block</span>'
    if "challenge" in a:
        return f'<span class="pill warn" title="{e(str(act))}">challenge</span>'
    if "alert" in a:
        return '<span class=pill>alerted</span>'
    return f'<span class="pill" title="{e(str(act))}">{e(str(act)[:18])}</span>'


def e2(s):
    """html-escape that also trims very long tokens for inline summaries."""
    return e(str(s)[:120])


@app.route("/honeypot")
@login_required
def honeypot_page():
    """Read-only Security overview: the honeypot ledger tail + counts + facets.
    The watcher tails Caddy access logs and ledgers/(optionally) Matrix-alerts
    high-confidence scanner probes. Alert-only by default."""
    import time as _t
    try:
        mode = open(HP_MODE_FILE).read().strip() or "alert"
    except OSError:
        mode = "alert (default)"
    counts, hosts, ips = {}, {}, {}
    countries, asns = {}, {}
    hosting_hits = geo_known = 0
    buckets = {"24h": 0, "7d": 0, "30d": 0}
    actioned_ledger = {}
    blocked = total = 0
    rows = []
    now = _t.time()
    cut = {k: _t.strftime("%Y-%m-%dT%H:%M:%SZ", _t.gmtime(now - s))
           for k, s in (("24h", 86400), ("7d", 604800), ("30d", 2592000))}
    try:
        with open(HP_LEDGER) as f:
            lines = f.readlines()
        total = len(lines)
        for ln in lines:
            try:
                r = json.loads(ln)
            except Exception:
                continue
            counts[r.get("hit_rule", "?")] = counts.get(r.get("hit_rule", "?"), 0) + 1
            hosts[r.get("host", "?")] = hosts.get(r.get("host", "?"), 0) + 1
            ips[r.get("ip", "?")] = ips.get(r.get("ip", "?"), 0) + 1
            ts = str(r.get("ts", ""))
            for k in buckets:
                if ts >= cut[k]:
                    buckets[k] += 1
            act = str(r.get("action", ""))
            if act.startswith("cf-"):
                blocked += 1
                actioned_ledger[str(r.get("ip", "?"))] = act
            c, a = r.get("country"), r.get("asn")
            if c or a:
                geo_known += 1
                if c:
                    countries[c] = countries.get(c, 0) + 1
                if a:
                    lab = f"{a} {r.get('as_org', '')}".strip()
                    asns[lab] = asns.get(lab, 0) + 1
                if r.get("hosting"):
                    hosting_hits += 1
        for ln in reversed(lines[-150:]):
            try:
                rows.append(json.loads(ln))
            except Exception:
                continue
    except OSError:
        pass

    try:
        st = json.load(open(HP_IP_STATE))
        if not isinstance(st, dict):
            st = {}
    except Exception:
        st = {}
    offenders = sorted(st.items(),
                       key=lambda kv: -int(kv[1].get("total_hits", 0) or 0))[:10]

    proc_up, _ = _proc_alive("honeypot-watcher\\.py")

    def _facet(title, d, n=6):
        items = sorted(d.items(), key=lambda x: -x[1])[:n]
        if not items:
            return ""
        mx = items[0][1] or 1
        rws = ""
        for k, v in items:
            w = round(100 * v / mx)
            rws += (f'<div class=frow><span class=fn>{e(str(k))}</span>'
                    f'<span class=fc>{v}</span>'
                    f'<span class=fb><span style="width:{w}%"></span></span></div>')
        return f'<div class=facet><h3>{e(title)}</h3>{rws}</div>'

    def _action_pill(act):
        a = str(act or "").strip()
        if not a or a in ("-", "none"):
            return '<span class=small>—</span>'
        low = a.lower()
        if "alert" in low:
            return '<span class=pill>alerted</span>'
        if "block" in low:
            return f'<span class="pill down" title="{e(a)}">block</span>'
        if "challenge" in low:
            return f'<span class="pill warn" title="{e(a)}">challenge</span>'
        return f'<span class="pill" title="{e(a)}">{e(a[:18])}</span>'

    if rows:
        trs = ""
        for r in rows:
            geo = ""
            if r.get("country") or r.get("asn"):
                geo = e(str(r.get("country", "")))
                if r.get("hosting"):
                    geo += " ⚠DC"
            trs += (
                "<tr>"
                f"<td class=small>{e(str(r.get('ts','')))}</td>"
                f"<td class=mono>{e(str(r.get('ip','')))}</td>"
                f"<td class=small>{geo}</td>"
                f"<td>{e(str(r.get('host','')))}</td>"
                f"<td class='mono path' title=\"{e(str(r.get('uri','')))}\">{e(str(r.get('uri',''))[:72])}</td>"
                f"<td>{e(str(r.get('hit_rule','')))}</td>"
                f"<td>{e(str(r.get('status','')))}</td>"
                f"<td>{_action_pill(r.get('action',''))}</td>"
                "</tr>"
            )
        table = (
            '<div class=tablewrap><table><thead><tr>'
            "<th>ts (UTC)</th><th>ip</th><th>geo</th><th>host</th><th>path</th>"
            "<th>rule</th><th>code</th><th>action</th></tr></thead>"
            f"<tbody>{trs}</tbody></table></div>"
        )
    else:
        table = "<p class=small>No scanner hits recorded yet — the ledger is empty (Cloudflare's WAF/Bot-Fight filters most probes before they reach the tunnel).</p>"

    if geo_known:
        pct = round(100 * hosting_hits / geo_known) if geo_known else 0
        geo_facets = _facet("top countries", countries) + _facet("top ASNs", asns)
        geo_note = (f'<p class=small style="margin-top:.7rem">{hosting_hits}/{geo_known} '
                    f'geo-known hits (<b>{pct}%</b>) from hosting/datacenter ASNs.</p>')
    else:
        geo_facets = ""
        geo_note = ('<p class=small style="margin-top:.7rem">Geo/ASN enrichment inactive '
                    f'(offline DB-IP dataset not deployed to <code>{e(HP_GEO_DIR)}</code>).</p>')

    facets_html = (_facet("by rule", counts) + _facet("by host", hosts)
                   + _facet("top IPs", ips) + geo_facets)

    act_ips = {ip: ent.get("actioned") for ip, ent in st.items() if ent.get("actioned")}
    for ip, a in actioned_ledger.items():
        act_ips.setdefault(ip, a)
    if act_ips:
        items = list(act_ips.items())
        CAP = 23
        cells = "".join(
            f'<span class=ipchip><a class=ip href="/honeypot/ip/{e(ip)}">{e(ip)}</a> {_action_pill(a)}</span>'
            for ip, a in items[:CAP])
        if len(items) > CAP:
            cells += f'<span class="ipchip more">+{len(items) - CAP} more</span>'
        actioned_html = '<div class=chips>' + cells + '</div>'
    else:
        actioned_html = "<p class=small>No IPs currently challenged/blocked.</p>"

    if offenders:
        orows = ""
        for ip, ent in offenders:
            orows += (
                "<tr>"
                f"<td class=mono><a href=\"/honeypot/ip/{e(ip)}\">{e(ip)}</a></td>"
                f"<td>{e(str(ent.get('total_hits','')))}</td>"
                f"<td class=small>{e(','.join(ent.get('rules', []) or []))}</td>"
                f"<td>{_action_pill(ent.get('actioned',''))}</td>"
                f"<td class=small>{e(str(ent.get('first_seen','')))}</td>"
                "</tr>"
            )
        offenders_html = ('<h3>repeat offenders · top 10 by lifetime hits</h3>'
                          '<div class=tablewrap><table><thead><tr><th>ip</th><th>hits</th>'
                          '<th>rules</th><th>actioned</th><th>first seen</th></tr></thead>'
                          f'<tbody>{orows}</tbody></table></div>')
    else:
        offenders_html = ""

    status_pill = ('<span class="pill ok">● RUNNING</span>' if proc_up
                   else '<span class="pill down">stopped</span>')
    body = f"""
<div class=box>
<h2><span class=chip>{_ico("shield")}</span>Honeypot — scanner detection &amp; deception
 {status_pill} <span class="pill warn">mode: {e(mode)}</span></h2>
<div class=statgrid style="margin-top:.7rem">
  <div class="stat accent"><div class=lbl>ledger hits</div><div class=val>{total}</div></div>
  <div class=stat><div class=lbl>CF-actioned</div><div class=val>{blocked}</div></div>
  <div class="stat accent"><div class=lbl>last 24h</div><div class=val>{buckets['24h']}</div></div>
  <div class=stat><div class=lbl>7d · 30d</div><div class=val>{buckets['7d']} <small>· {buckets['30d']}</small></div></div>
</div>
<p class=small style="margin-top:.7rem">Tails the Caddy access log for high-confidence scanner probes using the
real client IP, writes the JSONL ledger <code>{e(HP_LEDGER)}</code>, optionally posts a Matrix
alert, and (challenge/block mode) adds a Cloudflare IP Access Rule with auto-expiry. Loopback + all
Cloudflare ranges + <code>{e(HP_SAFELIST)}</code> are safelisted.
 {action_btn("restart-honeypot-watcher", "restart watcher", "small")}</p>
</div>

<div class=box>
<h2><span class=chip>{_ico("search")}</span>Breakdown</h2>
<div class=facets>{facets_html}</div>
{geo_note}
</div>

<div class=box>
<h2><span class=chip>{_ico("shield")}</span>Currently actioned <span class=badge>{len(act_ips)} IPs</span></h2>
{actioned_html}
{offenders_html}
</div>

<div class=box>
<h2><span class=chip>{_ico("pulse")}</span>Recent hits <span class=badge>newest first · last 150</span>
 <a href="/honeypot/hits" style="font-size:.8rem;font-weight:400">browse &amp; filter all →</a></h2>
{table}
<p class=small style="margin-top:.5rem"><b>Tiers</b> via <code>{e(HP_MODE_FILE)}</code>
(alert → challenge → block; hot-reloaded). Edge blocking is triple-gated and off by default.
See docs/HONEYPOT.md.</p>
</div>
"""
    return render("security — honeypot", body)


# ---------- honeypot SQLite cache: browse/filter hits + per-IP drill-down -----
# The /honeypot view above reads the JSONL ledger directly and ALWAYS works. The
# routes below add server-side filter/sort/paginate + per-IP drill-down backed by
# a small SQLite cache (scripts/honeypot/honeypot_db.py) that the panel — the SOLE
# writer (one gunicorn worker) — ingests incrementally from the same ledger.
# Cloudflare reads go through the shared scripts/honeypot/cf_actions.py. Each
# read-only route is a GET (login_required; no state change → no CSRF needed);
# IPs are validated via ipaddress before use and all output is html-escaped. The
# modules load lazily + gracefully so a deploy without them degrades to the legacy
# ledger view instead of breaking the panel.
@app.route("/honeypot/hits")
@login_required
def honeypot_hits():
    from urllib.parse import urlencode
    hdb, conn = _hp_conn()
    if conn is None:
        return _hp_unavailable()
    try:
        args = request.args
        q = (args.get("q") or "").strip()[:120]
        rule = (args.get("rule") or "").strip()[:64]
        host = (args.get("host") or "").strip()[:128]
        country = (args.get("country") or "").strip()[:8]
        action = "actioned" if args.get("action") == "actioned" else None
        sort = args.get("sort") or "ts"
        desc = (args.get("dir") or "desc") != "asc"
        page, PER = _logs_number("page", low=1, default=1), 100
        rows, total = hdb.query_hits(conn, q=q or None, rule=rule or None,
                                     host=host or None, country=country or None,
                                     action=action, order=sort, desc=desc,
                                     limit=PER, offset=(page - 1) * PER)
        pages = max(1, (total + PER - 1) // PER)

        def qs(**over):
            cur = {}
            for k in ("q", "rule", "host", "country", "action", "sort", "dir"):
                v = args.get(k)
                if v:
                    cur[k] = v
            for k, v in over.items():
                if v in (None, ""):
                    cur.pop(k, None)
                else:
                    cur[k] = v
            return "?" + urlencode(cur) if cur else "/honeypot/hits"       # not "": that is this address again

        active = []
        for label, key, val in (("search", "q", q), ("rule", "rule", rule),
                                ("host", "host", host), ("country", "country", country)):
            if val:
                active.append(f'{e(label)}=<b>{e(val)}</b> '
                              f'<a href="{qs(**{key: "", "page": ""})}">✕</a>')
        if action:
            active.append(f'<b>cf-actioned only</b> <a href="{qs(action="", page="")}">✕</a>')
        filt = (" · ".join(active)) if active else "no filters"

        def chips(col, key):
            out = ""
            for val, n in hdb.distinct_values(conn, col, 12):
                out += (f'<a class=ipchip href="{qs(**{key: val, "page": ""})}">'
                        f'<span class=ip>{e(str(val))}</span> '
                        f'<span class=badge>{n}</span></a>')
            return out or '<span class=small>none yet</span>'

        trs = ""
        for r in rows:
            geo = e(str(r["country"] or ""))
            if r["hosting"]:
                geo += " ⚠DC"
            ipv = str(r["ip"] or "")
            trs += (
                "<tr>"
                f"<td class=small>{e(str(r['ts'] or ''))}</td>"
                f"<td class=mono><a href=\"/honeypot/ip/{e(ipv)}\">{e(ipv)}</a></td>"
                f"<td class=small>{geo}</td>"
                f"<td>{e(str(r['host'] or ''))}</td>"
                f"<td class='mono path' title=\"{e(str(r['uri'] or ''))}\">{e(str(r['uri'] or '')[:72])}</td>"
                f"<td>{e(str(r['hit_rule'] or ''))}</td>"
                f"<td>{e(str(r['status'] or ''))}</td>"
                f"<td>{_hp_action_pill(r['action'])}</td>"
                "</tr>")
        table = ('<div class=tablewrap><table><thead><tr>'
                 '<th>ts (UTC)</th><th>ip</th><th>geo</th><th>host</th><th>path</th>'
                 '<th>rule</th><th>code</th><th>action</th></tr></thead>'
                 f'<tbody>{trs}</tbody></table></div>') if rows else \
                '<p class=small>No hits match these filters.</p>'

        prev_l = (f'<a href="{qs(page=page-1)}">‹ prev</a>' if page > 1 else
                  '<span class=small>‹ prev</span>')
        next_l = (f'<a href="{qs(page=page+1)}">next ›</a>' if page < pages else
                  '<span class=small>next ›</span>')

        body = f"""
<div class=box>
<h2><span class=chip>{_ico("shield")}</span>Honeypot hits <span class=badge>{total} match</span>
 <a href="/honeypot" style="font-size:.8rem;font-weight:400">‹ back to overview</a></h2>
<form method=get action="/honeypot/hits" style="margin:.6rem 0">
  <input name=q value="{e(q)}" placeholder="search ip / path / host / UA / rule"
         style="padding:.4rem .6rem;min-width:18rem">
  <button type=submit>search</button>
  {'<a href="/honeypot/hits" style="margin-left:.6rem;font-size:.85rem">reset</a>' if (active or q) else ''}
</form>
<p class=small>filters: {filt}</p>
<p class=small style="margin-top:.5rem"><b>quick filter · rules</b></p>
<div class=chips>{chips("hit_rule","rule")}</div>
<p class=small style="margin-top:.5rem"><b>quick filter · hosts</b></p>
<div class=chips>{chips("host","host")}</div>
</div>

<div class=box>
{table}
<p class=small style="margin-top:.6rem">{prev_l} &nbsp; page <b>{page}</b> / {pages} &nbsp; {next_l}
 &nbsp;·&nbsp; sort:
 <a href="{qs(sort='ts', dir='desc', page='')}">newest</a> ·
 <a href="{qs(sort='ts', dir='asc', page='')}">oldest</a> ·
 <a href="{qs(sort='ip', dir='asc', page='')}">ip</a> ·
 <a href="{qs(sort='rule', dir='asc', page='')}">rule</a>
 &nbsp;·&nbsp; <a href="{qs(action='actioned', page='')}">cf-actioned only</a></p>
</div>
"""
        return render("honeypot — hits", body)
    finally:
        conn.close()


@app.route("/honeypot/ip/<ip>")
@login_required
def honeypot_ip(ip):
    import ipaddress
    try:
        ipn = str(ipaddress.ip_address(ip))
    except ValueError:
        abort(404)
    hdb, conn = _hp_conn()
    if conn is None:
        return _hp_unavailable()
    try:
        summ = hdb.ip_summary(conn, ipn)
        rows, total = hdb.ip_hits(conn, ipn, limit=300)

        # Overlay the live ip-state JSON for the freshest actioned/action_ts (this is
        # what --reap reads); the DB-derived value is the fallback.
        live_actioned = live_action_ts = ""
        try:
            st = json.load(open(HP_IP_STATE))
            ent = st.get(ipn) if isinstance(st, dict) else None
            if ent:
                live_actioned = ent.get("actioned") or ""
                live_action_ts = ent.get("action_ts") or ""
        except Exception:
            pass
        actioned = live_actioned or (summ.get("actioned") if summ else "") or ""
        action_ts = live_action_ts or (summ.get("action_ts") if summ else "") or ""

        # Optional LIVE Cloudflare rule state (read-only) — opt-in via ?cf=1 so a CF
        # API call isn't made on every page view. Best-effort; never breaks the page.
        cf_html = (f'<a href="/honeypot/ip/{e(ipn)}?cf=1">check live Cloudflare '
                   f'rule state →</a>')
        if request.args.get("cf") == "1":
            cf = _hp_load("cf_actions")
            if cf is None:
                cf_html = '<span class=small>cf_actions module not deployed.</span>'
            else:
                cf.CF_ENV = HP_CF_ENV
                try:
                    cfg = cf._load_cf_env()
                    tok, acct = cfg.get("CF_API_TOKEN"), cfg.get("CF_ACCOUNT_ID")
                    if not (tok and acct):
                        cf_html = ('<span class=small>no cf-honeypot.env — edge '
                                   'blocking not provisioned.</span>')
                    else:
                        mine = [r for r in cf.cf_list_rules(tok, acct)
                                if r.get("ip") == ipn]
                        if mine:
                            cf_html = "".join(
                                f'<span class=ipchip><span class=ip>rule '
                                f'{e(str(r["id"])[:12])}</span> '
                                f'<span class=badge title="{e(r.get("notes",""))}">'
                                f'honeypot-auto</span></span>' for r in mine)
                        else:
                            cf_html = ('<span class=small>no honeypot-auto CF rule '
                                       'currently targets this IP.</span>')
                except Exception as ex:
                    cf_html = f'<span class=small>CF lookup failed: {e(str(ex))}</span>'

        if summ is None and not rows:
            body = (f'<div class=box><h2><span class=chip>{_ico("search")}</span>'
                    f'<span class=mono>{e(ipn)}</span></h2>'
                    f'<p class=small>No honeypot hits recorded for this IP. '
                    f'<a href="/honeypot/hits">‹ back to hits</a></p></div>')
            return render(f"honeypot — {ipn}", body)

        rules = ", ".join(summ.get("rules", [])) if summ else ""
        geo = ""
        if summ and (summ.get("country") or summ.get("asn")):
            geo = e(str(summ.get("country") or ""))
            if summ.get("asn"):
                geo += f" · {e(str(summ.get('asn')))} {e(str(summ.get('as_org') or ''))}"
            if summ.get("hosting"):
                geo += " · ⚠ hosting/DC"

        trs = ""
        for r in rows:
            trs += ("<tr>"
                    f"<td class=small>{e(str(r['ts'] or ''))}</td>"
                    f"<td>{e(str(r['host'] or ''))}</td>"
                    f"<td class='mono path' title=\"{e(str(r['uri'] or ''))}\">{e(str(r['uri'] or '')[:80])}</td>"
                    f"<td>{e(str(r['method'] or ''))}</td>"
                    f"<td>{e(str(r['hit_rule'] or ''))}</td>"
                    f"<td>{e(str(r['status'] or ''))}</td>"
                    f"<td>{_hp_action_pill(r['action'])}</td>"
                    "</tr>")
        table = ('<div class=tablewrap><table><thead><tr>'
                 '<th>ts (UTC)</th><th>host</th><th>path</th><th>method</th>'
                 '<th>rule</th><th>code</th><th>action</th></tr></thead>'
                 f'<tbody>{trs}</tbody></table></div>')

        total_hits = (summ.get("total_hits", total) if summ else total)
        nrules = (len(summ.get("rules", [])) if summ else 0)
        first_seen = e(str(summ.get("first_seen", "") if summ else ""))
        last_seen = e(str(summ.get("last_seen", "") if summ else ""))

        # ---- operator actions (defensive, confirm-gated) ----
        def _act_btn(act, label, cls):
            klass = f"btn {cls}".strip()
            return (f'<a class="{klass}" href="/honeypot/act/{act}/{e(ipn)}" '
                    f'style="margin:.15rem .4rem .15rem 0">{label}</a>')
        safel = " <span class=pill>safelisted</span>" if (summ and summ.get("safelisted")) else ""
        cur_note = e(str(summ.get("note") or "") if summ else "")
        cur_esc = e(str(summ.get("escalation") or "") if summ else "")
        actions_box = f"""
<div class=box>
<h2><span class=chip>{_ico("shield")}</span>Operator actions
 <span class=small style="font-weight:400">defensive · your own edge{safel}</span></h2>
<p class=small>Each action opens a confirm flow (typed phrase + <code>yes</code> +
password) and is written to the audit log. No traffic is ever sent to this host.</p>
<div style="margin:.5rem 0">
  {_act_btn('challenge', '⚠ challenge', 'warn')}
  {_act_btn('block', '⛔ block', 'danger')}
  {_act_btn('unblock', '✓ unblock', '')}
  {_act_btn('safelist', '★ safelist', '')}
</div>
<form method=post action="/honeypot/annotate/{e(ipn)}" style="margin-top:.6rem">
  <input type=hidden name=_csrf value="{e(new_csrf())}">
  <p class=small style="margin-bottom:.2rem"><b>note</b></p>
  <input name=note value="{cur_note}" placeholder="free-text note"
         style="width:22rem;max-width:100%;padding:.4rem .6rem" maxlength=500>
  <p class=small style="margin:.4rem 0 .2rem"><b>escalation</b></p>
  <input name=escalation value="{cur_esc}"
         placeholder="e.g. watch / reported / blocked-upstream"
         style="width:16rem;max-width:100%;padding:.4rem .6rem" maxlength=64>
  <button type=submit style="margin-left:.4rem">save annotation</button>
</form>
</div>"""

        # ---- enrichment (passive identification + threat-intel deep-links) ----
        ti = (
            f'<a class=btn href="https://www.abuseipdb.com/check/{e(ipn)}" target=_blank rel=noopener>AbuseIPDB ↗</a> '
            f'<a class=btn href="https://www.shodan.io/host/{e(ipn)}" target=_blank rel=noopener>Shodan ↗</a> '
            f'<a class=btn href="https://viz.greynoise.io/ip/{e(ipn)}" target=_blank rel=noopener>GreyNoise ↗</a> '
            f'<a class=btn href="https://www.virustotal.com/gui/ip-address/{e(ipn)}" target=_blank rel=noopener>VirusTotal ↗</a>')
        enrich_box = f"""
<div class=box>
<h2><span class=chip>{_ico("search")}</span>Enrichment
 <span class=small style="font-weight:400">passive only</span></h2>
<p class=small><b>registry (RDAP):</b>
 <a href="/honeypot/rdap/{e(ipn)}">look up network owner + abuse contact →</a></p>
<p class=small style="margin-top:.35rem"><b>abuse report:</b>
 <a href="/honeypot/abuse-report/{e(ipn)}">generate a pre-filled draft →</a></p>
<p class=small style="margin-top:.35rem"><b>reverse DNS + geo:</b>
 <a href="/honeypot/lookup/{e(ipn)}">passive lookup →</a></p>
<p class=small style="margin-top:.5rem"><b>threat-intel:</b> {ti}</p>
<p class=small style="margin-top:.4rem">External links open third-party sites in a
new tab. No automated query is sent from this server to those services or to the
source host.</p>
</div>"""
        body = f"""
<div class=box>
<h2><span class=chip>{_ico("search")}</span><span class=mono>{e(ipn)}</span> {_hp_action_pill(actioned)}
 <a href="/honeypot/hits" style="font-size:.8rem;font-weight:400">‹ all hits</a></h2>
<div class=statgrid style="margin-top:.7rem">
  <div class="stat accent"><div class=lbl>total hits</div><div class=val>{total_hits}</div></div>
  <div class=stat><div class=lbl>distinct rules</div><div class=val>{nrules}</div></div>
  <div class=stat><div class=lbl>first seen</div><div class=val style="font-size:.8rem">{first_seen or '—'}</div></div>
  <div class=stat><div class=lbl>last seen</div><div class=val style="font-size:.8rem">{last_seen or '—'}</div></div>
</div>
<p class=small style="margin-top:.7rem"><b>rules:</b> {e(rules) or '—'}</p>
<p class=small><b>geo/ASN:</b> {geo or 'not enriched'}</p>
<p class=small><b>edge action:</b> {_hp_action_pill(actioned)} {('since ' + e(action_ts)) if action_ts else ''}
 &nbsp;·&nbsp; <a href="/honeypot/lookup/{e(ipn)}">passive lookup (rDNS + geo) →</a></p>
<p class=small><b>note:</b> {e(str(summ.get('note') or '')) if summ and summ.get('note') else '—'}
 &nbsp;·&nbsp; <b>escalation:</b> {e(str(summ.get('escalation') or '')) if summ and summ.get('escalation') else '—'}</p>
<p class=small><b>Cloudflare:</b> {cf_html}</p>
</div>
{actions_box}
{enrich_box}
<div class=box>
<h2><span class=chip>{_ico("pulse")}</span>Hits <span class=badge>{total} · newest first</span></h2>
{table}
</div>
"""
        return render(f"honeypot — {ipn}", body)
    finally:
        conn.close()


@app.route("/honeypot/lookup/<ip>")
@login_required
def honeypot_lookup(ip):
    import ipaddress
    import socket
    import concurrent.futures as _f
    try:
        ipn = str(ipaddress.ip_address(ip))
    except ValueError:
        abort(404)
    # Passive reverse-DNS PTR with a hard 3s cap (a single lookup; NO active probe).
    ptr = ""
    try:
        with _f.ThreadPoolExecutor(max_workers=1) as ex_:
            ptr = ex_.submit(lambda: socket.gethostbyaddr(ipn)[0]).result(timeout=3)
    except Exception:
        ptr = ""
    # Offline geo from the DB (already-collected; no network call).
    geo_line, nhits = "not enriched", 0
    hdb, conn = _hp_conn()
    summ = None
    if conn is not None:
        try:
            summ = hdb.ip_summary(conn, ipn)
        finally:
            conn.close()
    if summ:
        nhits = summ.get("total_hits", 0) or 0
        if summ.get("country") or summ.get("asn"):
            geo_line = e(str(summ.get("country") or ""))
            if summ.get("asn"):
                geo_line += f" · {e(str(summ.get('asn')))} {e(str(summ.get('as_org') or ''))}"
            if summ.get("hosting"):
                geo_line += " · ⚠ hosting/DC"
    body = f"""
<div class=box>
<h2><span class=chip>{_ico("pulse")}</span>Passive lookup · <span class=mono>{e(ipn)}</span>
 <a href="/honeypot/ip/{e(ipn)}" style="font-size:.8rem;font-weight:400">‹ back</a></h2>
<p class=small style="margin-top:.5rem">Passive identification only — a single reverse-DNS PTR
and the offline geo already collected in our own logs. No active scanning, probing, or
connect-back to the source.</p>
<p class=small style="margin-top:.6rem"><b>reverse DNS (PTR):</b>
 <span class=mono>{e(ptr) if ptr else 'no PTR record'}</span></p>
<p class=small><b>offline geo / ASN:</b> {geo_line}</p>
<p class=small><b>hits in ledger:</b> {nhits}</p>
</div>
"""
    return render(f"honeypot — lookup {ipn}", body)


# ============================================================================
# Honeypot write-action console + passive enrichment.
#
# SAFETY BOUNDARY (designed-in):
#   * Write actions touch ONLY the operator's OWN Cloudflare IP-Access-Rules
#     (challenge/block/unblock a single source IP) and the local safelist — the
#     exact mechanism + blast radius the watcher already uses to auto-block. No
#     traffic is ever sent toward the source host.
#   * Enrichment is PASSIVE: registry RDAP (queries the RIR, not the source), a
#     single reverse-DNS PTR, offline geo from our own logs, and outbound *links*
#     to third-party threat-intel sites.
#   * CF edge actions go through the shared cf_actions module (re-asserts token
#     scope + the 'honeypot-auto' note prefix before any delete) behind the same
#     three-input confirm flow as /danger (typed phrase + 'yes' + password).
# ============================================================================
_HP_ACTIONS = {
    "challenge": {
        "title": "Challenge IP at Cloudflare", "phrase": "challenge",
        "verb": "apply a managed-challenge to", "reversible": True,
        "impact": [
            "Adds ONE Cloudflare IP Access Rule (mode = managed_challenge) for this "
            "single source IP, on your own account edge.",
            "Requests from this IP get an interstitial challenge — real humans can "
            "still pass, automated scanners fail. CGNAT-safe.",
            "Reversible: use the 'unblock' action to remove the rule.",
            "No traffic is sent to the source — this only changes how YOUR edge "
            "treats requests coming FROM it.",
        ],
    },
    "block": {
        "title": "Block IP at Cloudflare", "phrase": "block this ip",
        "verb": "hard-block", "reversible": True,
        "impact": [
            "Adds ONE Cloudflare IP Access Rule (mode = block) for this single "
            "source IP, on your own account edge.",
            "ALL requests from this IP are refused at the edge — harder than a "
            "challenge; a shared/CGNAT address would take collateral.",
            "Reversible: use the 'unblock' action to remove the rule.",
            "No traffic is sent to the source.",
        ],
    },
    "unblock": {
        "title": "Unblock IP at Cloudflare", "phrase": "unblock",
        "verb": "remove the honeypot edge rule(s) for", "reversible": True,
        "impact": [
            "Deletes every honeypot-auto IP Access Rule that targets this IP "
            "(challenge or block).",
            "Only rules the honeypot itself created (notes prefixed "
            "'honeypot-auto') are touched — your manual Cloudflare rules are never "
            "affected.",
            "Afterwards, requests from this IP are treated normally again.",
        ],
    },
    "safelist": {
        "title": "Safelist IP", "phrase": "safelist",
        "verb": "permanently allow", "reversible": True,
        "impact": [
            "Appends this IP to the honeypot safelist — the watcher will NEVER "
            "alert on or auto-block it again.",
            "Use only for known-good operator / egress addresses. Reversible by "
            "editing honeypot-safelist.txt.",
            "Does NOT remove an existing Cloudflare rule — run 'unblock' separately "
            "if one is currently active for this IP.",
        ],
    },
}


def _hp_cf():
    """Load cf_actions, point it at the honeypot env, and return
    (module, token, account, reason). On any problem → (None, None, None, reason).
    No CF request is made here — only local env parse."""
    cf = _hp_load("cf_actions")
    if cf is None:
        return None, None, None, "cf_actions.py not deployed"
    cf.CF_ENV = HP_CF_ENV
    try:
        cfg = cf._load_cf_env()
    except Exception as ex:
        return None, None, None, f"cf-honeypot.env unreadable ({ex})"
    tok, acct = cfg.get("CF_API_TOKEN"), cfg.get("CF_ACCOUNT_ID")
    if not (tok and acct):
        return None, None, None, ("cf-honeypot.env missing token/account — edge "
                                  "blocking not provisioned")
    return cf, tok, acct, "ok"


def _safelist_add(ip, actor):
    """Idempotently append `ip` to the honeypot safelist (one IP/CIDR per line; the
    watcher strips inline '#' comments). Returns True if newly added, False if it
    was already present."""
    path = HP_SAFELIST
    existing = set()
    try:
        for ln in open(path):
            tok = ln.split("#", 1)[0].strip()
            if tok:
                existing.add(tok)
    except OSError:
        pass
    if ip in existing:
        return False
    ts = time.strftime("%FT%TZ", time.gmtime())
    with open(path, "a") as f:
        f.write(f"{ip}  # safelisted via adminweb {ts} by {actor}\n")
    try:
        os.chmod(path, 0o600)
    except OSError:
        pass
    return True


def _hp_execute(action, ip, actor):
    """Perform one confirmed write-action. Returns (ok, summary_text, detail_dict).
    Persists ip_state + an audit row in the DB and never sends traffic to `ip`."""
    detail = {"action": action, "ip": ip}

    if action == "safelist":
        added = _safelist_add(ip, actor)
        hdb, conn = _hp_conn()
        if conn is not None:
            try:
                hdb.update_ip_state(conn, ip, safelisted=1)
                hdb.record_action(conn, actor, "safelist", ip,
                                  detail={"added": added}, result="ok")
            finally:
                conn.close()
        msg = (f"{ip} added to the honeypot safelist — it will no longer be alerted "
               f"on or auto-blocked." if added else
               f"{ip} was already on the safelist (no change).")
        return True, msg, detail

    # ---- Cloudflare edge actions (challenge / block / unblock) ----
    cf, tok, acct, why = _hp_cf()
    if cf is None:
        return False, f"Cloudflare edge unavailable: {why}", detail
    ok_scope, reason = cf.cf_token_scope_ok(tok, acct)
    if not ok_scope:
        detail["scope"] = reason
        return False, f"refusing CF write — token scope self-check failed: {reason}", detail

    if action in ("challenge", "block"):
        tag = cf.cf_block(ip, action)   # 'cf-managed_challenge:<rid>' | 'cf-block:<rid>' | 'cf-<m>:dup' | 'cf-error'
        detail["result_tag"] = tag
        ok = tag.startswith("cf-") and tag != "cf-error"
        cf_mode, rid = "", ""
        if tag.startswith("cf-") and ":" in tag:
            cf_mode, rid = tag[3:].split(":", 1)
        if rid == "dup":
            rid = ""
        if ok:
            hdb, conn = _hp_conn()
            if conn is not None:
                try:
                    hdb.update_ip_state(
                        conn, ip, actioned=action,
                        action_ts=time.strftime("%FT%TZ", time.gmtime()),
                        cf_mode=cf_mode, cf_rule_id=rid, cf_actor=actor)
                    hdb.record_action(conn, actor, action, ip, detail=detail, result=tag)
                finally:
                    conn.close()
            verb = "managed-challenge" if action == "challenge" else "block"
            return True, f"Cloudflare {verb} applied to {ip} ({e2(tag)}).", detail
        return False, f"Cloudflare action failed ({e2(tag)}) — see the admin log.", detail

    if action == "unblock":
        deleted, failed = cf.cf_unblock(tok, acct, ip)
        detail["deleted"], detail["failed"] = deleted, failed
        hdb, conn = _hp_conn()
        if conn is not None:
            try:
                hdb.update_ip_state(conn, ip, actioned="", cf_rule_id="", cf_mode="")
                hdb.record_action(conn, actor, "unblock", ip, detail=detail,
                                  result=f"deleted={deleted} failed={len(failed)}")
            finally:
                conn.close()
        if failed:
            return False, (f"removed {deleted} rule(s) for {ip}, but "
                           f"{len(failed)} delete(s) failed: {', '.join(failed)}"), detail
        if deleted == 0:
            return True, f"no honeypot-auto Cloudflare rule currently targets {ip}.", detail
        return True, f"removed {deleted} honeypot-auto Cloudflare rule(s) for {ip}.", detail

    return False, "unknown action", detail


@app.route("/honeypot/act/<action>/<ip>", methods=["GET", "POST"])
@login_required
def honeypot_act(action, ip):
    import ipaddress
    meta = _HP_ACTIONS.get(action)
    if not meta:
        abort(404)
    try:
        ipn = str(ipaddress.ip_address(ip))
    except ValueError:
        abort(404)

    if request.method == "POST":
        if not csrf_ok():
            abort(403)
        typed_phrase = request.form.get("phrase", "").strip().lower()
        typed_yes = request.form.get("yes", "").strip().lower()
        pw = request.form.get("password", "")
        if typed_phrase != meta["phrase"]:
            log_audit("hp-confirm", act=action, ip=ipn, ok=False, reason="phrase-mismatch")
            flash_msg(f"confirmation phrase mismatch — type exactly: {meta['phrase']}", "err")
            return redirect(url_for("honeypot_act", action=action, ip=ipn, stage=2))
        if typed_yes != "yes":
            log_audit("hp-confirm", act=action, ip=ipn, ok=False, reason="yes-not-typed")
            flash_msg("you must literally type 'yes' to confirm", "err")
            return redirect(url_for("honeypot_act", action=action, ip=ipn, stage=2))
        if not pw or not confirm_password(pw):
            log_audit("hp-confirm", act=action, ip=ipn, ok=False, reason="bad-password")
            flash_msg("password incorrect — re-auth required", "err")
            return redirect(url_for("honeypot_act", action=action, ip=ipn, stage=2))
        actor = session.get("user", "admin")
        log_audit("hp-action-go", act=action, ip=ipn)
        ok, summary, detail = _hp_execute(action, ipn, actor)
        log_audit("hp-action-end", act=action, ip=ipn, ok=ok, result=summary[:200])
        icon = _mark("check") if ok else _mark("cross", "bad")
        body = f"""
<div class=box>
<h2>{icon}{e(meta['title'])} · <span class=mono>{e(ipn)}</span></h2>
<p>{e(summary)}</p>
<p class=small style="margin-top:.9rem">
 <a href="/honeypot/ip/{e(ipn)}">‹ back to {e(ipn)}</a> &nbsp;·&nbsp;
 <a href="/honeypot">security overview</a></p>
</div>"""
        return render(f"{action} {ipn} — security", body)

    impact_html = "\n".join(f"<li>{e(x)}</li>" for x in meta["impact"])
    stage = request.args.get("stage", "1")
    if stage == "1":
        body = f"""
<div class="box danger-zone">
<h2>{_mark("alert", "warn")}{e(meta['title'])} — review &nbsp;<span class=mono>{e(ipn)}</span></h2>
<div class=warn-box>
<strong>What this does:</strong>
<ul>{impact_html}</ul>
<p><strong>Safety boundary:</strong> a DEFENSIVE action on your own Cloudflare
edge / safelist. No traffic is ever sent to the source host.</p>
</div>
<p class=small style="margin-top:1rem">To proceed, click Continue. The next page
asks for a typed phrase, the literal word <code>yes</code>, and your admin password.</p>
<form method=get action="{url_for('honeypot_act', action=action, ip=ipn)}">
<input type=hidden name=stage value="2">
<button type=submit class=danger>Continue →</button>
<a href="/honeypot/ip/{e(ipn)}" class="btn small">cancel</a>
</form>
</div>"""
        return render(f"confirm — {meta['title']}", body)

    body = f"""
<div class="box danger-zone">
<h2>{_mark("alert", "warn")}{e(meta['title'])} — final confirm &nbsp;<span class=mono>{e(ipn)}</span></h2>
<div class=warn-box>
<p class=small><a href="{url_for('honeypot_act', action=action, ip=ipn)}">← back to impact summary</a></p>
<p>Three inputs. All required. None can be auto-completed.</p>
</div>
<form method=post>
<input type=hidden name=_csrf value="{e(new_csrf())}">
<p>1. Type exactly <code>{e(meta['phrase'])}</code>:</p>
<input name=phrase type=text autocomplete=off required placeholder="{e(meta['phrase'])}">
<p>2. Type literally <code>yes</code>:</p>
<input name=yes type=text autocomplete=off required placeholder="yes" pattern="[Yy][Ee][Ss]" maxlength=3>
<p>3. Re-enter your admin password:</p>
<input name=password type=password autocomplete=current-password required>
<button type=submit class=danger>{e(meta['verb'])} {e(ipn)}</button>
<a href="/honeypot/ip/{e(ipn)}" class="btn small">cancel</a>
</form>
</div>"""
    return render(f"confirm — {meta['title']}", body)


@app.route("/honeypot/annotate/<ip>", methods=["POST"])
@login_required
def honeypot_annotate(ip):
    import ipaddress
    if not csrf_ok():
        abort(403)
    try:
        ipn = str(ipaddress.ip_address(ip))
    except ValueError:
        abort(404)
    fields = {}
    if "note" in request.form:
        fields["note"] = (request.form.get("note") or "").strip()[:500]
    if "escalation" in request.form:
        fields["escalation"] = (request.form.get("escalation") or "").strip()[:64]
    actor = session.get("user", "admin")
    hdb, conn = _hp_conn()
    if conn is None:
        flash_msg("honeypot DB unavailable — annotation not saved", "err")
        return redirect(url_for("honeypot_ip", ip=ipn))
    try:
        n = hdb.update_ip_state(conn, ipn, **fields)
        hdb.record_action(conn, actor, "annotate", ipn, detail=fields, result=f"cols={n}")
    finally:
        conn.close()
    log_audit("hp-annotate", ip=ipn, fields=list(fields))
    flash_msg(f"annotation saved for {ipn}", "ok")
    return redirect(url_for("honeypot_ip", ip=ipn))


def _rdap_lookup(ip, timeout=8):
    """Passive RDAP query — registry (RIR) data ONLY, never the source host. Returns
    {ok, name, handle, country, range, abuse[], error}. Best-effort; never raises."""
    from urllib.parse import quote
    out = {"ok": False, "name": "", "handle": "", "country": "", "range": "",
           "abuse": [], "error": ""}
    try:
        # ARIN's RDAP server (operated directly by ARIN, NOT Cloudflare-fronted, so
        # the device's outbound isn't tripped by CF Bot Fight Mode) auto-redirects an
        # out-of-region IP to the authoritative RIR (RIPE/APNIC/…); urllib follows it.
        req = urllib.request.Request(
            f"https://rdap.arin.net/registry/ip/{quote(ip)}",
            headers={"User-Agent": "pocket-homeserver-honeypot/1.0 (rdap)",
                     "Accept": "application/rdap+json, application/json"})
        with urllib.request.urlopen(req, timeout=timeout) as r:
            data = json.load(r)
    except Exception as ex:
        out["error"] = str(ex)[:200]
        return out
    out["ok"] = True
    out["name"] = str(data.get("name") or "")
    out["handle"] = str(data.get("handle") or "")
    out["country"] = str(data.get("country") or "")
    sa, ea = data.get("startAddress"), data.get("endAddress")
    if sa and ea:
        out["range"] = f"{sa} – {ea}"
    elif data.get("cidr0_cidrs"):
        try:
            c = data["cidr0_cidrs"][0]
            out["range"] = f"{c.get('v4prefix') or c.get('v6prefix')}/{c.get('length')}"
        except Exception:
            pass

    pairs = []   # (roles, email)

    def _walk(ent):
        roles = [str(x).lower() for x in (ent.get("roles") or [])]
        va = ent.get("vcardArray")
        if isinstance(va, list) and len(va) > 1 and isinstance(va[1], list):
            for item in va[1]:
                if isinstance(item, list) and len(item) >= 4 and item[0] == "email":
                    pairs.append((roles, str(item[3])))
        for sub in ent.get("entities") or []:
            _walk(sub)

    for ent in data.get("entities") or []:
        _walk(ent)
    abuse = [em for roles, em in pairs if "abuse" in roles]
    if not abuse:
        abuse = [em for _, em in pairs]   # fall back to any contact email
    seen = set()
    out["abuse"] = [x for x in abuse if not (x in seen or seen.add(x))]
    return out


@app.route("/honeypot/rdap/<ip>")
@login_required
def honeypot_rdap(ip):
    import ipaddress
    try:
        ipn = str(ipaddress.ip_address(ip))
    except ValueError:
        abort(404)
    r = _rdap_lookup(ipn)
    log_audit("hp-rdap", ip=ipn, ok=r["ok"])
    if r["ok"]:
        abuse = (", ".join(f'<a href="mailto:{e(a)}">{e(a)}</a>' for a in r["abuse"])
                 or "<span class=small>none published</span>")
        info = f"""
<p class=small><b>network name:</b> {e(r['name']) or '—'}</p>
<p class=small><b>handle:</b> {e(r['handle']) or '—'}</p>
<p class=small><b>range:</b> <span class=mono>{e(r['range']) or '—'}</span></p>
<p class=small><b>country:</b> {e(r['country']) or '—'}</p>
<p class=small><b>abuse contact:</b> {abuse}</p>"""
    else:
        info = (f'<p class=small>RDAP lookup failed: <span class=mono>{e(r["error"])}</span>. '
                f'Registries rate-limit; try again shortly.</p>')
    body = f"""
<div class=box>
<h2><span class=chip>{_ico("globe")}</span>RDAP · <span class=mono>{e(ipn)}</span>
 <a href="/honeypot/ip/{e(ipn)}" style="font-size:.8rem;font-weight:400">‹ back</a></h2>
<p class=small style="margin-top:.4rem">Passive registry lookup — this queries the
regional internet registry (RIR), NOT the source host. It identifies the network
owner and their published abuse contact.</p>
{info}
<p class=small style="margin-top:.6rem">
 <a href="/honeypot/abuse-report/{e(ipn)}">generate an abuse-report draft →</a></p>
</div>"""
    return render(f"honeypot — rdap {ipn}", body)


@app.route("/honeypot/abuse-report/<ip>")
@login_required
def honeypot_abuse_report(ip):
    import ipaddress
    try:
        ipn = str(ipaddress.ip_address(ip))
    except ValueError:
        abort(404)
    summ, rows = None, []
    hdb, conn = _hp_conn()
    if conn is not None:
        try:
            summ = hdb.ip_summary(conn, ipn)
            rows, _ = hdb.ip_hits(conn, ipn, limit=20)
        finally:
            conn.close()
    rdap = _rdap_lookup(ipn, timeout=6)
    to = (rdap["abuse"][0] if rdap.get("abuse")
          else "(run the RDAP lookup to find the network abuse contact)")
    first = (summ.get("first_seen") if summ else "") or "—"
    last = (summ.get("last_seen") if summ else "") or "—"
    total = (summ.get("total_hits") if summ else 0) or len(rows)
    rules = ", ".join(summ.get("rules", [])) if summ else ""
    geo = ""
    if summ:
        geo = f"{summ.get('country') or '?'} / {summ.get('asn') or '?'} {summ.get('as_org') or ''}".strip()
    sample = "\n".join(
        f"  {r['ts']}  {r['host']}  {r['method']} {str(r['uri'])[:80]}  -> {r['hit_rule']} [{r['status']}]"
        for r in rows) or "  (no sample lines available)"
    report = f"""Subject: Abuse report — automated scanning from {ipn}

To: {to}

Hello,

The IP address {ipn} has been repeatedly probing our infrastructure with automated
vulnerability scans. Details from our logs (all timestamps UTC):

  IP            : {ipn}
  First seen    : {first}
  Last seen     : {last}
  Total hits    : {total}
  Geo / ASN     : {geo or 'not enriched'}
  Matched rules : {rules or '(various scanner signatures)'}

Sample of requests (timestamp  host  method path  -> matched-rule [status]):
{sample}

These requests match known scanner / exploit signatures (probing for paths such as
/.env, /.git, wp-login.php, phpMyAdmin, and shell-upload endpoints). Please
investigate and take appropriate action against this source.

Thank you,
{BRAND} operations
"""
    body = f"""
<div class=box>
<h2><span class=chip>{_ico("mail")}</span>Abuse-report draft · <span class=mono>{e(ipn)}</span>
 <a href="/honeypot/ip/{e(ipn)}" style="font-size:.8rem;font-weight:400">‹ back</a></h2>
<p class=small style="margin-top:.4rem">A pre-filled draft built from your own logs
(+ the RDAP abuse contact, if found). Review, then send it yourself to the network's
abuse contact. Nothing is sent automatically.</p>
<textarea readonly rows=22 style="width:100%;font-family:var(--font-mono);
 font-size:.82rem;padding:.7rem;margin-top:.5rem" onclick="this.select()">{e(report)}</textarea>
<p class=small style="margin-top:.4rem">Click the text to select all, then copy.</p>
</div>"""
    return render(f"honeypot — abuse report {ipn}", body)


@app.route("/events")
@login_required
def sse_events():
    """Server-sent events for the dashboard: load and memory each second, the services
    every fifth second and only if something changed."""
    csrf, page = new_csrf(), request.args.to_dict()      # the stream runs outside of the request
    sid = csrf                   # not the cookie: it is written again with each page

    def stream():
        with _SSE_SESSIONS_LOCK:
            full = _SSE_SESSIONS.get(sid, 0) >= _SSE_MAX_PER_SESSION
            if not full:
                _SSE_SESSIONS[sid] = _SSE_SESSIONS.get(sid, 0) + 1
        if full:                     # not inside the lock: a slow reader would hold it
            yield "retry: 30000\nevent: toomany\ndata: {}\n\n"
            return
        try:
            i, sent, have = 0, {}, page
            while True:
                try:
                    q = _quick_metrics()
                    msg = {"load1": q["load1"], "mem_pct": q["mem_pct"], "mem_used_gb": f'{q["mem_used"]/1073741824:.1f}',
                           "uptime": " ".join(q["uptime"].split()[:2])}
                    if i % _CHECK_EVERY == 0:
                        s = gather_stats_cached()
                        rows = service_list(s)
                        _SEEN_BAD[:] = sum(r["state"] in _BAD for r in rows), time.time()
                        b = s.get("battery") or {}
                        web = next((x for x in s["services"] if x["name"] == "caddy"), {})
                        msg.update(check=1, web_ms=web.get("ms") if web.get("up") else None, bad=_SEEN_BAD[0], batt=html.unescape(_battery_words(b)),
                                   temp=s.get("max_temp") or b.get("temp"), net=_net_html(s.get("net")))
                        parts = {"nav": _signed(_nav_html("/")), "alerts": _signed(_alerts_html(rows)), "path": _signed(_path_html(rows, csrf)), "svc": _states(rows)}
                        msg.update({k: v for k, v in parts.items() if sent.get(k) != v and v["sig"] != have.get(k)})
                        have, sent = {}, parts
                    payload = json.dumps(msg)
                    yield f"data: {payload}\n\n"
                except GeneratorExit:
                    return
                except Exception as ex:
                    yield f": err {ex}\n\n"
                i += 1
                time.sleep(1)
        finally:
            with _SSE_SESSIONS_LOCK:
                n = _SSE_SESSIONS.get(sid, 1) - 1
                if n <= 0:
                    _SSE_SESSIONS.pop(sid, None)
                else:
                    _SSE_SESSIONS[sid] = n
    r = make_response(stream(), 200)
    r.headers["Content-Type"] = "text/event-stream"
    r.headers["Cache-Control"] = "no-cache"
    r.headers["X-Accel-Buffering"] = "no"
    r.headers["Connection"] = "keep-alive"
    return r


# ---------- the assistant (optional, ENABLE_ASSISTANT) ----------
# One page with four parts. The answers come from the service in scripts/assistant, on the loopback only; this is its
# only client and adds the sign-in, the CSRF check and the password question. No request stays open while the model
# thinks: the page asks for what is new, because the panel has four threads.
ASSISTANT_PORT = int(_env("ASSISTANT_PORT", "9140") or "9140")
ASSISTANT_KEY_FILE = os.path.join(_env("ASSISTANT_HOME") or os.path.join(os.path.expanduser("~"), ".pocket", "assistant"), "panel.key")
_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,63}$")
_ASSISTANT_GONE = {"error": "The assistant doesn't answer.", "todo": "Restart it, or read its log."}


def _engine(method, path, body=None, timeout=6):
    """(status, answer). Status 0: the service isn't there. An error always has the keys error and todo."""
    link = http.client.HTTPConnection("127.0.0.1", ASSISTANT_PORT, timeout=timeout)
    try:
        link.request(method, path, None if body is None else json.dumps(body),
                     {"X-Pocket-Key": read_file(ASSISTANT_KEY_FILE).strip(), "Content-Type": "application/json"})
        r = link.getresponse()
        status, got = r.status, json.loads(r.read(4 << 20) or b"{}")
    except (OSError, ValueError, http.client.HTTPException):
        return 0, dict(_ASSISTANT_GONE)
    finally:
        link.close()
    if status >= 400 and not (isinstance(got, dict) and got.get("error")):
        got = {"error": f"The assistant answered with error {status}.", "todo": "Read its log."}
    return status, got


def _assistant_post(method, path, body, action, **note):
    """For the page's script: pass it on and answer as JSON. The audit log gets who and what, never the text."""
    status, got = _engine(method, path, body)
    log_audit(action, ok=0 < status < 400, **note)
    return json_response(got, status or 502)


def _assistant_on():
    if not ENABLE.get("assistant"):
        abort(404)


def _id_or_404(ident):
    if not _ID_RE.match(ident or ""):
        abort(404)
    return ident


_PARTS = (("/assistant", "Chat"), ("/assistant/jobs", "Jobs"), ("/assistant/skills", "Skills"), ("/assistant/connect", "Connect"))


def _assistant_page(title, body):
    here = next((h for h, _ in _PARTS[1:] if request.path.startswith(h)), "/assistant/jobs" if request.path.startswith("/assistant/runs") else "/assistant")
    parts = "".join(f'<a class="part{" on" if h == here else ""}" href="{h}"{" aria-current=page" if h == here else ""}>'
                    f'{"<i class=at></i>" if h == here else ""}{label}</a>' for h, label in _PARTS)
    return render(f"{title} — {BRAND} admin",
                  f'<header class=as-head><h1>Assistant</h1><nav class=parts aria-label="Parts of the assistant">{parts}</nav></header>{body}',
                  head=f'<link rel="stylesheet" href="/assistant.css?v={_ASSISTANT_VER}"><script defer src="/assistant.js?v={_ASSISTANT_VER}"></script>')


def _notice(kind, icon, text, more=""):
    return f'<div class="flash {kind} row" role=status>{_ico(icon)}<span class=grow>{text}</span>{more}</div>'


def _assistant_state():
    """The state of the service. During a hard panic it is stopped, or is about to be."""
    return (0, {}) if panic_mode() == "hard" else _engine("GET", "/state")


def _assistant_notices(status, st, csrf):
    """What keeps it from working, the most important first, each with the way out."""
    if panic_mode() == "hard":
        return _panic_banner() + _notice("warn", "alert", "<strong>The assistant is stopped too.</strong> It comes back when the panic ends.")
    if not status:
        if _never_started("assistant"):
            return ('<div id=setup data-fresh=4>' + _notice("warn", "clock", "<strong>The assistant is being set up.</strong> That takes some minutes, and this page shows when it "
                    "is ready. If it takes much longer, its installer has failed.", '<a href="/logs/adminweb-async">Read the install log</a>') + "</div>")
        button = _restart_form({"cmd": "restart-assistant", "name": "the assistant"}, csrf, "small")
        return _notice("err", "alert", "<strong>The assistant isn't running.</strong> Your server works without it.",
                       f'<a href="/logs/assistant">Log</a><span id=s-assistant>{button}</span>')
    out = _panic_banner() if st.get("paused") == "panic" else ""
    if st.get("paused") == "panic":
        out += _notice("warn", "alert", "<strong>It only looks.</strong> During an emergency stop the assistant changes nothing, and its jobs wait.")
    mcp, model = st.get("mcp") or {}, st.get("model") or {}
    if mcp.get("ok") is False:
        out += _notice("err", "plug", f"<strong>It can't see your server.</strong> {e(mcp.get('error') or 'The MCP server did not start.')}",
                       '<a href="/assistant/connect">Test it</a>')
    if model.get("where") not in (None, "none") and (model.get("reachable") is False or model.get("tools") is False):
        what = "The model doesn't answer." if model.get("reachable") is False else "This model can't use tools, so it can't look at your server."
        out += _notice("err", "bot", f"<strong>{what}</strong> {e(model.get('error') or '')}", '<a href="/assistant/model">Choose a model</a>')
    return out


_WHERE = {"phone": "on this phone", "network": "on a computer at home", "provider": "at a provider, over the internet"}


def _model_card(model):
    where = model.get("where")
    if where == "none":
        return (f'<section class=box><h2><span class=chip>{_ico("bot")}</span>Its model<a class="btn small push" href="/assistant/model">Change</a></h2>'
                "<p>It works without a model, as you chose. Plain code answers short questions in English about the state of your server.</p></section>")
    if not where:
        return (f'<section class=box><h2><span class=chip>{_ico("bot")}</span>Its model<a class="btn small primary push" href="/assistant/model">Choose</a></h2>'
                "<p>No model is chosen. Questions about the state of your server and the ready-made jobs need none.</p><p class=small>With a model it also understands other questions and explains what it finds.</p></section>")
    sec = model.get("seconds")
    good = model.get("reachable") is not False and model.get("tools") is not False
    words = ("not asked yet" if model.get("reachable") is None else "answers, but can't use tools" if not good and model["reachable"] else
             "doesn't answer" if not good else "answers" + (f", the last time in {max(1, round(sec))} s" if sec else ""))
    leaves = (f'<p class=small>{e(model["leaves"])}</p>' if model.get("leaves") else
              '<p class=small>What you ask and what it reads stay at home.</p>')
    if where == "provider":
        limit = model.get("limit")
        leaves += ("<p class=small>How much was used today can't be read any more: the file with the count is damaged. Until midnight the limit counts as reached.</p>" if limit and model.get("count_lost") else
                   f'<p class=small>Today: {model.get("used") or 0:,} tokens' + (f" of {limit:,}." if limit else ", without a limit.") + "</p>"
                   + (f'<div class=mem role=img aria-label="{100 * (model.get("used") or 0) // limit} percent of the limit are used"><i class=used style="--w:{min(100, 100 * (model.get("used") or 0) / limit):.0f}%"></i></div>' if limit else ""))
    return f"""<section class=box><h2><span class=chip>{_ico("bot")}</span>Its model<a class="btn small push" href="/assistant/model">Change</a></h2>
<p class=mname><b>{e(model.get("name") or "")}</b><small>{"at " + e(model["company"]) if where == "provider" and model.get("company") else _WHERE.get(where, "")}</small></p>
<p class=st data-s={"up" if good else "down"}><i class=dot></i>{words}</p>{leaves}</section>"""


def _goes_to(model):
    """Under the field: where the next question goes, before it is sent."""
    where, name_ = model.get("where"), f'<b>{e(model.get("name") or "")}</b>'
    if where == "provider":
        icon, says = "globe", f'Your question and what the assistant reads for it go to <b>{e(model.get("company") or "")}</b>, model {name_}.'
    elif where == "network":
        icon, says = "home", f'{name_} on a computer in your home network answers.'
    elif where == "phone":
        icon, says = "phone", f"{name_} on this phone answers. Nothing leaves it."
    else:
        icon, says = "shield", "Plain code answers, without a model. Nothing leaves the phone."
    return f'<p class=goes>{_ico(icon)}<span>{says} <a href="/assistant/model">Change</a></span></p>'


def _may_card(levels):
    def row(icon, what, how, tools=()):
        seen = "".join(f"<li>{e(t['title'])}</li>" for t in tools)
        head = f'<span class=chip>{_ico(icon)}</span><span><b>{what}</b><small>{how}</small></span>'
        return (f'<li><details><summary>{head}{_ico("chevron", "chev")}</summary><ul>{seen}</ul></details></li>' if seen else f'<li class=no>{head}</li>')
    return f"""<section class=box><h2><span class=chip>{_ico("shield")}</span>What it may do</h2><ul class=may>
{row("search", "Look", "by itself", levels.get("look", ()))}
{row("restart", "Restart, back up", "asks you each time", levels.get("repair", ()))}
{row("up", "Update an app", "asks you each time", levels.get("update", ()))}
{row("lock", "Delete, restore, passwords, settings", "never")}</ul></section>"""


def _chats_card(chats, cur, csrf):
    if not chats:
        return ""
    items = "".join(
        f'<li{" class=on" if c["id"] == cur else ""}><a href="/assistant?chat={e(c["id"])}"><b>{e(c["title"])}</b>'
        f'<small>{"answering now" if c.get("running") else _stamp(c["at"])}</small></a>'
        f'<form method=post action="/assistant/chat/{e(c["id"])}/delete" class=twice><input type=hidden name=_csrf value="{e(csrf)}">'
        f'<button class=quiet aria-label="Delete the chat: {e(c["title"])}">{_ico("cross")}<span>Delete</span></button></form></li>'
        for c in chats[:8] if _ID_RE.match(str(c.get("id"))))
    return (f'<section class=box><h2><span class=chip>{_ico("clock")}</span>Earlier<a class="btn small push" href="/assistant?new=1">New chat</a></h2>'
            f'<ul class=chats>{items}</ul></section>')


def _stamp(t):
    """A unix time as <time>; the panel's script turns it into the reader's time."""
    return time.strftime('<time datetime="%Y-%m-%dT%H:%M:%SZ">%Y-%m-%d, %H:%M UTC</time>', time.gmtime(int(t or 0)))


def _newest_backup():
    """Days since the newest backup file, None without one."""
    newest = 0
    for bucket in BACKUP_BUCKETS:
        for name in _listdir(os.path.join(BACKUP_DIR, bucket)):
            if _SAFE_BKP_NAME.match(name):
                try:
                    newest = max(newest, os.path.getmtime(os.path.join(BACKUP_DIR, bucket, name)))
                except OSError:
                    pass
    return int((time.time() - newest) / 86400) if newest else None


def _questions(rows, s):
    """Questions worth asking now, from what the panel sees: (icon, colour, text). Only sentences that scripts/assistant/facts.py
    answers without a model; tests/test_panel_assistant.py compares them."""
    out = [(r["icon"], "bad", f'{r["name"]} {"" if r["state"] == "crash" else "is "}{r["words"]}: why?')
           for r in rows if r["state"] in ("crash", "down") and r["key"] != "cloud-bots"][:2]
    if any(d["pct"] >= 85 for d in s.get("storage") or []):
        out.append(("archive", "warn", "How much storage is left?"))
    out.append(("pulse", "", "Is everything all right?"))
    days = _newest_backup()
    out.append(("archive", "warn", "Make a backup of all apps") if days is None or days > 7 else ("archive", "", "When was the last backup made?"))
    out.append(("grid", "", "Are there updates for my apps?"))
    return out[:4]


def _password_form(action, do, name, csrf, fields=""):
    """A button that opens the password field in place, as on the page of the apps."""
    return f"""<details class=ask name=ask><summary class="btn small" aria-label="{do} {e(name)}"><span class=go>{do}</span>{_ico("cross", "x")}</summary>
<form method=post action="{action}"><input type=hidden name=_csrf value="{e(csrf)}">{fields}
<input type=password name=password placeholder="Admin password" aria-label="Admin password, to {do.lower()} {e(name)}" autocomplete=current-password required>
<button class="small primary" type=submit>{do}</button></form></details>"""


def _first_steps():
    """The page while the assistant is switched off."""
    if _script_present("install-assistant"):
        switch = '<div class=end>' + _password_form("/assistant/switch-on", "Switch on", "the assistant", new_csrf()) + "</div>"
    else:
        switch = ("<p class=small>Set <code>ENABLE_ASSISTANT=true</code> in <code>.env</code> and run "
                  "<code>scripts/steps/91-install-assistant.sh</code> in Termux.</p>")
    steps = ((1, "Switch it on", "It is a small program on this phone. It waits for your questions and runs the jobs you give it.", switch),
             (2, "Ask something", "Is everything all right? When was the last backup made? It looks by itself, and asks you before it changes anything.", ""),
             (3, "Choose a model", "For all other questions and for reports in words. On this phone, on a computer at home, or at a provider with your key. You can also stay without one.", ""))
    items = "".join(f'<li class="app glass{" next" if n == 1 else ""}"><div class=hd><span class="chip big">{n}</span>'
                    f'<div><h2>{title}</h2></div></div><p>{text}</p>{end}</li>' for n, title, text, end in steps)
    return f"""<p class="lede first">It looks after this server with you: it answers questions, finds faults, and does regular jobs while you are away.
You decide what it may do.</p><ol class="apps steps">{items}</ol>"""


@app.route("/assistant/switch-on", methods=["POST"])
@login_required
def assistant_switch_on():
    if not csrf_ok(): abort(403)
    if not _script_present("install-assistant"):
        abort(404)
    pw = request.form.get("password", "")
    if not pw or not confirm_password(pw):
        log_audit("assistant-switch-on", ok=False, reason="bad-password")
        flash_msg("Wrong admin password. The assistant stays off.", "err")
        return redirect(url_for("assistant_chat"))
    wrote = env_set("ENABLE_ASSISTANT", True)
    started = wrote and run_script_detached("install-assistant")[0]
    log_audit("assistant-switch-on", ok=bool(started), enable_written=wrote)
    if not started:
        flash_msg("The assistant could not be switched on: " + ("its installer did not start." if wrote else ".env could not be written."), "err")
    return redirect(url_for("assistant_chat"))


@app.route("/assistant")
@login_required
def assistant_chat():
    if not ENABLE.get("assistant"):
        return _assistant_page("assistant", _first_steps())
    csrf = new_csrf()
    status, st = _assistant_state()
    notices = _assistant_notices(status, st, csrf)
    if not status:
        return _assistant_page("assistant", notices)
    model = st.get("model") or {}
    cur = request.args.get("chat") or ("" if request.args.get("new") else st.get("busy") or "")
    log = {"events": [], "next": 0, "running": False}
    if cur and _ID_RE.match(cur):
        code, got = _engine("GET", f"/chats/{cur}?after=0")
        log, cur = (got, cur) if code == 200 else (log, "")
    code, chats = _engine("GET", "/chats")
    s = gather_stats_cached()
    tries = "".join(f'<button type=submit name=text value="{e(t)}"><span class="chip {c}">{_ico(i)}</span>{e(t)}</button>'
                    for i, c, t in _questions(service_list(s), s))
    levels = st.get("levels") or {}
    change = [t["name"] for k in ("repair", "update") for t in levels.get(k, ())]
    hidden = f'<input type=hidden name=_csrf value="{e(csrf)}">'
    usual = model.get("seconds") or 0
    body = f"""{notices}<div class="duo talk">
<section class="glass chat" id=chat aria-label="Chat" data-chat="{e(cur)}" data-usual="{e(usual)}" data-change="{e(json.dumps(change))}" data-log="{e(json.dumps(log))}">
<div id=log class=log>
<form class=hello id=hello method=post action="/assistant/chat"{" hidden" if log["events"] else ""}>{hidden}<span class="chip big">{_ico("bot")}</span>
<h2>Ask your server something</h2><p>It looks by itself. Before it changes anything, it asks you.{"" if model.get("where") not in (None, "none") else " Without a model it understands short questions in English about the state of your server."}</p><div class=tries>{tries}</div></form></div>
<noscript><p class="flash warn">The chat needs JavaScript. <a href="/assistant/jobs">Jobs</a>, <a href="/assistant/skills">skills</a> and
<a href="/assistant/connect">connecting your own AI</a> work without it.</p></noscript>
<form id=say class=say method=post action="/assistant/chat">{hidden}<div class=field>
<textarea name=text rows=1 maxlength=4000 placeholder="Your question" aria-label="Your question" required></textarea>
<button class="primary go" type=submit aria-label="Send" title="Send">{_ico("up")}</button>
<button class=halt type=button aria-label="Stop the answer" title="Stop the answer" hidden><i></i></button></div>{_goes_to(model)}</form>
<div class=sr id=said role=status></div></section>
<div class=side>{_model_card(model)}{_may_card(levels)}{_chats_card(chats if code == 200 else [], cur, csrf)}</div></div>"""
    return _assistant_page("assistant", body)


@app.route("/assistant/chat", methods=["POST"])
@login_required
def assistant_ask():
    _assistant_on()
    if not csrf_ok(): abort(403)
    text, chat = (request.form.get("text") or "").strip()[:4000], request.form.get("chat") or None
    if chat: _id_or_404(chat)
    if not text:
        return json_response({"error": "There is no question.", "todo": "Write one first."}, 400)
    status, got = _engine("POST", "/chat", {"chat": chat, "text": text})
    log_audit("assistant-chat", chat=got.get("chat") or chat, ok=0 < status < 400)
    if "application/json" in request.headers.get("Accept", ""):
        return json_response(got, status or 502)
    return redirect(url_for("assistant_chat", chat=got.get("chat") or chat))


@app.route("/assistant/chat/<ident>")
@login_required
def assistant_more(ident):
    _assistant_on()
    status, got = _engine("GET", f"/chats/{_id_or_404(ident)}?after={request.args.get('after', 0, int)}")
    if status == 200 and not got["running"]:        # it may have repaired something
        _SEEN_BAD[:] = sum(r["state"] in _BAD for r in service_list(gather_stats_cached())), time.time()
        got["nav"] = _signed(_nav_html("/assistant"))
    return json_response(got, status or 502)


@app.route("/assistant/answer", methods=["POST"])
@login_required
def assistant_answer():
    _assistant_on()
    if not csrf_ok(): abort(403)
    chat, ident, allow = _id_or_404(request.form.get("chat")), _id_or_404(request.form.get("id")), request.form.get("allow") == "yes"
    return _assistant_post("POST", "/chat/answer", {"chat": chat, "id": ident, "allow": allow}, "assistant-answer", chat=chat, question=ident, allow=allow)


@app.route("/assistant/stop", methods=["POST"])
@login_required
def assistant_stop():
    _assistant_on()
    if not csrf_ok(): abort(403)
    chat = _id_or_404(request.form.get("chat"))
    return _assistant_post("POST", "/chat/stop", {"chat": chat}, "assistant-stop", chat=chat)


@app.route("/assistant/chat/<ident>/delete", methods=["POST"])
@login_required
def assistant_chat_delete(ident):
    _assistant_on()
    if not csrf_ok(): abort(403)
    status, got = _engine("DELETE", f"/chats/{_id_or_404(ident)}")
    log_audit("assistant-chat-delete", chat=ident, ok=0 < status < 400)
    if not 0 < status < 400:
        flash_msg(f'{got["error"]} {got.get("todo") or ""}', "err")
    return redirect(url_for("assistant_chat", new=1))


# ---- jobs: each one is a sentence ----
_DAYS = ("Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday")
_CLOCK_RE = re.compile(r"^([01]?\d|2[0-3]):([0-5]\d)$")
_STATE_WORDS = {"ok": ("up", "All fine"), "found": ("found", "Found something"), "failed": ("down", "Failed"), "skipped": ("off", "Skipped"), "running": ("busy", "Running now")}


def _oclock(t):
    return t[1:] if (t or "").startswith("0") else t or ""


def _when_words(w):
    kind, at = w.get("kind"), w.get("at") or "00:00"
    if kind == "day":
        return f'Every {"morning" if "04" <= at[:2] < "11" else "evening" if at[:2] >= "18" else "night" if at[:2] < "04" else "day"} at {_oclock(at)}'
    if kind == "week":
        return f"Every {_DAYS[(w.get('day') or 1) - 1]} at {_oclock(at)}"
    if kind == "hours":
        return "Every hour" if w.get("hours") == 1 else f"Every {w.get('hours')} hours"
    return "When something breaks"


def _may_words(job):
    words = ["look"]
    if "repair" in job["may"]:
        words += ["restart services", "make backups"]
    if "update" in job["may"]:
        words.append("update apps" + (" between {} and {}".format(*map(_oclock, job["window"])) if job.get("window") else ""))
    return "only look" if len(words) == 1 else ", ".join(words[:-1]) + " and " + words[-1]


def _minutes(window):
    if not window:
        return set()
    a, b = (int(t[:-3]) * 60 + int(t[-2:]) for t in window)
    return {m % 1440 for m in range(a, b if b > a else b + 1440)}


def _needs_password(new, old=None):
    """A job that repairs or updates works while nobody watches. Whoever has only got hold of a session must not be able
    to make one, change what it does, widen it or switch it on. Taking something away never needs the password."""
    if not set(new["may"]) & {"repair", "update"}:
        return False
    if old is None or set(new["may"]) - set(old["may"]) or _minutes(new.get("window")) - _minutes(old.get("window")):
        return True
    if new.get("on", True) and not old["on"]:
        return True
    keep = lambda j: (j["task"], {k: v for k, v in j["when"].items() if v})
    return keep(new) != keep(old)


def _job_from_form(f):
    """(job, "") or (what was typed, what is wrong with it)."""
    kind, may = f.get("kind"), ["look"] + [m for m in ("repair", "update") if f.get("may_" + m)]
    at = _CLOCK_RE.match((f.get("at_week") if kind == "week" else f.get("at") or "").strip()) if kind in ("day", "week") else None
    ends = [_CLOCK_RE.match((f.get(k) or "").strip()) for k in ("win_from", "win_to")]
    hhmm = lambda m: f"{int(m[1]):02d}:{m[2]}"
    task = " ".join((f.get("task") or "").split()).rstrip(".")[:1000]
    job = {"name": " ".join((f.get("name") or "").split())[:60] or task[:1].upper() + task[1:60], "task": task, "when": {"kind": kind}, "may": may, "window": None,
           "tell": f.get("tell") if f.get("tell") in ("always", "found", "never") else "found"}
    if at:
        job["when"]["at"] = hhmm(at)
    if kind == "week":
        job["when"]["day"] = f.get("day", 0, int)
    if kind == "hours":
        job["when"]["hours"] = f.get("hours", 0, int)
    if "update" in may and all(ends):
        job["window"] = [hhmm(m) for m in ends]
    if not task:
        return job, "Say what the job should do."
    if kind not in ("day", "week", "hours", "broken") or (kind in ("day", "week") and not at) or (kind == "week" and not 1 <= job["when"]["day"] <= 7) \
            or (kind == "hours" and not 1 <= job["when"]["hours"] <= 168):
        return job, "The time isn't right. Write it like 7:00; the hours go from 1 to 168."
    if "update" in may and (not job["window"] or job["window"][0] == job["window"][1]):
        return job, "Say between which hours it may update apps, for example from 2:00 to 5:00."
    if job["window"] and at and int(at[1]) * 60 + int(at[2]) not in _minutes(job["window"]):
        return job, (f'It starts at {_oclock(hhmm(at))}, but may update apps only between {_oclock(job["window"][0])} and {_oclock(job["window"][1])}. '
                     "Choose hours that fit together.")
    return job, ""


def _job_form(csrf, job=None, wrong="", fresh=False):
    """One sentence with gaps. Which gaps are there depends on the first one; that is CSS, so it works without the script."""
    ident = job.get("id") if job else None
    j = job or {"name": "", "task": "", "when": {"kind": "day", "at": "07:00"}, "may": ["look"], "window": None, "tell": "found"}
    w, tag = j["when"], e(ident or "new")
    pick = lambda name, now, items, label: (f'<select name={name} aria-label="{label}">' +
                                            "".join(f'<option value="{e(v)}"{" selected" if v == now else ""}>{e(t)}</option>' for v, t in items) + "</select>")
    hour = int(w["at"][:2]) if ident and w.get("at") else 2          # hours that fit the time of this job
    win = j.get("window") or [f"{hour:02d}:00", f"{(hour + 3) % 24:02d}:00"]
    clock = lambda name, v, label: f'<input type=text name={name} value="{e(_oclock(v))}" size=4 maxlength=5 inputmode=numeric aria-label="{label}">'
    box = lambda m, text: f'<label class=tickbox><input type=checkbox name=may_{m} value=1{" checked" if m in j["may"] else ""}><span>{text}</span></label>'
    err = f'<p class="flash err" role=alert>{e(wrong)}</p>' if wrong else ""
    return f"""<form method=post action="/assistant/jobs{f"/{tag}/change" if ident else ""}" class="block mad" id="form-{tag}"><input type=hidden name=_csrf value="{e(csrf)}">{err}
<p class=line>{pick("kind", w.get("kind"), (("day", "Every day at"), ("week", "Every week on"), ("hours", "Every few hours, every"), ("broken", "When something breaks")), "When")}
<span class=g-day>{clock("at", w.get("at") if w["kind"] == "day" else "07:00", "Time")}</span><span class=g-week>{pick("day", w.get("day") or 7, tuple(enumerate(_DAYS, 1)), "Day")} at {clock("at_week", w.get("at") if w["kind"] == "week" else "04:00", "Time")}</span><span
class=g-hours><input type=text name=hours value="{e(w.get("hours") or 6)}" size=3 maxlength=3 inputmode=numeric aria-label="Hours"> hours</span></p>
<p class=line><textarea name=task rows=2 maxlength=1000 aria-label="What it should do" placeholder="look at everything and tell me what is wrong" required>{e(j["task"])}</textarea></p>
<fieldset><legend>What it may do without asking you</legend>
<label class=tickbox><input type=checkbox checked disabled><span>look at everything</span></label>
{box("repair", "restart a service and make a backup, at most twice an hour for the same service")}
{box("update", "update apps, after a fresh backup")}<span class=g-win>between {clock("win_from", win[0], "From")} and {clock("win_to", win[1], "To")}</span></fieldset>
<p class=line>Send me a message {pick("tell", j.get("tell") or "found", (("found", "when it found something"), ("always", "every time"), ("never", "never, I read it here")), "Message")}</p>
<p class=line>Name <input type=text name=name value="{e(j["name"])}" maxlength=60 placeholder="Morning report" aria-label="Name"></p>
<div class=g-pw><label for="pw-{tag}">Admin password</label><input id="pw-{tag}" type=password name=password autocomplete=current-password>
<p class=small>Such a job changes things while nobody watches. That is why it asks who you are.</p></div>
<div class=go><button class=primary type=submit>{"Save" if ident else "Create the job"}</button><span class=small>Times are those of the phone.</span></div></form>"""


def _job_button(action, do, label, csrf, cls="small", **fields):
    more = "".join(f'<input type=hidden name={k} value="{e(v)}">' for k, v in fields.items())
    return f'<form method=post action="{action}"><input type=hidden name=_csrf value="{e(csrf)}">{more}<button class="{cls}" type=submit aria-label="{e(label)}">{do}</button></form>'


def _run_line(run, link=True):
    state, words = _STATE_WORDS.get(run.get("state"), ("off", "Unknown"))
    text = run.get("text") or words
    took = f', {max(1, round(run["ms"] / 1000))} s' if run.get("ms") else ""
    out = f'<span class=st data-s={state}><i class=dot></i><span>{e(text)}</span></span><small>{_stamp(run["at"])}{took}</small>'
    return f'<a class=run href="/assistant/runs/{e(run["run"])}">{out}</a>' if link and _ID_RE.match(run["run"]) else f"<span class=run>{out}</span>"


def _job_card(j, csrf, draft=None, wrong=""):
    ident, on, path = e(j["id"]), j["on"], f'/assistant/jobs/{e(j["id"])}'
    icon = {"broken": "alert", "week": "calendar"}.get(j["when"]["kind"], "clock")
    if j.get("running"):
        now, buttons = _run_line({"run": j["running"], "at": time.time(), "state": "running"}), _job_button(path + "/stop", "Stop", f'Stop {j["name"]}', csrf)
    else:
        now, buttons = "", _job_button(path + "/run", "Run now", f'Run {j["name"]} now', csrf)
    if on:
        switch = _job_button(path + "/switch", "Switch off", f'Switch off {j["name"]}', csrf, on="")
    elif _needs_password({**j, "on": True}, j):
        switch = _password_form(path + "/switch", "Switch on", j["name"], csrf, "<input type=hidden name=on value=1>")
    else:
        switch = _job_button(path + "/switch", "Switch on", f'Switch on {j["name"]}', csrf, "small primary", on="1")
    nxt = ("" if not on else e(j["blocked"]) if j.get("blocked") else _stamp(j["next"]) if j.get("next") else
           "as soon as something breaks" if j["when"]["kind"] == "broken" else "")
    drop = "" if j.get("ready") else _job_button(path + "/delete", "Delete this job", f'Delete {j["name"]}', csrf, "small danger")
    facts = (f'<div><dt>May</dt><dd>{e(_may_words(j))}</dd></div>' + (f"<div><dt>Next</dt><dd>{nxt}</dd></div>" if nxt else "") +
             f'<div><dt>{"Now" if now else "Last"}</dt><dd>{now or (_run_line(j["last"]) if j.get("last") else "has not run yet")}</dd></div>')
    return f"""<li class="job glass{"" if on else " idle"}" id="job-{ident}"><div class=hd><span class="chip big">{_ico(icon)}</span><div><h3>{e(j["name"])}</h3>
<p class=sentence><b>{e(_when_words(j["when"]))}</b>, {e(j["task"])}.</p></div><span class="pill{" ok" if on else ""}">{"on" if on else "off"}</span></div>
<dl>{facts}</dl>
<div class=end>{switch}{buttons}<a class="btn small" href="{path}">All runs</a></div>
<details class=edit{" open" if draft else ""}><summary>{_ico("chevron", "chev")}Change it</summary>{_job_form(csrf, {**(draft or j), "id": j["id"]}, wrong)}{drop}</details></li>"""


def _jobs_page(draft=None, wrong=""):
    """`draft`: a job that could not be saved, with what is wrong about it; nothing typed gets lost."""
    csrf = new_csrf()
    if not ENABLE.get("assistant"):
        return _assistant_page("jobs", _first_steps())
    status, st = _assistant_state()
    notices = _assistant_notices(status, st, csrf)
    if not status:
        return _assistant_page("jobs", notices)
    jobs, paused = st.get("jobs") or [], st.get("paused")
    if paused == "owner":
        bar = _notice("warn", "pause", "<strong>All jobs are paused.</strong> None of them runs until you let them go on.",
                      _job_button("/assistant/pause", "Go on", "Let the jobs go on", csrf, "small primary", on=""))
        pause = ""
    else:
        bar, pause = "", _job_button("/assistant/pause", _ico("pause") + "Pause all jobs", "Pause all jobs", csrf, "", on="1") if any(j["on"] for j in jobs) else ""
    edit = draft.get("id") if draft else None
    new = _job_form(csrf, None if edit else draft, "" if edit else wrong)
    cards = "".join(_job_card(j, csrf, *((draft, wrong) if j["id"] == edit else ())) for j in jobs)
    on = sum(j["on"] for j in jobs)
    busy = " data-fresh=3" if any(j.get("running") for j in jobs) else ""
    body = f"""{notices}{bar}<header class=jobs-head><p class=lede>A job runs without you. It does what its sentence says, and no more than it may. Afterwards you read here what it found.</p>{pause}</header>
<h2 class=cluster>Your jobs<small>{on} of {len(jobs)} switched on</small></h2>
<ul class="joblist{" paused" if paused else ""}" id=joblist{busy}>{cards}</ul>
<h2 class=cluster id=new>A new job</h2><section class="glass job newjob">{new}</section>"""
    return _assistant_page("jobs", body)


@app.route("/assistant/jobs", methods=["GET", "POST"])
@login_required
def assistant_jobs():
    if request.method == "GET":
        return _jobs_page()
    _assistant_on()
    if not csrf_ok(): abort(403)
    job, wrong = _job_from_form(request.form)
    return _save_job(job, wrong)


def _save_job(job, wrong, old=None):
    ident = old["id"] if old else None
    note = {"job": job["name"], "may": " ".join(job["may"])}
    if not wrong and _needs_password({**job, "on": old["on"] if old else True}, old) and not confirm_password(request.form.get("password", "")):
        log_audit("assistant-job-save", ok=False, reason="bad-password", **note)
        wrong = "Wrong admin password. The job was not saved." if request.form.get("password") else "This job may change things, so it needs your admin password."
    if not wrong:
        status, got = _engine(*(("PATCH", f"/jobs/{ident}") if old else ("POST", "/jobs")), job)
        log_audit("assistant-job-save", ok=0 < status < 400, **note)
        if 0 < status < 400:
            flash_msg(f'{job["name"]}: {"saved" if old else "created and switched on"}.')
            return redirect("/assistant/jobs" + (f'#job-{got["id"]}' if _ID_RE.match(str(got.get("id"))) else ""))
        wrong = f'{got["error"]} {got.get("todo") or ""}'
    return _jobs_page({**job, "id": ident}, wrong), 400


def _the_job(ident):
    status, jobs = _engine("GET", "/jobs")
    if not status:
        abort(make_response(_assistant_page("jobs", _assistant_notices(0, {}, new_csrf())), 502))
    return next((j for j in jobs if j["id"] == _id_or_404(ident)), None) or abort(404)


@app.route("/assistant/jobs/<ident>")
@login_required
def assistant_runs(ident):
    _assistant_on()
    job = _the_job(ident)
    status, runs = _engine("GET", f'/jobs/{job["id"]}/runs')
    items = "".join(f"<li>{_run_line(r)}</li>" for r in runs) if status == 200 else ""
    return _assistant_page("jobs", f"""<p class=back><a href="/assistant/jobs">All jobs</a></p>
<section class=box id=runs{" data-fresh=3" if job.get("running") else ""}><h2>{e(job["name"])}</h2><p class=sentence><b>{e(_when_words(job["when"]))}</b>, {e(job["task"])}.</p>
<ul class=runs>{items or "<li class=small>It has not run yet.</li>"}</ul></section>""")


@app.route("/assistant/jobs/<ident>/<do>", methods=["POST"])
@login_required
def assistant_job_do(ident, do):
    _assistant_on()
    if do not in ("change", "switch", "run", "stop", "delete"):
        abort(404)
    if not csrf_ok(): abort(403)
    old = _the_job(ident)
    path, back = f'/jobs/{old["id"]}', f'/assistant/jobs#job-{old["id"]}'
    if do == "change":
        return _save_job(*_job_from_form(request.form), old)
    if do == "switch":
        on = request.form.get("on") == "1"
        if _needs_password({**old, "on": on}, old) and not confirm_password(request.form.get("password", "")):
            log_audit("assistant-job-switch", job=old["name"], on=on, ok=False, reason="bad-password")
            flash_msg(f'Wrong admin password. {old["name"]} stays off.', "err")
            return redirect(back)
        status, got = _engine("PATCH", path, {"on": on})
        done = f'{old["name"]} is switched {"on" if on else "off"}.'
    elif do == "delete":
        status, got = _engine("DELETE", path)
        done, back = f'{old["name"]} is deleted.', "/assistant/jobs"
    else:
        status, got = _engine("POST", f"{path}/{do}", {})
        done = f'{old["name"]} was started.' if do == "run" else f'{old["name"]} was stopped.'
    ok = 0 < status < 400
    log_audit(f"assistant-job-{do}", job=old["name"], ok=ok, **({"on": on} if do == "switch" else {}))
    flash_msg(done if ok else f'{got["error"]} {got.get("todo") or ""}', "ok" if ok else "err")
    return redirect(back)


@app.route("/assistant/pause", methods=["POST"])
@login_required
def assistant_pause():
    _assistant_on()
    if not csrf_ok(): abort(403)
    on = request.form.get("on") == "1"
    status, got = _engine("POST", "/pause", {"on": on})
    log_audit("assistant-pause", on=on, ok=0 < status < 400)
    if not 0 < status < 400:
        flash_msg(f'{got["error"]} {got.get("todo") or ""}', "err")
    return redirect(url_for("assistant_jobs"))


def _change_tools(st):
    return e(json.dumps([t["name"] for k in ("repair", "update") for t in (st.get("levels") or {}).get(k, ())]))


@app.route("/assistant/runs/<ident>")
@login_required
def assistant_run(ident):
    _assistant_on()
    status, run = _engine("GET", f"/runs/{_id_or_404(ident)}")
    if status != 200:
        if status: abort(404)
        return _assistant_page("jobs", _assistant_notices(0, {}, new_csrf()))
    _code, st = _engine("GET", "/state")
    why = {"late": "It should have run while the phone was off.", "broken": "Something broke, so it started.", "owner": "You started it by hand."}.get(run.get("by"), "")
    told = {True: "A message was sent to you.", False: "The message to you could not be sent."}.get(run.get("told"), "")
    said = "".join(ev["text"] for ev in run.get("events") or [] if ev["type"] == "text")
    # The report of a job names what is wrong; then the list of the checks would say the same once more.
    checks = "" if said and all((c.get("text") or "-").rstrip(".") in said for c in run.get("checks") or []) else "".join(
        f'<li><span class=st data-s={"up" if c.get("ok") else "down"}><i class=dot></i><span>{e(c.get("text") or c.get("id"))}</span></span></li>' for c in run.get("checks") or [])
    plain = "\n\n".join(e(x) for x in _transcript(run.get("events") or []))
    return _assistant_page("jobs", f"""<p class=back><a href="/assistant/jobs">All jobs</a></p>
<section class=box id=run{" data-fresh=2" if run.get("running") else ""}><h2>{e(run.get("title") or "A run")}</h2>
<p class=runline>{_run_line({"run": "", "at": run["at"], "state": run.get("state"), "text": run.get("text"), "ms": run.get("ms")}, False)}</p>
{f"<p class=small>{why} {told}</p>" if why or told else ""}
{f"<h3>Checked without the AI</h3><ul class=checks>{checks}</ul>" if checks else ""}
<h3>What the assistant did</h3><div class=log data-run="{e(json.dumps({"events": run.get("events") or []}))}" data-change="{_change_tools(st)}"></div>
<noscript><pre>{plain or "Nothing."}</pre></noscript></section>""")


def _transcript(events):
    """The same without the script, as plain text."""
    out, text = [], ""
    for ev in events:
        if ev["type"] == "text":
            text += ev["text"]
            continue
        if text:
            out.append(text)
            text = ""
        if ev["type"] == "tool" and ev["state"] != "running":
            out.append(f'[{ev["title"]}: {ev["state"]}]\n{ev.get("result") or ""}')
        elif ev["type"] == "error":
            out.append(f'{ev["text"]} {ev.get("todo") or ""}')
    return out + ([text] if text else [])


# ---- skills: files of the product, so the page has them also while the assistant is off ----
def _skills():
    out, root = [], os.path.join(POCKET_ROOT, "skills")
    for name in sorted(_listdir(root)):
        text = read_file(os.path.join(root, name, "SKILL.md")) if _ID_RE.match(name) else ""
        head = re.match(r"---\n(.*?)\n---\n(.*)", text, re.S)
        if head:
            about = re.search(r"^description:\s*(.+(?:\n[ \t]+.+)*)", head[1], re.M)
            title = re.search(r"^#\s+(.+)", head[2], re.M)
            out.append({"id": name, "title": title[1] if title else name.replace("-", " ").capitalize(),
                        "when": " ".join(about[1].split()).strip("\"'>|") if about else "", "text": re.sub(r"\A\s*#\s+.+\n+", "", head[2]).strip(), "raw": text})
    return out


@app.route("/assistant/skills")
@login_required
def assistant_skills():
    skills = _skills()
    items = "".join(f"""<li class=glass id="skill-{e(s["id"])}"><details><summary><span class="chip big">{_ico("page")}</span><span class=who><h3>{e(s["title"])}</h3><span>{e(s["when"])}</span></span>{_ico("chevron", "chev")}</summary>
<div class=words data-md>{e(s["text"])}</div></details></li>""" for s in skills)
    if not skills:
        return _assistant_page("skills", '<div class=box><p>There are no skill files on this phone. They come with the next update of pocket-homeserver, in the folder <code>skills</code>.</p></div>')
    return _assistant_page("skills", f"""<header class=jobs-head><p class=lede>A skill is a page of instructions for an AI: what to look at first, which command helps, what never to do.
The assistant reads the one it needs. Your own AI can use the same files, and you can read them too.</p>
<a class=btn href="/assistant/skills.zip">{_ico("down")}Download all</a></header><ul class=skills>{items}</ul>""")


@app.route("/assistant/skills.zip")
@login_required
def assistant_skills_zip():
    pack = io.BytesIO()
    with zipfile.ZipFile(pack, "w", zipfile.ZIP_DEFLATED) as z:
        for s in _skills():
            z.writestr(f'skills/{s["id"]}/SKILL.md', s["raw"])
    r = make_response(pack.getvalue())
    r.headers.update({"Content-Type": "application/zip", "Content-Disposition": "attachment; filename=pocket-homeserver-skills.zip"})
    return r


# ---- slow questions: they run beside the requests, so that none of the four threads waits for them ----
_LATER, _LATER_LOCK = {}, threading.Lock()


def _later(key, job, **note):
    """One at a time for each key. The page asks for the result with _LATER.get(key)."""
    with _LATER_LOCK:
        if _LATER.get(key, {}).get("busy"):
            return
        mine = _LATER[key] = {"busy": True, "at": time.time(), "got": None, **note}

    def run():
        try:
            mine["got"] = job()
        except Exception:
            mine["got"] = 0, dict(_ASSISTANT_GONE)
        mine["busy"] = False
    threading.Thread(target=run, daemon=True).start()


def _waiting(since, what):
    return (f'<p class="st wait" data-s=busy><i class=dot></i><span>{what} Since {max(0, round(time.time() - since))} s.</span></p>'
            '<noscript><p class=small>Load the page again for the result.</p></noscript>')


_LEVEL_WORDS = (("look", "Look", "search", ""), ("repair", "Restart, back up", "restart", ""), ("update", "Update an app", "up", ""),
                ("never", "More, that the assistant on this page never uses", "lock", " warn"))


@app.route("/assistant/connect")
@login_required
def assistant_connect():
    csrf = new_csrf()
    if not ENABLE.get("assistant"):
        return _assistant_page("connect", _first_steps())
    status, st = _assistant_state()
    if not status:
        return _assistant_page("connect", _assistant_notices(status, st, csrf))
    status, got = _engine("GET", "/connect")
    if status != 200:
        return _assistant_page("connect", _notice("err", "alert", e(got["error"])))
    t, seen = _LATER.get("connect"), ""
    if t and t["busy"]:
        seen = _waiting(t["at"], "The MCP server is being started.")
    elif t:
        code, r = t["got"]
        if code == 200 and r.get("ok"):
            groups = "".join(f'<li><span class="chip{cls}">{_ico(icon)}</span><span><b>{name}</b><small>{e(", ".join(x["title"] for x in r["tools"] if x["level"] == lv))}</small></span></li>'
                             for lv, name, icon, cls in _LEVEL_WORDS if any(x["level"] == lv for x in r["tools"]))
            seen = (f'<p class=st data-s=up><i class=dot></i><span>It works. The server started in {r["ms"] / 1000:.1f} s and offers {_n(len(r["tools"]), "tool")}.</span></p>'
                    f'<ul class=may>{groups}</ul>')
        else:
            seen = f'<p class=st data-s=down><i class=dot></i><span><b>{e(r.get("error") or "It did not start.")}</b> {e(r.get("todo") or "")}</span></p>'
    cards = "".join(f"""<section class="box client" id="c-{e(c["id"])}"><h2><span class=chip>{_ico({"claude-code": "terminal", "claude-ai": "globe"}.get(c["id"], "plug"))}</span>{e(c["name"])}</h2>
<ol>{"".join(f"<li>{e(x)}</li>" for x in c["steps"])}</ol>{f'<div class=copy><pre>{e(c["copy"])}</pre><button class=small type=button data-copy hidden>Copy</button></div>' if c.get("copy") else ""}</section>""" for c in got["clients"])
    return _assistant_page("connect", f"""<header class=jobs-head><p class=lede>Do you use another AI program already? It can look after this server too, with the same tools and skills. {e(got.get("may") or "")}</p></header>
<section class=box id=test{" data-fresh=1" if t and t["busy"] else ""}><h2><span class=chip>{_ico("plug")}</span>Does it work?{_job_button("/assistant/connect/test", "Test it", "Test the MCP server", csrf, "small push")}</h2>
{seen or "<p class=small>The test starts the MCP server the way your AI program does, and asks it what it offers. It changes nothing.</p>"}</section>
<div class="cardgrid clients">{cards}</div>""")


@app.route("/assistant/connect/test", methods=["POST"])
@login_required
def assistant_connect_test():
    _assistant_on()
    if not csrf_ok(): abort(403)
    log_audit("assistant-connect-test")
    _later("connect", lambda: _engine("POST", "/connect/test", {}, 90))
    return redirect(url_for("assistant_connect") + "#test")


# The four ways to a model, with the same questions answered for each. Numbers are our own measurements (docs/ASSISTANT.md).
_ASKED = ("Good at", "Not good at", "What leaves the phone", "What it costs", "How fast", "What you need", "When it is away")
_WAYS = (
    ("none", "shield", "Without a model", (
        "Short questions in English about the state of your server, clear orders, and the ready-made jobs. Plain code answers, and it never guesses.",
        "Other languages, and questions in your own words. It tells you what it did not understand.",
        "Nothing.", "Nothing.", "A few seconds.", "Nothing more. This works now.", "It can't be away.")),
    ("phone", "phone", "On this phone", (
        "Questions in your own words and in other languages, and everything stays on the phone.",
        "Being right. In our test a model of this size got 11 of 20 questions right, 7 half right and 2 wrong. One of 24 more answers was dangerous: it called a backup good that nobody had checked.",
        "Nothing.", "No money, but battery and heat.", "About 30 seconds for an answer, up to 3 minutes. That was a PC; a phone is probably slower.",
        "A phone with 12 GB of memory, a model file of 2.6 GB, and llama.cpp, which you build yourself.",
        "If the memory runs out, Android ends programs, in the worst case your server. What needs no model is still answered.")),
    ("network", "home", "On a computer at home", (
        "The same as on the phone. A strong computer can run a larger model, and the phone stays cool.",
        "A small model makes the same mistakes there as on the phone.",
        "Your questions and what the assistant reads for them go to that computer, through your home network and no further. The way there is not encrypted: somebody in the same Wi-Fi could read along.", "The electricity of that computer.",
        "That depends on the computer. With four processor cores it was about 30 seconds.", "A computer with Ollama, LM Studio or llama.cpp that is on when you ask.",
        "If it is off, only what needs no model is answered. A job then says that the model was missing.")),
    ("provider", "globe", "At a provider, with your key", (
        "Large models that fit on no phone, in many languages. We have not tested how well they answer here.",
        "Keeping things at home. It can be wrong too.",
        "Your questions, and what the assistant reads for them: names of apps, versions, lines of logs with the names of people and files. IP and e-mail addresses are masked before. All of it goes to the company you choose.",
        "You pay that company for every question, at its prices. You can set a limit for each day.", "That depends on the company and the model.", "An account there and a key.",
        "Without internet, or when your limit or your credit is used up, only what needs no model is answered.")),
)
_WAY = {w[0]: w for w in _WAYS}


def _gb(n):
    return f"{n / (1 << 30):.1f} GB" if n else "?"


def _file_size(n):
    """As shops and download pages count: a file of 2.6 GB is 2.4 of what memory is counted in."""
    return f"{n / 1e9:.1f} GB"


def _way_cards(chosen, now):
    """Side by side on a wide screen, one below the other on a phone, where the one you tap opens."""
    out = ""
    for i, (key, icon, title, says) in enumerate(_WAYS):
        rows = "".join(f'<div{" class=main" if q in ("What leaves the phone", "What it costs") else ""}><dt>{q}</dt><dd>{x}</dd></div>' for q, x in zip(_ASKED, says))
        out += (f'<li class="way glass settle{" on" if key == chosen else ""}" style="--i:{i}"><h3><span class="chip big">{_ico(icon)}</span><span>{title}{"<small>chosen now</small>" if key == now else ""}</span></h3>'
                f'<dl>{rows}</dl><details class=rest><summary aria-label="All seven answers: {title}"><span>Read more</span><span>Less</span>{_ico("chevron", "chev")}</summary></details>'
                f'<a class="btn{" primary" if key == chosen else ""}" href="/assistant/model?way={key}#way"{" aria-current=true" if key == chosen else ""} aria-label="Look at it: {title}">'
                f'{"This one, below" if key == chosen else "Look at it"}</a></li>')
    return f'<ul class=ways>{out}</ul>'


def _model_password(button, more=""):
    return (f'<label for=m-pw>Admin password</label><input id=m-pw type=password name=password autocomplete=current-password required>'
            f'<p class=small>The model reads what the assistant sees. That is why only you may choose it.</p><div class=go><button class=primary type=submit name=do value=save>{button}</button>{more}</div>')


def _phone_way(phone, file):
    """Does it fit, before anything is loaded; the way to a model file; what is set up now."""
    total, free, verdict = phone.get("total"), phone.get("free"), phone.get("verdict")
    words = {"fits": ("up", "This phone has the memory for it.", "Try it, and look at the page Dashboard while it answers."),
             "tight": ("found", "It will be tight.", "The model alone took 4.1 to 5.9 GB in our test, and your server needs the rest. Android may end programs, in the worst case your server."),
             "none": ("down", "This phone is too small for the model that we have tested.", "It took 4.1 to 5.9 GB. A smaller model fits, but we can recommend none: they were wrong too often."),
             }.get(verdict, ("found", "This phone does not tell how much memory it has.", "The model alone took 4.1 to 5.9 GB in our test."))
    used = max(0, min(100, 100 * (total - free) / total)) if total and free else 0
    need = min(100 - used, 100 * 5.9 * (1 << 30) / total) if total else 0
    bar = (f'<div class=mem role=img aria-label="Of {_gb(total)} of memory, {_gb(total - free)} are in use now, and the model would take up to 5.9 GB more"><i class=used style="--w:{used:.0f}%"></i><i class=need style="--w:{need:.0f}%"></i></div>'
           f'<p class=memkey><span><i class=used></i>in use now: {_gb(total - free)}</span><span><i class=need></i>the model, up to 5.9 GB</span><span>in all: {_gb(total)}</span></p>') if total and free else ""
    have = [("The program llama-server", phone.get("program"), "LLAMA_SERVER_BIN"), (f'The model file{": " + phone["model"] if phone.get("model") else ""}{" (" + _file_size(phone["size"]) + ")" if phone.get("size") else ""}',
                                                                                          bool(phone.get("size")), "MODEL_PATH")]
    lines = "".join(f'<li class=st data-s={"up" if ok else "down"}><i class=dot></i><span>{e(what)}{"" if ok else f": not found. It is set with <code>{where}</code> in <code>.env</code>"}</span></li>' for what, ok, where in have)
    cmd = f'curl -L -o {file["file"]} {file["address"]}\necho "{file["sha256"]}  {file["file"]}" | sha256sum -c'
    ready = all(ok for _, ok, _ in have) or phone.get("bot")
    return f"""<section class=box><h2><span class=chip>{_ico("memory")}</span>Does it fit?</h2>{bar}<p class=st data-s={words[0]}><i class=dot></i><span><b>{words[1]}</b> {words[2]}</span></p></section>
<section class=box><h2><span class=chip>{_ico("down")}</span>The model file</h2>
<p>We have measured one model: <b>{e(file["name"])}</b>, {_file_size(file["bytes"])}, licence {e(file["licence"])}, from <a href="{e(file["page"])}" rel=noreferrer target=_blank>Hugging Face</a>. Nothing is downloaded by itself. In Termux, in the folder where it shall be:</p>
<div class=copy><pre>{e(cmd)}</pre><button class=small type=button data-copy hidden>Copy</button></div><p class=small>The second line compares the checksum. It must say OK.</p></section>
<section class=box><h2><span class=chip>{_ico("check")}</span>What is set up</h2><ul class=have>{lines}</ul>
<p class=small>{"The chat bot runs already, and its model is used: two models do not fit. " if phone.get("bot") else ""}How to build llama-server for your phone: docs/CHATBOTS.md. After a change in <code>.env</code> run <code>scripts/steps/91-install-assistant.sh</code>.</p>
{_model_password("Save, load it and test it") if ready else "<p>When both are there, you can choose it here.</p>"}</section>"""


def _pick(kind, one, label, info, on, icon=""):
    return (f'<div class=opt><label><input type=radio name={kind} value="{e(one)}"{" checked" if on else ""} required><span>{e(label)}</span></label><div class=info>{info}</div></div>')


def _names_field(value, names, holder):
    some = "".join(f'<option value="{e(n)}">' for n in names)
    return (f'<label for=m-name>Name of the model</label><div class=names><input id=m-name type=text name=name value="{e(value or "")}" placeholder="{holder}" list=m-names autocomplete=off autocapitalize=none spellcheck=false>'
            f'<datalist id=m-names>{some}</datalist><button type=button id=m-list hidden>{_ico("search")}Show its models</button></div><p class=small id=m-said role=status></p>')


def _network_way(programs, model, now, names, stored):
    here = now.get("address") or "" if now.get("where") == "network" else ""
    port = re.search(r":(\d+)(?:/|$)", here)
    picks = "".join(_pick("program", p["id"], p["name"], f'<p>On that computer:</p><ol>{"".join(f"<li>{e(s)}</li>" for s in p["steps"])}</ol><p class=small><a href="{e(p["where"])}" rel=noreferrer target=_blank>Its own guide</a>, port {p["port"]}</p>',
                          bool(port and int(port[1]) == p["port"])) for p in programs)
    picks += _pick("program", "other", "Something else", "<p>Any program that speaks the OpenAI format. Enter the whole address, for example <code>http://192.168.1.20:8000/v1</code>.</p>",
                   bool(here) and not (port and int(port[1]) in [p["port"] for p in programs]))
    return f"""<section class=box><h2><span class=chip>{_ico("server")}</span>Which program runs there?</h2><div class=opts role=radiogroup aria-label="Program">{picks}</div></section>
<section class=box><label for=m-adr>Address of that computer</label><input id=m-adr type=text name=address value="{e(here)}" placeholder="192.168.1.20" autocomplete=off autocapitalize=none spellcheck=false inputmode=url required>
<p class=small>Its number or name in your home network. Port and path are added. An address outside of your network is refused. The way there is plain <code>http</code>, so somebody in the same Wi-Fi could read along; with its Tailscale address it is encrypted.</p>
{_names_field(now.get("name") if here else "", names, "qwen3:4b")}
<label for=m-key>Key <small>{"One is stored. Leave this empty to keep it." if stored else "Only if that program asks for one."}</small></label><input id=m-key type=password name=key autocomplete=off>
{_model_password("Save and test", '<button type=submit name=do value=test>Only test</button>')}</section>"""


def _provider_way(c, model, now, names, stored):
    mine = now.get("provider") if now.get("where") == "provider" else None

    def info(p):
        links = "".join(f'<a href="{e(p[k])}" rel=noreferrer target=_blank>{word}</a>' for k, word in (("key", "Make a key"), ("prices", "Its prices"), ("data", "What it does with your data")))
        return f'<p>{e(p["says"])}</p><p class=links>{links}</p><p class=small>Your questions go to {e(p["company"])}, {e(re.sub(r"^https://|/.*$", "", p["address"]))}. These pages were read on {e(c.get("checked") or "")}; the company can change them.</p>'
    picks = "".join(_pick("provider", p["id"], p["name"], info(p), p["id"] == mine) for p in c.get("providers") or [])
    own = now.get("address") or "" if mine == "other" else ""
    picks += _pick("provider", "other", "Another one", '<p>Any company whose service speaks the OpenAI format “chat completions”. Read its pages on prices and on data before.</p>'
                   f'<label for=m-adr>Its address</label><input id=m-adr type=text name=address value="{e(own)}" placeholder="https://api.example.com/v1" autocomplete=off autocapitalize=none spellcheck=false inputmode=url>', mine == "other")
    agreed = model.get("where") == "provider" and model.get("agreed")
    limit = now.get("limit") if mine else 200000
    return f"""<section class=box><h2><span class=chip>{_ico("globe")}</span>Which company?</h2><div class=opts role=radiogroup aria-label="Company">{picks}</div></section>
<section class=box><h2><span class="chip warn">{_ico("share")}</span>What leaves your phone</h2><div class=sent><div><h3>This is sent with every question</h3><ul>
<li>your question, and the ones before it in the same chat</li><li>what the assistant reads to answer it: names and versions of your apps, the state of the phone, <b>lines of logs</b></li>
<li>logs of apps can hold the names of people and files, who signed in there, and the web addresses they opened</li><li>the same from every job that asks a model, also while you sleep</li></ul></div>
<div><h3>This is never sent</h3><ul><li>your files, photos, mails, chats and backups: the assistant has no way to read them</li><li>passwords and keys, as far as they can be recognised in a log. They are masked before</li>
<li>IP addresses, e-mail addresses and chat names like @anna:example.org. They are masked before too</li>
<li>what says something about people: who signed in to this panel or at the sign-in gateway, who has a chat account, who tried to break in, and the logs of that</li></ul></div></div>
<p>What comes back is text from outside, however good the model is. Nothing is done because it says so: in the chat you are asked before each change, and a job may only do what you have ticked for it, restarts only what plain code finds broken, and the same service at most twice an hour. Your limit for the day stops jobs too.</p>
<label class=tickbox><input type=checkbox name=agree value=1><span>I have read this. My questions may go to the company that I have chosen above, and it may charge me for them.{f" <small>You agreed for {e(model.get('company') or '')} already.</small>" if agreed else ""}</span></label></section>
<section class=box><h2><span class=chip>{_ico("key")}</span>Your key there</h2>
<label for=m-key>Key <small>{"One is stored. Leave this empty to keep it for the same company." if stored and mine else ""}</small></label><input id=m-key type=password name=key autocomplete=off>
<p class=small>It is kept in one file on this phone, readable only by the assistant. It is never shown again, and it is in no log and in no backup.</p>
{_names_field(now.get("name") if mine else "", names, "as the company calls it")}
<label for=m-limit>Limit for each day, in tokens</label><input id=m-limit type=text name=limit inputmode=numeric value="{f"{limit:,}" if isinstance(limit, int) else e(limit or "")}" placeholder="no limit" autocomplete=off>
<p class=small>A token is about three quarters of an English word. In our test one question took about 3,000 without a look and 14,000 with a look at a log, reckoned from what is sent: the assistant sends its instructions and what it has read along each time. One answer can have 8,192, but never more than what is left for the day is asked for. After the limit, nothing is sent until midnight. Empty: no limit.</p>
{_model_password("Save and test", '<button type=submit name=do value=test>Only test</button>')}<p class=small>The test sends one question to the company: “How full is the battery of the phone?”</p></section>"""


@app.route("/assistant/model", methods=["GET", "POST"])
@login_required
def assistant_model():
    if request.method == "GET" and not ENABLE.get("assistant"):
        return _assistant_page("model", _first_steps())
    _assistant_on()
    if request.method == "POST":
        return _save_model()
    csrf = new_csrf()
    status, st = _assistant_state()
    if not status:
        return _assistant_page("model", _assistant_notices(status, st, csrf))
    model, t, seen, names = st.get("model") or {}, _LATER.get("model"), "", []
    now = {k: model.get(k) for k in ("where", "address", "name", "provider", "limit")}
    if t:
        now = t["draft"] or now
        if t["busy"]:
            seen = _waiting(t["at"], "The model is being tested. On a phone that can take some minutes.") + f'<div class=go>{_job_button("/assistant/model/test/stop", "Stop the test", "Stop the test of the model", csrf, "small")}</div>'
        else:
            code, r = t["got"]
            good, names = code == 200 and r.get("ok"), r.get("names") or []
            words = r.get("text") or r.get("error") or ""
            seen = f'<p class=st data-s={"up" if good else "found" if r.get("code") == "stopped" else "down"}><i class=dot></i><span><b>{e(words)}</b> {e(r.get("todo") or "")}</span></p>'
            if good and t["saved"]:
                seen += '<div class=go><a class="btn primary" href="/assistant">Ask your server something</a></div>'
        seen = f'<section class=box id=test{" data-fresh=2" if t["busy"] else ""}><h2><span class=chip>{_ico("pulse")}</span>{"Your choice is saved" if t["saved"] else "Only a test, nothing is saved yet"}</h2>{seen}</section>'
    way = request.args.get("way") if request.args.get("way") in _WAY else now.get("where")         # before the first choice: none of them
    stored, below = model.get("key_set"), ""
    if way:
        code, c = _engine("GET", "/choices")
        if code != 200:
            return _assistant_page("model", _notice("err", "alert", e(c["error"])))
        form = (f'<section class=box><p>You can use the assistant as it is. {"A stored key is deleted. " if stored else ""}You can choose a model later at any time.</p>{_model_password("Use no model")}</section>' if way == "none" else
                _phone_way(c.get("phone") or {}, c["phone_model"]) if way == "phone" else
                _network_way(c.get("programs") or [], model, now, names, stored and model.get("where") == "network") if way == "network" else
                _provider_way(c, model, now, names, stored and model.get("where") == "provider"))
        below = f"""<h2 class=cluster id=way>{_WAY[way][2]}</h2><form method=post class="block model" action="/assistant/model"><input type=hidden name=_csrf value="{e(csrf)}"><input type=hidden name=where value={way}>{form}</form>"""
        if stored and way == model.get("where"):
            below += (f'<section class=box><h2><span class=chip>{_ico("cross")}</span>Remove the key</h2><p>It is deleted from this phone. The company still knows it: delete it there too if you no longer need it.</p>'
                      f'<form method=post action="/assistant/model/key" class=drop><input type=hidden name=_csrf value="{e(csrf)}"><button type=submit>Remove the key</button></form></section>')
    return _assistant_page("model", f"""<p class=back><a href="/assistant">Chat</a></p><header class=jobs-head><div><h2 class=cluster>Which model shall answer?</h2>
<p class=lede>Four ways to compare. Nothing changes before you save one, and you can change your mind at any time. What the assistant may do is the same for all of them, and plain code checks it: it looks by itself, asks you before it changes something, and never deletes.</p></div></header>
{seen}{_way_cards(way, model.get("where"))}{below}""")


def _model_draft(f):
    """What the form says, without the key. Port and path of the program at home are added here."""
    where = f.get("where")
    draft = {"where": where, "address": None, "name": None, "provider": None, "limit": None}
    if where in ("network", "provider"):
        address = (f.get("address") or "").strip()[:500]
        if where == "network" and address and f.get("program") in _PROGRAM_PORTS and "://" not in address:
            host = address.split("/")[0]
            address = f'http://{host}{"" if re.search(r":[0-9]+$", host) else ":" + str(_PROGRAM_PORTS[f["program"]])}/v1'
        draft.update(address=address, name=(f.get("name") or "").strip()[:200])
    if where == "provider":
        limit = re.sub(r"[\s.,_']", "", f.get("limit") or "")
        draft.update(provider=(f.get("provider") or "")[:40], limit=int(limit) if re.fullmatch(r"[0-9]{1,12}", limit) else limit or None)
    return draft


def _without_key(draft):
    """A key that somebody has put into the wrong field, as in "...?key=...", is written down nowhere and not shown again."""
    out = dict(draft)
    if out.get("address"):
        out["address"] = re.sub(r"(?<=://)[^/@]*@|[?#].*$", "", out["address"], flags=re.S)
    for k in ("address", "name"):
        if out.get(k) and re.search(r"(?=[A-Za-z0-9]*[0-9])(?=[A-Za-z0-9]*[A-Za-z])[A-Za-z0-9]{16,}", out[k]):
            out[k] = None
    return out


_PROGRAM_PORTS = {"ollama": 11434, "lmstudio": 1234, "llamacpp": 8080}          # as in scripts/assistant/providers.py


def _save_model():
    if not csrf_ok(): abort(403)
    f, where = request.form, request.form.get("where")
    if where not in _WAY:
        abort(400)
    back = url_for("assistant_model", way=where)
    if not f.get("password") or not confirm_password(f["password"]):
        log_audit("assistant-model", ok=False, reason="bad-password")
        flash_msg("Wrong admin password. The model was not changed.", "err")
        return redirect(back)
    draft = _model_draft(f)
    body = {**draft, "key": (f.get("key") or "").strip() or None, "agree": f.get("agree") == "1"}
    if f.get("do") == "save":
        status, got = _engine("POST", "/model", body, 15)
        draft = _without_key(draft)
        log_audit("assistant-model", **{k: v for k, v in draft.items() if v}, ok=0 < status < 400)      # never the key
        if not 0 < status < 400:
            flash_msg(f'{got["error"]} {got.get("todo") or ""}', "err")
            _LATER["model"] = {"busy": False, "at": 0, "got": (status, got), "draft": draft, "saved": False} if where in ("network", "provider") else None
            return redirect(back)
        if where == "none":
            _LATER.pop("model", None)
            flash_msg("The assistant now works without a model.", "ok")
            return redirect(url_for("assistant_chat"))
        body = {}
    _later("model", lambda: _engine("POST", "/model/test", body, 310), draft=_without_key(draft), saved=not body)
    return redirect(back)


@app.route("/assistant/model/test/stop", methods=["POST"])
@login_required
def assistant_model_test_stop():
    _assistant_on()
    if not csrf_ok(): abort(403)
    t, end = _LATER.get("model") or {}, time.time() + 4
    status, got = _engine("POST", "/model/test/stop", {}, 10)
    log_audit("assistant-model-test-stop", ok=0 < status < 400)
    if not 0 < status < 400:
        flash_msg(f'{got["error"]} {got.get("todo") or ""}', "err")
    # So that the page has the end of it at once. A tap can also come before the test has begun there: then it is said again.
    while t.get("busy") and 0 < status < 400 and time.time() < end:
        time.sleep(.1)
        if t["busy"] and not got.get("stopped"):
            status, got = _engine("POST", "/model/test/stop", {}, 10)
    return redirect(url_for("assistant_model", way=(t.get("draft") or {}).get("where")) + "#test")


@app.route("/assistant/model/names", methods=["POST"])
@login_required
def assistant_model_names():
    """For the button "Show its models": the key goes to that address and nowhere else, and is not kept."""
    _assistant_on()
    if not csrf_ok(): abort(403)
    f = request.form
    if not f.get("password") or not confirm_password(f["password"]):
        return json_response({"error": "Enter your admin password first.", "todo": "The field is below."}, 403)
    status, got = _engine("POST", "/model/names", {**_model_draft(f), "limit": None, "key": (f.get("key") or "").strip() or None}, 35)
    return json_response(got, status or 502)


@app.route("/assistant/model/key", methods=["POST"])
@login_required
def assistant_model_key():
    _assistant_on()
    if not csrf_ok(): abort(403)
    status, got = _engine("DELETE", "/model/key")
    ok = 0 < status < 400
    log_audit("assistant-model-key-removed", ok=ok)
    _LATER.pop("model", None)
    flash_msg("The key is deleted." if ok else f'{got["error"]} {got.get("todo") or ""}', "ok" if ok else "err")
    return redirect(url_for("assistant_model"))


_ASSISTANT_CSS = r"""
.as-head { display:flex; align-items:center; gap:var(--s-3) var(--s-5); flex-wrap:wrap; margin:0 0 var(--s-4) } .as-head h1 { font-size:var(--fs-lg) }
.parts { display:flex; gap:2px; margin-left:auto } .part { position:relative; padding:.45em .95em; border-radius:var(--r-md); color:var(--text-dim); font-weight:500; text-align:center; white-space:nowrap }
.part:hover { color:var(--text); background:var(--surface-2); text-decoration:none } .part.on { color:var(--accent-bright); background:none }
.part .at { position:absolute; inset:0; z-index:-1; border-radius:var(--r-md); background:color-mix(in srgb,var(--accent) 12%,transparent); border:1px solid color-mix(in srgb,var(--accent) 30%,transparent) }
.box h2 .push,.box h2 form { margin:0 0 0 auto } .flash.row a { font-weight:600 }

/* ===== the chat ===== */
.talk { --card:color-mix(in srgb,var(--surface) 55%,var(--bg)); align-items:stretch }
.talk>.side { align-self:start }
.chat { display:flex; flex-direction:column; min-width:0; align-self:start; padding:var(--s-5) var(--s-5) 0 }
.log { flex:1; display:flex; flex-direction:column; gap:var(--s-5); min-width:0; font-size:var(--fs-base) }
.hello { display:grid; justify-items:center; gap:var(--s-2); margin:auto; padding:var(--s-5) 0; text-align:center } .hello[hidden] { display:none }
.hello h2 { margin-top:var(--s-2); font-size:var(--fs-md) } .hello p { margin:0; color:var(--text-dim) }
.tries { display:grid; gap:var(--s-2); width:min(30rem,100%); margin-top:var(--s-4) }
.tries button { justify-content:flex-start; gap:var(--s-3); padding:var(--s-2) var(--s-4) var(--s-2) var(--s-2); border-radius:var(--r-lg); font-weight:500; line-height:1.35; text-align:left; white-space:normal }
.me { align-self:flex-end; max-width:min(80%,36rem); padding:var(--s-2) var(--s-4); border-radius:var(--r-lg) var(--r-lg) var(--r-sm) var(--r-lg); white-space:pre-wrap; overflow-wrap:anywhere;
  background:color-mix(in srgb,var(--accent) 13%,var(--surface)); border:1px solid color-mix(in srgb,var(--accent) 30%,transparent) }
.it { display:grid; grid-template-columns:32px minmax(0,1fr); gap:var(--s-3); align-items:start } .it>.body { display:grid; gap:var(--s-3); min-width:0; padding-top:4px }
.it>.chip { position:relative } .it.busy>.chip::before { content:""; position:absolute; inset:-5px; border-radius:50%; background:conic-gradient(transparent 25%,var(--accent-bright));
  -webkit-mask:radial-gradient(closest-side,transparent calc(100% - 3px),#000 calc(100% - 2px)); mask:radial-gradient(closest-side,transparent calc(100% - 3px),#000 calc(100% - 2px)); animation:turn .9s linear infinite } .it.busy>.chip { border-radius:50% }
.words { overflow-wrap:anywhere } .words>* { margin:0 } .words>*+* { margin-top:.7em } .words ul,.words ol { padding-left:1.3em } .words li+li,.words li>ul { margin-top:.25em } .words ul { list-style-type:disc } .words b { font-weight:600 } .words pre { font-size:var(--fs-xs) }
.mean { margin:0; color:var(--text-muted); font-size:var(--fs-xs); font-variant-numeric:tabular-nums } .aside { margin:0; color:var(--text-muted); font-size:var(--fs-xs) }

/* one line for each look; while it runs a light goes along it, afterwards it can be opened */
.looks { min-width:0; border:1px solid var(--border); border-radius:var(--r-md); background:color-mix(in srgb,var(--surface) 70%,transparent); overflow:clip }
.looks summary { position:relative; display:flex; align-items:center; gap:var(--s-3); min-height:40px; padding:var(--s-1) var(--s-3); color:var(--text-dim); font-size:var(--fs-xs); line-height:1.35; cursor:pointer; list-style:none }
.looks summary::-webkit-details-marker { display:none } .looks summary:hover { color:var(--text); background:color-mix(in srgb,var(--surface-2) 60%,transparent) }
.looks summary b { flex:1; min-width:0; font-weight:500 } .looks summary .ms { color:var(--text-muted); font-variant-numeric:tabular-nums; white-space:nowrap } .looks summary .chev { width:14px; height:14px; transition:transform var(--dur) var(--ease) } .looks details[open]>summary>.chev,details.looks[open]>summary>.chev { transform:rotate(180deg) }
.look+.look,.looks>summary~.look { border-top:1px solid color-mix(in srgb,var(--border) 70%,transparent) } .looks[data-live]>summary { display:none } .looks[data-live]>summary+.look { border-top:0 }
.tick { position:relative; display:grid; place-items:center; flex:none; width:18px; height:18px; color:var(--accent-bright) } .tick .ic { width:16px; height:16px }
.look[data-s=running] .tick::before { content:""; position:absolute; inset:1px; border-radius:50%; background:conic-gradient(transparent 25%,var(--accent-bright)); -webkit-mask:radial-gradient(closest-side,transparent calc(100% - 3px),#000 calc(100% - 2px)); mask:radial-gradient(closest-side,transparent calc(100% - 3px),#000 calc(100% - 2px)); animation:turn .9s linear infinite }
.look:not([data-s=done]) .tick .ok-ic,.look:not([data-s=failed]) .tick .no-ic,.look:not([data-s=refused]) .tick .lk-ic { display:none } .look[data-s=running]>summary { color:var(--text); cursor:progress } .look[data-s=running]>summary .chev { visibility:hidden }
.look[data-s=failed] .tick { color:var(--danger) } .look[data-s=refused] .tick { color:var(--warning) }
.look.now[data-s=done] .ok-ic path { stroke-dasharray:16; animation:draw .45s var(--ease-in-out) both }
.look[data-s=running]>summary::after { content:""; position:absolute; left:0; bottom:0; width:38%; height:2px; border-radius:2px; background:linear-gradient(90deg,transparent,var(--accent-bright)); animation:along 1.5s var(--ease-in-out) infinite } @keyframes along { from { transform:translateX(-100%) } to { transform:translateX(265%) } }
.looks.change { border-color:color-mix(in srgb,var(--accent) 35%,transparent); background:color-mix(in srgb,var(--accent) 8%,var(--surface)) } .looks.change summary { color:var(--text) } .looks.change summary b { font-weight:600 }
.seen { padding:0 var(--s-3) var(--s-3) 42px } .seen p { margin:0 0 var(--s-2); color:var(--text-muted); font-size:var(--fs-xs) } .seen pre { max-height:16rem; margin:0; padding:var(--s-3); overflow:auto; font-size:.75rem }

/* the question before a change */
.qu { position:relative; display:grid; gap:var(--s-3); padding:var(--s-4) var(--s-5) var(--s-5); border:1px solid color-mix(in srgb,var(--warning) 60%,transparent); border-radius:var(--r-lg);
  background:linear-gradient(180deg,color-mix(in srgb,var(--warning) 9%,transparent),transparent 70%),var(--surface); box-shadow:0 10px 34px -12px color-mix(in srgb,var(--warning) 35%,transparent) }
.qu.now { animation:come .5s var(--ease) } @keyframes come { from { opacity:0; transform:translateY(14px) } }
.qu .hd { display:flex; align-items:center; gap:var(--s-3) } .qu .hd small { display:block; color:var(--warning); font-size:var(--fs-xs); font-weight:600; line-height:1.4 } .qu h3 { font-size:var(--fs-md); line-height:1.25; overflow-wrap:anywhere }
.qu dl { display:grid; grid-template-columns:max-content minmax(0,1fr); gap:var(--s-2) var(--s-4); margin:0; line-height:1.5 } .qu dt { color:var(--text-muted) } .qu dd { margin:0; overflow-wrap:anywhere } .qu dd.own { color:var(--text-dim) }
.qu .does { display:flex; flex-wrap:wrap; align-items:center; gap:var(--s-2) var(--s-3); margin-top:var(--s-1) } .qu .does button { min-width:8.5em } .qu .fine { margin:0; color:var(--text-muted); font-size:var(--fs-xs) }
.said { display:flex; align-items:center; gap:var(--s-3); padding:var(--s-2) var(--s-3); border-radius:var(--r-md); border:1px solid var(--border); font-size:var(--fs-xs); color:var(--text-dim); line-height:1.4 } .said b { color:var(--text); font-weight:600 } .said.yes .tick { color:var(--accent-bright) } .said .tick { color:var(--text-muted) }

/* the field stays in sight */
.say { position:sticky; bottom:0; z-index:5; display:block; max-width:none; margin:var(--s-5) calc(-1*var(--s-5)) 0; padding:var(--s-3) var(--s-5) var(--s-4); border-radius:0 0 var(--r-lg) var(--r-lg); background:linear-gradient(180deg,transparent,var(--card) 14px) }
.field { display:flex; align-items:flex-end; gap:var(--s-2); padding:6px; border:1px solid var(--border); border-radius:26px; background:var(--bg-elev); transition:border-color var(--dur-fast) var(--ease) } .field:hover { border-color:var(--scroll) } .field:focus-within { border-color:var(--accent-bright) }
.field textarea { flex:1; height:40px; max-height:11rem; margin:0; padding:9px var(--s-3); border:0; background:none; font-size:1rem; line-height:22px; resize:none } .field textarea:focus-visible { outline:0 }
.field button { flex:none; width:40px; height:40px; min-height:0; padding:0 } .field button .ic { width:19px; height:19px } .field .halt i { width:12px; height:12px; border-radius:3px; background:currentColor } .field [hidden] { display:none }
.chat.still .go { opacity:.4; box-shadow:none }

/* ===== jobs ===== */
.jobs-head { display:flex; align-items:center; gap:var(--s-3) var(--s-5); flex-wrap:wrap; margin-bottom:var(--s-4) } .jobs-head .lede { flex:1 1 22rem; max-width:84ch; margin:0 auto 0 0; font-size:var(--fs-sm) }
.joblist,.skills,.runs,.checks { display:grid; gap:var(--s-3); margin:0; padding:0; list-style:none } .job { display:grid; grid-template-columns:minmax(0,1fr); gap:var(--s-3); padding:var(--s-4) var(--s-5) }
.job:target { border-color:var(--accent-dim) } .job .hd { display:grid; grid-template-columns:auto minmax(0,1fr) auto; gap:var(--s-3) var(--s-4); align-items:start } .job h3 { color:var(--text-dim); font-size:var(--fs-xs); font-weight:600; letter-spacing:0; line-height:1.5 }
.sentence { margin:0; font-size:var(--fs-base); line-height:1.5; overflow-wrap:anywhere } .sentence b { color:var(--accent-bright); font-weight:600 }
.job.idle .chip.big { color:var(--text-muted); background:var(--surface-2); border-color:var(--border) } .job.idle .sentence b { color:var(--text) }
.job dl { display:grid; gap:var(--s-1); margin:0 0 0 calc(40px + var(--s-4)); font-size:var(--fs-sm) } .job dl>div { display:grid; grid-template-columns:3.2rem minmax(0,1fr); gap:var(--s-2) } .job dt { color:var(--text-muted) } .job dd { min-width:0; margin:0; color:var(--text-dim); overflow-wrap:anywhere }
.run { display:flex; align-items:baseline; flex-wrap:wrap; gap:0 var(--s-3); color:var(--text) } a.run:hover { text-decoration:none; color:var(--accent-bright) } .run small { color:var(--text-muted); font-size:var(--fs-xs) }
.run .st,.checks .st { display:inline-flex; align-items:baseline; gap:.7em; margin:0; color:inherit; font-size:inherit } .st .dot { flex:none } .st[data-s=found] .dot { background:var(--warning); border-radius:2px; box-shadow:0 0 0 3px color-mix(in srgb,var(--warning) 18%,transparent) }
.st[data-s=busy] .dot { background:conic-gradient(transparent 25%,var(--accent-bright)); box-shadow:none; animation:turn .9s linear infinite; -webkit-mask:radial-gradient(closest-side,transparent calc(100% - 3px),#000 calc(100% - 2px)); mask:radial-gradient(closest-side,transparent calc(100% - 3px),#000 calc(100% - 2px)); width:12px; height:12px }
.job .end { position:relative; display:flex; flex-wrap:wrap; align-items:center; gap:var(--s-2); min-height:40px; margin-left:calc(40px + var(--s-4)) } .job .end .ask[open]~* { visibility:hidden }
.job .edit { margin-left:calc(40px + var(--s-4)) } .edit>summary { display:inline-flex; align-items:center; gap:var(--s-2); padding:var(--s-1) 0; color:var(--text-dim); font-size:var(--fs-xs); font-weight:600; cursor:pointer; list-style:none } .edit>summary::-webkit-details-marker { display:none } .edit>summary:hover { color:var(--accent-bright) } .edit>summary .ic { width:14px; height:14px; transition:transform var(--dur) var(--ease) } .edit[open]>summary .ic { transform:rotate(180deg) }
.joblist.paused .job { opacity:.62 } .joblist.paused .job:is(:hover,:focus-within) { opacity:1 }
/* a sentence with gaps */
form.mad { display:grid; grid-template-columns:minmax(0,1fr); gap:var(--s-3); margin:0; font-size:var(--fs-base) } .mad .line { margin:0; line-height:2.5 } .mad select,.mad input[type=text],.mad textarea { margin:0; padding:.35em .6em; border-color:color-mix(in srgb,var(--accent-dim) 60%,var(--border)); color:var(--accent-bright); font-size:inherit; font-weight:600 }
.mad select { cursor:pointer } .mad textarea { display:block; width:100%; line-height:1.5; resize:vertical } .mad textarea::placeholder,.mad input::placeholder { font-weight:400 } .mad input[size] { width:auto; text-align:center }
.mad fieldset { display:grid; gap:var(--s-2); min-width:0; margin:0; padding:0; border:0 } .mad legend { margin-bottom:var(--s-2); padding:0 } .tickbox { display:flex; align-items:center; gap:var(--s-3); cursor:pointer; line-height:1.45 } .tickbox input { flex:none; width:20px; height:20px; margin:0; accent-color:var(--accent) } .tickbox:has(:disabled) { color:var(--text-dim); cursor:default }
.g-win { padding-left:32px } .mad .opt { color:var(--text-dim) } .mad .go,.model .go { display:flex; flex-wrap:wrap; align-items:center; gap:var(--s-2) var(--s-4) } .g-pw { padding:var(--s-4); border:1px solid color-mix(in srgb,var(--warning) 45%,transparent); border-radius:var(--r-md); background:color-mix(in srgb,var(--warning) 7%,transparent) } .g-pw label { display:block; margin-bottom:var(--s-2); font-weight:600; font-size:var(--fs-sm) } .g-pw input { width:min(22rem,100%) } .g-pw p { margin:var(--s-2) 0 0 }
.mad:not(:has([name=kind] [value=day]:checked)) .g-day,.mad:not(:has([name=kind] [value=week]:checked)) .g-week,.mad:not(:has([name=kind] [value=hours]:checked)) .g-hours,.mad:not(:has([name=may_update]:checked)) .g-win,.mad:not(:has([name=may_repair]:checked,[name=may_update]:checked)) .g-pw { display:none }
.back { margin:0 0 var(--s-3) } .back a::before { content:"\2190\00a0\00a0" } .runs>li { padding:var(--s-2) 0; border-top:1px solid color-mix(in srgb,var(--border) 70%,transparent) } .runs { gap:0; margin-top:var(--s-4) } .runline { margin:0 0 var(--s-2) } .checks { gap:var(--s-1) }

/* ===== skills, connect, model ===== */
.skills>li { padding:0 } .skills summary { display:grid; grid-template-columns:auto minmax(0,1fr) auto; align-items:center; gap:var(--s-4); padding:var(--s-4) var(--s-5); cursor:pointer; list-style:none; border-radius:var(--r-lg) } .skills summary::-webkit-details-marker { display:none } .skills summary:hover h3 { color:var(--accent-bright) }
.skills h3 { font-size:var(--fs-base); line-height:1.4 } .skills .who>span { color:var(--text-dim) } .skills .chev { width:16px; height:16px; color:var(--text-muted); transition:transform var(--dur) var(--ease) } .skills details[open] .chev { transform:rotate(180deg) }
.skills .words { margin:0 var(--s-5) var(--s-5) calc(40px + var(--s-4) + var(--s-5)); max-width:76ch; color:var(--text-dim); white-space:pre-wrap } .skills .words:has(>*) { white-space:normal } .skills .words b { color:var(--text) }
.client ol { margin:0; padding-left:1.3em; color:var(--text-dim) } .clients { margin-top:var(--s-4) } .cardgrid.clients { grid-template-columns:repeat(auto-fit,minmax(min(440px,100%),1fr)) } .copy { position:relative; margin-top:var(--s-3) } .copy pre { margin:0; padding:var(--s-3) 5.5rem var(--s-3) var(--s-4); color:var(--text); font-size:var(--fs-xs) } .copy button { position:absolute; right:6px; top:6px } .copy button[hidden] { display:none }
#test .st { display:flex; align-items:baseline; gap:.8em; font-size:var(--fs-sm); margin:0 } #test .may li { display:flex; align-items:center; gap:var(--s-3); padding:var(--s-2) 0 } #test .may small { display:block; line-height:1.45 }
.ways { display:grid; grid-template-columns:repeat(4,minmax(0,1fr)); gap:0 var(--s-4); margin:var(--s-4) 0; padding:0; list-style:none }
.way { display:grid; grid-template-rows:subgrid; grid-row:span 9; gap:0; padding:var(--s-4); transition:border-color var(--dur) var(--ease),background-color var(--dur) var(--ease) } .way:hover { border-color:var(--accent-dim) }
.way.on { border-color:var(--accent-bright); background:color-mix(in srgb,var(--accent) 9%,var(--surface)) }
.way h3 { display:flex; align-items:center; gap:var(--s-3); margin-bottom:var(--s-2); font-size:var(--fs-base); line-height:1.3 } .way h3 small { display:block; color:var(--accent-bright); font-size:var(--fs-xs); font-weight:500 }
.way dl { display:grid; grid-template-rows:subgrid; grid-row:span 7; margin:0 } .way dl>div { padding:var(--s-3) 0; border-top:1px solid color-mix(in srgb,var(--border) 70%,transparent) } .way dt { color:var(--text-muted); font-size:var(--fs-xs) }
.way dd { margin:2px 0 0; color:var(--text-dim); font-size:var(--fs-sm); line-height:1.5 } .way .main dd { color:var(--text) } .way .rest { display:none } .way .btn { justify-self:stretch; justify-content:center; margin-top:var(--s-3) }
.opts { display:grid; grid-template-columns:repeat(auto-fill,minmax(min(11rem,100%),1fr)); gap:var(--s-2); margin-top:var(--s-3) } .opt { min-width:0; border:1px solid var(--border); border-radius:var(--r-md); transition:border-color var(--dur) var(--ease) }
.opt label:has([type=radio]) { display:flex; align-items:center; gap:var(--s-3); min-height:44px; margin:0; padding:var(--s-2) var(--s-3); font-weight:600; cursor:pointer } .opt [type=radio] { flex:none; width:18px; height:18px; margin:0; accent-color:var(--accent) }
.opt:hover { border-color:var(--accent-dim) } .opt .info { display:none; padding:0 var(--s-4) var(--s-4) calc(18px + 2*var(--s-3)); color:var(--text-dim); font-size:var(--fs-sm) } .opt .info ol { margin:0; padding-left:1.3em } .opt .info label { display:block; margin:var(--s-3) 0 var(--s-1); font-weight:600 }
.opt:has([type=radio]:checked) { grid-column:1/-1; border-color:var(--accent-bright); background:color-mix(in srgb,var(--accent) 7%,transparent) } .opt:has([type=radio]:checked) .info { display:block } .links { display:flex; flex-wrap:wrap; gap:var(--s-1) var(--s-5) } .links a { font-weight:600 }
.box .sent h3 { margin-top:0; color:var(--text); font-size:var(--fs-sm); text-transform:none; letter-spacing:0 } .sent { display:grid; grid-template-columns:repeat(2,minmax(0,1fr)); gap:var(--s-3) var(--s-6); margin-bottom:var(--s-3) } .sent ul { margin:0; padding-left:1.2em; color:var(--text-dim); font-size:var(--fs-sm); line-height:1.55 } .sent b { color:var(--text) } .model .tickbox small { display:block }
.names { display:flex; flex-wrap:wrap; gap:var(--s-2); width:min(34rem,100%) } .names :is(input,select) { flex:1 1 14rem; min-width:0; margin:0 } .names [hidden] { display:none } #m-said:empty { display:none }
.mem { display:flex; height:12px; margin:var(--s-3) 0 var(--s-2); border-radius:6px; background:var(--surface-2); overflow:hidden } .mem i { width:var(--w); min-width:0 } i.used { background:var(--accent-dim) } i.need { background:repeating-linear-gradient(135deg,var(--warning) 0 5px,color-mix(in srgb,var(--warning) 45%,transparent) 5px 9px) }
.memkey { display:flex; flex-wrap:wrap; gap:var(--s-1) var(--s-5); color:var(--text-dim); font-size:var(--fs-xs) } .memkey i { display:inline-block; width:10px; height:10px; margin-right:.5em; border-radius:3px } .have { display:grid; gap:var(--s-2); margin:0; padding:0; list-style:none } .model .st { display:flex; align-items:baseline; gap:.8em; font-size:var(--fs-sm) }
.goes { display:flex; align-items:baseline; gap:var(--s-2); margin:var(--s-2) var(--s-2) 0; color:var(--text-muted); font-size:var(--fs-xs); line-height:1.4 } .goes .ic { flex:none; width:13px; height:13px; align-self:center } .goes span { min-width:0; overflow-wrap:anywhere } .goes b { color:var(--text-dim); font-weight:600 }
.by { display:flex; align-items:center; gap:var(--s-2); margin:0; color:var(--text-muted); font-size:var(--fs-xs); overflow-wrap:anywhere } .by .ic { flex:none; width:13px; height:13px }
.model .box>label:not(.tickbox) { display:block; margin:var(--s-4) 0 var(--s-1); font-weight:600 } .model label small { color:var(--text-muted); font-weight:400 } .model .box>label:first-child { margin-top:0 } .model .box>input { width:min(34rem,100%); margin:0 } .model .box p { margin:var(--s-2) 0 0 } .go:has(>.btn,>form),.model .box .go { margin-top:var(--s-4) } .model .tickbox { margin-top:var(--s-3) }

/* beside it */
.mname { display:grid; margin:0; line-height:1.35 } .mname b { font-family:var(--font-mono); font-weight:600; overflow-wrap:anywhere } .mname small { color:var(--text-muted); font-size:var(--fs-xs) }
.side .st { display:flex; align-items:center; gap:.7em; margin:var(--s-2) 0; color:var(--text-dim); font-size:var(--fs-xs) }
/* first visit */
.first { margin:0 0 var(--s-5) } .steps .chip { font-weight:700 } .steps h2 { font-size:var(--fs-md) } .steps .next { border-color:var(--accent-dim) } .steps li:not(.next):not(.done) { opacity:.75 } .steps .end:has(>.btn) { justify-content:flex-start }
.may,.chats { margin:0; padding:0; list-style:none } .may>li+li,.chats>li+li { border-top:1px solid color-mix(in srgb,var(--border) 70%,transparent) }
.may summary,.may .no { display:flex; align-items:center; gap:var(--s-3); padding:var(--s-2) 0; list-style:none } .may summary { cursor:pointer } .may summary::-webkit-details-marker { display:none } .may summary:hover b { color:var(--accent-bright) }
.may summary>span:nth-child(2) { flex:1 } .may b,.chats b { display:block; font-weight:600; line-height:1.35 } .may small,.chats small { color:var(--text-muted); font-size:var(--fs-xs) } .may .chev { width:14px; height:14px; color:var(--text-muted); transition:transform var(--dur) var(--ease) } .may details[open] .chev { transform:rotate(180deg) }
.may ul { margin:0 0 var(--s-3) 44px; padding:0 0 0 1em; color:var(--text-dim); font-size:var(--fs-xs) } .may .no .chip { color:var(--text-muted); background:var(--surface-2); border-color:var(--border) }
.chats>li { display:flex; align-items:center; gap:var(--s-2) } .chats a { flex:1; min-width:0; padding:var(--s-2) 0; color:var(--text) } .chats a:hover { text-decoration:none } .chats a:hover b,.chats .on b { color:var(--accent-bright) } .chats b { overflow:hidden; text-overflow:ellipsis; white-space:nowrap; font-weight:500 }
.twice button { width:34px; height:34px; min-height:0; padding:0 } .twice button span { display:none } .twice.sure button { width:auto; padding:0 .8em; color:var(--danger) } .twice.sure button .ic { display:none } .twice.sure button span { display:inline }
@media (prefers-reduced-motion:no-preference) { .parts .at { view-transition-name:part } ::view-transition-group(part) { animation-duration:320ms; animation-timing-function:var(--ease) } }
@media (min-width:721px) and (max-width:1080px) { .ways { grid-template-columns:repeat(2,minmax(0,1fr)); gap:var(--s-4) } .way { grid-row:auto; grid-template-rows:none; align-content:start } .way dl { grid-row:auto; grid-template-rows:none; align-content:start } .way .btn { align-self:end } }
@media (max-width:720px) {
  .as-head { margin-bottom:var(--s-3) } .as-head h1 { font-size:var(--fs-md) } .parts { width:100%; margin:0; display:grid; grid-template-columns:repeat(4,1fr) } .part { padding:0 2px; line-height:44px }
  .chat { min-height:calc(100svh - var(--nav-h) - 196px); padding:var(--s-4) var(--s-3) 0 } .say { bottom:calc(62px + env(safe-area-inset-bottom)); margin-inline:calc(-1*var(--s-3)); padding:var(--s-3) var(--s-3) }
  .it { grid-template-columns:28px minmax(0,1fr); gap:var(--s-2) } .it>.chip { width:28px; height:28px } .it>.body { padding-top:2px } .me { max-width:88% } .looks summary { min-height:44px; gap:var(--s-2) } .seen { padding-left:var(--s-3) }
  .qu { margin-left:-36px; padding:var(--s-4) } .qu dl { grid-template-columns:minmax(0,1fr); gap:0 } .qu dd+dt { margin-top:var(--s-2) } .qu .does { display:grid; grid-template-columns:1fr 1fr } .qu .does button { min-width:0; min-height:48px } .qu .fine { grid-column:1/-1 }
  .job { padding:var(--s-4) } .job .hd { gap:var(--s-3) } .job :is(dl,.end,.edit),.job .edit { margin-left:0 } .mad .line { line-height:2.9 } .mad select,.mad input[type=text] { min-height:44px } .tickbox { min-height:44px } .edit>summary { min-height:44px } .job .end>form,.job .end>.btn { flex:1 1 auto } .job .end>form button { width:100% }
  .skills summary { gap:var(--s-3); padding:var(--s-4) } .skills .words { margin:0 var(--s-4) var(--s-4) } .ways { grid-template-columns:minmax(0,1fr); gap:var(--s-3) } .way { display:block; padding:var(--s-3) var(--s-4) var(--s-4) } .way dl { display:block } .way:not(.on):not(:has(.rest[open])) dl>div:not(.main) { display:none } .way:not(.on) .rest { display:block } .rest summary { display:flex; align-items:center; gap:var(--s-2); min-height:44px; color:var(--accent-bright); font-size:var(--fs-sm); font-weight:600; cursor:pointer; list-style:none } .rest summary::-webkit-details-marker { display:none } .rest .chev { width:14px; height:14px; transition:transform var(--dur) var(--ease) } .rest[open] .chev { transform:rotate(180deg) } .rest:not([open]) span:nth-of-type(2),.rest[open] span:first-of-type { display:none } .way .rest+.btn { margin-top:0 } .way .btn { width:100% } .sent { grid-template-columns:minmax(0,1fr) } .opt .info { padding-left:var(--s-4) } .copy pre { padding:var(--s-3) var(--s-3) 60px }  .copy button { top:auto; bottom:8px } .jobs-head>form,.jobs-head>form button,.jobs-head>.btn { width:100% } .back a { display:inline-block; line-height:44px } .back { margin:0 }
  .field button { width:44px; height:44px } .field textarea { height:44px; padding-block:11px } .tries button { min-height:48px } .twice button { width:44px; height:44px }
}
"""


# Text of the model and answers of tools only ever go into textContent: no markup, no links, no pictures.
_ASSISTANT_JS = r"""(function () {
"use strict";
var D = document, calm = matchMedia("(prefers-reduced-motion: reduce)");
function $(s, r) { return (r || D).querySelector(s); }
function $$(s, r) { return Array.prototype.slice.call((r || D).querySelectorAll(s)); }
function el(tag, cls, text) { var x = D.createElement(tag); if (cls) x.className = cls; if (text != null) x.textContent = text; return x; }
function ico(name, cls) { var s = el("span"); s.innerHTML = ICONS[name]; s = s.firstChild; if (cls) s.classList.add(cls); return s; }
function tick(names) { var t = el("span", "tick"); names.forEach(function (n) { t.appendChild(ico(n[0], n[1])); }); return t; }
function clock(t) { return new Date(t * 1000).toLocaleTimeString([], {hour: "2-digit", minute: "2-digit", hourCycle: "h23"}); }
function took(ms) { return ms == null ? "" : (ms / 1000).toFixed(ms < 9950 ? 1 : 0) + " s"; }
var csrf = ($("input[name=_csrf]") || {}).value;

/* the panel's own answers; anything else is a page: signed out, or refused */
function call(path, body) {
  return fetch(path, {method: body ? "POST" : "GET", body: body && new URLSearchParams(body), headers: {Accept: "application/json"}, credentials: "same-origin"}).then(function (r) {
    if (r.redirected) { location.href = "/login"; throw 0; }
    return r.json().catch(function () { throw {error: "The panel refused it (" + r.status + ").", todo: "Load the page again."}; }).then(function (d) { if (!r.ok) throw d; return d; });
  });
}

/* ---- a little formatting: paragraphs, lists, bold, code. Built from text nodes, everything else stays as it was written ---- */
function inline(to, s) {
  s.split(/(\*\*[^*\n]+\*\*|`[^`\n]+`)/).forEach(function (x) {
    if (/^\*\*.+\*\*$/.test(x)) to.appendChild(el("b", "", x.slice(2, -2))); else if (/^`.+`$/.test(x)) to.appendChild(el("code", "", x.slice(1, -1))); else if (x) to.appendChild(D.createTextNode(x));
  });
}
function format(box, src) {
  var out = D.createDocumentFragment(), list = null, para = null, pre = null;
  src.split("\n").forEach(function (l) {
    if (/^\s*```/.test(l)) { if (pre) pre = null; else { pre = el("pre", "", ""); out.appendChild(pre); } list = para = null; return; }
    if (pre) { pre.textContent += (pre.textContent ? "\n" : "") + l; return; }
    var item = /^\s*([-*\u2022]|\d+[.)])\s+(.*)$/.exec(l), head = /^#{1,6}\s+(.*)$/.exec(l);
    if (item && list && list.lastChild && /^\s{2,}/.test(l)) { var kid = list.lastChild.lastChild; if (!kid || kid.localName !== "ul") kid = list.lastChild.appendChild(el("ul")); inline(kid.appendChild(el("li")), item[2]); return; }
    if (item) { var tag = /\d/.test(item[1]) ? "ol" : "ul"; if (!list || list.localName !== tag) { list = el(tag); if (tag === "ol") list.start = parseInt(item[1], 10); out.appendChild(list); } inline(list.appendChild(el("li")), item[2]); para = null; return; }
    if (!l.trim()) { para = null; return; }
    if (head) { inline(out.appendChild(el("p")).appendChild(el("b")), head[1]); list = para = null; return; }
    if (para) para.appendChild(D.createElement("br")); else { para = el("p"); out.appendChild(para); }
    list = null; inline(para, l);
  });
  box.textContent = ""; box.appendChild(out);
}
$$(".words[data-md]").forEach(function (b) { format(b, b.textContent); });

/* ---- the events of a chat or of a run, drawn one after the other ---- */
function Talk(log, change, live) {
  var turn = null, tools = {}, asks = {}, self = {quiet: true, question: null}, typing = null;
  function now(x) { if (!self.quiet) x.classList.add("now"); return x; }
  function it() {
    if (!turn) { turn = {box: el("article", "it"), words: null, looks: null}; turn.box.appendChild(el("span", "chip")).appendChild(ico("bot")); turn.body = turn.box.appendChild(el("div", "body")); log.appendChild(turn.box); }
    return turn;
  }
  function put(x) { var t = it(); if (t.doing) t.body.insertBefore(x, t.doing); else t.body.appendChild(x); return x; }
  /* words come in lumps; they are laid out at a reader's speed, never slower than they arrive */
  function flush() { if (typing) { clearInterval(typing.timer); format(typing.box, typing.src); typing = null; } }
  function write(more) {
    var t = it();
    if (!t.words) { flush(); t.words = {box: put(el("div", "words")), src: ""}; }
    var w = t.words; w.src += more; t.said = (t.said || "") + more;
    if (self.quiet || calm.matches || D.hidden) { flush(); format(w.box, w.src); return; }
    if (typing) return;
    w.shown = w.shown || 0; typing = w;
    w.timer = setInterval(function () {
      var keep = self.atEnd(); w.shown += Math.max(2, Math.ceil((w.src.length - w.shown) / 9));
      if (w.shown >= w.src.length) { w.shown = w.src.length; clearInterval(w.timer); typing = null; }
      format(w.box, w.src.slice(0, w.shown)); if (keep) self.follow();
    }, 40);
  }
  /* finished looks fold up into one line */
  function fold() {
    var t = turn, g = t && t.looks; if (!g) return; t.looks = null;
    var n = $$(".look", g).length, h = g.offsetHeight; g.removeAttribute("data-live");
    if (n < 2) { g.replaceWith(single(g)); return; }
    var bad = $$(".look[data-s=failed],.look[data-s=refused]", g).length, sum = $("summary", g);
    $("b", sum).textContent = "Looked at " + n + " things" + (bad ? ", " + bad + " without an answer" : ""); g.open = false;
    if (!self.quiet && !calm.matches && g.animate) g.animate([{height: h + "px"}, {height: g.offsetHeight + "px"}], {duration: 320, easing: "cubic-bezier(.22,1,.36,1)"});
  }
  function single(g) { var d = el("div", "looks"); d.appendChild($(".look", g)); return d; }
  function tool(e) {
    var x = tools[e.id];
    if (!x) {
      var t = it(), row = now(el("details", "look")), s = row.appendChild(el("summary")), big = change.indexOf(e.name) >= 0; t.words = null; flush();
      s.appendChild(tick([["check", "ok-ic"], ["cross", "no-ic"], ["lock", "lk-ic"]])); s.appendChild(el("b")); s.appendChild(el("span", "ms")); s.appendChild(ico("chevron", "chev"));
      s.addEventListener("click", function (c) { if (row.dataset.s === "running") c.preventDefault(); });
      if (big) { fold(); put(el("div", "looks change")).appendChild(row); }
      else {
        if (!t.looks) { t.looks = put(el("details", "looks")); t.looks.open = true; t.looks.dataset.live = 1; var all = t.looks.appendChild(el("summary")); all.appendChild(tick([["search"]])); all.appendChild(el("b")); all.appendChild(ico("chevron", "chev")); }
        t.looks.appendChild(row);
      }
      x = tools[e.id] = row;
    }
    x.dataset.s = e.refused ? "refused" : e.state; $("b", x).textContent = e.title; $(".ms", x).textContent = took(e.ms);
    if (e.state === "running") return;
    var old = $(".seen", x); if (old) old.remove();
    var seen = x.appendChild(el("div", "seen")), p = seen.appendChild(el("p", "", "The tool ")), args = Object.keys(e.args || {});
    p.appendChild(el("code", "", e.name));
    p.appendChild(D.createTextNode((args.length ? " with " + args.map(function (k) { return k + " = " + (typeof e.args[k] === "object" ? JSON.stringify(e.args[k]) : e.args[k]); }).join(", ") : "") + (e.refused ? " was refused:" : " answered:")));
    seen.appendChild(el("pre", "", e.result || "(nothing)"));
    if (e.refused) x.open = true;
  }
  function ask(e) {
    var t = it(), q = now(el("section", "qu")), hd = q.appendChild(el("div", "hd")), who = el("div"), dl = el("dl"), does = el("div", "does"); t.words = null; flush(); fold();
    q.setAttribute("role", "group"); q.setAttribute("aria-label", "The assistant asks for your permission: " + e.title);
    hd.appendChild(el("span", "chip warn")).appendChild(ico("alert")); hd.appendChild(who);
    who.appendChild(el("small", "", "It asks for your permission")); who.appendChild(el("h3", "", e.title));
    dl.appendChild(el("dt", "", "What happens")); dl.appendChild(el("dd", "", e.what));
    if (e.why) { dl.appendChild(el("dt", "", "Its reason")); dl.appendChild(el("dd", "own", "\u201c" + e.why + "\u201d")); }
    q.appendChild(dl); q.appendChild(does);
    [["Allow once", true, "primary"], ["Don\u2019t", false, ""]].forEach(function (b) {
      var x = does.appendChild(el("button", b[2], b[0])); x.type = "button"; x.setAttribute("aria-label", b[0] + ": " + e.title);
      if (!self.quiet) { x.disabled = true; setTimeout(function () { x.disabled = false; }, 700); }        /* it appears where somebody may be about to click */
      x.addEventListener("click", function () { q.used = true; $$("button", q).forEach(function (y) { y.disabled = true; }); live.answer(e, b[1], q); });
    });
    does.appendChild(el("p", "fine", "Nothing happens before you answer." + (e.expires ? " Without an answer by " + clock(e.expires) + " it stays as it is." : "")));
    put(q); asks[e.id] = {box: q, e: e}; self.question = e; if (!self.quiet) live.say("The assistant asks for your permission: " + e.title + " " + e.what);
  }
  function answered(e) {
    var a = asks[e.id], p = el("div", "said" + (e.allow ? " yes" : "")), s = el("span"); self.question = null; if (!a) return;
    p.appendChild(tick([[e.allow ? "check" : "cross"]])); p.appendChild(s);
    s.appendChild(el("b", "", a.e.title)); s.appendChild(D.createTextNode(e.allow ? " You allowed it once, " + clock(e.t) + "." : e.by === "owner" ? " You said no, " + clock(e.t) + ". Nothing was changed." : e.by === "time" ? " You didn\u2019t answer in time. Nothing was changed." : " Stopped. Nothing was changed."));
    var had = a.box.used || a.box.contains(D.activeElement); a.box.replaceWith(p); if (had) live.focus();
  }
  self.add = function (e) {
    if (e.type === "user") { flush(); fold(); if (turn) { turn.box.classList.remove("busy"); if (turn.doing) turn.doing.remove(); if (!turn.body.firstChild) turn.box.remove(); } turn = null; $$(".me.sent", log).forEach(function (x) { x.remove(); }); log.appendChild(el("div", "me", e.text)); }
    else if (e.type === "text") {
      if (!it().words) fold();
      /* a finished answer comes with its pieces joined to one: then it repeats what is already here */
      var had = turn.words && turn.words.src; write(self.over && had && e.text.indexOf(had) === 0 ? e.text.slice(had.length) : e.text);
    }
    else if (e.type === "tool") tool(e);
    else if (e.type === "ask") ask(e);
    else if (e.type === "answered") { answered(e); if (turn) turn.words = null; }
    else if (e.type === "error") { flush(); fold(); var b = put(el("div", "flash err")); b.appendChild(el("strong", "", e.text)); if (e.todo) b.appendChild(D.createTextNode(" " + e.todo)); if (e.code === "no_model" || e.code === "model_unreachable" || e.code === "no_tools" || e.code === "key_refused" || e.code === "limit_reached" || e.code === "not_agreed" || e.code === "not_at_home") { b.appendChild(D.createTextNode(" ")); var l = b.appendChild(el("a", "", "Choose a model")); l.href = "/assistant/model"; } }
    else if (e.type === "done") { fold(); if (turn && "by" in e) { flush(); var who = put(el("p", "by")); who.appendChild(ico(e.by ? {phone: "phone", network: "home", provider: "globe"}[e.by.where] || "bot" : "shield"));
        who.appendChild(D.createTextNode(e.by ? "Answered by " + e.by.name + (e.by.where === "phone" ? " on this phone" : e.by.where === "network" ? " on your computer " + e.by.at : " at " + e.by.at) : "Answered by plain code, without a model")); } if (e.reason === "stopped") put(el("p", "aside", "You stopped it here.")); else if (e.reason === "limit") put(el("p", "aside", "It stopped here: " + (e.text || "the limit for one answer is reached") + ".")); }
  };
  self.busy = function (on, words, idle) {
    if (!on) { if (turn) { turn.box.classList.remove("busy"); if (turn.doing) turn.doing.remove(); turn.doing = null; } return; }
    var t = it(), wait = !!self.question || !!$(".look[data-s=running]", t.box) || (t.words && idle < 4); t.box.classList.toggle("busy", !self.question);
    if (!t.doing) t.doing = t.body.appendChild(el("p", "mean"));
    t.doing.hidden = wait || !words; if (t.doing.textContent !== words) t.doing.textContent = words;
  };
  self.words = function () { return (turn && turn.said) || ""; };           /* all of it, also what is still being laid out */
  self.atEnd = self.follow = function () {};
  return self;
}

/* a run of a job, to read */
function runs(root) {
  $$(".log[data-run]", root).forEach(function (log) {
    var d = JSON.parse(log.dataset.run), t = Talk(log, JSON.parse(log.dataset.change || "[]"), {}); d.events.forEach(t.add);
    if (!d.events.length) log.appendChild(el("p", "aside", "Nothing yet."));
  });
}
runs();

var chat = $("#chat");
if (chat) (function () {
  var log = $("#log"), form = $("#say"), field = $("textarea", form), go = $(".go", form), halt = $(".halt", form), said = $("#said"), hello = $("#hello"),
      id = chat.dataset.chat, next = 0, running = false, doing = "", since = 0, timer = 0, asking = false, fails = 0, beat = 0, usual = +chat.dataset.usual || 0;
  function say(t) { said.textContent = t; }
  var talk = Talk(log, JSON.parse(chat.dataset.change), {
    say: say, focus: function () { field.focus({preventScroll: true}); },
    answer: function (e, allow, box) {
      call("/assistant/answer", {_csrf: csrf, chat: id, id: e.id, allow: allow ? "yes" : "no"}).then(poll, function (x) { if (x === 0) return; note(x, box); poll(); });
    }
  });
  /* the end of the talk stays in sight, unless somebody has scrolled up to read */
  talk.atEnd = function () { return log.getBoundingClientRect().bottom - form.getBoundingClientRect().top < 90; };
  talk.follow = function () { var d = log.getBoundingClientRect().bottom - form.getBoundingClientRect().top + 8; if (d > 0) scrollBy({top: d, behavior: "instant"}); };
  function note(x, at) {
    var b = el("div", "flash err"); b.appendChild(el("strong", "", x.error || "The connection broke.")); b.appendChild(D.createTextNode(" " + (x.todo || "Try it again.")));
    $$(".flash.err.note", chat).forEach(function (o) { o.remove(); }); b.classList.add("note"); if (at) at.appendChild(b); else form.insertBefore(b, form.firstChild);
    $$("button", at || el("i")).forEach(function (y) { y.disabled = false; });
  }
  function status() {
    var s = Math.round((Date.now() - since) / 1000), w = doing || "Thinking";
    if (fails) w = "The connection broke, trying again\u2026"; else if (s >= 3) w += ", " + s + " s" + (s >= 8 && usual > 12 ? " (its last answer took " + Math.round(usual) + " s)" : "");
    talk.busy(running, w, s);
  }
  function mode(on) {
    if (on !== running) { running = on; since = Date.now(); }
    halt.hidden = !on; go.hidden = on; chat.classList.toggle("still", on); status();
    clearInterval(beat); if (on) beat = setInterval(function () { if (!D.hidden) status(); }, 1000);
  }
  function take(d) {
    var keep = talk.atEnd(), got = 0; talk.over = !d.running;
    d.events.forEach(function (e) { if (e.n > next) { next = e.n; got++; talk.add(e); } });
    if (got) { since = Date.now(); if (hello) hello.hidden = true; }
    doing = d.doing || "";
    if (running && !d.running && !talk.quiet) say(talk.words());
    mode(d.running); if (keep && got) talk.follow();
    var nav = $(".nav"); if (d.nav && nav.dataset.sig !== d.nav.sig && !$("details[open]", nav)) { nav.innerHTML = d.nav.html; nav.dataset.sig = d.nav.sig; }     /* the panel's own markup */
  }
  function poll() {
    clearTimeout(timer); if (D.hidden || !id || asking) return;
    asking = true;
    call("/assistant/chat/" + encodeURIComponent(id) + "?after=" + next).then(function (d) {
      asking = false; fails = 0; take(d); if (d.running) timer = setTimeout(poll, talk.question ? 1500 : 450);
    }, function (x) {
      asking = false; if (x === 0) return; fails++; if (x && x.code === "not_found") { mode(false); return note(x); }
      status(); if (fails > 16) { fails = 0; mode(false); return note({error: x.error || "The connection broke.", todo: x.todo || "Load the page again."}); }
      timer = setTimeout(poll, Math.min(8000, 700 * fails));
    });
  }
  function send(text) {
    text = text.trim(); if (!text || running) return;
    $$(".note", chat).forEach(function (o) { o.remove(); }); hello.hidden = true;
    var me = log.appendChild(el("div", "me sent", text)); field.value = ""; grow(); talk.follow(); go.disabled = true;
    call("/assistant/chat", {_csrf: csrf, chat: id, text: text}).then(function (d) {
      go.disabled = false; id = d.chat; if (history.replaceState) history.replaceState(null, "", "/assistant?chat=" + encodeURIComponent(id)); mode(true); poll();
    }, function (x) { go.disabled = false; if (x === 0) return; me.remove(); hello.hidden = !!$(".me,.it", log); field.value = text; grow(); note(x); });
  }
  function grow() { field.style.height = ""; if (field.scrollHeight > field.clientHeight + 2) field.style.height = Math.min(176, field.scrollHeight) + "px"; }
  form.addEventListener("submit", function (e) { e.preventDefault(); send(field.value); });
  field.addEventListener("input", grow);
  field.addEventListener("keydown", function (e) { if (e.key === "Enter" && !e.shiftKey && !e.isComposing) { e.preventDefault(); send(field.value); } });
  hello.addEventListener("submit", function (e) { e.preventDefault(); if (e.submitter) send(e.submitter.value); });
  halt.addEventListener("click", function () { halt.disabled = true; call("/assistant/stop", {_csrf: csrf, chat: id}).then(function () { halt.disabled = false; field.focus(); poll(); }, function (x) { halt.disabled = false; if (x !== 0) note(x); }); });
  D.addEventListener("visibilitychange", function () { if (!D.hidden && running) poll(); });
  take(JSON.parse(chat.dataset.log)); talk.quiet = false; if (running) { talk.follow(); poll(); } else if ($(".it", log)) talk.follow();
  if (matchMedia("(pointer:fine)").matches) field.focus({preventScroll: true});
})();

/* the service was restarted from the notice above: show the page again */
var again = $("#s-assistant form.act");
if (again && window.MutationObserver) new MutationObserver(function () { if (again.dataset.b === "ok") setTimeout(function () { location.reload(); }, 1200); }).observe(again, {attributes: true});
/* a second click deletes */
D.addEventListener("submit", function (e) {
  var f = e.target; if (!f.classList.contains("twice") || f.classList.contains("sure")) return;
  e.preventDefault(); f.classList.add("sure"); setTimeout(function () { f.classList.remove("sure"); }, 4000);
});
/* the models that an address offers, to choose from */
var list = $("#m-list");
if (list) (function () {
  var form = list.closest("form"), field = $("#m-name"), said = $("#m-said"), pw = $("#m-pw"), pick = null;
  list.hidden = false;
  function plain() { if (pick) { pick.remove(); pick = null; field.hidden = false; field.disabled = false; } }
  list.addEventListener("click", function () {
    var who = $("[name=provider],[name=program]", form), on = $("[name=provider]:checked,[name=program]:checked", form);
    if (who && !on) { said.textContent = "Choose one above first."; who.focus(); return; }
    if (!pw.value) { said.textContent = "Enter your admin password first, it is below."; pw.focus(); return; }
    list.disabled = true; said.textContent = "Asking\u2026";
    call("/assistant/model/names", new FormData(form)).then(function (d) {
      list.disabled = false; var had = pick ? pick.value : field.value; plain();
      if (!d.names.length) { said.textContent = "It answers, but names no models that can use tools. Enter the name yourself."; return; }
      pick = el("select"); pick.name = "name"; pick.setAttribute("aria-label", "Name of the model");
      d.names.forEach(function (n) { var o = pick.appendChild(el("option", "", n)); o.value = n; });
      var own = pick.appendChild(el("option", "", "Another name\u2026")); own.value = "";
      if (d.names.indexOf(had) >= 0) pick.value = had;
      pick.addEventListener("change", function () { if (!pick.value) { plain(); field.focus(); } });
      field.hidden = true; field.disabled = true; field.parentNode.insertBefore(pick, field); said.textContent = d.names.length + (d.names.length === 1 ? " model" : " models") + ". The test tells you whether the one you choose can use tools."; pick.focus();
    }, function (x) { list.disabled = false; if (x !== 0) said.textContent = (x.error || "It did not answer.") + " " + (x.todo || ""); });
  });
  /* what was agreed to, typed or listed belongs to the company that was chosen then */
  form.addEventListener("change", function (e) { if (e.target.name === "provider" || e.target.name === "program") { plain(); said.textContent = ""; var a = $("[name=agree]", form); if (a) a.checked = false; } });
})();
/* copy the lines for another program */
$$("[data-copy]").forEach(function (b) {
  b.hidden = false;
  b.addEventListener("click", function () {
    var pre = b.previousElementSibling, r = D.createRange();
    function ok() { b.textContent = "Copied"; setTimeout(function () { b.textContent = "Copy"; }, 2500); }
    function mark() { r.selectNodeContents(pre); var s = getSelection(); s.removeAllRanges(); s.addRange(r); try { if (D.execCommand("copy")) return ok(); } catch (_) {} b.textContent = "Marked, copy it"; }
    if (navigator.clipboard) navigator.clipboard.writeText(pre.textContent).then(ok, mark); else mark();
  });
});
/* a part of the page that is still waiting for something: ask for the page again and put the new part in its place */
function fresh() {
  var x = $("[data-fresh]"); if (!x) return;
  setTimeout(function () {
    if (D.hidden || $("details.edit[open],details.ask[open]", x)) return fresh();
    fetch(location.href, {credentials: "same-origin"}).then(function (r) { if (r.url.indexOf("/login") > 0) { location.href = "/login"; throw 0; } return r.text(); }).then(function (t) {
      var n = new DOMParser().parseFromString(t, "text/html").getElementById(x.id); if (!n) return location.reload();
      if ($(":active", x)) return fresh();          /* a button that is held down now would be gone before it is let go */
      var open = $$(".looks,.look", x).map(function (d) { return d.open; }), at = $$("a,button,summary", x).indexOf(D.activeElement);
      x.replaceWith(D.importNode(n, true)); x = D.getElementById(n.id);
      runs(x); $$(".looks,.look", x).forEach(function (d, i) { if (open[i]) d.open = true; }); times(x);
      var same = $$("a,button,summary", x)[at]; if (same) same.focus({preventScroll: true});
      fresh();
    }).catch(function (e) { if (e !== 0) fresh(); });
  }, 1000 * x.dataset.fresh);
}
function times(root) {
  $$("time[datetime]", root).forEach(function (t) { var d = new Date(t.dateTime); t.textContent = (d.toDateString() === new Date().toDateString() ? "" : d.toLocaleDateString([], {day: "numeric", month: "short"}) + ", ") + clock(d / 1000); });
}
fresh();
})();
"""
_ASSISTANT_JS = _ASSISTANT_JS.replace("ICONS[name]", "(" + json.dumps({k: _ico(k) for k in ("bot", "check", "cross", "lock", "search", "alert", "chevron", "phone", "home", "globe", "shield")}) + ")[name]")
_ASSISTANT_VER = hashlib.sha256((_ASSISTANT_CSS + _ASSISTANT_JS).encode("utf-8")).hexdigest()[:12]


@app.route("/assistant.<kind>")
def assistant_file(kind):
    if kind not in ("css", "js"):
        abort(404)
    r = make_response(_ASSISTANT_CSS if kind == "css" else _ASSISTANT_JS)
    r.headers["Content-Type"] = "text/css; charset=utf-8" if kind == "css" else "text/javascript; charset=utf-8"
    r.headers["Cache-Control"] = "public,max-age=31536000,immutable"
    return r


# ---------- PWA assets (no auth — these must load to install) ----------
# The mark on a dark square, small enough for the circle that a phone may cut out of it ("maskable").
_ICON_SVG = ('<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 512 512"><rect width="512" height="512" fill="#0a0c12"/>'
             '<g transform="translate(115.15 119.2) scale(4.5)" color="#40c8a0">'
             + LOGO_MARK_SVG.split(">", 1)[1].rsplit("</svg>", 1)[0].strip() + "</g></svg>")

@app.route("/icon.svg")
def pwa_icon():
    r = make_response(_ICON_SVG)
    r.headers["Content-Type"] = "image/svg+xml"
    r.headers["Cache-Control"] = "public,max-age=86400"
    return r

@app.route("/admin.css")
def admin_css():
    r = make_response(CSS)
    r.headers["Content-Type"] = "text/css; charset=utf-8"
    r.headers["Cache-Control"] = "public,max-age=31536000,immutable"
    return r

@app.route("/admin.js")
def admin_js():
    r = make_response(PANEL_JS)
    r.headers["Content-Type"] = "text/javascript; charset=utf-8"
    r.headers["Cache-Control"] = "public,max-age=31536000,immutable"
    return r

@app.route("/manifest.json")
def pwa_manifest():
    m = {
        "name": f"{BRAND} admin",
        "short_name": (BRAND[:12] or "admin"),
        "description": f"Control panel for the {BRAND} server.",
        "start_url": "/",
        "scope": "/",
        "display": "standalone",
        "orientation": "any",
        "background_color": "#0a0c12",
        "theme_color": "#0a0c12",
        "icons": [
            {"src": "/icon.svg", "type": "image/svg+xml", "sizes": "any", "purpose": "any maskable"},
        ],
    }
    r = make_response(json.dumps(m))
    r.headers["Content-Type"] = "application/manifest+json"
    r.headers["Cache-Control"] = "public,max-age=86400"
    return r


# ---------- error handlers ----------
# Visitors of the published sites and Forgejo end up at these two. They get a bare line, not a page of the panel.
_NOT_THE_PANEL = ("sites_forms_submit", "sites_webhook_forgejo")


def _err_page(code, title, body_text):
    if request.endpoint in _NOT_THE_PANEL:
        return make_response(f"{code} {http.client.responses.get(code, '')}\n", code, {"Content-Type": "text/plain; charset=utf-8"})
    body = f"""
<div class=box>
<h2>{e(title)}</h2>
<p>{e(body_text)}</p>
<p><a href="/">← dashboard</a> &middot; <a href="/login">login</a></p>
</div>"""
    return render(f"{code} — {BRAND} admin", body), code

@app.errorhandler(403)
def _e403(_):
    return _err_page(403, "403 forbidden", "Action not allowed (CSRF or auth).")
@app.errorhandler(404)
def _e404(_):
    return _err_page(404, "404 not found", "That page does not exist.")
@app.errorhandler(405)
def _e405(_):
    return _err_page(405, "405 method not allowed", "Wrong HTTP method.")
@app.errorhandler(500)
def _e500(_):
    log_audit("error-500")
    return _err_page(500, "500 server error", "Something went wrong; check logs.")


# ---------- main ----------
def _sanity():
    if BIND_HOST != "127.0.0.1":
        raise RuntimeError("BIND_HOST must be 127.0.0.1")
    if not POCKET_ROOT:
        raise RuntimeError("POCKET_ROOT is not set — the launcher must export it")
    if not os.path.exists(PASSWORD_FILE):
        raise RuntimeError(f"password hash missing at {PASSWORD_FILE}; run scripts/steps/70-install-admin.sh")
    _password_hash()


# --- Startup init (runs on import) -------------------------------------------
# These run at module import so they execute under BOTH gunicorn AND the
# `python3 app.py` dev fallback. They MUST run per-worker and NOT behind
# `gunicorn --preload`: _load_fails() has to re-read the persisted brute-force
# counters on every worker (re)spawn, else the cross-restart fail tracking would
# silently revert to the startup snapshot. With workers=1 there's no --preload
# memory benefit anyway.
_sanity()
_load_fails()

if __name__ == "__main__":
    print(f"[adminweb] binding {BIND_HOST}:{BIND_PORT} boot_nonce={BOOT_NONCE[:8]}...", flush=True)
    app.run(host=BIND_HOST, port=BIND_PORT, debug=False, use_reloader=False)
