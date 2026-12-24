"""tests/test_panel_status.py — the panel must not say things that aren't so.

Each test failed before its fix. The panel is imported against a throwaway tree
and never launches a script; cloudflared is a small HTTP server that answers
`/ready` as cloudflared 2026.3.0 does.
"""
import functools
import hashlib
import importlib.util
import json
import os
import re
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
          "POCKET_STATE_DIR": str(STATE), "POCKET_LOG_DIR": str(LOGS), "POCKET_ENV": str(ENVFILE),
          "POCKET_HEALTH_FILE": str(_BASE / "health.json")}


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
PROBE, PROC_ALIVE = A._probe_http, A._proc_alive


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
    monkeypatch.setattr(A, "_port_open", lambda port: True, raising=False)
    monkeypatch.setattr(A, "run_script", lambda key, timeout=600: (0, "ok"))
    monkeypatch.setattr(A, "run_script_detached", lambda key: (True, "log"))
    return down


@functools.lru_cache(None)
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
        threading.Thread(target=self.http.serve_forever, args=(0.02,), daemon=True).start()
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


# ── a panic stop ─────────────────────────────────────────────────────────────

@pytest.fixture()
def panic(cloudflared, panel, monkeypatch):
    """What scripts/ops/panic-*.sh leave behind: the record, and nothing of what they stop."""
    def start(mode):
        (STATE / "panic").write_text(mode + "\n")
        cloudflared.stop()
        if mode == "soft":
            panel.add("cloudflared")
            return
        monkeypatch.setattr(A, "_proc_alive", lambda pat: (True, 1) if "app:app" in pat else (False, 0))
        monkeypatch.setattr(A, "_port_open", lambda port: port == A.BIND_PORT, raising=False)
        monkeypatch.setattr(A, "_probe_http", lambda p, timeout=5: {
            "code": 200 if p["path"] == "/login" else 0, "latency_ms": 1, "ok": p["path"] == "/login", "error": "refused"})
        (STATE / "matrix.degraded").write_text("service=matrix\n")        # left by an older version
    return start


@pytest.mark.parametrize("mode,meaning", [("soft", "Cloudflare Tunnel"), ("hard", "Everything except this panel")])
def test_the_dashboard_shows_a_panic_and_the_way_out(panic, mode, meaning):
    assert "panic is active" not in page("/")
    panic(mode)
    text = page("/")
    assert f"A {mode} panic is active" in text and meaning in text
    assert 'href="/confirm/end-panic"' in text and "scripts/start-stack.sh" in text


@pytest.mark.parametrize("mode", ["soft", "hard"])
def test_what_a_panic_stopped_is_not_a_failure(panic, mode):
    panic(mode)
    text = page("/")
    assert "Open problems" not in text and "keeps crashing" not in text
    assert not re.search(r'data-s="?(crash|down|bad)\b', text) and re.search(r'id="s-cloudflared" data-s="off"', text)
    assert "stopped by the panic" in text
    text = page("/problems")
    assert "not running" not in text and "probe failure" not in text and "endpoint probes failing" not in text
    text = page("/health")
    assert "health-err" not in text and "ALL GREEN" not in text and "PANIC STOP" in text


def test_a_failure_during_a_soft_panic_still_shows(panic, panel):
    panic("soft")
    panel.add("conduwuit")
    assert "matrix" in page("/problems") and "not running" in page("/problems")


def test_what_survives_a_panic_is_reported(panic, monkeypatch):
    panic("hard")
    monkeypatch.setattr(A, "_proc_alive", lambda pat: (True, 7) if "app:app" in pat or "caddy" in pat else (False, 0))
    assert "should have stopped" in page("/problems")
    assert not A.gather_health()["summary"]["all_green"]


def test_no_button_offers_what_a_panic_refuses(panic):
    panic("soft")
    text = page("/")
    assert 'value="restart-matrix"' in text and 'value="restart-cloudflared"' not in text
    panic("hard")
    assert 'value="restart-matrix"' not in page("/")


