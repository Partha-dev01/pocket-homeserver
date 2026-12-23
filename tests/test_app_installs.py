"""tests/test_app_installs.py — Forgejo, Kavita, AdGuard, Trilium, Audiobookshelf, Linkding and IT-Tools install, and run with the config they were given.

The real install scripts run with small stand-ins for the apps. A mount exists only
during the command that asks for it, as on the phone: a config written without the
mount is not there when the app runs, and the app then listens on every address.
"""
import hashlib
import io
import shutil
import socket
import subprocess
import sys
import tarfile
import time
import urllib.request
import zipfile

import pytest

import fake_apps
from fake_userland import Userland
from test_source_build_updates import upstream


OWNED = {"kavita": fake_apps.Kavita, "trilium": fake_apps.Trilium}


def tarball(files, mode="w:gz"):
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode=mode) as t:
        for name, text in files.items():
            info = tarfile.TarInfo(name)
            info.size, info.mode = len(text), 0o755
            t.addfile(info, io.BytesIO(text.encode()))
    return buf.getvalue()


@pytest.fixture()
def box(tmp_path):
    u = Userland(tmp_path, "", "ADMIN_USER=alice\nADMIN_PASSWORD=Test-pass-1\n")
    (u.data / "binaries").mkdir()
    u.stub("curl", "#!/bin/sh\nexit 0\n")
    u.stub("ss", "#!/bin/sh\nfor p in 9121 9124 9128 9127 9129 9130; do echo \"LISTEN 0 1 127.0.0.1:$p 0.0.0.0:*\"; done\n")
    u.stub("htpasswd", "#!/bin/sh\ncat >/dev/null; echo 'alice:$2y$05$abc'\n")
    u.stub("dpkg-query", "#!/bin/sh\necho 'ii '\n")
    yield u
    u.stop_all()


def cached(u, prefix, filename, data):
    (u.data / "binaries" / filename).write_bytes(data)
    u.env[prefix + "_SHA256"] = hashlib.sha256(data).hexdigest()


def install(u, app):
    if app in OWNED:                                      # set up long ago; test_app_owner.py has the first account
        fake_apps.make_database(u, OWNED[app])
    r = u.run(f"apps/{app}.sh")
    assert r.returncode == 0, (r.stdout + r.stderr)[-1500:]
    return r


@pytest.fixture()
def kavita(box):
    cached(box, "KAVITA", "kavita-linux-arm64.tar.gz", tarball({"Kavita/Kavita": "#!/bin/sh\n"}))
    script = box.repo / "scripts/apps/kavita.sh"
    script.write_text(script.read_text().replace("LIBRARY_MOUNT=/library", "LIBRARY_MOUNT=/opt/library"))    # the stub maps /opt
    return box


def test_kavita_gets_its_settings(kavita):
    install(kavita, "kavita")
    assert '"IpAddresses": "127.0.0.1"' in (kavita.home / ".pocket/kavita/appsettings.json").read_text()


def test_kavita_settings_open_to_the_network_are_replaced(kavita):
    settings = kavita.home / ".pocket/kavita/appsettings.json"
    settings.parent.mkdir(parents=True)
    settings.write_text('{\n  "TokenKey": "old",\n  "Port": 5000,\n  "IpAddresses": "0.0.0.0,::"\n}\n')
    install(kavita, "kavita")
    assert '"IpAddresses": "127.0.0.1"' in settings.read_text()
    key = settings.read_text()
    install(kavita, "kavita")
    assert settings.read_text() == key                    # a good file stays, or every session would end


def test_adguard_installs_and_can_be_run_again(box):
    # As the real one, it wants a sign-in for its status, but not for its sign-in page.
    box.stub("curl", '#!/bin/sh\ncase "$*" in *-f*/control/*) exit 22 ;; esac\n')
    box.env["AGH_VER"] = "9.9.9"
    cached(box, "AGH", "AdGuardHome_9.9.9_linux_arm64.tar.gz", tarball({"./AdGuardHome/AdGuardHome": "#!/bin/sh\necho v9.9.9\n"}))
    for _ in range(2):
        r = install(box, "adguard")
        assert "not yet answering" not in r.stderr
    assert "address: 127.0.0.1:9129" in (box.home / ".pocket/adguard/AdGuardHome.yaml").read_text()
    assert (box.home / ".pocket/adguard/work").is_dir()


