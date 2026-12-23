"""tests/fake_homeserver.py CONFIG PORT DB — the parts of continuwuity 26.11.1 that accounts and invites need.

Its answers were copied from the real server: the one-time token in the log until the
first account exists, 403 while nobody can register, tokens that end after one use,
and the commands of the admin room. It reads its config at start and on reload-config.
"""
import http.server
import json
import re
import secrets
import sys
import urllib.parse
from pathlib import Path

CONFIG, PORT, DB = Path(sys.argv[1]), int(sys.argv[2]), Path(sys.argv[3])
db = json.loads(DB.read_text()) if DB.exists() else {"users": {}, "admins": [], "invites": []}
conf, sessions, access, events = {}, set(), db.setdefault("access", {}), []
DISABLED = {"errcode": "M_FORBIDDEN", "error": "This server is not accepting registrations at this time."}


def load():
    text = CONFIG.read_text()
    shared = re.search(r'^registration_token *= *"(.*)"', text, re.M)
    conf.update(open=bool(re.search(r"^allow_registration *= *true", text, re.M)), shared=shared and shared[1])


def admin_command(line):
    if line == "server reload-config":
        load()
        return "| level | span | message |\n\nSuccessfully reconfigured from paths: []"
    if line == "server uptime":
        return "1 second."
    if line == "token issue --once":
        if not conf["open"]:
            return "Command failed with error:\n```\nRegistration has been disabled on this homeserver.\n```"
        db["invites"].append(secrets.token_hex(8))
        return f"New registration token issued: `{db['invites'][-1]}` . Expires after 1 uses.\nInvite link using this token" ': https://x'
    if line == "token list":
        return "Found some registration tokens:\n" + "".join(
            f"- `{t}` --- Token created by @boss:example.org and used 0 times. Expires after 1 uses.\n" for t in db["invites"])
    if line.startswith("token revoke "):
        db["invites"].remove(line.split()[-1])
        return "Token revoked successfully."
    return "error: unrecognized subcommand"


class Server(http.server.BaseHTTPRequestHandler):
    def log_message(self, *a): pass

    def answer(self, code, body):
        DB.write_text(json.dumps(db))
        data = json.dumps(body).encode()
        self.send_response(code)
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def login(self, name):
        token = secrets.token_hex(12)
        access[token] = name
        self.answer(200, {"user_id": f"@{name}:example.org", "access_token": token})

    def register(self, body):
        first = not db["users"]
        if not (first or conf["open"]):
            return self.answer(403, DISABLED)
        valid = [FIRST] if first else [t for t in [conf["shared"], *db["invites"]] if t]
        if not valid:
            return self.answer(403, DISABLED)
        auth, flows = body.get("auth"), {"flows": [{"stages": ["m.login.registration_token"]}], "session": secrets.token_hex(8)}
        if not auth:
            sessions.add(flows["session"])
            return self.answer(401, flows)
        if auth["type"] != "m.login.registration_token":
            return self.answer(400, {"errcode": "M_INVALID_PARAM", "error": "No flows include the supplied stage"})
        if auth["session"] not in sessions:
            return self.answer(400, {"errcode": "M_INVALID_PARAM", "error": "Invalid session"})
        if auth["token"] not in valid:
            return self.answer(401, {**flows, "errcode": "M_FORBIDDEN", "error": "Invalid registration token"})
        if not body.get("password"):
            return self.answer(400, {"errcode": "M_INVALID_PARAM", "error": "A password must be provided."})
        db["users"][body["username"]] = body["password"]
        if first:
            db["admins"].append(body["username"])
        if auth["token"] in db["invites"]:
            db["invites"].remove(auth["token"])
        self.login(body["username"])

    def handle_any(self):
        body = json.loads(self.rfile.read(int(self.headers.get("Content-Length") or 0)) or b"{}")
        path = urllib.parse.unquote(self.path)
        who = access.get((self.headers.get("Authorization") or "").removeprefix("Bearer "))
        if path == "/_matrix/client/versions":
            return self.answer(200, {"versions": ["v1.11"]})
        if path.endswith("/v3/register"):
            return self.register(body)
        if path.endswith("/v3/login"):
            name = body["identifier"]["user"]
            if db["users"].get(name) != body["password"]:
                return self.answer(403, {"errcode": "M_FORBIDDEN", "error": "Invalid identifier or password"})
            return self.login(name)
        if not who:
            return self.answer(401, {"errcode": "M_UNKNOWN_TOKEN"})
        if path.endswith("/account/whoami"):
            return self.answer(200, {"user_id": f"@{who}:example.org"})
        if path.endswith("/logout"):
            del access[self.headers["Authorization"].removeprefix("Bearer ")]
            return self.answer(200, {})
        if "/directory/room/#admins:" in path:
            return self.answer(200, {"room_id": "!admins"})
        if who not in db["admins"]:
            return self.answer(403, {"errcode": "M_FORBIDDEN"})
        if "/join/" in path:
            return self.answer(200, {})
        if "/send/m.room.message/" in path:
            number = f"${len(events)}"
            events.append({"type": "m.room.message", "event_id": number, "sender": f"@{who}:example.org", "content": body})
            for text, to in (("Failed to check for announcements", None), (admin_command(body["body"].removeprefix("!admin ")), number)):
                events.append({"type": "m.room.message", "event_id": f"${len(events)}", "sender": "@conduit:example.org",
                               "content": {"body": text, **({"m.relates_to": {"m.in_reply_to": {"event_id": to}}} if to else {})}})
            return self.answer(200, {"event_id": number})
        if "/messages" in path:
            return self.answer(200, {"chunk": events[::-1][:int(re.search(r"limit=(\d+)", path)[1])]})
        self.answer(404, {"errcode": "M_UNRECOGNIZED", "error": "not found :("})

    do_GET = do_POST = do_PUT = handle_any


load()
FIRST = secrets.token_hex(8)
if not db["users"]:
    print(f"register an account on \x1b[1;32mexample.org\x1b[0m using the registration token \x1b[1;32m{FIRST}\x1b[0m . Pick your own", flush=True)
http.server.ThreadingHTTPServer.allow_reuse_address = True
http.server.ThreadingHTTPServer(("127.0.0.1", PORT), Server).serve_forever()
