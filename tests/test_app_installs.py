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
