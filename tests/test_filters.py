"""tests/test_filters.py — the two optional filters in front of the chat server."""
import gzip
import http.server
import json
import os
import socket
import subprocess
import sys
import threading
import time
import urllib.request
from pathlib import Path

import pytest

FILTERS = Path(__file__).resolve().parents[1] / "scripts/filters"
SVG = b'<svg xmlns="http://www.w3.org/2000/svg"><script>alert(1)</script></svg>'


class Homeserver(http.server.BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def answer(self, body, ctype, **headers):
        self.send_response(200)
        for k, v in {"Content-Type": ctype, "Content-Length": len(body), **headers}.items():
            self.send_header(k.replace("_", "-"), str(v))
        self.end_headers()
        self.wfile.write(body)

    def do_POST(self):
        self.rfile.read(int(self.headers["Content-Length"]))
        body = json.dumps({"results": [{"user_id": "@hidden:example.org"}, {"user_id": "@bob:example.org"}]}).encode()
        if "gzip" in self.headers.get("Accept-Encoding", ""):
            self.answer(gzip.compress(body), "application/json", Content_Encoding="gzip")
        else:
            self.answer(body, "application/json")

    def do_GET(self):
        self.answer(SVG if "svg" in self.path else b"\x89PNG\r\n\x1a\n....", "application/octet-stream")


@pytest.fixture()
def start(tmp_path):
    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Homeserver)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    procs = []

    def run(name, var):
        with socket.socket() as s:
            s.bind(("127.0.0.1", 0))
            port = s.getsockname()[1]
        (tmp_path / "private.txt").write_text("@hidden:example.org\n")
        env = {**os.environ, var: str(port), "MATRIX_LOOPBACK": f"http://127.0.0.1:{server.server_port}",
               "PRIVATE_USERS_FILE": str(tmp_path / "private.txt"), "POCKET_LOG_DIR": str(tmp_path)}
        procs.append(subprocess.Popen([sys.executable, str(FILTERS / name)], env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL))
        for _ in range(200):
            try:
                urllib.request.urlopen(f"http://127.0.0.1:{port}/healthz", timeout=2).read()
                return f"http://127.0.0.1:{port}"
            except OSError:
                time.sleep(0.05)
        pytest.fail(f"{name} does not answer")

    yield run
    for p in procs:
        p.kill()
        p.wait()
    server.shutdown()


@pytest.mark.parametrize("headers", [{}, {"Accept-Encoding": "gzip, br"}], ids=["plain", "browser"])
def test_a_private_user_is_not_found(start, headers):
    """Every browser accepts gzip, and a compressed answer went through unfiltered."""
    url = start("user-filter.py", "USER_FILTER_PORT") + "/_matrix/client/v3/user_directory/search"
    req = urllib.request.Request(url, b'{"search_term":"h"}', {"Content-Type": "application/json", **headers})
    with urllib.request.urlopen(req, timeout=10) as r:
        body = r.read()
        if r.headers.get("Content-Encoding") == "gzip":
            body = gzip.decompress(body)
    assert [u["user_id"] for u in json.loads(body)["results"]] == ["@bob:example.org"]


def test_an_upload_is_not_turned_into_a_page_with_scripts(start):
    """The address is Element's own, where a script could read the session."""
    base = start("media-filter.py", "MEDIA_FILTER_PORT") + "/_matrix/media/v3/download/example.org/"
    with urllib.request.urlopen(base + "svg", timeout=10) as r:
        assert r.headers["Content-Type"] == "application/octet-stream"
    with urllib.request.urlopen(base + "png", timeout=10) as r:
        assert r.headers["Content-Type"] == "image/png"