def test_an_app_that_never_ran_was_not_stopped_by_the_panic(panic, env):
    env("ENABLE_KAVITA=true", "ENABLE_MEMOS=true")
    started("memos")
    panic("hard")
    procs = {p["name"]: p for p in (page("/health") and A.gather_health()["procs"])}
    assert procs["memos"]["stopped"] and procs["kavita"]["pending"] and not procs["kavita"]["stopped"]


def test_the_panel_and_the_launcher_agree_on_what_a_panic_stops():
    """panic_stops in common.sh decides; the panel only repeats its rule."""
    text = (REPO_ROOT / "scripts/lib/common.sh").read_text(encoding="utf-8")
    assert 'soft) [ "$1" = "cloudflared" ]' in text and 'hard) [ "$1" != "adminweb" ]' in text
    for mode, stopped in (("soft", {"cloudflared"}), ("hard", {"cloudflared", "matrix", "memos"})):
        assert {n for n in ("cloudflared", "matrix", "memos", "adminweb") if A._stopped_by_panic(n, mode)} == stopped


# ── which apps are switched on ───────────────────────────────────────────────

@pytest.fixture()
def env():
    """Write .env and let the panel notice, as after a catalog install or an edit by hand."""
    def write(*lines):
        ENVFILE.write_text("\n".join(("DOMAIN=ci.example.org",) + lines) + "\n")
    yield write
    write()
    page("/")


def started(*names):
    for n in names:
        (STATE / f"{n}.cmd").write_text("sleep\n300\n")


def test_an_app_shows_up_without_a_panel_restart(env):
    assert "restart-wallabag" not in page("/")
    env("ENABLE_WALLABAG=true")
    started("wallabag")
    assert "restart-wallabag" in page("/") and "wallabag/php-fpm" in page("/health")
    env("ENABLE_WALLABAG=false")
    assert "restart-wallabag" not in page("/")


@pytest.mark.parametrize("line,on", [
    ("ENABLE_TRILIUM=true     # notes / wiki -> wiki.example.org", True),      # as in .env.example
    ('export ENABLE_TRILIUM="true"', True),
    ("ENABLE_TRILIUM=false    # was true", False),
    ("ENABLE_TRILIUM=true\nENABLE_TRILIUM=false", False),                      # bash takes the last one
    ("#ENABLE_TRILIUM=true", False),
])
def test_the_catalog_reads_env_like_the_scripts_do(env, line, on):
    env("ENABLE_APP_CATALOG=true", line)
    started("trilium")
    row = next(r for r in page("/catalog").split("<li ") if "ENABLE_TRILIUM" in r)
    assert ("pill ok" in row) is on


def test_the_launcher_does_not_freeze_the_flags():
    """An exported copy would be as old as the last run of the installer."""
    text = (REPO_ROOT / "scripts/steps/70-install-admin.sh").read_text(encoding="utf-8")
    launcher = text.split("<<LAUNCH", 1)[1].split("\nLAUNCH\n", 1)[0]
    assert "export DATA_DIR=" in launcher
    assert not [ln for ln in launcher.splitlines()
                if ln.startswith(("export ENABLE_", "export EXOBOT_UI", "export MCP_TRANSPORT"))]


def test_the_catalog_names_only_what_exists(env):
    env("ENABLE_APP_CATALOG=true")
    text = page("/catalog")
    assert "restart adminweb" not in text and "panel restart" not in text
    assert "<strong>web server</strong> (caddy) on the" in text
    assert 'value="restart-caddy"' in page("/") and 'aria-label="Restart Web server"' in page("/")


