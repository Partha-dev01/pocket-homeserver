"""tests/test_memos_signup.py — a new Memos must not be open to its first visitor.

The real memos.sh runs against a stand-in for the Memos API. Its answers were
compared with Memos 0.29.0, 0.31.0 and 26.11.3: the paths moved from /api/v1 to
/api in 26.x, the behaviour is the same.
"""
import hashlib
import io
import json
import socket
import tarfile
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer

import pytest

from fake_userland import Userland

PASSWORD = "it's a \"test\" $HOME \\ `x`"


class Memos(HTTPServer):
    allow_reuse_address = True

    def __init__(self, port, api):
        super().__init__(("127.0.0.1", port), Handler)
        self.api, self.users, self.closed, self.ignore_setting = api, {}, False, False


class Handler(BaseHTTPRequestHandler):
    def reply(self, code, body):
        self.send_response(code)
        self.end_headers()
        self.wfile.write(json.dumps(body).encode())

    def do(self):
        m, path = self.server, self.path.split("?")[0]
        body = json.loads(self.rfile.read(int(self.headers.get("Content-Length") or 0)) or "{}")
        if path == "/":
            return self.reply(200, {})
        if not path.startswith(m.api + "/"):
            return self.reply(410 if path.startswith("/api/v1/") else 404, {"message": "not here"})
        call = self.command + path[len(m.api):]
        if call == "GET/instance/profile":
            return self.reply(200, {"version": "test"})
        if call == "POST/users":
            if m.users and m.closed:
                return self.reply(403, {"code": 7, "message": "user registration is not allowed"})
            if "_" in body["username"]:
                return self.reply(400, {"code": 3, "message": "invalid username: " + body["username"]})
            role = "USER" if m.users else "ADMIN"
            if "validateOnly=true" not in self.path:
                m.users[body["username"]] = (body["password"], role)
            return self.reply(200, {"username": body["username"], "role": role})
        if call == "POST/auth/signin":
            login = body["passwordCredentials"]
            good = m.users.get(login["username"], ("",))[0] == login["password"]
            return self.reply(200, {"accessToken": "tok"}) if good else self.reply(401, {})
        if call == "PATCH/instance/settings/GENERAL" and self.headers["Authorization"] == "Bearer tok":
            m.closed = body["generalSetting"]["disallowUserRegistration"] and not m.ignore_setting
            return self.reply(200, body)
        return self.reply(404, {})

    do_GET = do_POST = do_PATCH = do

    def log_message(self, *args):
        pass


def make_box(tmp_path, version="0.31.0"):
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as t:
        data = f"#!/bin/sh\n[ \"$1\" = version ] && echo {version}\n".encode()
        info = tarfile.TarInfo("memos")
        info.size, info.mode = len(data), 0o755
        t.addfile(info, io.BytesIO(data))
    sha = hashlib.sha256(buf.getvalue()).hexdigest()
    quoted = PASSWORD.replace("'", "'\\''")
    u = Userland(tmp_path, f'MEMOS_VER="${{MEMOS_VER:-{version}}}"\nMEMOS_SHA256="${{MEMOS_SHA256:-{sha}}}"\n',
                 f"ENABLE_MEMOS=true\nADMIN_USER=owner\nADMIN_PASSWORD='{quoted}'\n")
    (u.data / "binaries").mkdir()
    (u.data / f"binaries/memos_{version}_linux_arm64.tar.gz").write_bytes(buf.getvalue())
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        u.env["MEMOS_PORT"] = str(s.getsockname()[1])
    u.log_argv_of("python3", "curl")
    return u


@pytest.fixture(params=["/api/v1", "/api"])
def box(tmp_path, request):
    u = make_box(tmp_path)
    u.memos = Memos(int(u.env["MEMOS_PORT"]), request.param)
    threading.Thread(target=u.memos.serve_forever, daemon=True).start()
    yield u
    u.memos.shutdown()
    u.memos.server_close()
    u.stop_all()


def test_a_new_install_gets_an_admin_and_no_sign_up(box):
    r = box.run("apps/memos.sh")
    assert r.returncode == 0, r.stderr
    assert box.memos.users == {"owner": (PASSWORD, "ADMIN")} and box.memos.closed
    assert "sign-up is closed" in r.stderr
    assert PASSWORD not in box.argv.read_text() and PASSWORD not in r.stderr
    assert r.stderr.index("1. Cloudflare Access") < r.stderr.index("2. Public hostname")
    again = box.run("apps/memos.sh")
    assert again.returncode == 0 and "sign-up is closed" in again.stderr and len(box.memos.users) == 1


def test_an_existing_install_is_left_alone_but_reported(box):
    box.memos.users["somebody"] = ("their own password", "ADMIN")
    r = box.run("apps/memos.sh")
    assert r.returncode == 0 and "SIGN-UP IS OPEN" in r.stderr
    assert not box.memos.closed and list(box.memos.users) == ["somebody"]


def test_it_does_not_claim_success_when_it_failed(box):
    box.memos.ignore_setting = True
    r = box.run("apps/memos.sh")
    assert r.returncode == 0 and "NOT SAFE TO PUBLISH YET" in r.stderr and "sign-up is closed" not in r.stderr


def test_a_name_memos_does_not_accept(box):
    box.dotenv("ENABLE_MEMOS=true\nADMIN_USER=the_owner\nADMIN_PASSWORD=long-enough-pw\n")
    r = box.run("apps/memos.sh")
    assert "invalid username: the_owner" in r.stderr and "NOT SAFE TO PUBLISH YET" in r.stderr


@pytest.mark.parametrize("version,tag", [("0.31.0", "v0.31.0"), ("26.11.3", "26.11.3")])
def test_the_download_address_follows_the_tag_names(tmp_path, version, tag):
    u = make_box(tmp_path, version)
    for f in (u.data / "binaries").iterdir():
        f.unlink()
    u.stub("curl", '#!/bin/sh\necho "$*" >> "$FAKE_ARGV"\nexit 22\n')
    assert u.run("apps/memos.sh").returncode != 0
    assert f"/releases/download/{tag}/memos_{version}_linux_arm64.tar.gz" in u.argv.read_text()
