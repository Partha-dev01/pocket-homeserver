"""The chat address, as the internet sees it: the real Caddyfile template in a real Caddy.

The homeserver lists published rooms with their names and topics to anybody who asks
without signing in, and has no setting against it. The web server has to refuse that.
"""
import http.server
import shutil
import socket
import subprocess
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path

import pytest

CADDY = shutil.which("caddy")
TEMPLATE = Path(__file__).resolve().parents[1] / "config" / "Caddyfile.tmpl"
pytestmark = pytest.mark.skipif(not CADDY, reason="caddy not installed")
SIGNED_IN = {"Authorization": "Bearer abc"}


def free_port():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


@pytest.fixture(scope="module")
def chat(tmp_path_factory):
    """ask(path, headers, method) -> status, and what reached the homeserver"""
    reached = []

    class Homeserver(http.server.BaseHTTPRequestHandler):
        def answer(self):
            reached.append(self.path)
            self.send_response(200)
            self.end_headers()
        do_GET = do_POST = do_OPTIONS = answer

        def log_message(self, *_):
            pass

    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Homeserver)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    tmp, port = tmp_path_factory.mktemp("caddy"), free_port()
    text = TEMPLATE.read_text()
    for old, new in (("${DOMAIN}", "example.org"), ("${MATRIX_SERVER_NAME}", "example.org"),
                     ("${CADDY_PORT}", str(port)), ("${CADDY_BIND}", "127.0.0.1"),
                     ("127.0.0.1:8448", f"127.0.0.1:{server.server_port}"),
                     ("/var/log/pocket", str(tmp)), ("/etc/caddy/apps", str(tmp / "apps"))):
        text = text.replace(old, new)
    (tmp / "Caddyfile").write_text(text)
    log = open(tmp / "log", "w")
    caddy = subprocess.Popen([CADDY, "run", "--adapter", "caddyfile", "--config", str(tmp / "Caddyfile")],
                             stdout=log, stderr=log, env={"HOME": str(tmp), "PATH": "/usr/bin:/bin"})

    def ask(path, headers=None, method="GET"):
        reached.clear()
        request = urllib.request.Request(f"http://127.0.0.1:{port}{path}", method=method,
                                         headers={"Host": "chat.example.org", **(headers or {})})
        try:
            with urllib.request.urlopen(request, timeout=5) as r:
                status = r.status
        except urllib.error.HTTPError as e:
            status = e.code
        return status, list(reached)

    for _ in range(100):
        try:
            ask("/_matrix/client/versions")
            break
        except OSError:
            time.sleep(0.1)
    else:
        pytest.fail((tmp / "log").read_text()[-2000:])
    yield ask
    caddy.terminate()
    caddy.wait(10)
    server.shutdown()


@pytest.mark.parametrize("path", [
    "/_matrix/client/v3/publicRooms",
    "/_matrix/client/v3/publicRooms?limit=5",
    "/_matrix/client/r0/publicRooms",
    "/_matrix/client/v3/public%52ooms",
    "/_matrix/client/v3/publicRooms/",
    "/_matrix/client/v1/room_summary/!abc",
    "/_matrix/client/v1/rooms/!abc/summary",
    "/_matrix/client/unstable/im.nheko.summary/summary/!abc",
    "/_matrix/client/unstable/im.nheko.summary/rooms/!abc/summary",
])
def test_rooms_are_not_listed_for_strangers(chat, path):
    assert chat(path) == (401, [])
    assert chat(path, SIGNED_IN) == (200, [path])


def test_everything_a_client_needs_before_it_signs_in_still_works(chat):
    for method, path in (("GET", "/_matrix/client/versions"), ("GET", "/_matrix/client/v3/login"),
                         ("POST", "/_matrix/client/v3/login"), ("POST", "/_matrix/client/v3/register"),
                         ("OPTIONS", "/_matrix/client/v3/publicRooms")):     # a browser asks this without the token
        assert chat(path, method=method) == (200, [path])


def test_discovery(chat):
    assert chat("/.well-known/matrix/client") == (200, [])
    assert chat("/.well-known/matrix/server") == (200, [])
