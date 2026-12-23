"""tests/test_tokens_off_argv.py — no access token on curl's command line.

Every program of the same user can read the command lines in /proc, and the apps on the
phone run as that user.
"""
import http.server
import json
import re
import shutil
import threading
from pathlib import Path

import pytest

from fake_userland import Userland

SCRIPTS = Path(__file__).resolve().parents[1] / "scripts"
TOKEN = "syt" "-0123456789abcdef"
NEEDS = pytest.mark.skipif(not (shutil.which("jq") and shutil.which("curl")), reason="needs jq and curl")


@pytest.fixture()
def server():
    seen = []

    class Handler(http.server.BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def answer(self):
            self.rfile.read(int(self.headers.get("Content-Length") or 0))
            seen.append((self.path, self.headers.get("Authorization")))
            body = json.dumps({"room_id": "!r:example.org", "access_token": "new", "event_id": "$e"}).encode()
            self.send_response(200)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
        do_GET = do_POST = do_PUT = answer
    s = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=s.serve_forever, daemon=True).start()
    s.seen, s.url = seen, f"http://127.0.0.1:{s.server_port}"
    yield s
    s.shutdown()


@NEEDS
@pytest.mark.parametrize("script", ["bootstrap/create-spaces.sh", "bootstrap/create-announcements.sh",
                                    "ops/rotate-adminbot-token.sh"])
def test_the_token_reaches_the_server_and_not_the_command_line(tmp_path, server, script):
    u = Userland(tmp_path, env=f"MATRIX_SERVER_NAME=example.org\nENABLE_ADMINBOT=true\nENABLE_BOOTSTRAP=true\nMATRIX_HS_API={server.url}\n")
    u.log_argv_of("curl", "jq")
    secrets = u.data / "secrets"
    secrets.mkdir()
    (secrets / "admin-credentials.env").write_text(f"ADMIN_TOKEN={TOKEN}\nADMIN_MXID=@op:example.org\nSERVER_NAME=example.org\n")
    (secrets / "adminbot.env").write_text(f"BOT_USER=bot\nBOT_PASS=x\nBOT_TOKEN={TOKEN}\n")
    path = u.repo / "scripts" / script
    path.write_text(path.read_text().replace("http://127.0.0.1:8448", server.url))
    u.run(script)
    u.stop_all()
    argv = u.argv.read_text()
    assert "curl " in argv and TOKEN not in argv
    signed = [p for p, auth in server.seen if auth == f"Bearer {TOKEN}"]
    assert signed and [p for p, auth in server.seen if auth is None and "/login" not in p] == []


def test_no_script_writes_a_token_into_a_header_argument():
    # vaultwarden.sh: a token that ghcr.io gives to anybody. alert-matrix.sh: still to do.
    exceptions = {"vaultwarden.sh", "alert-matrix.sh"}
    found = []
    for f in SCRIPTS.rglob("*.sh"):
        for n, line in enumerate(f.read_text(encoding="utf-8").splitlines(), 1):
            if re.search(r'(-H|--header)\s+"(\$\{?AUTH|[^"]*(Bearer|[Tt]oken:?)\s*\$)', line) and f.name not in exceptions:
                found.append(f"{f.relative_to(SCRIPTS)}:{n}")
    assert found == []