# As AdGuard 1.0.3 writes it, shortened, after the owner used its pages.
OWNERS_ADGUARD = """http:
  doh:
    routes:
      - GET /dns-query
    insecure_enabled: true
  pprof:
    port: 6060
    enabled: false
  address: 127.0.0.1:9129
  session_ttl: 30d
users:
  - name: alice
    password: $2y$05$Test-pass-1
  - name: 'guest'
    password: $2y$05$guest
dns:
  blocking_ipv4: 0.0.0.0
  bind_hosts:
    - 127.0.0.1
  upstream_dns:
    - https://dns.example.net/dns-query
  port: 9130
user_rules:
  - 0.0.0.0 tracker.example.net
  - '||ads.example.net^'
clients:
  persistent:
    - name: alice
      port: 1
schema_version: 35
"""


@pytest.fixture()
def adguard(box):
    box.env["AGH_VER"] = "9.9.9"
    cached(box, "AGH", "AdGuardHome_9.9.9_linux_arm64.tar.gz", tarball({"./AdGuardHome/AdGuardHome": "#!/bin/sh\necho v9.9.9\n"}))
    # The "hash" shows the password. -v compares, as the real one does.
    box.stub("htpasswd", """#!/bin/bash
IFS= read -r pw
if [ "$1" = -vi ]; then grep -qxF -- "$3:\\$2y\\$05\\$$pw" "$2"; else echo "$2:\\$2y\\$05\\$$pw"; fi
""")
    box.config = box.home / ".pocket/adguard/AdGuardHome.yaml"
    box.config.parent.mkdir(parents=True)
    return box


def test_adguard_keeps_what_the_owner_changed(adguard):
    """A second run or an update wrote the whole file anew: rules, clients and upstreams were gone."""
    adguard.config.write_text(OWNERS_ADGUARD)
    install(adguard, "adguard")
    assert adguard.config.read_text() == OWNERS_ADGUARD
    assert (adguard.config.parent / "AdGuardHome.yaml.before-install").read_text() == OWNERS_ADGUARD


def test_adguard_changes_only_its_ports_and_the_login(adguard):
    adguard.config.write_text(OWNERS_ADGUARD.replace("127.0.0.1", "0.0.0.0").replace("insecure_enabled: true", "insecure_enabled: false")
                              .replace("    - 0.0.0.0\n", "    - 0.0.0.0\n    - '::'\n"))
    adguard.dotenv("ADMIN_USER=alice\nADMIN_PASSWORD=Other-pass-2\nADGUARD_PORT=9127\nADGUARD_DNS_PORT=9128\n")
    install(adguard, "adguard")
    assert adguard.config.read_text().replace("'$2y$05$Other-pass-2'", "$2y$05$Other-pass-2") == (
        OWNERS_ADGUARD.replace("Test-pass-1", "Other-pass-2").replace("9129", "9127").replace("9130", "9128"))
    assert adguard.config.stat().st_mode & 0o777 == 0o600


def test_adguard_gets_a_new_admin_beside_the_old_accounts(adguard):
    adguard.config.write_text(OWNERS_ADGUARD)
    adguard.dotenv("ADMIN_USER=bob\nADMIN_PASSWORD=Test-pass-1\n")
    r = install(adguard, "adguard")
    assert adguard.config.read_text() == OWNERS_ADGUARD.replace(
        "    password: $2y$05$guest\n", "    password: $2y$05$guest\n  - name: 'bob'\n    password: '$2y$05$Test-pass-1'\n")
    assert "alice, guest" in r.stderr


def test_an_adguard_config_it_does_not_understand_is_left_alone(adguard):
    adguard.config.write_text("something: else\n")
    r = adguard.run("apps/adguard.sh")
    assert r.returncode != 0 and "AdGuardHome.yaml" in r.stderr
    assert adguard.config.read_text() == "something: else\n" and not adguard.running("adguard")


def trilium_download(u):
    top = "TriliumNotes-Server-9.9.9-linux-arm64/"
    u.env["TRILIUM_VERSION"] = "9.9.9"
    cached(u, "TRILIUM", "TriliumNotes-Server-v9.9.9-linux-arm64.tar.xz", tarball({
        top + "node/bin/node": "#!/bin/sh\n", top + "main.mjs": "", top + "trilium.sh": "",
        top + "node_modules/better-sqlite3/package.json": "{}"}, "w:xz"))


def test_trilium_installs_when_the_unpacking_says_nothing(box):
    trilium_download(box)
    install(box, "trilium")
    launcher = (box.root / "opt/trilium/run.sh").read_text()
    assert "main.mjs" in launcher and "TRUSTEDREVERSEPROXY=loopback" in launcher    # `true` is not an address: it crashed


