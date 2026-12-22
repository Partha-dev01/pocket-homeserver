"""tests/test_app_installers.py — the PHP apps, webmail, mail and vault installers.

The real installers run against a fake userland: `proot-distro login` runs the
command on this machine, with bind targets, /opt, /etc and /run moved into a
temporary directory. PHP, php-fpm and Caddy are stand-ins. The php-fpm one opens
whatever its pool file says, so the tests see what another app would see.
"""
import hashlib
import os
import re
import shutil
import signal
import socket
import stat
import subprocess
import time
import urllib.request
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
REAL_CADDY = shutil.which("caddy")
APPS = {  # installer, service, vhost, socket
    "freshrss": ("apps/freshrss.sh", "freshrss", "freshrss", "freshrss"),
    "wallabag": ("apps/wallabag.sh", "wallabag", "wallabag", "wallabag"),
    "webmail": ("steps/86-install-webmail.sh", "snappymail-fpm", "webmail", "snappymail"),
}

PROOT = r"""#!/usr/bin/env -S python3 -IS
import os, re, sys
root, args = os.environ["FAKE_ROOT"], sys.argv[1:]
cut = args.index("--")
binds = [args[i + 1].rsplit(":", 1) for i, a in enumerate(args[:cut]) if a == "--bind"]
def inside(text):
    for host, target in binds:
        text = text.replace(target, host)
    return re.sub(r"(?<![\w./-])/(opt|etc|run)/", root + r"/\1/", text)
with open(root + "/argv.log", "a") as f:
    f.write(repr(args) + "\n")
cmd = ["-c" if a == "-lc" else inside(a) for a in args[cut + 1:]]   # no login profile: faster
if cmd[0] == "bash" and cmd[1].endswith(".sh"):      # a launcher that an installer wrote
    cmd = ["bash", "-c", inside(open(cmd[1]).read())]
os.execvp(cmd[0], cmd)
"""
FPM = r"""#!/usr/bin/env -S python3 -IS
import os, re, signal, socket, sys
conf = open(sys.argv[sys.argv.index("-y") + 1]).read()
get = lambda k: (re.search(r"^%s = (.*)$" % re.escape(k), conf, re.M) or [None, None])[1]
where = get("listen")
if where.startswith("/"):
    where = os.environ["FAKE_ROOT"] + where
    if os.path.exists(where): os.unlink(where)
    os.umask(0o777 ^ int(get("listen.mode") or "660", 8))
    s = socket.socket(socket.AF_UNIX); s.bind(where)
else:
    host, port = where.rsplit(":", 1)
    s = socket.socket(); s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1); s.bind((host, int(port)))
s.listen(); signal.pause()
"""
# `php -r CODE SOCKET` is the readiness probe; the rest of the PHP work is not under test.
PHP = r"""#!/usr/bin/env -S python3 -IS
import socket, sys
if len(sys.argv) > 3 and sys.argv[3].endswith(".sock"):
    s = socket.socket(socket.AF_UNIX); s.connect(sys.argv[3])
print("ok")
"""


