"""tests/test_accounts.py — the first chat account, and invites that let in one person each.

The real scripts run against fake_homeserver.py, which answers like the real server.
"""
import hashlib
import importlib.util
import json
import os
import pty
import shutil
import socket
import subprocess
import time
import urllib.error
import urllib.request

import pytest

from fake_userland import REPO_ROOT, Userland

ADMIN, INVITE, ROTATE, CLOSE = ("bootstrap/create-admin.sh", "ops/user-invite.sh", "ops/rotate-registration-token.sh", "ops/close-registration.sh")


class Phone(Userland):
    def __init__(self, tmp):
        binary = tmp / "server"
        binary.write_text("#!/bin/sh\necho continuwuity 1\n")
        sha = hashlib.sha256(binary.read_bytes()).hexdigest()
        super().__init__(tmp, f"CW_VER=1\nCW_URL=file://{binary}\nCW_SHA256={sha}\n")
        with socket.socket() as s:
            s.bind(("127.0.0.1", 0))
            port = s.getsockname()[1]
        self.toml, self.db = self.root / "etc/conduwuit/conduwuit.toml", tmp / "db.json"
        self.creds, self.invites = self.data / "secrets/admin-credentials.env", self.data / "secrets/invite-tokens.txt"
        self.url = f"http://127.0.0.1:{port}/_matrix/client/v3"
        self.env.update(MATRIX_HS_API=f"http://127.0.0.1:{port}", REGISTRATION_WAIT_SECS="8", POCKET_RESPAWN_MIN="1",
                        FAKE_SERVICE=f'case "$FAKE_CMD" in *conduwuit*) exec python3 "{REPO_ROOT}/tests/fake_homeserver.py" '
                                     f'"{self.toml}" {port} "{self.db}" ;; esac; exec sleep 300')
        shutil.copy(REPO_ROOT / "pocket.sh", self.repo)
        self.ok("steps/40-install-matrix.sh")

    def start(self):
        self.ok("start-stack.sh")
        self.wait()

    def wait(self):
        end = time.time() + 15
        while time.time() < end:
            if self.register()[0]:
                return
            time.sleep(0.1)
        raise AssertionError((self.logs / "matrix.log").read_text())

    def ok(self, *args, **kw):
        r = self.run(*args, **kw)
        assert r.returncode == 0, r.stderr
        return r

    def post(self, path, body):
        try:
            with urllib.request.urlopen(urllib.request.Request(self.url + path, json.dumps(body).encode()), timeout=5) as r:
                return r.status, json.loads(r.read())
        except urllib.error.HTTPError as e:
            return e.code, json.loads(e.read())
        except OSError:
            return 0, {}

    def register(self, name=None, invite=None):
        code, body = self.post("/register", {})
        if name is None or code != 401:
            return code, body
        return self.post("/register", {"username": name, "password": "a-password", "auth": {
            "type": "m.login.registration_token", "token": invite, "session": body["session"]}})

    def users(self):
        return json.loads(self.db.read_text())["users"]

    def setting(self):
        return self.lib('. "$POCKET_ROOT/scripts/lib/registration.sh"; registration_state').stdout.strip()

    def saved(self):
        return dict(line.split("=", 1) for line in self.creds.read_text().splitlines())

    def invite(self, *args):
        return self.ok(INVITE, *args).stdout.split()


@pytest.fixture
def new(tmp_path):
    """A phone right after the installer: the server runs and has no account."""
    phone = Phone(tmp_path)
    phone.start()
    yield phone
    phone.stop_all()


@pytest.fixture
def phone(new):
    """The same with the first account."""
    new.ok(ADMIN)
    return new


@pytest.fixture
def used(tmp_path):
    """An older install: accounts, but nothing of ours signed in to the administrator's."""
    phone = Phone(tmp_path)
    phone.db.write_text(json.dumps({"users": {"boss": "boss's $pass", "kim": "kim-password"}, "admins": ["boss"], "invites": []}))
    phone.start()
    yield phone
    phone.stop_all()


# ── the first account ────────────────────────────────────────────────────────

def test_the_first_account_and_then_nobody(new):
    new.lib("unsupervise matrix")                                      # every start writes another token into the log
    new.start()
    assert (new.logs / "matrix.log").read_text().count("using the registration token") == 2
    new.log_argv_of("curl", "jq", "python3", "sed", "openssl")
    r = new.ok(ADMIN)
    creds = new.saved()
    chosen = creds["ADMIN_PASS"].strip("'")
    assert new.users() == {"admin": chosen} and creds["ADMIN_MXID"] == "@admin:example.org"
    assert new.creds.stat().st_mode & 0o777 == 0o600
    assert new.setting() == "closed" and new.register()[0] == 403
    first = (new.logs / "matrix.log").read_text().split("\x1b[1;32m")[-1].split("\x1b")[0]
    for secret in (chosen, creds["ADMIN_TOKEN"], first):
        assert secret not in new.argv.read_text() and secret not in r.stdout + r.stderr
    assert "nothing to do" in new.ok(ADMIN).stderr and len(new.users()) == 1


