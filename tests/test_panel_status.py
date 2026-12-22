"""tests/test_panel_status.py — the panel must not say things that aren't so.

Each test failed before its fix. The panel is imported against a throwaway tree
and never launches a script; cloudflared is a small HTTP server that answers
`/ready` as cloudflared 2026.3.0 does.
"""
import hashlib
import importlib.util
import json
import os
import socket
import sys
import tempfile
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

import pytest

pytest.importorskip("flask")
REPO_ROOT = Path(__file__).resolve().parents[1]
PW = "correct horse"

_BASE = Path(tempfile.mkdtemp(prefix="panel-status."))
STATE, LOGS, ENVFILE = _BASE / "state", _BASE / "logs", _BASE / "env"
for _d in (STATE, LOGS, _BASE / "data/secrets"):
    _d.mkdir(parents=True)
ENVFILE.write_text("DOMAIN=ci.example.org\n")
_salt = os.urandom(16)
(_BASE / "data/secrets/adminweb-password.hash").write_text(
    _salt.hex() + ":" + hashlib.scrypt(PW.encode(), salt=_salt, n=2 ** 14, r=8, p=1, dklen=32).hex())
_SEAMS = {"DATA_DIR": str(_BASE / "data"), "POCKET_ROOT": str(REPO_ROOT), "DOMAIN": "ci.example.org",
          "POCKET_STATE_DIR": str(STATE), "POCKET_LOG_DIR": str(LOGS), "POCKET_ENV": str(ENVFILE)}


def _import_app():
    keep = {k: v for k, v in os.environ.items() if not k.startswith("ENABLE_")}
    saved = dict(os.environ)
    os.environ.clear()
    os.environ.update({**keep, **_SEAMS})
    try:
        spec = importlib.util.spec_from_file_location("admin_app_status", REPO_ROOT / "admin/app.py")
        mod = importlib.util.module_from_spec(spec)
        sys.modules["admin_app_status"] = mod
        spec.loader.exec_module(mod)
        return mod
    finally:
        os.environ.clear()
        os.environ.update(saved)


A = _import_app()


@pytest.fixture(autouse=True)
def panel(monkeypatch):
    """A clean tree in which every process is up and every page answers, unless a test says otherwise."""
    for d in (STATE, LOGS):
        for f in d.iterdir():
            f.unlink()
    down = set()
    monkeypatch.setattr(A, "_proc_alive", lambda pat: (False, 0) if any(n in pat for n in down) else (True, 4242))
    monkeypatch.setattr(A, "_probe_http",
                        lambda p, timeout=5: {"code": p["expect"], "latency_ms": 1, "ok": True, "error": ""})
    monkeypatch.setattr(A, "run_script", lambda key, timeout=600: (0, "ok"))
    monkeypatch.setattr(A, "run_script_detached", lambda key: (True, "log"))
    return down


def signed_in():
    c = A.app.test_client()
    c.get("/login")
    with c.session_transaction() as s:
        csrf = s["csrf"]
    assert c.post("/login", data={"_csrf": csrf, "password": PW}).status_code == 302
    return c


def page(path):
    r = signed_in().get(path)
    assert r.status_code == 200
    return r.get_data(as_text=True)


def service(name):
    return next(s for s in A.gather_stats()["services"] if s["name"] == name)


# ── the tunnel ───────────────────────────────────────────────────────────────

class Cloudflared:
    def __init__(self):
        self.connections = 4
        outer = self

        class Ready(BaseHTTPRequestHandler):
            def do_GET(self):
                n = outer.connections
                body = json.dumps({"status": 200 if n else 503, "readyConnections": n, "connectorId": "x"}).encode()
                self.send_response(200 if n and self.path == "/ready" else 503)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *a):
                pass
        self.http = HTTPServer(("127.0.0.1", 0), Ready)
        threading.Thread(target=self.http.serve_forever, daemon=True).start()
        with socket.socket() as s:                 # a port from an earlier run, now closed
            s.bind(("127.0.0.1", 0))
            old = s.getsockname()[1]
        (LOGS / "cloudflared.log").write_text(
            f"2026-12-20T07:52:45Z INF Starting metrics server on 127.0.0.1:{old}/metrics\n"
            "2026-12-20T07:52:46Z INF Registered tunnel connection connIndex=0 location=ams01 protocol=http2\n"
            f"2026-12-22T07:52:45Z INF Starting metrics server on 127.0.0.1:{self.http.server_port}/metrics\n"
            "2026-12-22T07:52:46Z INF Registered tunnel connection connIndex=0 location=ams01 protocol=http2\n")

    def stop(self):
        self.http.shutdown()
        self.http.server_close()


@pytest.fixture()
def cloudflared(monkeypatch):
    monkeypatch.setattr(A, "TUNNEL_METRICS_PORTS", (), raising=False)     # this machine's own ones
    c = Cloudflared()
    yield c
    c.stop()


def test_tunnel_is_up_while_it_has_a_connection(cloudflared):
    assert service("cloudflared")["up"]
    cloudflared.connections = 1
    assert service("cloudflared")["up"]


def test_tunnel_is_down_after_its_last_connection_is_lost(cloudflared):
    cloudflared.connections = 0
    s = service("cloudflared")
    assert not s["up"] and "not connected" in s["note"]
    assert not A.gather_health()["summary"]["all_green"]
    assert "cloudflared" in page("/problems")


def test_tunnel_is_down_when_its_process_is_gone(cloudflared, panel):
    cloudflared.stop()
    panel.add("cloudflared")
    s = service("cloudflared")
    assert not s["up"] and s["note"] == "not running"


def test_a_tunnel_that_does_not_answer_is_not_called_up(cloudflared):
    cloudflared.stop()
    assert not service("cloudflared")["up"]


def test_nothing_claims_to_have_tested_the_public_address(cloudflared):
    for path in ("/", "/health", "/confirm/end-panic"):
        text = page(path)
        assert "reachable from the internet" not in text and "publicly reachable" not in text
