"""tests/test_second_source.py — the publisher of a program can be away.

On 2026-12-24 the site that publishes the chat server answered 403 to everybody. An install
and an update ended with "download failed" and an address, without a word on what now. The
chat server has a second source for such a day. The checksum decides for both.
"""
import hashlib
import http.server
import os
import re
import subprocess
import threading
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
GOOD = b"the program" * 100
SHA = hashlib.sha256(GOOD).hexdigest()


@pytest.fixture()
def web():
    """/good is the file, /page a page that says 200, /away 403. Remembers what was asked for."""
    asked = []

    class Handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            asked.append(self.path)
            code, body = {"/good": (200, GOOD), "/page": (200, b"<h1>Back soon</h1>")}.get(self.path, (403, b""))
            self.send_response(code)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *a):
            pass

    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{server.server_port}", asked
    server.shutdown()


@pytest.fixture()
def fetch(tmp_path, web):
    base, asked = web
    (tmp_path / "env").write_text(f"DATA_DIR={tmp_path}/data\n")
    env = {**os.environ, "POCKET_ENV": str(tmp_path / "env"), "POCKET_STATE_DIR": str(tmp_path / "state")}
    dest = tmp_path / "cache/program"

    def run(*sources):
        first, *second = [base + s for s in sources]
        r = subprocess.run(["bash", "-c", f'. "{REPO_ROOT}/scripts/lib/common.sh"; load_env; fetch_verified "$@"; echo GOES ON', "_",
                            first, str(dest), SHA, *second], env=env, stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=60)
        r.out = r.stdout + r.stderr
        return r
    run.dest, run.asked, run.base = dest, asked, base
    return run


@pytest.mark.parametrize("first", ["/away", "/page"])
def test_the_second_source_helps_out(fetch, first):
    r = fetch(first, "/good")
    assert r.returncode == 0 and "GOES ON" in r.out, r.out
    assert fetch.dest.read_bytes() == GOOD
    assert fetch.asked[-1] == "/good"


def test_a_publisher_that_answers_is_the_only_one_asked(fetch):
    r = fetch("/good", "/page")
    assert r.returncode == 0, r.out
    assert fetch.asked == ["/good"]


@pytest.mark.parametrize("sources", [("/away", "/page"), ("/page", "/page"), ("/page",)])
def test_another_file_is_never_used(fetch, sources):
    r = fetch(*sources)
    assert r.returncode != 0 and "GOES ON" not in r.out, r.out
    assert "sha256 MISMATCH" in r.out
    assert list(fetch.dest.parent.iterdir()) == []


@pytest.mark.parametrize("sources", [("/away",), ("/away", "/away2")])
def test_nobody_answers(fetch, sources):
    r = fetch(*sources)
    assert r.returncode != 0 and "GOES ON" not in r.out, r.out
    for s in sources:
        assert fetch.base + s in r.out
    assert "run it again later" in r.out.lower()
    assert list(fetch.dest.parent.iterdir()) == []


def test_the_chat_server_has_a_second_source_for_exactly_this_version():
    """A new version needs a new copy there, so the version is in the name of the file."""
    step = (REPO_ROOT / "scripts/steps/40-install-matrix.sh").read_text()
    second = re.search(r'^CW_URL2="\$\{CW_URL2-(.+)\}"$', step, re.M).group(1)
    assert second.startswith("https://github.com/Partha-dev01/pocket-homeserver/releases/download/") and "${CW_VER}" in second
    assert 'fetch_verified "${CW_URL}" "${CW_LOCAL}" "${CW_SHA256}" "${CW_URL2}"' in step
