"""tests/test_sticker_backend.py — who may write sticker packs, and with what.

The real backend runs as a subprocess on a loopback port, in front of a fake
homeserver that records every path it is asked for.
"""
import contextlib
import hashlib
import hmac
import http.client
import json
import os
import socket
import struct
import subprocess
import sys
import threading
import time
import zlib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
SECRET = "url-signing-key"
ALICE = "@alice:example.org"
ORIGIN = "https://stickers.my.example.org"


def png(width, height, rows=None):
    """A PNG whose header claims width x height; the pixel data may be shorter."""
    def chunk(kind, data):
        return struct.pack(">I", len(data)) + kind + data + struct.pack(">I", zlib.crc32(kind + data))
    line = b"\0" + b"\0" * ((width + 7) // 8)
    raw = zlib.compress(line * (height if rows is None else rows))
    return (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", width, height, 1, 0, 0, 0, 0))
            + chunk(b"IDAT", raw) + chunk(b"IEND", b""))


class FakeHomeserver(BaseHTTPRequestHandler):
    def _send(self, body, ctype="application/json"):
        self.send_response(200)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        self.server.paths.append(self.path)
        self._send(self.server.media)

    def do_POST(self):
        self.rfile.read(int(self.headers["Content-Length"]))
        self.server.uploads += 1
        self._send(json.dumps({"content_uri": f"mxc://example.org/up{self.server.uploads}"}).encode())

    def log_message(self, *args):
        pass


class Backend:
    def __init__(self, tmp, **extra):
        self.packs = tmp / "packs"
        self.packs.mkdir(exist_ok=True)
        self.hs = ThreadingHTTPServer(("127.0.0.1", 0), FakeHomeserver)
        self.hs.paths, self.hs.uploads, self.hs.media = [], 0, png(8, 8)
        threading.Thread(target=self.hs.serve_forever, args=(0.02,), daemon=True).start()
        with socket.socket() as s:
            s.bind(("127.0.0.1", 0))
            self.port = s.getsockname()[1]
        env = {k: v for k, v in os.environ.items() if not k.startswith(("STICKER_", "GIPHY_"))}
        env.update(STICKER_SERVICE_TOKEN="svc", STICKER_PACKS_DIR=str(self.packs), STICKER_URL_SECRET=SECRET,
                   MATRIX_SERVER_NAME="example.org", STICKER_WIDGET_ORIGIN=ORIGIN, GIPHY_API_KEY="",
                   STICKER_BIND_PORT=str(self.port), HS_LOCAL=f"http://127.0.0.1:{self.hs.server_port}")
        env.update(extra)
        self.log = open(tmp / "backend.log", "w+")
        self.proc = subprocess.Popen([sys.executable, str(REPO_ROOT / "scripts/sticker/sticker-backend.py")],
                                     env=env, stdout=self.log, stderr=self.log)
        end = time.time() + 10
        while time.time() < end:
            with contextlib.suppress(OSError):
                if self.call("GET", "/api/health")[0] == 200:
                    return
            time.sleep(0.05)
        raise AssertionError("backend did not start")

    def close(self):
        self.proc.kill()
        self.proc.wait()
        self.log.close()
        self.hs.shutdown()
        self.hs.server_close()

    def call(self, method, path, body=None, headers=None, timeout=10):
        c = http.client.HTTPConnection("127.0.0.1", self.port, timeout=timeout)
        try:
            c.request(method, path, body=body, headers=headers or {})
            r = c.getresponse()
            data = r.read()
            return r.status, json.loads(data) if data else {}
        finally:
            c.close()

    def post(self, path, payload, **headers):
        return self.call("POST", path, json.dumps(payload).encode(),
                         {"Content-Type": "application/json", **headers})

    def add(self, user=None, mxc="mxc://example.org/abc123", **extra):
        headers = {"Origin": extra.pop("origin")} if "origin" in extra else {}
        return self.post("/api/import-mxc", {"user_id": user or signed(ALICE), "mxc": mxc, **extra}, **headers)

    def upload(self, data, user=None, **fields):
        fields = {"user_id": user or signed(ALICE), "body": "hello", **fields}
        parts = [f'--B\r\nContent-Disposition: form-data; name="{k}"\r\n\r\n{v}\r\n'.encode()
                 for k, v in fields.items()]
        parts.append(b'--B\r\nContent-Disposition: form-data; name="file"; filename="a.png"\r\n'
                     b"Content-Type: image/png\r\nContent-Transfer-Encoding: binary\r\n\r\n" + data + b"\r\n--B--\r\n")
        return self.call("POST", "/api/upload-sticker", b"".join(parts),
                         {"Content-Type": "multipart/form-data; boundary=B"})

    def files(self):
        return {str(p.relative_to(self.packs)) for p in self.packs.rglob("*") if p.is_file()}


def signed(mxid):
    return f"{mxid}|{hmac.new(SECRET.encode(), mxid.encode(), hashlib.sha256).hexdigest()}"


@pytest.fixture()
def start(tmp_path):
    running = []

    def go(**extra):
        running.append(Backend(tmp_path, **extra))
        return running[-1]
    yield go
    for b in running:
        b.close()


# ── Identity ────────────────────────────────────────────────────────────────
@pytest.mark.parametrize("mode", [None, "", "enforced", "enforce"])
def test_only_a_signed_identity_may_write(start, mode):
    b = start(**({} if mode is None else {"STICKER_IDENTITY_MODE": mode}))
    assert b.add(user=ALICE)[0] == 403
    assert b.add(user=f"{ALICE}|{'0' * 64}")[0] == 403
    assert b.call("GET", "/api/user-packs?user=@alice:example.org")[0] == 403
    assert b.files() == set()
    assert b.add()[0] == 200
    assert "users/@alice:example.org/mobile-imports.json" in b.files()


@pytest.mark.parametrize("mode", ["log", "enforce"])
@pytest.mark.parametrize("mxid", ["@alice:evil.example", "@alice:example.org.evil.example", "@alice:example.org:1"])
def test_a_user_of_another_server_is_refused(start, mode, mxid):
    b = start(STICKER_IDENTITY_MODE=mode)
    assert b.add(user=signed(mxid))[0] == 403
    assert b.add(user=mxid)[0] == 403
    assert b.files() == set()


def test_log_mode_still_accepts_unsigned_members(start):
    assert start(STICKER_IDENTITY_MODE="log").add(user=ALICE)[0] == 200


@pytest.mark.parametrize("origin", ["https://evil.example", "null", "https://my.example.org"])
def test_another_site_cannot_write(start, origin):
    b = start()
    assert b.add(origin=origin)[0] == 403
    assert b.files() == set()


def test_the_widget_itself_can_write(start):
    assert start().add(origin=ORIGIN)[0] == 200


def test_giphy_search_is_rate_limited_per_visitor(start):
    # No request leaves the machine: the proxy address refuses connections.
    b = start(GIPHY_API_KEY="k", HTTPS_PROXY="http://127.0.0.1:9", https_proxy="http://127.0.0.1:9")

    def search(ip):
        return b.call("GET", "/api/giphy-search?q=cat", headers={"X-Real-IP": ip})[0]
    codes = [search("198.51.100.7") for _ in range(80)]
    assert codes[0] == 502 and codes[-1] == 429
    assert search("198.51.100.8") == 502
    assert [search(f"2001:db8:1:2::{i:x}") for i in range(80)][-1] == 429


def test_signed_widget_url_is_accepted(start):
    b = start()
    out = subprocess.run([sys.executable, str(REPO_ROOT / "scripts/sticker/sticker-backend.py"), "--widget-url", ALICE],
                         env={**os.environ, "STICKER_URL_SECRET": SECRET, "MATRIX_SERVER_NAME": "example.org",
                              "STICKER_WIDGET_ORIGIN": ORIGIN}, capture_output=True, text=True, timeout=20)
    assert out.returncode == 0, out.stderr
    url = out.stdout.strip()
    assert url.startswith(ORIGIN + "/?")
    value = dict(p.split("=", 1) for p in url.split("?", 1)[1].split("&"))["matrix_user_id"]
    assert b.call("GET", f"/api/user-packs?user={value}")[0] == 200


# ── Input ───────────────────────────────────────────────────────────────────
@pytest.mark.parametrize("media_id", ["../../outside", "real/../../../versions", "..", "real#/x", "real?x=1", "", "x" * 256, "a\nz"])
def test_a_crafted_media_id_goes_nowhere(start, media_id):
    b = start()
    code = b.add(mxc=f"mxc://example.org/{media_id}")[0]
    assert not (b.packs.parent / "outside").exists(), "wrote outside the packs folder"
    assert code == 400
    assert b.hs.paths == [] and b.files() == set()


@pytest.mark.parametrize("path", ["/api/import-mxc", "/api/delete-sticker", "/api/giphy-pick"])
def test_body_size_is_limited(start, path):
    b = start(GIPHY_API_KEY="k")
    big = json.dumps({"user_id": signed(ALICE), "pad": "x" * 200_000}).encode()
    assert b.call("POST", path, big)[0] == 400
    for length in ("-1", "x", "99999999999"):
        # The connection stays open: a backend that reads until EOF never answers.
        assert b.call("POST", path, headers={"Content-Length": length}, timeout=3)[0] == 400


@pytest.mark.parametrize("payload", [[], "x", {"user_id": ["a"]}, {"user_id": signed(ALICE), "mxc": {}},
                                     {"user_id": signed(ALICE), "mxc": "mxc://example.org/abc", "w": "wide", "size": {}}])
def test_wrong_json_types_get_an_answer(start, payload):
    assert start().post("/api/import-mxc", payload)[0] in (200, 400, 403)


def test_pack_name_index_is_reserved(start):
    b = start()
    assert b.upload(png(8, 8), pack_id="Index")[0] == 400
    assert b.add(pack_id="index")[0] == 400
    assert b.upload(png(8, 8))[0] == 200
    index = json.loads((b.packs / "users/@alice:example.org/index.json").read_text())
    assert index["packs"] == ["my-stickers.json"]


def test_only_images_are_stored(start):
    b = start()
    assert b.upload(b"<html><script>alert(1)</script>")[0] == 415
    b.hs.media = b"<html><script>alert(1)</script>"
    assert b.add()[0] == 415
    b.hs.media = png(8, 8) + b"x" * (5 * 1024 * 1024)
    assert b.add()[0] == 415
    assert b.files() == set() and b.hs.uploads == 0


def test_an_image_with_too_many_pixels_is_refused(start):
    pytest.importorskip("PIL")
    b = start()
    bomb = png(12000, 12000)          # 144 megapixels in under 30 KB
    assert len(bomb) < 30_000
    assert b.upload(bomb)[0] == 415
    b.hs.media = bomb
    assert b.add()[0] == 415
    assert b.files() == set()
    assert b.upload(png(4000, 3000))[0] == 200


# ── Packs ───────────────────────────────────────────────────────────────────
def test_parallel_uploads_lose_nothing(start):
    b = start()
    users = [f"@u{i}:example.org" for i in range(24)]
    codes = []
    threads = [threading.Thread(target=lambda u=u: codes.append(b.add(user=signed(u))[0])) for u in users]
    [t.start() for t in threads]
    [t.join() for t in threads]
    assert codes == [200] * len(users)
    listed = json.loads((b.packs / "index.json").read_text())["packs"]
    assert sorted(listed) == sorted(f"users/{u}/mobile-imports.json" for u in users)


def test_deleting_the_last_sticker_removes_the_pack(start):
    """The picker breaks for everybody on a listed pack that is empty or missing."""
    b = start()
    b.add()
    b.add(mxc="mxc://example.org/second")
    assert b.post("/api/delete-sticker", {"user_id": signed(ALICE), "sticker_id": "abc123"})[1]["removed"] == 1
    assert json.loads((b.packs / "index.json").read_text())["packs"] != []
    b.post("/api/delete-sticker", {"user_id": signed(ALICE), "sticker_id": "second"})
    assert json.loads((b.packs / "index.json").read_text())["packs"] == []
    assert json.loads((b.packs / "users/@alice:example.org/index.json").read_text())["packs"] == []


def test_importer_bot_delete_also_updates_the_shared_index(start, monkeypatch):
    import importlib.util
    b = start()
    b.add()
    for k, v in {"STICKER_BOT_TOKEN": "t", "STICKER_BOT_MXID": "@bot:example.org", "STICKER_URL_SECRET": SECRET,
                 "STICKER_PACKS_DIR": str(b.packs), "STICKER_BACKEND_URL": f"http://127.0.0.1:{b.port}"}.items():
        monkeypatch.setenv(k, v)
    spec = importlib.util.spec_from_file_location("importer_delete", REPO_ROOT / "scripts/sticker/importer-bot.py")
    bot = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(bot)
    monkeypatch.setattr(bot, "post_text", lambda *a, **k: None)
    bot.handle_image("!r", ALICE, {"content": {"url": "mxc://example.org/fromdm"}})      # signed, so enforce accepts it
    assert len(bot.list_user_packs(ALICE)[0]["stickers"]) == 2
    assert bot.delete_user_pack(ALICE, "mobile-imports")
    assert json.loads((b.packs / "index.json").read_text())["packs"] == []
