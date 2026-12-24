"""tests/test_exposure_check.py — which addresses are open to everybody?

A small web server stands in for the internet: it answers by host name.
"""
import http.client
import http.server
import importlib.util
import json
import re
import socket
import subprocess
import threading

import pytest

from fake_userland import REPO_ROOT, Userland

spec = importlib.util.spec_from_file_location("exposure_check", REPO_ROOT / "scripts/ops/exposure-check.py")
check = importlib.util.module_from_spec(spec)
spec.loader.exec_module(check)

ACCESS = "https://team.cloudflareaccess.com/cdn-cgi/access/login/tools.example.org?kid=1"
PAGE = "<html><div id=app></div></html>"
FORM = "<form><input name=p type='password'></form>"


@pytest.fixture()
def internet(monkeypatch, tmp_path):
    """internet[host] = {path: (status, headers, page)}. Other hosts don't exist."""
    sites = {}

    class Handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            status, headers, page = sites[self.headers["Host"].split(":")[0]].get(self.path, (404, {}, ""))
            self.send_response(status)
            for name, value in headers.items():
                self.send_header(name, value)
            self.end_headers()
            self.wfile.write(page.encode())

        def log_message(self, *args):
            pass

    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()

    def connect(host):
        if host not in sites:
            raise socket.gaierror(-2, "Name or service not known")
        conn = http.client.HTTPConnection(host, timeout=5)
        conn.sock = socket.create_connection(server.server_address)
        return conn

    monkeypatch.setattr(check, "connect", connect)
    monkeypatch.setenv("POCKET_HEALTH_FILE", str(tmp_path / "health.json"))
    yield sites
    server.shutdown()
    server.server_close()


@pytest.fixture()
def caddy(tmp_path):
    (tmp_path / "apps").mkdir()
    (tmp_path / "Caddyfile").write_text("{\n\tadmin off\n}\n# http://old.example.org:8443 {\nhttp://chat.example.org:8443 {\n\tbind 127.0.0.1\n}\n")

    def add(app, *hosts):
        (tmp_path / "apps" / f"{app}.caddy").write_text(f"# {app}\n" + ", ".join(f"http://{h}:8443" for h in hosts) + " {\n\tbind 127.0.0.1\n}\n")
    add.dir = str(tmp_path)
    add.state = tmp_path / "health.json"
    return add


def results(caddy):
    return {host: a["result"] for host, a in json.loads(caddy.state.read_text())["exposure"]["addresses"].items()}


def test_who_answers_what(internet, caddy, capsys):
    cases = {
        "searxng": ("search", {"/": (200, {}, PAGE)}, "open"),
        "ittools": ("tools", {"/": (302, {"Location": ACCESS}, "")}, "access"),
        "gatus": ("status", {"/": (302, {"Location": "/authgw/login?next=/"}, ""), "/authgw/login?next=/": (200, {}, FORM)}, "gateway"),
        "exobot-ui": ("ai", {"/": (403, {"cf-mitigated": "challenge"}, "")}, "no answer"),
        "dufs": ("files", {"/": (401, {"WWW-Authenticate": "Basic"}, "")}, "login"),
        "freshrss": ("rss", {"/": (302, {"Location": "/i/"}, ""), "/i/": (200, {}, FORM)}, "login"),
        "linkding": ("links", {"/": (302, {"Location": "/login/?next=/x"}, ""), "/login/?next=/x": (200, {}, PAGE)}, "login"),
        "memos": ("notes", {"/": (200, {}, PAGE)}, "app"),
        "forgejo": ("git", {"/": (502, {}, "")}, "no answer"),
        "radicale": ("dav", {"/": (403, {}, "")}, "refused"),
        "landing": ("www", {"/": (200, {}, PAGE)}, "public"),
        "byo-nas": ("nas", {"/": (200, {}, PAGE)}, "unsure"),
        "wallabag": ("read", {"/": (302, {"Location": "/"}, "")}, "no answer"),
    }
    internet["chat.example.org"] = {"/": (200, {}, PAGE)}
    for app, (name, answers, _) in cases.items():
        caddy(app, f"{name}.example.org")
        internet[f"{name}.example.org"] = answers
    caddy("vikunja", "tasks.example.org")                                       # not in the DNS
    caddy("sites", "*.example.org")
    assert check.main([caddy.dir]) == 1
    expected = {f"{name}.example.org": result for name, _, result in cases.values()}
    assert results(caddy) == {**expected, "chat.example.org": "public", "tasks.example.org": "no answer"}
    out = capsys.readouterr().out
    assert "search.example.org (searxng): OPEN" in out and "in front of search.example.org:" in out
    assert "*.example.org (sites): meant for everybody" in out and "old.example.org" not in out


def test_the_first_page_of_a_tool_can_hold_a_password_field(internet, caddy):
    """IT-Tools has password tools. That is no sign-in."""
    caddy("ittools", "tools.example.org")
    internet["tools.example.org"] = {"/": (200, {}, FORM)}
    assert check.main([caddy.dir]) == 1


def test_once_a_day_and_not_while_offline(internet, caddy, capfd):
    caddy("ittools", "tools.example.org")
    check.main([caddy.dir, "--if-due"])
    assert not caddy.state.exists()                                             # offline: try again next time
    internet["tools.example.org"] = {"/": (200, {}, PAGE)}
    assert check.main([caddy.dir, "--if-due"]) == 1
    assert results(caddy)["tools.example.org"] == "open"
    internet["tools.example.org"] = {"/": (302, {"Location": ACCESS}, "")}
    check.main([caddy.dir, "--if-due"])
    assert results(caddy)["tools.example.org"] == "open"                        # asked less than a day ago
    check.main([caddy.dir])
    assert results(caddy)["tools.example.org"] == "access"


def test_every_app_with_an_address_is_known():
    """A new app must say whether it has a login of its own."""
    used = set()
    for f in (REPO_ROOT / "scripts").rglob("*.sh"):
        used |= set(re.findall(r"(?:/etc/caddy/apps/|^\s*install_vhost )([a-z-]+)(?:\.caddy| <<)", f.read_text(encoding="utf-8"), re.M))
    assert used == (check.NO_LOGIN | check.OWN_LOGIN | check.PUBLIC) - {"chat"}


def test_an_open_app_is_an_alert(tmp_path):
    phone = Userland(tmp_path)
    phone.dotenv("ENABLE_ALERTS=true\nALERT_SKIP='service tunnel disk backup'\nPOCKET_ALERT_CMD='echo \"$POCKET_ALERT_TEXT\" >> \"$HOME/sent\"'\n")
    health = phone.home / ".pocket/health/health.json"
    health.parent.mkdir(parents=True)

    def round_with(result):
        health.write_text(json.dumps({**(json.loads(health.read_text()) if health.exists() else {}),
                                      "exposure": {"time": "2999-01-01T00:00:00Z", "addresses": {"tools.example.org": {"app": "ittools", "result": result}}}}))
        assert phone.run("ops/alerts.sh", "check").returncode == 0
        return (phone.home / "sent").read_text().splitlines() if (phone.home / "sent").exists() else []

    assert round_with("open") == ["Open to everybody on the internet, without a sign-in: tools.example.org."]
    assert len(round_with("no answer")) == 1
    assert round_with("access")[1:] == ["No longer open to everybody: tools.example.org."]


def test_the_command_without_any_address(tmp_path):
    r = Userland(tmp_path).run("ops/exposure-check.sh")
    assert r.returncode == 0 and "found no address" in r.stdout
    assert subprocess.run(["python3", str(REPO_ROOT / "scripts/ops/exposure-check.py")], capture_output=True).returncode == 1
