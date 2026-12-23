"""tests/test_app_owner.py: an app has its owner before it has a public address.

Some apps make whoever opens them first the administrator. The real installers run
against the stand-ins in fake_apps.py.
"""
import hashlib
import json
import threading

import pytest

import fake_apps
import test_audiobookshelf_update
from fake_userland import Userland
from test_app_installs import tarball, trilium_download

PASSWORD = "it's a \"test\" $HOME \\ `x` ü&=+%"


def navidrome(u):
    data = tarball({"navidrome": "#!/bin/sh\necho 9.9.9\n"})
    (u.data / "binaries/navidrome_9.9.9_linux_arm64.tar.gz").write_bytes(data)
    u.env.update(NAVIDROME_VER="9.9.9", NAVIDROME_SHA256=hashlib.sha256(data).hexdigest())


def kavita(u):
    data = tarball({"Kavita/Kavita": "#!/bin/sh\n"})
    (u.data / "binaries/kavita-linux-arm64.tar.gz").write_bytes(data)
    u.env["KAVITA_SHA256"] = hashlib.sha256(data).hexdigest()
    u.stub("dpkg-query", "#!/bin/sh\necho 'ii '\n")
    script = u.repo / "scripts/apps/kavita.sh"
    script.write_text(script.read_text().replace("LIBRARY_MOUNT=/library", "LIBRARY_MOUNT=/opt/library"))    # the stub maps /opt


def audiobookshelf(u):
    test_audiobookshelf_update.prepare(u)
    u.env["ABS_TAG"] = "v1.0.0"


# And what their installers would download.
APPS = {fake_apps.Navidrome: navidrome, fake_apps.Kavita: kavita, fake_apps.Audiobookshelf: audiobookshelf,
        fake_apps.Trilium: trilium_download}


def write_env(u, pw=PASSWORD, user="owner"):
    quoted = pw.replace("'", "'\\''")
    u.dotenv(f"ADMIN_USER='{user}'\nADMIN_PASSWORD='{quoted}'\n")


REFUSED = [(app, *unfit) for app in APPS for unfit in app.unfit]


@pytest.fixture(params=APPS, ids=lambda a: a.name)
def box(tmp_path, request):
    u = Userland(tmp_path)
    write_env(u)
    (u.data / "binaries").mkdir()
    APPS[request.param](u)
    u.vhost = u.root / f"etc/caddy/apps/{request.param.name}.caddy"
    u.app = request.param(u.vhost)
    port = str(u.app.server_address[1])
    u.env[u.app.port] = port
    u.stub("ss", f"#!/bin/sh\necho 'LISTEN 0 1 127.0.0.1:{port} 0.0.0.0:*'\n")
    u.log_argv_of("python3", "curl")
    threading.Thread(target=u.app.serve_forever, daemon=True).start()
    u.install = lambda: u.run(f"apps/{u.app.name}.sh")
    yield u
    u.app.shutdown()
    u.app.server_close()
    u.stop_all()


def no_secret(u, r):
    logs = "".join(f.read_text() for f in u.logs.glob("*"))
    for text in (r.stdout, r.stderr, u.argv.read_text(), logs):
        assert PASSWORD not in text and json.dumps(PASSWORD)[1:-1] not in text


def test_the_owner_is_there_before_the_address(box):
    r = box.install()
    assert r.returncode == 0, r.stderr
    assert box.app.owner == ("owner", PASSWORD) and box.app.public is False
    assert box.vhost.exists() and "command not found" not in r.stderr
    no_secret(box, r)


def test_a_second_run_changes_nothing(box):
    box.install()
    write_env(box, "another password")
    r = box.install()
    assert r.returncode == 0, r.stderr
    assert box.app.owner == ("owner", PASSWORD) and box.vhost.exists()


def test_an_app_with_an_owner_is_left_alone_and_its_administrators_are_named(box):
    fake_apps.make_database(box, box.app)
    box.app.owner = ("stranger", "their own password")
    r = box.install()
    assert r.returncode == 0, r.stderr
    assert box.app.owner == ("stranger", "their own password") and box.vhost.exists()
    assert not [c for c in box.app.asked if c.startswith("POST")]
    assert "first visitor" in r.stderr and "\x1b" not in r.stderr
    if box.app.name != "trilium":                          # that has no names
        assert "'stranger\\x1b[2J'" in r.stderr and "guest" not in r.stderr


