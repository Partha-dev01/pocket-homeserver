"""tests/test_registration.py — who may create a Matrix account, and until when.

The real install.sh (with most steps emptied), rotate and close scripts run
against a stand-in homeserver that reads its config once at start, like the real
one, and answers /register with 401 (asks for a token) or 403 (closed).
"""
import hashlib
import shutil
import socket
import subprocess
import time
import urllib.error
import urllib.request

import pytest

from fake_userland import REPO_ROOT, Userland

SERVER = """
import http.server, re, sys
conf = open(sys.argv[1]).read()
code = 401 if re.search(r"^allow_registration *= *true", conf, re.M) else 403
class H(http.server.BaseHTTPRequestHandler):
    def do_POST(self):
        self.send_response(code); self.end_headers()
    def log_message(self, *a): pass
http.server.HTTPServer.allow_reuse_address = True
http.server.HTTPServer(("127.0.0.1", int(sys.argv[2])), H).serve_forever()
"""
KEEP = ("40-install-matrix.sh",)


@pytest.fixture()
def box(tmp_path):
    binary = b"#!/bin/sh\necho continuwuity 1\n"
    sha = hashlib.sha256(binary).hexdigest()
    u = Userland(tmp_path, f'CW_VER="${{CW_VER:-1}}"\nCW_SHA256="${{CW_SHA256:-{sha}}}"\n', "ADMIN_PASSWORD=long-enough-pw\n")
    (u.data / "binaries").mkdir()
    (u.data / "binaries/conduwuit-linux-static-arm64").write_bytes(binary)
    for step in (u.repo / "scripts/steps").glob("*.sh"):
        if step.name not in KEEP:
            step.write_text("exit 0\n")
    (u.repo / "scripts/ops/doctor.sh").write_text("exit 0\n")
    (tmp_path / "server.py").write_text(SERVER)
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    toml = u.root / "etc/conduwuit/conduwuit.toml"
    u.env.update(MATRIX_HS_API=f"http://127.0.0.1:{port}", REGISTRATION_WAIT_SECS="8", POCKET_RESPAWN_MIN="1",
                 FAKE_SERVICE=f'case "$FAKE_CMD" in *conduwuit*) exec python3 "{tmp_path}/server.py" "{toml}" {port} ;; esac; exec sleep 300')
    u.toml = toml
    r = u.run("install.sh")
    assert r.returncode == 0, r.stderr
    assert "registration is OPEN" not in r.stderr and setting(u) == "false"
    yield u
    u.stop_all()


def setting(u):
    lines = [line for line in u.toml.read_text().splitlines() if line.startswith("allow_registration")]
    assert len(lines) == 1
    return lines[0].split("=")[1].strip()


def token(u):
    lines = [line for line in u.toml.read_text().splitlines() if line.startswith("registration_token")]
    return lines[0].split('"')[1] if lines else None


def answer(u):
    try:
        urllib.request.urlopen(urllib.request.Request(u.env["MATRIX_HS_API"] + "/_matrix/client/v3/register", b"{}"), timeout=5)
    except urllib.error.HTTPError as e:
        return e.code
    except OSError:
        return 0


def wait_for(ready, seconds=10):
    end = time.time() + seconds
    while time.time() < end and not ready():
        time.sleep(0.1)
    assert ready()


def open_registration(u):
    u.log_argv_of("sed", "awk")
    r = u.run("ops/rotate-registration-token.sh")
    assert r.returncode == 0, r.stderr
    saved = (u.data / "secrets/registration-token.txt").read_text().strip()
    assert setting(u) == "true" and token(u) == saved and len(saved) == 32
    assert saved not in u.argv.read_text()                        # nor on any command line
    wait_for(lambda: answer(u) == 401)
    return saved


