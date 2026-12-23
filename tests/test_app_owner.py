"""tests/test_app_owner.py — an app has its owner before it has a public address.

Navidrome makes whoever opens it first the administrator. The real installer runs
against a stand-in for its first-account request, written from the source of 0.65.0
and compared with the real program. Another app is one more class in APPS.
"""
import hashlib
import json
import socket
import sqlite3
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs

import pytest

from fake_userland import Userland
from test_app_installs import tarball

PASSWORD = "it's a \"test\" $HOME \\ `x` ü&=+%"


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
    name, service, port, data = "navidrome", "navidrome", "NAVIDROME_PORT", "navidrome.db"
    claims = "POST /auth/createAdmin"
    tables = ("CREATE TABLE user (user_name TEXT, is_admin BOOL)", "INSERT INTO user VALUES ('stranger\x1b[2J', 1), ('guest', 0)")

    def answer(self, call, raw):
        if call == "GET /ping":
            return 200, "."
        body = json.loads(raw or "{}")
        if call == self.claims:
            if self.owner:
                return 403, {"error": "Cannot create another first admin"}
            self.claim(body["username"], body["password"])
            return 200, {"isAdmin": True, "token": "t"}
        if call == "POST /auth/login":
            good = (body["username"], body["password"]) == self.owner
            return (200, {"isAdmin": True, "token": "t"}) if good else (401, {"error": "Invalid username or password"})
        return 404, ""

    @staticmethod
    def prepare(u):
        data = tarball({"navidrome": "#!/bin/sh\necho 9.9.9\n"})
        (u.data / "binaries/navidrome_9.9.9_linux_arm64.tar.gz").write_bytes(data)
        u.env.update(NAVIDROME_VER="9.9.9", NAVIDROME_SHA256=hashlib.sha256(data).hexdigest())


APPS = [Navidrome]


def write_env(u, pw=PASSWORD):
    quoted = pw.replace("'", "'\\''")
    u.dotenv(f"ADMIN_USER=owner\nADMIN_PASSWORD='{quoted}'\n")


@pytest.fixture(params=APPS, ids=lambda a: a.name)
def box(tmp_path, request):
    u = Userland(tmp_path)
    write_env(u)
    (u.data / "binaries").mkdir()
    request.param.prepare(u)
    u.vhost = u.root / f"etc/caddy/apps/{request.param.name}.caddy"
    u.app = request.param(u.vhost)
    port = str(u.app.server_address[1])
    u.env[u.app.port] = port
    u.stub("ss", f"#!/bin/sh\necho 'LISTEN 0 1 127.0.0.1:{port} 0.0.0.0:*'\n")
    u.log_argv_of("python3", "curl")
    threading.Thread(target=u.app.serve_forever, daemon=True).start()
    u.install = lambda: u.run(f"apps/{u.app.name}.sh")
    u.dir = u.home / ".pocket" / u.app.name
    yield u
    u.app.shutdown()
    u.app.server_close()
    u.stop_all()


def make_database(u):
    f = u.dir / u.app.data
    f.parent.mkdir(parents=True, exist_ok=True)
    db = sqlite3.connect(f)
    for line in u.app.tables:
        db.execute(line)
    db.commit()
    db.close()


def no_secret(u, r):
    logs = "".join(f.read_text() for f in u.logs.glob("*"))
    for text in (r.stdout, r.stderr, u.argv.read_text(), logs):
        assert PASSWORD not in text and json.dumps(PASSWORD)[1:-1] not in text


def test_the_owner_is_there_before_the_address(box):
    r = box.install()
    assert r.returncode == 0, r.stderr
    assert box.app.owner == ("owner", PASSWORD) and box.app.public is False
    assert box.vhost.exists()
    no_secret(box, r)


def test_a_second_run_changes_nothing(box):
    box.install()
    write_env(box, "another password")
    r = box.install()
    assert r.returncode == 0, r.stderr
    assert box.app.owner == ("owner", PASSWORD) and box.vhost.exists()


def test_an_app_with_an_owner_is_left_alone_and_its_administrators_are_named(box):
    make_database(box)
    box.app.owner = ("stranger", "their own password")
    r = box.install()
    assert r.returncode == 0, r.stderr
    assert box.app.owner == ("stranger", "their own password") and box.vhost.exists()
    assert not [c for c in box.app.asked if c.startswith("POST")]
    assert "first visitor" in r.stderr and "\x1b" not in r.stderr
    assert "'stranger\\x1b[2J'" in r.stderr and "guest" not in r.stderr


def test_an_app_with_an_owner_keeps_its_address_while_it_starts_slowly(box):
    """An update can convert the database for minutes. update.sh would take a failure for a broken version."""
    make_database(box)
    box.app.shutdown()
    box.app.server_close()
    box.stub("seq", "#!/bin/sh\necho 1\n")                # one try instead of minutes
    r = box.install()
    assert r.returncode == 0 and box.vhost.exists()
    assert "not yet answering" in r.stderr


def published(u):
    u.vhost.parent.mkdir(parents=True, exist_ok=True)
    u.vhost.write_text("from v1.1.0")
    u.lib("supervise caddy -- proot-distro login debian -- caddy run")
    return (u.state / "caddy.pid").read_text()


def refused(u, r, caddy):
    assert r.returncode != 0
    assert not u.vhost.exists() and "no owner" in r.stderr
    assert (u.state / "caddy.pid").read_text() != caddy     # the running one still had the address


def test_no_address_if_the_server_says_yes_and_has_no_owner(box):
    caddy = published(box)
    box.app.broken = True
    r = box.install()
    refused(box, r, caddy)
    no_secret(box, r)


def test_no_address_if_the_app_does_not_answer(box):
    caddy = published(box)
    box.app.shutdown()
    box.app.server_close()
    box.stub("seq", "#!/bin/sh\necho 1\n")
    refused(box, box.install(), caddy)


def test_an_answer_that_repeats_the_password_is_not_shown(box):
    box.app.answer = lambda call, raw, real=box.app.answer: real(call, raw) if call.startswith("GET") else (500, f"no: {PASSWORD} {raw}")
    r = box.install()
    assert r.returncode != 0 and "500" in r.stderr and not box.vhost.exists()
    no_secret(box, r)