def test_a_new_trilium_replaces_the_running_one(box):
    """The old process went on without its files, and answered 500 to what it had not loaded yet."""
    trilium_download(box)
    box.lib("supervise trilium -- proot-distro login debian -- bash /opt/trilium/run.sh")
    pid = lambda: (box.state / "trilium.pid").read_text()  # noqa: E731
    old = pid()
    install(box, "trilium")
    new = pid()
    assert new != old and box.running("trilium")
    install(box, "trilium")                                # the same version again: it goes on
    assert pid() == new


FORGEJO = """#!/bin/bash
case "$*" in *"generate secret"*) echo "new-$3" ;; --version) echo "forgejo version 9.9.9" ;; esac
"""
# What the server does as its own user. Everything else it is asked for is the service itself.
AS_USER = """case "$FAKE_CMD" in
  *"user create"*) echo "generated random password is 'pw'" ;;
  *"user list"*)   echo "1 stranger s@example.net true true" ;;
  *) exec sleep 300 ;;
esac"""


@pytest.fixture()
def forgejo(box):
    box.env.update(FORGEJO_VER="9.9.9", FAKE_SERVICE=AS_USER)
    cached(box, "FORGEJO", "forgejo-9.9.9-linux-arm64", FORGEJO.encode())
    for name in ("useradd", "chown"):
        box.stub(name, "#!/bin/sh\nexit 0\n")
    box.ini = box.home / ".pocket/forgejo/app.ini"
    return box


def test_forgejo_gets_its_config(forgejo):
    r = install(forgejo, "forgejo")
    assert "HTTP_ADDR = 127.0.0.1" in forgejo.ini.read_text()
    assert "was set up through its install page" not in r.stderr
    assert not list(forgejo.ini.parent.glob("*.replaced"))


def test_forgejo_set_up_by_a_stranger_is_reported_and_kept(forgejo):
    forgejo.ini.parent.mkdir(parents=True)
    (forgejo.ini.parent / "data/forgejo-repositories").mkdir(parents=True)
    forgejo.ini.write_text(f"[server]\nHTTP_PORT = 3000\n[repository]\nROOT = {forgejo.ini.parent}/data/forgejo-repositories\n[security]\nSECRET_KEY = old-key\n")
    r = install(forgejo, "forgejo")
    assert "HTTP_ADDR = 127.0.0.1" in forgejo.ini.read_text()
    assert f"\nROOT = {forgejo.ini.parent}/data/forgejo-repositories\n" in forgejo.ini.read_text()
    assert "old-key" in (forgejo.ini.parent / "app.ini.replaced").read_text()
    assert "stranger s@example.net" in r.stderr and "admin user list" in r.stderr
    r = install(forgejo, "forgejo")                       # said once, and the copy stays
    assert "stranger" not in r.stderr
    assert "old-key" in (forgejo.ini.parent / "app.ini.replaced").read_text()


@pytest.mark.parametrize("app, process", [("forgejo", "/opt/forgejo/forgejo web --config x"), ("kavita", "./Kavita")])
def test_an_old_one_is_stopped_first(request, app, process):
    """v1.1.0 left both running without their config, open to the network."""
    box = request.getfixturevalue(app)
    old = subprocess.Popen(["bash", "-c", f"exec -a '{process}' sleep 60"], start_new_session=True)
    try:
        install(box, app)
        assert old.wait(timeout=5) != 0
    finally:
        old.kill()


PYPROJECT = """[project]
name = "linkding"
version = "1.45.0"
dependencies = ["django>=6.0", "uwsgi>=2.0.31"]
"""
UV_LOCK = """version = 1
[[package]]
name = "django"
version = "6.0.7"
source = { registry = "https://pypi.org/simple" }
[[package]]
name = "linkding"
version = "1.45.0"
source = { virtual = "." }
"""


def test_linkding_installs_the_locked_dependencies_and_not_its_folder(box):
    """pip refuses upstream's folder: "Multiple top-level packages discovered in a flat-layout"."""
    box.stub("npm", "#!/bin/sh\nexit 0\n")
    box.stub("python3", f"""#!/bin/bash
[ "$1 $2" = "-m venv" ] || exit 0
mkdir -p "$3/bin"
printf '#!/bin/bash\\n[ "$*" != - ] || exec {sys.executable} -\\necho key\\n' > "$3/bin/python"
printf '#!/bin/bash\\necho "$*" >> "$FAKE_ROOT/pip"\\n' > "$3/bin/pip"
printf '#!/bin/sh\\n' > "$3/bin/gunicorn"
chmod +x "$3"/bin/*
""")
    box.env.update(LINKDING_VERSION="1.45.0", LINKDING_REPO=upstream(
        box.tmp / "ld.git", {"manage.py": "", "pyproject.toml": PYPROJECT, "uv.lock": UV_LOCK}, ("v1.45.0",)))
    install(box, "linkding")
    asked = (box.root / "pip").read_text().splitlines()
    assert asked[-1] == "install -r .pocket-wanted -c .pocket-locked gunicorn"
    assert not [a for a in asked if a.endswith("/opt/linkding")]
    assert (box.root / "opt/linkding/.pocket-wanted").read_text() == "django>=6.0\n"
    assert (box.root / "opt/linkding/.pocket-locked").read_text() == "django==6.0.7\n"