class Phone:
    def __init__(self, tmp):
        self.home, self.root, self.data = tmp / "home", tmp / "u", tmp / "data"
        self.repo, self.state = tmp / "repo", tmp / "state"
        for d in (self.home, self.root / "opt", self.root / "run", self.root / "etc/caddy/apps",
                  self.data / "binaries", self.state, tmp / "bin", self.repo / "config"):
            d.mkdir(parents=True)
        subprocess.run(["cp", "-r", str(REPO_ROOT / "scripts"), str(self.repo / "scripts")], check=True)
        for name, text in {"proot-distro": PROOT, "php-fpm8.4": FPM, "php": PHP, "caddy": "#!/bin/sh\n"}.items():
            (tmp / "bin" / name).write_text(text)
            (tmp / "bin" / name).chmod(0o755)
        self._preinstalled()
        envf = tmp / "env"
        envf.write_text(f"DOMAIN=my.example.org\nDATA_DIR={self.data}\nADMIN_PASSWORD=pw-of-the-admin\n"
                        "ENABLE_EMAIL=true\nFRESHRSS_VERSION=1\nWALLABAG_VERSION=1\nSNAPPYMAIL_VERSION=1\n"
                        f"WALLABAG_SHA256={self.wallabag_sha}\n")
        self.env = {**os.environ, "HOME": str(self.home), "POCKET_ENV": str(envf), "FAKE_ROOT": str(self.root),
                    "POCKET_STATE_DIR": str(self.state), "POCKET_LOG_DIR": str(tmp / "logs"),
                    "PATH": f"{tmp / 'bin'}:{os.environ['PATH']}"}

    def _preinstalled(self):
        """What earlier steps of the installers would have downloaded."""
        opt = self.root / "opt"
        for f, text in {"freshrss/constants.php": "define('FRESHRSS_VERSION', '1');", "freshrss/p/index.php": "",
                        "wallabag/.pocket-installed-version": "1\n", "wallabag/web/app.php": "",
                        "wallabag/bin/console": "", "snappymail/snappymail/v/1/include.php": "",
                        "snappymail/index.php": ""}.items():
            (opt / f).parent.mkdir(parents=True, exist_ok=True)
            (opt / f).write_text(text)
        (opt / "wallabag/bin/console").chmod(0o755)
        tar = self.data / "binaries/wallabag-1.tar.gz"
        tar.write_bytes(b"x")
        self.wallabag_sha = hashlib.sha256(b"x").hexdigest()
        ini = self.data / "snappymail/_data_/_default_/configs/application.ini"
        ini.parent.mkdir(parents=True)
        ini.write_text("")
        for step in ("freshrss-apt", "wallabag-apt", "webmail-apt"):
            (self.state / f"{step}.done").write_text("")

    def bash(self, code):
        return subprocess.run(["bash", "-c", '. "$1/scripts/lib/common.sh"; load_env; ' + code, "_", str(self.repo)],
                              env=self.env, capture_output=True, text=True, timeout=60)

    def install(self, script):
        r = subprocess.run(["bash", str(self.repo / "scripts" / script)], env=self.env,
                           stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=60)
        assert r.returncode == 0, r.stdout[-1500:] + r.stderr[-1500:]
        return r.stdout + r.stderr

    def start_caddy(self):
        self.bash('supervise caddy -- sleep 300')
        return self.pid("caddy")

    def pid(self, service):
        for _ in range(100):
            f = self.state / f"{service}.pid"
            if f.exists() and f.read_text().strip():
                return int(f.read_text())
            time.sleep(0.05)
        raise AssertionError(f"{service} never started")

    def vhost(self, name):
        return (self.root / f"etc/caddy/apps/{name}.caddy").read_text()

    def argv(self):
        return (self.root / "argv.log").read_text()


@pytest.fixture
def phone(tmp_path):
    p = Phone(tmp_path)
    yield p
    for f in p.state.glob("*.pid"):
        try:
            os.killpg(int(f.read_text()), signal.SIGKILL)
        except (OSError, ValueError):
            pass


@pytest.fixture(params=APPS)
def app(request):
    return APPS[request.param]


def test_php_is_only_reachable_by_the_termux_user(phone, app):
    script, service, vhost, name = app
    phone.install(script)
    sock = phone.root / f"run/pocket/{name}.sock"
    assert stat.S_ISSOCK(sock.stat().st_mode) and stat.S_IMODE(sock.stat().st_mode) == 0o600
    assert stat.S_IMODE(sock.parent.stat().st_mode) == 0o700
    s = socket.socket(socket.AF_UNIX)
    s.connect(str(sock))
    s.close()
    dial = re.findall(r"^\s*php_fastcgi (\S+)", phone.vhost(vhost), re.M)
    assert dial == [f"unix//run/pocket/{name}.sock"]
    assert not (phone.state / "caddy.pid").exists()      # start-stack.sh starts it, after the last app