def test_name_and_password_typed_on_a_terminal(new):
    ours, theirs = pty.openpty()
    p = subprocess.Popen(["bash", str(new.repo / "scripts" / ADMIN)], env=new.env, stdin=theirs, stderr=subprocess.PIPE, stdout=subprocess.PIPE)
    os.write(ours, b"ana\nshort\nlong 'enough' $1\nsomething else\nlong 'enough' $1\nlong 'enough' $1\n")
    out, err = p.communicate(timeout=60)
    assert p.returncode == 0, err
    assert b"too short" in err and b"different" in err
    assert new.users() == {"ana": "long 'enough' $1"}
    assert "ADMIN_PASS" not in new.saved() and "enough" not in new.creds.read_text()


def test_a_shared_token_before_the_first_account_is_refused(new):
    """The server ignores it until then; SETUP.md of v1.1.0 told people to use it."""
    r = new.run(ROTATE)
    assert r.returncode != 0 and "create-admin.sh" in r.stderr
    assert new.setting() == "closed"


def test_an_older_install_signs_in_and_registers_nobody(used):
    before = used.users()
    r = used.run(ADMIN)
    assert r.returncode != 0 and "terminal" in r.stderr
    r = used.run(ADMIN, ADMIN_MATRIX_USER="kim", ADMIN_MATRIX_PASS="kim-password")
    assert r.returncode != 0 and "not an administrator" in r.stderr
    assert not used.creds.exists() and json.loads(used.db.read_text())["access"] == {}
    r = used.run(ADMIN, ADMIN_MATRIX_USER="boss", ADMIN_MATRIX_PASS="wrong")
    assert r.returncode != 0 and "Invalid identifier or password" in r.stderr
    used.ok(ADMIN, ADMIN_MATRIX_USER="boss", ADMIN_MATRIX_PASS="boss's $pass")
    assert used.users() == before and used.setting() == "closed"
    assert used.saved()["ADMIN_MXID"] == "@boss:example.org" and "ADMIN_PASS" not in used.saved()
    assert len(used.invite()) == 1


# ── invites ──────────────────────────────────────────────────────────────────

def test_an_invite_lets_in_one_person_once(phone):
    pid = (phone.state / "matrix.pid").read_text()
    phone.log_argv_of("curl", "jq", "sed")
    token, = phone.invite()
    assert token in phone.invites.read_text() and phone.invites.stat().st_mode & 0o777 == 0o600
    assert phone.register("eve", "guess")[0] == 401
    assert phone.register("bob", token)[0] == 200
    assert phone.register("carol", token)[0] == 403 and phone.register()[0] == 403
    assert sorted(phone.users()) == ["admin", "bob"]
    assert (phone.state / "matrix.pid").read_text() == pid             # nobody's chat was interrupted
    assert phone.saved()["ADMIN_TOKEN"] not in phone.argv.read_text()


def test_several_invites_at_once(phone):
    tokens = phone.invite("40")
    assert len(set(tokens)) == 40
    assert [phone.register(f"u{n}", t)[0] for n, t in enumerate(tokens[:3])] == [200] * 3
    for bad in ("0", "100", "-1", "x", "1; id"):
        assert phone.run(INVITE, bad).returncode != 0


def test_closing_ends_unused_invites_for_good(phone):
    old, = phone.invite()
    assert phone.setting() == "invites"
    phone.ok(CLOSE)
    assert phone.setting() == "closed" and phone.register("eve", old)[0] == 403
    new, = phone.invite()
    assert phone.register("eve", old)[0] == 401
    assert phone.register("bob", new)[0] == 200


def test_a_shared_token_does_not_bring_old_invites_back(phone):
    """The server keeps an unused invite when registration is closed, and took it again as soon as a shared token opened it."""
    old, = phone.invite()
    r = phone.ok(CLOSE)
    assert old not in json.loads(phone.db.read_text())["invites"] and "cancelled" in r.stderr
    phone.ok(ROTATE)
    phone.wait()
    assert phone.setting() == "open" and phone.register("eve", old)[0] == 401 and "eve" not in phone.users()


def test_a_shared_token_ends_what_an_older_version_left(phone):
    """Registration was closed before the scripts cancelled anything."""
    old, = phone.invite()
    phone.lib('. "$POCKET_ROOT/scripts/lib/registration.sh"; set_registration closed; export DATA_DIR; matrix_admin server reload-config')
    assert phone.register()[0] == 403 and old in json.loads(phone.db.read_text())["invites"]
    phone.ok(ROTATE)
    phone.wait()
    assert phone.register("eve", old)[0] == 401