@pytest.mark.skipif(not shutil.which("caddy"), reason="caddy not installed")
def test_ittools_opens_at_the_address_of_a_tool(box):
    """/token-generator is not a file; a reload of that page was a 404."""
    dist = io.BytesIO()
    with zipfile.ZipFile(dist, "w") as z:
        z.writestr("dist/index.html", "the app")
        z.writestr("dist/assets/x.js", "a part")
    cached(box, "ITTOOLS_ZIP", "it-tools-1.zip", dist.getvalue())
    with socket.create_server(("127.0.0.1", 0)) as s:
        port = s.getsockname()[1]
    box.env.update(ITTOOLS_VERSION="1", CADDY_PORT=str(port))
    install(box, "ittools")
    site = box.tmp / "Caddyfile"
    site.write_text("{\n\tadmin off\n}\n" + (box.root / "etc/caddy/apps/ittools.caddy").read_text()
                    .replace("/var/www", f"{box.root}/var/www"))
    caddy = subprocess.Popen([shutil.which("caddy"), "run", "--config", str(site), "--adapter", "caddyfile"], stderr=subprocess.DEVNULL)

    def get(path):
        return urllib.request.urlopen(urllib.request.Request(
            f"http://127.0.0.1:{port}{path}", headers={"Host": "tools.example.org"}), timeout=5).read()
    try:
        for _ in range(100):
            with socket.socket() as s:
                if s.connect_ex(("127.0.0.1", port)) == 0:
                    break
            time.sleep(0.05)
        assert [get(p) for p in ("/", "/token-generator", "/assets/x.js")] == [b"the app", b"the app", b"a part"]
    finally:
        caddy.kill()


@pytest.fixture()
def gatus(box):
    """Already built, so that only the config and the service are left to do."""
    src = box.root / "opt/gatus-src"
    for f, text in {"opt/go/bin/go": "echo go version go9.9.9 linux/arm64", "opt/gatus-src/gatus": "echo 9.9.9"}.items():
        (box.root / f).parent.mkdir(parents=True, exist_ok=True)
        (box.root / f).write_text(f"#!/bin/sh\n{text}\n")
        (box.root / f).chmod(0o755)
    (src / "go.mod").touch()
    box.stub("git", "#!/bin/sh\necho v9.9.9\n")
    box.stub("ss", "#!/bin/sh\nfor p in 9115 9116; do echo \"LISTEN 0 1 127.0.0.1:$p 0.0.0.0:*\"; done\n")
    box.env.update(GO_VER="9.9.9", GATUS_VER="9.9.9")
    box.config = box.root / "opt/gatus/config.yaml"
    return box


def test_gatus_keeps_the_checks_of_the_owner(gatus):
    """The file says to add endpoints there, and every run wrote it anew."""
    install(gatus, "gatus")
    pid = (gatus.state / "gatus.pid").read_text()
    mine = gatus.config.read_text() + "  - name: nas\n    url: http://192.0.2.9:8080/port\n"
    mine = mine.replace('title: "example.org status"', 'title: "home"')
    gatus.config.write_text(mine)
    gatus.env["GATUS_PORT"] = "9116"
    install(gatus, "gatus")
    assert gatus.config.read_text() == mine.replace("port: 9115", "port: 9116")
    assert (gatus.config.parent / "config.yaml.before-install").read_text() == mine
    assert (gatus.state / "gatus.pid").read_text() != pid                       # it reads the file only at its start


@pytest.mark.parametrize("web", ["web:\n  port: 9115\n", 'web:\n  address: "0.0.0.0"\n  port: 1 # mine\n', "web: {port: 9115}\n", ""])
def test_a_gatus_open_to_the_network_is_closed_or_refused(gatus, web):
    gatus.config.parent.mkdir(parents=True)
    gatus.config.write_text(web + "endpoints:\n  - name: nas\n    url: tcp://192.0.2.9:22\n")
    r = gatus.run("apps/gatus.sh")
    text = gatus.config.read_text()
    assert "nas" in text
    if r.returncode == 0:
        assert text.startswith('web:\n  address: "127.0.0.1"\n  port: 9115\n')
    else:
        assert "web" in r.stderr and not gatus.running("gatus")
    assert (r.returncode == 0) == ("{" not in web)