def test_closing_is_real_and_a_rerun_keeps_it(box):
    open_registration(box)
    r = box.run("ops/close-registration.sh")
    assert r.returncode == 0, r.stderr
    assert "refuses new accounts" in r.stderr and answer(box) == 403
    assert setting(box) == "false" and token(box) is None
    assert not (box.data / "secrets/registration-token.txt").exists()
    for args in ((), ("--force",)):
        r = box.run("install.sh", *args)
        assert r.returncode == 0 and "OPEN" not in r.stderr
        assert setting(box) == "false"


def test_a_rerun_keeps_an_open_registration_and_says_so(box):
    before = open_registration(box)
    for args in ((), ("--force",)):
        r = box.run("install.sh", *args)
        assert r.returncode == 0, r.stderr
        assert "registration is OPEN" in r.stderr and "close-registration.sh" in r.stderr
        assert setting(box) == "true" and token(box) == before
    assert before not in box.argv.read_text()


def test_a_server_that_still_runs_with_the_old_setting_is_restarted(box):
    """`install.sh --force` of v1.1.0 closed the config but left the server open."""
    open_registration(box)
    box.toml.write_text(box.toml.read_text().replace("allow_registration = true", "allow_registration = false"))
    r = box.run("ops/close-registration.sh")
    assert r.returncode == 0, r.stderr
    assert answer(box) == 403


def test_closing_fails_loudly_if_the_server_stays_open(box):
    box.env["FAKE_SERVICE"] = box.env["FAKE_SERVICE"].replace(str(box.toml), str(box.tmp / "always-open"))
    (box.tmp / "always-open").write_text("allow_registration = true\n")
    open_registration(box)
    r = box.run("ops/close-registration.sh", REGISTRATION_WAIT_SECS="3")
    assert r.returncode != 0 and "still accepts" in r.stderr


@pytest.mark.parametrize("still_running", [True, False])
def test_closing_when_the_restart_is_refused(box, still_running):
    """Closed in the config is only good enough if no server runs with the old one."""
    open_registration(box)
    if not still_running:
        box.lib("unsupervise matrix")
        wait_for(lambda: answer(box) == 0)
    (box.state / "panic").write_text("hard\n")
    r = box.run("ops/close-registration.sh")
    assert setting(box) == "false"
    if still_running:
        assert r.returncode != 0 and "still accepts new accounts" in r.stderr and "panic" in r.stderr
    else:
        assert r.returncode == 0 and "from its next start" in r.stderr


def test_rotate_all_does_not_reopen(box):
    assert box.run("ops/rotate-registration-token.sh", "--if-open").returncode == 0
    assert setting(box) == "false" and not (box.data / "secrets/registration-token.txt").exists()
    assert "rotate-registration-token.sh\" --if-open" in (box.repo / "scripts/ops/rotate-all.sh").read_text()
    first = open_registration(box)
    assert box.run("ops/rotate-registration-token.sh", "--if-open").returncode == 0
    assert setting(box) == "true" and token(box) != first


def test_no_old_token_stays_in_the_backup_folder(box):
    tokens = [open_registration(box), open_registration(box)]
    assert not [f for f in (box.data / "backups").rglob("*") if f.is_file() and any(t in f.read_text() for t in tokens)]


def test_the_rest_of_the_config_survives(box):
    before = [line for line in box.toml.read_text().splitlines() if "registration" not in line]
    open_registration(box)
    box.run("ops/close-registration.sh")
    assert [line for line in box.toml.read_text().splitlines() if "registration" not in line] == before
    assert box.toml.read_text().index("allow_registration") < box.toml.read_text().index("[global.oauth]")


def test_the_terminal_menu_can_close_it(box):
    open_registration(box)
    shutil.copy(REPO_ROOT / "pocket.sh", box.repo)
    p = subprocess.run(["bash", str(box.repo / "pocket.sh")], env=box.env, input="9\n7\n\nb\nq\n",
                       capture_output=True, text=True, timeout=60)
    assert p.returncode == 0, p.stderr
    assert setting(box) == "false"