def test_a_new_shared_token_leaves_the_invites_that_work_now(phone):
    now, = phone.invite()
    phone.ok(ROTATE)
    phone.wait()
    assert phone.register("bob", now)[0] == 200


@pytest.mark.parametrize("why", ["no administrator", "stopped"])
def test_old_invites_that_can_not_be_cancelled_are_named(phone, why):
    phone.invite()
    creds = phone.creds.read_text()
    if why == "stopped":
        phone.lib("unsupervise matrix")
    else:
        phone.creds.unlink()
    r = phone.ok(CLOSE)
    assert phone.setting() == "closed" and "could not be cancelled" in r.stderr and "close-registration.sh" in r.stderr
    assert "invites are cancelled" not in r.stderr
    phone.creds.write_text(creds)                                      # what the script says is left to do
    if why == "stopped":
        phone.start()
    assert "invites are cancelled" in phone.ok(CLOSE).stderr and json.loads(phone.db.read_text())["invites"] == []


def test_a_rerun_of_the_installer_keeps_invites_valid(phone):
    token, = phone.invite()
    phone.ok("steps/40-install-matrix.sh")
    assert phone.setting() == "invites"
    phone.lib("unsupervise matrix")
    phone.start()
    assert phone.register("bob", token)[0] == 200


def test_a_shared_token_stays_valid_beside_an_invite(phone):
    phone.ok(ROTATE)
    phone.wait()
    shared = (phone.data / "secrets/registration-token.txt").read_text().strip()
    token, = phone.invite()
    assert phone.setting() == "open"
    assert phone.register("bob", token)[0] == 200 and phone.register("carol", shared)[0] == 200


def test_an_invite_starts_nothing_during_a_panic(phone):
    phone.lib("panic_set hard; unsupervise matrix")
    r = phone.run(INVITE)
    assert r.returncode != 0 and "not running" in r.stderr
    assert not phone.running("matrix") and phone.setting() == "closed"


def test_an_invite_waits_for_a_server_that_was_just_started(phone):
    """As it is right after a backup."""
    phone.lib("unsupervise matrix")
    phone.env["FAKE_SERVICE"] = "sleep 4; " + phone.env["FAKE_SERVICE"]
    phone.ok("start-stack.sh")
    assert phone.register()[0] == 0
    assert len(phone.invite()) == 1


def test_a_server_that_missed_the_new_config_is_told_again(phone):
    phone.lib('. "$POCKET_ROOT/scripts/lib/registration.sh"; set_registration invites')
    token, = phone.invite()
    assert phone.register("bob", token)[0] == 200


def test_the_menu_and_the_admin_bot_make_invites(phone, monkeypatch):
    p = subprocess.run(["bash", str(phone.repo / "pocket.sh")], env=phone.env, input="12\n2\n\nb\nq\n", capture_output=True, text=True, timeout=60)
    assert p.returncode == 0, p.stderr
    first = phone.invites.read_text().split()[0]
    assert first in p.stdout and phone.register("bob", first)[0] == 200

    for name, value in {**phone.env, "BOT_TOKEN": "t", "ADMIN_ROOM": "!ops", "ADMIN_MXID": "@op:example.org",
                        "POCKET_ROOT": str(phone.repo), "DATA_DIR": str(phone.data)}.items():
        monkeypatch.setenv(name, value)
    spec = importlib.util.spec_from_file_location("bot_under_test", phone.repo / "scripts/adminbot/bot.py")
    bot = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(bot)
    said = []
    monkeypatch.setattr(bot, "send", lambda text, html=None: said.append(text))
    bot.handle({"sender": "@eve:example.org", "content": {"body": "!invite-token"}})
    assert said == []
    bot.handle({"sender": "@op:example.org", "content": {"body": "!invite-token"}})
    second = phone.invites.read_text().splitlines()[1].split()[0]
    assert second in said[-1] and phone.register("carol", second)[0] == 200


def test_an_update_of_the_template_reaches_the_server(phone):
    rendered = phone.repo / "config/rendered/conduwuit.toml"
    rendered.write_text('[global]\nserver_name = "example.org"\nallow_registration = false\n')
    os.utime(rendered, (1, 1))
    phone.ok("steps/40-install-matrix.sh")
    assert '[global.oauth]\ncompatibility_mode = "disabled"' in phone.toml.read_text()


def test_a_failed_command_is_not_a_success(phone):
    r = phone.lib('. "$POCKET_ROOT/scripts/lib/registration.sh"; export DATA_DIR; matrix_admin token issue --once')
    assert r.returncode == 1 and "has been disabled" in r.stdout
    assert "announcements" not in r.stdout                             # said by the server, but not to us
