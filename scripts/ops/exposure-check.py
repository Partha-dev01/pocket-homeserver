#!/usr/bin/env python3
"""exposure-check.py CADDY_DIR [--if-due]: the part of ops/exposure-check.sh that asks.

Results: open (no sign-in, and the app has none), unsure (a page without a sign-in, and we
don't know the app), app (the app's page; it has its own login), login, gateway, access,
refused, public (meant for everybody), no answer. An open address that then gives no answer
stays open, with "unanswered" and the time it was last seen: nobody has seen it closed.
"""
import concurrent.futures
import glob
import http.client
import json
import os
import re
import socket
import ssl
import subprocess
import sys
import time
import urllib.parse

HERE = os.path.dirname(os.path.abspath(__file__))
SECS = 20
# File names in /etc/caddy/apps. docs/APP_AUTH.md has the same list for people.
NO_LOGIN = {"searxng", "ittools", "gatus", "exobot-ui"}
OWN_LOGIN = {"adguard", "admin", "audiobookshelf", "dufs", "filebrowser", "forgejo", "freshrss", "kavita", "linkding", "mcp",
             "memos", "navidrome", "pingvin", "radicale", "trilium", "vaultwarden", "vikunja", "wallabag", "webmail",
             "webmail-admin"}
PUBLIC = {"chat", "landing", "sites", "stickers"}
SAYS = {
    "open": "OPEN: everybody can use it, it has no login",
    "unsure": "shows a page without asking for a sign-in. Has it a login of its own?",
    "app": "can be reached by everybody; its own login protects it",
    "login": "asks for a password",
    "gateway": "asks for your chat account (sign-in gateway)",
    "access": "asks for a sign-in first (Cloudflare Access)",
    "refused": "refuses strangers",
    "public": "meant for everybody",
    "no answer": "no answer",
}


def addresses(folder):
    """{host: app} for each http:// site in Caddy's configuration."""
    found = {}
    files = [(os.path.join(folder, "Caddyfile"), "chat")]
    files += [(path, os.path.basename(path)[:-len(".caddy")]) for path in sorted(glob.glob(os.path.join(folder, "apps", "*.caddy")))]
    for path, app in files:
        try:
            with open(path, encoding="utf-8", errors="replace") as f:
                lines = f.read().splitlines()
        except OSError:
            continue
        for line in lines:
            if line.startswith("http://") and line.rstrip().endswith("{"):
                for host in re.findall(r"http://([^\s:/,{]+)", line):
                    found.setdefault(host.lower(), app)
    return found


def connect(host):
    return http.client.HTTPSConnection(host, timeout=SECS, context=ssl.create_default_context())


def ask(host, path):
    conn = connect(host)
    try:
        conn.request("GET", path, headers={"User-Agent": "Mozilla/5.0 (pocket-homeserver exposure check)", "Accept": "text/html,*/*"})
        r = conn.getresponse()
        return r.status, r.headers, r.read(256 * 1024).decode("utf-8", "replace")
    finally:
        conn.close()


def judge(host, app):
    """What does a stranger get? Returns (result, detail)."""
    path = "/"
    for _ in range(6):
        try:
            status, headers, page = ask(host, path)
        except socket.gaierror:
            return "no answer", "the name doesn't exist, or the phone is offline"
        except ssl.SSLError:
            return "no answer", "the certificate is not valid"
        except (OSError, http.client.HTTPException):
            return "no answer", "no connection"
        if headers.get("cf-mitigated") == "challenge":
            return "no answer", "Cloudflare asked the phone whether it is a person, so it can't tell"
        if status not in (301, 302, 303, 307, 308):
            break
        to = urllib.parse.urlsplit(urllib.parse.urljoin(f"https://{host}{path}", headers.get("Location") or "/"))
        if (to.hostname or "").endswith(".cloudflareaccess.com") or to.path.startswith("/cdn-cgi/access/"):
            return "access", ""
        if "/authgw/" in to.path:
            return "gateway", ""
        if to.hostname != host:
            return "public" if app in PUBLIC else "unsure", f"sends visitors to {to.hostname}"
        path = urllib.parse.urlunsplit(("", "", to.path or "/", to.query, ""))
    else:
        return "no answer", "it sends visitors in circles"
    if status == 401:
        return "login", ""
    if status == 403:
        return "refused", ""
    if status >= 400:
        return "no answer", f"error {status}"
    if app in PUBLIC:
        return "public", ""
    if app in NO_LOGIN:
        return "open", ""
    if re.search(r"""type=["']?password""", page, re.I) or re.search(r"/(log-?in|sign-?in|auth)\b", path, re.I):
        return "login", ""
    return ("app" if app in OWN_LOGIN else "unsure"), ""


def last_time():
    """When it was last asked, and what was found then."""
    try:
        with open(os.environ["POCKET_HEALTH_FILE"]) as f:
            last = json.load(f)["exposure"]
        return last["time"], last["addresses"]
    except (OSError, ValueError, KeyError, TypeError):
        return "", {}


def stamp(t):
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(t))


def main(args):
    if_due = "--if-due" in args
    folder = next((a for a in args if not a.startswith("--")), None)
    if not folder:
        sys.exit(__doc__)
    asked, before = last_time()
    if if_due and asked > stamp(time.time() - 86400):
        return 0
    found = addresses(folder)
    if not found:
        print("exposure: found no address in Caddy's configuration")
        return 0
    ask_for = {host: app for host, app in found.items() if "*" not in host}
    with concurrent.futures.ThreadPoolExecutor(4) as pool:
        answers = dict(zip(ask_for, pool.map(lambda item: judge(*item), ask_for.items())))
    if if_due and all(result == "no answer" for result, _ in answers.values()):
        return 0                                        # offline: ask again in the next round
    now, items = stamp(time.time()), {}
    for host, (result, detail) in answers.items():
        items[host] = {"app": ask_for[host], "result": result, "detail": detail}
        if result == "open":
            items[host]["seen"] = now
        elif result == "no answer" and before.get(host, {}).get("result") == "open":
            items[host].update(result="open", unanswered=True, seen=before[host].get("seen", asked))
    if not if_due:
        for host, app in found.items():
            result, detail = answers.get(host, ("public", "your own websites"))
            was = f". It was OPEN when it last answered, {items[host]['seen']}" if items.get(host, {}).get("unanswered") else ""
            print(f"{host} ({app}): {SAYS[result]}{f' ({detail})' if detail else ''}{was}")
    state = {"time": now, "addresses": items}
    subprocess.run([sys.executable, os.path.join(HERE, "alerts.py"), "record", "exposure"], input=json.dumps(state), text=True, check=False)
    bad, silent = [host for host in items if items[host]["result"] == "open"], [host for host in items if items[host]["result"] == "no answer"]
    if bad:
        if not if_due:
            print(f"\nPut Cloudflare Access in front of {', '.join(bad)}: docs/APP_AUTH.md shows how.")
        return 1
    if len(silent) == len(items):
        print(f"\nNot one of {len(items)} addresses answered, so nobody knows who can reach them. Is the phone offline, or the tunnel down?")
        return 2
    if not if_due:
        print(f"\nNone of the {len(items) - len(silent)} that answered is open to everybody." + (f" No answer from {', '.join(silent)}." if silent else ""))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