def test_the_socket_path_fits_behind_the_rootfs_path(app):
    termux = "/data/data/com.termux/files/usr/var/lib/proot-distro/containers/debian/rootfs"
    assert len(f"{termux}/run/pocket/{app[3]}.sock") < 108


def test_a_rerun_on_a_running_stack_goes_live(phone, app):
    script, service, _, _ = app
    caddy = phone.start_caddy()
    phone.bash(f'supervise {service} -- sleep 300')      # stands for the version from before
    before = phone.pid(service)
    phone.install(script)
    assert phone.pid(service) != before
    assert phone.pid("caddy") != caddy
    assert "sleep" not in (phone.state / f"{service}.cmd").read_text()


# ── vault: whose address the login limit counts ──────────────────────────────

VAULT = r"""#!/usr/bin/env python3
import http.server, os, sys
if "--version" in sys.argv: sys.exit("vaultwarden 1")
class H(http.server.BaseHTTPRequestHandler):
    def do_GET(self):
        body = ",".join(self.headers.get_all("X-Real-IP", [])).encode()
        self.send_response(200); self.send_header("Content-Length", str(len(body))); self.end_headers()
        self.wfile.write(body)
    def log_message(self, *a): pass
http.server.ThreadingHTTPServer(("127.0.0.1", int(os.environ["VAULTWARDEN_PORT"])), H).serve_forever()
"""


def free_port():
    with socket.create_server(("127.0.0.1", 0)) as s:
        return s.getsockname()[1]


@pytest.fixture
def vault(phone):
    opt = phone.root / "opt/vaultwarden"
    (opt / "web-vault").mkdir(parents=True)
    (opt / "web-vault/version.json").write_text("{}")
    (opt / "vaultwarden").write_text(VAULT)
    (opt / "vaultwarden").chmod(0o755)
    phone.vault, phone.edge = free_port(), free_port()
    phone.env.update(VAULTWARDEN_BIN_SHA256=hashlib.sha256(VAULT.encode()).hexdigest(),
                     VAULTWARDEN_PORT=str(phone.vault), CADDY_PORT=str(phone.edge))
    return phone


def test_vault_rerun_puts_the_new_vhost_live(vault):
    before = vault.start_caddy()
    vault.install("apps/vaultwarden.sh")
    assert vault.pid("caddy") != before
    assert re.search(r"reverse_proxy 127\.0\.0\.1:\d+ \{\s*header_up X-Real-IP \{client_ip\}\s*\}",
                     vault.vhost("vaultwarden"))


def test_a_visitor_cannot_choose_the_address_the_vault_sees(vault, tmp_path):
    if not REAL_CADDY:
        pytest.skip("caddy not installed")
    vault.install("apps/vaultwarden.sh")
    options = re.search(r"^\{.*?^\}", (REPO_ROOT / "config/Caddyfile.tmpl").read_text(encoding="utf-8"), re.M | re.S)
    (tmp_path / "Caddyfile").write_text(options[0] + "\n" + vault.vhost("vaultwarden"))
    caddy = subprocess.Popen([REAL_CADDY, "run", "--config", str(tmp_path / "Caddyfile"), "--adapter", "caddyfile"],
                             stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    try:
        for _ in range(100):
            with socket.socket() as s:
                if s.connect_ex(("127.0.0.1", vault.edge)) == 0:
                    break
            time.sleep(0.05)
        r = urllib.request.Request(f"http://127.0.0.1:{vault.edge}/", headers={
            "Host": "vault.my.example.org", "Cf-Connecting-IP": "203.0.113.9", "X-Real-IP": "192.0.2.1"})
        assert urllib.request.urlopen(r, timeout=5).read() == b"203.0.113.9"
    finally:
        caddy.kill()
