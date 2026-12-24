"""tests/test_app_installers.py — the PHP apps, webmail, mail and vault installers.

The real installers run against a fake userland: `proot-distro login` runs the
command on this machine, with bind targets, /opt, /etc and /run moved into a
temporary directory. PHP, php-fpm and Caddy are stand-ins. The php-fpm one opens
whatever its pool file says, so the tests see what another app would see.
"""
import hashlib
import io
import json
import os
import re
import shutil
import signal
import socket
import stat
import subprocess
import tarfile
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
    return re.sub(r"(?<![\w./-])/(opt|etc|run)(?=[/\s])", root + r"/\1", text)
with open(root + "/argv.log", "a") as f:
    f.write(repr(args) + "\n")
os.environ["FAKE_STATE"] = dict(b[::-1] for b in binds).get("/opt/maddy/state", root + "/opt/maddy/state")
cmd = ["-c" if a == "-lc" else inside(a) for a in args[cut + 1:]]   # no login profile: faster
if cmd[0] == "bash" and cmd[1].endswith(".sh"):      # a launcher that an installer wrote
    cmd = ["bash", "-c", inside(open(cmd[1]).read())]
os.execvp(cmd[0], cmd)
"""
# Like the real one it leaves its process group and renames itself.
FPM = r"""#!/usr/bin/env -S python3 -IS
import os, re, signal, socket, sys
path = sys.argv[-1]
if not sys.argv[0].startswith("-"):
    code = open(sys.argv[0]).read()
    title = "php-fpm: master process (%s)" % path.replace(os.environ["FAKE_ROOT"], "")
    os.execv(sys.executable, [title, "-c", code.replace("sys.argv[0]", "'-'"), path])
os.setsid()
conf = open(path).read()
get = lambda k: (re.search(r"^%s = (.*)$" % re.escape(k), conf, re.M) or [None, None])[1]
where = get("listen")
if where.startswith("/"):
    os.chdir(os.environ["FAKE_ROOT"] + os.path.dirname(where))      # the full path can be too long for a socket
    where = os.path.basename(where)
    if os.path.exists(where): os.unlink(where)
    os.umask(0o777 ^ int(get("listen.mode") or "660", 8))
    s = socket.socket(socket.AF_UNIX); s.bind(where)
else:
    host, port = where.rsplit(":", 1)
    s = socket.socket(); s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1); s.bind((host, int(port)))
s.listen(); signal.pause()
"""
# `php -r CODE SOCKET` is the readiness probe; the rest of the PHP work is not under test. It
# prints nothing, like any command that has nothing to say, and that is not a failure.
PHP = r"""#!/usr/bin/env -S python3 -IS
import json, os, socket, sys
open(os.environ["FAKE_ROOT"] + "/php.log", "a").write(json.dumps(sys.argv[1:]) + "\n")
if len(sys.argv) > 3 and sys.argv[3].endswith(".sock"):
    os.chdir(os.path.dirname(sys.argv[3]))
    s = socket.socket(socket.AF_UNIX); s.connect(os.path.basename(sys.argv[3]))
"""


# The installers look for php-fpm by name; keep them off the php-fpm of other tests.
PGREP = r"""#!/usr/bin/env -S python3 -IS
import os, re, signal, sys
a = sys.argv[1:]
if "-g" in a: os.execv("/usr/bin/pgrep", ["pgrep", *a])
found = 1
for pid in filter(str.isdigit, os.listdir("/proc")):
    try:
        cmd = open(f"/proc/{pid}/cmdline").read().replace("\0", " ")
        mine = f"FAKE_ROOT={os.environ['FAKE_ROOT']}\0" in open(f"/proc/{pid}/environ").read()
    except OSError: continue
    if mine and int(pid) != os.getpid() and re.search(a[-1], cmd):
        found = 0
        if sys.argv[0].endswith("pkill"): os.kill(int(pid), getattr(signal, "SIG" + a[0][1:]))