def test_an_app_with_an_owner_keeps_its_address_while_it_starts_slowly(box):
    """An update can convert the database for minutes. update.sh would take a failure for a broken version."""
    fake_apps.make_database(box, box.app)
    box.app.shutdown()
    box.app.server_close()
    box.stub("seq", "#!/bin/sh\necho 1\n")                # one try instead of minutes
    r = box.install()
    assert r.returncode == 0 and box.vhost.exists()
    assert "not yet answering" in r.stderr


def published(u):
    u.vhost.parent.mkdir(parents=True, exist_ok=True)
    u.vhost.write_text("from v1.1.0")
    u.lib("supervise caddy -- proot-distro login debian -- caddy run")
    return (u.state / "caddy.pid").read_text()


def refused(u, r, caddy):
    assert r.returncode != 0
    assert not u.vhost.exists() and "gets no address" in r.stderr
    assert (u.state / "caddy.pid").read_text() != caddy     # the running one still had the address


def test_no_address_if_the_server_says_yes_and_has_no_owner(box):
    caddy = published(box)
    box.app.broken = True
    r = box.install()
    refused(box, r, caddy)
    no_secret(box, r)


def test_no_address_if_the_app_does_not_answer(box):
    caddy = published(box)
    box.app.shutdown()
    box.app.server_close()
    box.stub("seq", "#!/bin/sh\necho 1\n")
    refused(box, box.install(), caddy)


def test_an_answer_that_repeats_the_password_is_not_shown(box):
    box.app.answer = lambda call, raw, real=box.app.answer: real(call, raw) if call.startswith("GET") else (500, f"no: {PASSWORD} {raw}")
    r = box.install()
    assert r.returncode != 0 and "500" in r.stderr and not box.vhost.exists()
    no_secret(box, r)


@pytest.mark.parametrize("box, user, pw, setting", REFUSED, indirect=["box"])
def test_a_name_or_password_that_the_app_refuses_is_explained(box, user, pw, setting):
    write_env(box, pw, user)
    r = box.install()
    assert r.returncode != 0 and not box.vhost.exists() and box.app.owner is None
    assert setting in r.stderr and pw not in r.stderr
    write_env(box)
    assert box.install().returncode == 0 and box.app.owner == ("owner", PASSWORD)


@pytest.mark.parametrize("box", [fake_apps.Audiobookshelf], indirect=True)
def test_the_check_leaves_no_session_and_a_root_without_a_password_is_named(box):
    """Audiobookshelf's first page also takes no password at all. Then anybody is root."""
    assert box.install().returncode == 0 and box.app.signed_in == 0
    box.app.tables = [t.replace("$2a$08$x", "") for t in box.app.tables]
    fake_apps.make_database(box, box.app)
    r = box.install()
    assert r.returncode == 0 and "'stranger\\x1b[2J' (HAS NO PASSWORD)" in r.stderr


@pytest.mark.parametrize("box", [fake_apps.Trilium], indirect=True)
def test_trilium_without_a_sign_in_is_left_as_its_owner_wants_it(box):
    """TRILIUM_NOAUTH=true: another gate stands in front of it, and it asks nobody for a password."""
    r = box.run("apps/trilium.sh", TRILIUM_NOAUTH="true")
    assert r.returncode == 0 and box.vhost.exists() and box.app.owner is None
    assert "asks nobody for a password" in r.stderr


@pytest.mark.parametrize("box", [fake_apps.Trilium], indirect=True)
def test_a_trilium_with_notes_and_no_password_gets_one_and_keeps_them(box):
    box.app.document = True
    assert box.install().returncode == 0 and box.app.owner == ("owner", PASSWORD)
    assert "POST /api/setup/new-document" not in box.app.asked


@pytest.mark.parametrize("box", [fake_apps.Trilium], indirect=True)
def test_notes_behind_a_start_over_are_not_erased(box):
    """Then Trilium reports itself as new, and a new document would replace the notes."""
    box.app.document = box.app.starting_over = True
    r = box.install()
    assert r.returncode != 0 and "Start over" in r.stderr and not box.vhost.exists()
    assert box.app.starting_over and "POST /api/setup/new-document" not in box.app.asked
