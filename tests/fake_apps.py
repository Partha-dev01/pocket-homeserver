"""tests/fake_apps.py: stand-ins for apps that give the first visitor an account.

Only the requests around the first account, written from the source of the pinned
versions and compared with the real programs (plan/batch-2/pins-scripts/apptest/owner.sh).
"""
import json
import re
import sqlite3
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs


class App(ThreadingHTTPServer):
    """One account at most. `broken`: says yes and does nothing."""
    allow_reuse_address = True

    def __init__(self, vhost):
        super().__init__(("127.0.0.1", 0), Handler)
        self.vhost, self.owner, self.asked, self.public, self.broken = vhost, None, [], None, False

    def claim(self, name, password):
        self.public = self.vhost.exists()
        if not self.broken:
            self.owner = (name, password)


class Handler(BaseHTTPRequestHandler):
    def do(self):
        raw = self.rfile.read(int(self.headers.get("Content-Length") or 0)).decode()
        self.server.asked.append(f"{self.command} {self.path}")
        code, body, *where = self.server.answer(f"{self.command} {self.path}", raw)
        data = body.encode() if isinstance(body, str) else json.dumps(body).encode()
        self.send_response(code)
        if where:
            self.send_header("Location", where[0])
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    do_GET = do_POST = do

    def log_message(self, *args):
        pass


class Navidrome(App):
    name, port, database = "navidrome", "NAVIDROME_PORT", "navidrome.db"
    tables = ("CREATE TABLE user (user_name TEXT, is_admin BOOL)", "INSERT INTO user VALUES ('stranger\x1b[2J', 1), ('guest', 0)")
    unfit = []

    def answer(self, call, raw):
        if call == "GET /ping":
            return 200, "."
        body = json.loads(raw or "{}")
        if call == "POST /auth/createAdmin":
            if self.owner:
                return 403, {"error": "Cannot create another first admin"}
            self.claim(body["username"], body["password"])
            return 200, {"isAdmin": True, "token": "t"}
        if call == "POST /auth/login":
            good = (body["username"], body["password"]) == self.owner
            return (200, {"isAdmin": True, "token": "t"}) if good else (401, {"error": "Invalid username or password"})
        return 404, ""


class Kavita(App):
    name, port, database = "kavita", "KAVITA_PORT", "kavita.db"
    tables = ("CREATE TABLE AspNetUsers (Id INTEGER, UserName TEXT)", "INSERT INTO AspNetUsers VALUES (1, 'stranger\x1b[2J'), (2, 'guest')",
              "CREATE TABLE AspNetRoles (Id INTEGER, Name TEXT)", "INSERT INTO AspNetRoles VALUES (1, 'Admin'), (2, 'Pleb')",
              "CREATE TABLE AspNetUserRoles (UserId INTEGER, RoleId INTEGER)", "INSERT INTO AspNetUserRoles VALUES (1, 1), (1, 2), (2, 2)")
    unfit = [("my name", "long-enough-pw", "ADMIN_USER"), ("owner", "short", "ADMIN_PASSWORD"), ("owner", "x" * 257, "ADMIN_PASSWORD")]

    def answer(self, call, raw):
        if call == "GET /api/health":
            return 200, "Ok"
        if call == "GET /api/Admin/exists":
            return 200, self.owner is not None
        body = json.loads(raw or "{}")
        if call == "POST /api/Account/register":
            if self.owner:
                return 400, "denied"
            if not re.fullmatch(r"[a-zA-Z0-9\-._@+/]+", body["username"]):
                return 400, [{"status": 400, "message": "invalid-username"}]
            if not 6 <= len(body["password"]) <= 256:
                return 400, {"errors": {"Password": ["length"]}}
            self.claim(body["username"], body["password"])
            return 200, {"username": body["username"], "token": "t", "roles": ["Admin", "Login"]}
        if call == "POST /api/Account/login":
            good = (body["username"], body["password"]) == self.owner
            return (200, {"username": body["username"], "token": "t"}) if good else (401, "Your credentials are not correct")
        return 404, ""


class Audiobookshelf(App):
    name, port, database = "audiobookshelf", "AUDIOBOOKSHELF_PORT", "config/absdatabase.sqlite"
    tables = ("CREATE TABLE users (username TEXT, pash TEXT, type TEXT)",
              "INSERT INTO users VALUES ('stranger\x1b[2J', '$2a$08$x', 'root'), ('guest', '$2a$08$y', 'user')")
    unfit = [("owner", " starts-with-a-blank", "ADMIN_PASSWORD")]
    signed_in = 0

    def answer(self, call, raw):
        if call == "GET /healthcheck":
            return 200, "OK"
        if call == "GET /status":
            return 200, {"app": "audiobookshelf", "isInit": self.owner is not None}
        if call == "POST /logout":
            self.signed_in -= 1
            return 200, {"redirect_url": None}
        body = json.loads(raw or "{}")
        if call == "POST /init":
            if self.owner:
                return 500, "Internal Server Error"
            self.claim(body["newRoot"]["username"], body["newRoot"]["password"])
            return 200, "OK"
        if call == "POST /login":
            if (body["username"], body["password"]) != self.owner:
                return 401, "Unauthorized"
            self.signed_in += 1
            return 200, {"user": {"username": body["username"], "type": "root", "refreshToken": "r"}}
        return 404, ""


class Trilium(App):
    """No names, only a password. Before that it wants a document."""
    name, port, database = "trilium", "TRILIUM_PORT", "document.db"
    tables = ("CREATE TABLE options (name TEXT, value TEXT)", "INSERT INTO options VALUES ('initialized', 'true'), ('passwordVerificationHash', 'x')")
    unfit = [("owner", "abc", "ADMIN_PASSWORD"), ("owner", "ends-with-a-blank ", "ADMIN_PASSWORD")]
    document = starting_over = False

    def answer(self, call, raw):
        form = {k: v[0] for k, v in parse_qs(raw).items()}
        if call == "GET /":
            return 200, "<html>"
        if call == "GET /api/setup/status":
            return 200, {"isInitialized": not self.starting_over and (self.document or self.owner is not None), "hasExistingData": self.starting_over}
        if call == "POST /api/setup/new-document":
            if (self.document or self.owner) and not self.starting_over:
                return 401, "App already initialized."
            self.starting_over = False                      # and the notes from before are gone
            self.document = True
            return 204, ""
        if call == "GET /set-password":
            return 302, "", "login" if self.owner else "."
        if call == "POST /set-password" and self.document:
            if not self.owner:
                if form["password1"] != form["password2"] or len(form["password1"].strip()) < 4:
                    return 400, {"message": "no"}
                self.claim("owner", form["password1"].strip())
            return 302, "", "login"
        if call == "POST /login":
            return (302, "", ".") if self.owner and form.get("password") == self.owner[1] else (401, {"success": False})
        return 404, ""


def make_database(u, app):
    """The app was set up long ago, by somebody called "stranger"."""
    f = u.home / ".pocket" / app.name / app.database
    if f.exists():
        return
    f.parent.mkdir(parents=True, exist_ok=True)
    db = sqlite3.connect(f)
    for line in app.tables:
        db.execute(line)
    db.commit()
    db.close()