sys.exit(found)
"""


def pack(path, files):
    with tarfile.open(path, "w:gz") as t:
        for name, text in files.items():
            i = tarfile.TarInfo(name)
            i.size, i.mode = len(text), 0o755
            t.addfile(i, io.BytesIO(text.encode()))
    return hashlib.sha256(path.read_bytes()).hexdigest()


class Phone:
    def __init__(self, tmp):
        self.home, self.root, self.data = tmp / "home", tmp / "u", tmp / "data"
        self.repo, self.state = tmp / "repo", tmp / "state"
        for d in (self.home, self.root / "opt", self.root / "run", self.root / "etc/caddy/apps",
                  self.data / "binaries", self.state, tmp / "bin", self.repo / "config"):
            d.mkdir(parents=True)
        subprocess.run(["cp", "-r", str(REPO_ROOT / "scripts"), str(self.repo / "scripts")], check=True)
        for name, text in {"proot-distro": PROOT, "php-fpm8.4": FPM, "php": PHP, "caddy": "#!/bin/sh\n",
                           "pgrep": PGREP, "pkill": PGREP}.items():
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
                        "snappymail/snappymail/v/1/include.php": "",
                        "snappymail/index.php": "define('APP_VERSION', '1');"}.items():
            (opt / f).parent.mkdir(parents=True, exist_ok=True)
            (opt / f).write_text(text)
        self.wallabag_sha = pack(self.data / "binaries/wallabag-1.tar.gz", {
            "wallabag-1/web/app.php": "", "wallabag-1/bin/console": "", "wallabag-1/data/db/empty": ""})
        ini = self.data / "snappymail/_data_/_default_/configs/application.ini"
        ini.parent.mkdir(parents=True)
        ini.write_text("")
        (self.home / ".pocket/maddy").mkdir(parents=True)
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

    def php_args(self, script):
        calls = [json.loads(x) for x in (self.root / "php.log").read_text().splitlines()]
        return next(c[1:] for c in calls if c[0] == script)

    def argv(self):
        return (self.root / "argv.log").read_text()


@pytest.fixture
def phone(tmp_path):
    p = Phone(tmp_path)
    yield p
    subprocess.run([str(tmp_path / "bin/pkill"), "-KILL", "-f", "^php-fpm: "], env=p.env)
    for f in p.state.glob("*.pid"):
        try:
            os.killpg(int(f.read_text()), signal.SIGKILL)
        except (OSError, ValueError):
            pass


@pytest.fixture(params=APPS)
def app(request):
    return APPS[request.param]


def test_the_socket_path_fits_behind_the_rootfs_path(app):
    termux = "/data/data/com.termux/files/usr/var/lib/proot-distro/containers/debian/rootfs"
    assert len(f"{termux}/run/pocket/{app[3]}.sock") < 108


def free_port():
    with socket.create_server(("127.0.0.1", 0)) as s:
        return s.getsockname()[1]


def answers(port):
    with socket.socket() as s:
        return s.connect_ex(("127.0.0.1", port)) == 0


def wait_until(check):
    for _ in range(200):
        if check():
            return True
        time.sleep(0.05)
    return False


def test_upgrading_a_running_v110_takes_php_off_the_network(phone, app):
    """One run per app, because an installer takes seconds: the old port is closed, only the
    Termux user can open the socket, Caddy uses it, and no secret was on a command line."""
    script, service, vhost, name = app
    caddy, port = phone.start_caddy(), free_port()
    d = phone.root / "opt" / name
    d.mkdir(exist_ok=True)
    (d / "php-fpm.conf").write_text(f"listen = 127.0.0.1:{port}\n")
    (d / "run-fpm.sh").write_text(f"#!/bin/bash\nexec php-fpm8.4 -R -F -y '/opt/{name}/php-fpm.conf'\n")
    phone.bash(f"supervise {service} -- proot-distro login debian -- bash {d}/run-fpm.sh")
    assert wait_until(lambda: answers(port))
    phone.install(script)
    assert not answers(port)
    sock = phone.root / f"run/pocket/{name}.sock"
    assert stat.S_ISSOCK(sock.stat().st_mode) and stat.S_IMODE(sock.stat().st_mode) == 0o600
    assert stat.S_IMODE(sock.parent.stat().st_mode) == 0o700
    assert re.findall(r"^\s*php_fastcgi (\S+)", phone.vhost(vhost), re.M) == [f"unix//run/pocket/{name}.sock"]
    assert phone.pid("caddy") != caddy
    for secret in phone.home.glob(".pocket/*/.pocket-secret"):
        assert secret.read_text() not in phone.argv()


def test_a_fresh_install_and_a_stop(phone):
    env = Path(phone.env["POCKET_ENV"])
    env.write_text(env.read_text().replace("pw-of-the-admin", '"it\'s \\$5"'))
    phone.install("apps/freshrss.sh")
    assert ["--password", "it's $5"] == phone.php_args("cli/create-user.php")[2:4]
    assert "it's" not in phone.argv() and "it\\'s" not in phone.argv()
    assert not (phone.state / "caddy.pid").exists()      # start-stack.sh starts it, after the last app
    running = lambda: phone.bash("pgrep -f '^php-fpm: master'").returncode == 0  # noqa: E731
    assert running()
    phone.bash("unsupervise freshrss")
    assert wait_until(lambda: not running())


def test_freshrss_keeps_the_sign_in_the_owner_chose(phone):
    """Only a new FreshRSS is told how people sign in. A second run used to set that back."""
    phone.install("apps/freshrss.sh")
    args = phone.php_args("cli/do-install.php")
    assert args[args.index("--auth-type") + 1] == "form"
    data = phone.home / ".pocket/freshrss"
    (data / "config.php").write_text("<?php return ['auth_type' => 'http_auth'];")
    (data / "applied_migrations.txt").write_text("")
    (phone.root / "php.log").unlink()
    phone.install("apps/freshrss.sh")
    calls = (phone.root / "php.log").read_text()
    assert "base_url" in calls and "do-install" not in calls
    assert "auth_type" not in calls and "allow_anonymous" not in calls


def test_a_freshrss_that_was_cut_off_in_its_setup_is_set_up_again(phone):
    """do-install writes config.php first and applied_migrations.txt last. Until that one is
    there, FreshRSS shows its install page to every visitor."""
    data = phone.home / ".pocket/freshrss"
    data.mkdir(parents=True)
    (data / "config.php").write_text("<?php return ['auth_type' => 'form'];")
    phone.install("apps/freshrss.sh")
    args = phone.php_args("cli/do-install.php")
    assert args[args.index("--auth-type") + 1] == "form"


@pytest.mark.parametrize("rsync", ["exit 1\n", 'exec /usr/bin/rsync "$@"\n'], ids=["cp", "rsync"])
def test_a_wallabag_upgrade_leaves_no_old_code_and_keeps_the_data(phone, rsync):
    """Upstream wants web/uploads/import and var/cache gone. rsync is not in the userland by default."""
    if "exec" in rsync and not Path("/usr/bin/rsync").exists():
        pytest.skip("rsync not installed")
    (phone.root.parent / "bin/rsync").write_text("#!/bin/sh\n" + rsync)
    (phone.root.parent / "bin/rsync").chmod(0o755)
    app = phone.root / "opt/wallabag"
    mine = ["data/db/mine.sqlite", "web/assets/images/a/photo.jpg"]      # it saves articles' pictures there
    old = ["web/uploads/import/x.php", "var/cache/prod/old.php", ".hidden", *mine]
    for f in old:
        (app / f).parent.mkdir(parents=True, exist_ok=True)
        (app / f).write_text("old")
    phone.install("apps/wallabag.sh")
    assert [f for f in old if (app / f).exists()] == mine
    assert (app / "web/app.php").exists()


# Wallabag's own installer makes the account wallabag, password wallabag, with administrator
# rights. This php keeps accounts in a file next to the database: "name password" per line.
# Like the real 2.6.18, it doesn't care whether an account is switched off.
WALLABAG_PHP = r"""#!/bin/bash
set -e
db=$(dirname "$0")/../home/.pocket/wallabag/db; users=$db/users
printf '%s\n' "${*//$'\n'/ }" >> "$FAKE_ROOT/php.calls"
[ -z "$BREAK" ] || case "$*" in *"$BREAK"*) echo broken >&2; exit 1 ;; esac
case "$*" in
  *wallabag:install*) echo made > "$db/wallabag.sqlite"; echo "wallabag wallabag" > "$users" ;;
  *fos:user:create*) echo "$3 own" >> "$users" ;;
  *fos:user:change-password*) IFS= read -r pw; [ ${#pw} -gt 40 ]; sed -i "s/^$3 .*/$3 random/" "$users" ;;
  *wallabag_user*) cut -d' ' -f1 "$users" ;;
esac
exec "$(dirname "$0")/php.real" "$@"
"""


@pytest.fixture
def wallabag(phone):
    php = phone.root.parent / "bin/php"
    php.rename(php.with_name("php.real"))
    php.write_text(WALLABAG_PHP)
    php.chmod(0o755)
    phone.db = phone.home / ".pocket/wallabag/db"
    phone.users = lambda: sorted((phone.db / "users").read_text().split("\n"))[1:]

    def run(broken=""):
        return subprocess.run(["bash", str(phone.repo / "scripts/apps/wallabag.sh")], env={**phone.env, "BREAK": broken},
                              stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=60)
    phone.run = run
    return phone


def test_a_wallabag_install_that_was_cut_off_starts_again(wallabag):
    assert wallabag.run("fos:user:create").returncode != 0
    assert wallabag.users() == ["wallabag wallabag"] and not (wallabag.state / "wallabag.pid").exists()
    assert wallabag.run().returncode == 0
    assert wallabag.users() == ["admin own", "wallabag random"]
    before = (wallabag.root / "php.calls").read_text().count("wallabag:install")
    assert wallabag.run().returncode == 0                # finished now: the database stays
    assert (wallabag.root / "php.calls").read_text().count("wallabag:install") == before


@pytest.mark.parametrize("others", ["", "owner own\n"])
def test_a_default_login_that_an_older_script_left_is_closed(wallabag, others):
    wallabag.db.mkdir(parents=True)
    (wallabag.db / "wallabag.sqlite").write_text("made")
    (wallabag.db / "users").write_text("wallabag wallabag\n" + others)
    r = wallabag.run()
    assert r.returncode == 0, r.stderr[-800:]
    assert wallabag.users() == (["owner own", "wallabag random"] if others else ["admin own", "wallabag random"])
    assert "wallabag/wallabag" in r.stderr


def test_wallabag_stays_off_while_its_default_login_is_open(wallabag):
    wallabag.bash("supervise wallabag -- sleep 300")
    r = wallabag.run("fos:user:change-password")
    assert r.returncode != 0 and not (wallabag.root / "etc/caddy/apps/wallabag.caddy").exists()
    assert not (wallabag.state / "wallabag.pid").exists()
    assert wallabag.run("fos:user:change-password").returncode != 0      # and it doesn't forget


def test_wallabag_is_not_migrated_without_a_copy(wallabag):
    wallabag.db.mkdir(parents=True)
    (wallabag.db / "wallabag.sqlite").write_text("made")
    (wallabag.db / "users").write_text("admin own\n")
    (wallabag.root.parent / "bin/cp").write_text('#!/bin/sh\ncase "$*" in *.bak-*) exit 1 ;; esac\nexec /bin/cp "$@"\n')
    (wallabag.root.parent / "bin/cp").chmod(0o755)
    assert wallabag.run().returncode != 0
    calls = wallabag.root / "php.calls"
    assert not calls.exists() or "migrations" not in calls.read_text()


def test_going_back_to_an_older_snappymail_serves_the_older_one(phone):
    """index.php decides which version runs; the older code may still be in its own folder."""
    index = phone.root / "opt/snappymail/index.php"
    index.write_text("define('APP_VERSION', '2');")
    sha = pack(phone.data / "sm.tgz", {"index.php": "define('APP_VERSION', '1');",
                                       "snappymail/v/1/include.php": ""})
    phone.env.update(SNAPPYMAIL_URL=f"file://{phone.data}/sm.tgz", SNAPPYMAIL_SHA256=sha)
    phone.install("steps/86-install-webmail.sh")
    assert "'1'" in index.read_text()


def test_wallabag_addresses_reach_its_front_controller(phone):
    """Caddy looks for each try_files entry of php_fastcgi as a file, so one with a query never matches."""
    phone.install("apps/wallabag.sh")
    block = re.search(r"php_fastcgi [^\n]*\{(.*?)\}\n", phone.vhost("wallabag"), re.S)[1]
    assert block.split() == ["index", "app.php"]
    if REAL_CADDY:
        vhost = phone.root / "etc/caddy/apps/wallabag.caddy"
        out = subprocess.run([REAL_CADDY, "adapt", "--config", str(vhost), "--adapter", "caddyfile"],
                             capture_output=True, text=True, check=True).stdout
        assert '"try_files":["{http.request.uri.path}","{http.request.uri.path}/app.php","app.php"]' in out


# ── sign-in gateway ──────────────────────────────────────────────────────────

def test_a_gateway_rerun_loads_the_new_code(phone):
    port = free_port()
    phone.env.update(ENABLE_AUTH_GATEWAY="true", AUTHGW_PORT=str(port))
    (phone.state / "authgw-apt.done").write_text("")
    phone.bash("supervise auth-gw -- sleep 300")         # stands for the version from before
    before = phone.pid("auth-gw")
    phone.install("steps/60-install-auth-gw.sh")
    assert phone.pid("auth-gw") != before
    assert urllib.request.urlopen(f"http://127.0.0.1:{port}/authgw/health", timeout=5).read() == b"ok"


# ── vault: whose address the login limit counts ──────────────────────────────

VAULT = r"""#!/usr/bin/env python3
import http.server, os, sys
if "--version" in sys.argv: sys.exit(print("vaultwarden 1"))
class H(http.server.BaseHTTPRequestHandler):
    def do_GET(self):
        body = ",".join(self.headers.get_all("X-Real-IP", [])).encode()
        self.send_response(200); self.send_header("Content-Length", str(len(body))); self.end_headers()
        self.wfile.write(body)
    def log_message(self, *a): pass
http.server.ThreadingHTTPServer(("127.0.0.1", int(os.environ["VAULTWARDEN_PORT"])), H).serve_forever()
"""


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


def test_a_vault_rerun_starts_the_new_program_with_the_owners_settings(vault):
    """The old program went on running, and the settings that docs/VAULT.md tells owners to add were gone."""
    vault.install("apps/vaultwarden.sh")
    before, envf = vault.pid("vaultwarden"), vault.root / "opt/vaultwarden/.env"
    envf.write_text(envf.read_text().replace("SIGNUPS_ALLOWED=false", "SIGNUPS_ALLOWED=true")
                    + "# mail\nSMTP_HOST=smtp.example.net\nROCKET_ADDRESS=0.0.0.0\nexport SIGNUPS_ALLOWED = true\n")
    old = envf.read_text()
    vault.install("apps/vaultwarden.sh")
    assert vault.pid("vaultwarden") != before
    new = envf.read_text()
    assert new.endswith("# mail\nSMTP_HOST=smtp.example.net\n") and new.count("SMTP_HOST") == 1
    assert re.findall(r"^.*(?:SIGNUPS_ALLOWED|ROCKET_ADDRESS).*$", new, re.M) == ["ROCKET_ADDRESS=127.0.0.1", "SIGNUPS_ALLOWED=false"]
    copy = envf.with_name(".env.before-install")
    assert copy.read_text() == old and stat.S_IMODE(copy.stat().st_mode) == stat.S_IMODE(envf.stat().st_mode) == 0o600
    vault.install("apps/vaultwarden.sh")
    assert envf.read_text() == new


def test_a_vault_from_before_keeps_the_owners_settings(vault):
    """v1.1.0 wrote no line that says where the owner's settings begin."""
    envf = vault.root / "opt/vaultwarden/.env"
    envf.write_text("# Generated by apps/vaultwarden.sh\nROCKET_ADDRESS=127.0.0.1\nROCKET_PORT=1\nSIGNUPS_ALLOWED=false\n"
                    "SHOW_PASSWORD_HINT=false\nADMIN_TOKEN='$argon2id$x'\nSMTP_HOST=smtp.example.net\n")
    r = vault.install("apps/vaultwarden.sh")
    new = envf.read_text()
    assert new.endswith("SHOW_PASSWORD_HINT=false\nADMIN_TOKEN='$argon2id$x'\nSMTP_HOST=smtp.example.net\n")
    assert f"ROCKET_PORT={vault.vault}\n" in new and "ROCKET_PORT=1\n" not in new
    assert "/admin panel is on" in r and "$argon2id" not in r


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


# ── secrets stay out of /proc/*/cmdline ──────────────────────────────────────

MADDY = r"""#!/usr/bin/env python3
import os, sys
seen = os.environ["FAKE_ROOT"] + "/maddy.log"
if sys.argv[1:] == ["version"]: print("1")
elif sys.argv[1:] == ["run"]: import signal; signal.pause()
elif sys.argv[1:3] == ["creds", "create"]:
    open(seen, "a").write(sys.argv[-1] + " " + sys.stdin.readline())
"""


def test_mail_rerun_restarts_maddy_and_hides_passwords(phone):
    maddy = phone.root / "opt/maddy/maddy"
    maddy.parent.mkdir()
    maddy.write_text(MADDY)
    maddy.chmod(0o755)
    (phone.repo / "scripts/email/mail-drain.py").write_text("import time\ntime.sleep(300)\n")
    secrets = phone.data / "secrets"
    secrets.mkdir()
    (secrets / "mail-r2.env").write_text("R2_BUCKET=x\n")
    (secrets / "mail-relay.env").write_text("RESEND_API_KEY=x\n")
    imap = socket.create_server(("127.0.0.1", 0))        # what the installer waits for
    phone.env.update(MADDY_VERSION="1", MAIL_IMAP_PORT=str(imap.getsockname()[1]))
    phone.bash("supervise maddy -- sleep 300; supervise mail-drain -- sleep 300")
    before = phone.pid("maddy"), phone.pid("mail-drain")
    phone.install("steps/85-install-email.sh")
    assert phone.pid("maddy") != before[0] and phone.pid("mail-drain") != before[1]
    made = dict(re.findall(r"^(\w+@\S+) (\w+)$", (phone.root / "maddy.log").read_text(), re.M))
    want = dict(re.findall(r"_USER=(\S+)\n\w+_PASS=(\S+)", (secrets / "mail-inject.env").read_text()
                           + (secrets / "mail-admin.env").read_text()))
    assert made == want and len(made) == 3
    assert not [pw for pw in made.values() if pw in phone.argv()]
    conf = (phone.root / "opt/maddy/maddy.conf").read_text()
    assert 'entry "ingest@mail.my.example.org" "*"' in conf and not re.search(r"^[^#]*__\w+__", conf, re.M)


# SnappyMail's IMAP client waits for a server greeting on every Connect, also on a connection
# that is still open, where none comes. The stand-in reports that as "HANG".
PLUGIN = r"""<?php
namespace RainLoop\Plugins { class AbstractPlugin {} }
namespace SnappyMail { class SensitiveString { function __construct(public $s) {} } }
namespace RainLoop { class Actions {
    public $open = false;
    function Logger() { return $this; } function Write() {} function WriteException() {}
    function ImapClient() { return $this; } function Disconnect() { $this->open = false; }
    function LoginProcess($user, $pass) {
        if ($this->open) { echo "HANG\n"; exit; }
        $this->open = true;
        if (!\is_file('boxes')) throw new \Exception('AuthError');
    }
} }
namespace {
eval('?>' . str_replace(['__MADDY_DIR__', '__MADDY_CONFIG__'], [$argv[2], 'c'], file_get_contents($argv[1])));
$create = new ReflectionMethod('LoginMatrixOidcPlugin', 'ensureMailbox');
foreach ([['bob@mail.example.org', 'pw1'], ['bob@mail.example.org', 'pw1'], ['eve@mail.example.org', '']] as $u) {
    echo json_encode($create->invoke(new LoginMatrixOidcPlugin, new \RainLoop\Actions, ...$u)), "\n";
}
\unlink('users'); \unlink('boxes');
$login = new ReflectionMethod('LoginMatrixOidcPlugin', 'loginWithProvision');
echo json_encode($login->invoke(new LoginMatrixOidcPlugin, new \RainLoop\Actions, 'bob@mail.example.org', 'pw1')), "\n";
}
"""
ACCOUNTS = r"""#!/bin/sh
echo "argv $*" >> log
case "$1 $2" in
  "creds list") cat users 2>/dev/null ;;
  "creds create") IFS= read -r p; echo "stdin $p" >> log; echo "$3" >> users ;;
  "imap-acct list") cat boxes 2>/dev/null ;;
  "imap-acct create") echo "$3" >> boxes ;;
esac
"""


@pytest.mark.skipif(not shutil.which("php"), reason="php not installed")
def test_first_webmail_sign_in_creates_the_mailbox_and_hides_its_password(tmp_path):
    (tmp_path / "maddy").write_text(ACCOUNTS)
    (tmp_path / "maddy").chmod(0o755)
    (tmp_path / "t.php").write_text(PLUGIN)
    src = REPO_ROOT / "scripts/email/snappymail/plugins/login-matrix-oidc/index.php"
    out = subprocess.run(["php", str(tmp_path / "t.php"), str(src), str(tmp_path)], cwd=tmp_path,
                         capture_output=True, text=True, timeout=60, check=True).stdout
    # new, already there, refused without a password; then a whole first sign-in
    assert out.split() == ["true", "false", "false", "true"]
    log = (tmp_path / "log").read_text().splitlines()
    assert log.count("stdin pw1") == 2 and not [x for x in log if x.startswith("argv") and "pw1" in x]
    assert "eve" not in " ".join(log)
