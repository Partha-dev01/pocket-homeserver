"""tests/test_app_installers.py — the PHP apps, webmail, mail and vault installers.

The real installers run against a fake userland: `proot-distro login` runs the
command on this machine, with bind targets, /opt, /etc and /run moved into a
temporary directory. PHP, php-fpm and Caddy are stand-ins. The php-fpm one opens
whatever its pool file says, so the tests see what another app would see.
"""
import hashlib
import os
import re
import signal
import socket
import stat
import subprocess
import time
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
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
