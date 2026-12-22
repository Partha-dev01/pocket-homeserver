"""tests/test_app_installs.py — apps install, and run with the config they were given.

The real install scripts run with small stand-ins for the apps. A mount exists only
during the command that asks for it, as on the phone: a config written without the
mount is not there when the app runs, and the app then listens on every address.
"""
import hashlib
import io
import subprocess
import tarfile

import pytest

from fake_userland import Userland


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
    r = u.run(f"apps/{app}.sh")
    assert r.returncode == 0, (r.stdout + r.stderr)[-1500:]
    return r


FORGEJO = """#!/bin/bash
case "$*" in *"generate secret"*) echo "new-$3" ;; esac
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


@pytest.mark.parametrize("app, process", [("forgejo", "/opt/forgejo/forgejo web --config x")])
def test_an_old_one_is_stopped_first(request, app, process):
    """v1.1.0 left it running without its config, open to the network."""
    box = request.getfixturevalue(app)
    old = subprocess.Popen(["bash", "-c", f"exec -a '{process}' sleep 60"], start_new_session=True)
    try:
        install(box, app)
        assert old.wait(timeout=5) != 0
    finally:
        old.kill()