def test_an_app_that_is_still_installing_is_not_a_failure(env, panel):
    env("ENABLE_APP_CATALOG=true", "ENABLE_AUDIOBOOKSHELF=true")
    panel.add("audiobookshelf")
    assert "audiobookshelf" not in page("/problems") and "not started yet" in page("/health")
    assert "not started yet" in page("/catalog")
    started("audiobookshelf")
    assert "audiobookshelf" in page("/problems")


def test_an_address_caddy_does_not_know_is_not_healthy(monkeypatch):
    """Caddy answers an unknown host with an empty 200, which looked like a healthy app."""
    class Caddy(BaseHTTPRequestHandler):
        def do_GET(self):
            known = self.headers["Host"] == "music.ci.example.org"
            self.send_response(200)
            if not known:
                self.send_header("Server", "Caddy")
            self.send_header("Content-Length", "1" if known else "0")
            self.end_headers()
            self.wfile.write(b"." if known else b"")

        def version_string(self):
            return "Caddy"

        def send_response(self, code, message=None):
            self.send_response_only(code, message)

        def log_message(self, *a):
            pass
    server = HTTPServer(("127.0.0.1", 0), Caddy)
    threading.Thread(target=server.serve_forever, args=(0.02,), daemon=True).start()
    monkeypatch.setattr(A, "CADDY_PORT", str(server.server_port))
    probe = {"path": "/ping", "expect": 200, "scheme": "loopback"}
    try:
        assert PROBE({**probe, "host": "music.ci.example.org"})["ok"]
        r = PROBE({**probe, "host": "books.ci.example.org"})
        assert not r["ok"] and "caddy" in r["error"].lower()
    finally:
        server.shutdown()
        server.server_close()


# ── closing registration ─────────────────────────────────────────────────────

@pytest.fixture()
def scripts(monkeypatch, tmp_path):
    (tmp_path / "ops").mkdir()
    monkeypatch.setattr(A, "SCRIPTS", str(tmp_path))
    for spec in A.SCRIPTS_OK.values():
        f = tmp_path / spec["argv"][0]
        f.parent.mkdir(exist_ok=True)
        f.touch()
    return tmp_path / "ops/close-registration.sh"


def test_registration_can_be_closed_from_the_danger_page(scripts, monkeypatch):
    ran = []
    monkeypatch.setattr(A, "run_script", lambda key, timeout=600: (ran.append(key) or 0, "ok"))
    assert "/confirm/close-registration" in page("/danger")
    c = signed_in()
    assert "No new accounts" in page("/confirm/close-registration")
    page("/confirm/close-registration?stage=2")
    with c.session_transaction() as s:
        form = {"_csrf": s["csrf"], "phrase": "close registration", "yes": "yes", "password": PW}
    c.post("/confirm/close-registration", data={**form, "phrase": "close"})
    assert not ran
    assert c.post("/confirm/close-registration", data=form).status_code == 200
    assert ran == ["close-registration"]


def test_a_missing_script_is_not_offered(scripts):
    scripts.unlink()
    assert "/confirm/close-registration" not in page("/danger") and "/confirm/rotate-reg-token" in page("/danger")
    assert signed_in().get("/confirm/close-registration").status_code == 404


def test_a_running_adguard_is_shown_as_running(monkeypatch):
    """Its /control/status wants a sign-in (401), so the panel always called it down."""
    class AdGuard(BaseHTTPRequestHandler):
        def do_GET(self):
            self.send_response(200 if self.path == "/login.html" else 401)
            self.end_headers()

        def log_message(self, *a):
            pass
    server = HTTPServer(("127.0.0.1", 0), AdGuard)
    threading.Thread(target=server.serve_forever, args=(0.02,), daemon=True).start()
    monkeypatch.setattr(A, "CADDY_PORT", str(server.server_port))
    monkeypatch.setitem(A.ENABLE, "adguard", True)
    try:
        probe, = [p for p in A._build_http_probes() if p["service"] == "adguard"]
        assert PROBE(probe)["ok"]
    finally:
        server.shutdown()
        server.server_close()
