"""tests/test_mail_store.py — one mail store, on internal storage, seen by everything that uses it.

Up to v1.1.0 the store was on the SD card, and only the Maddy server had it mounted: the
drain and webmail asked an empty database which mailboxes exist.
"""
import os
import re
import signal
import socket
import subprocess
import time

import pytest

from test_app_installers import REPO_ROOT, Phone, phone  # noqa: F401  (phone is a fixture)

TARGET = ":/opt/maddy/state"
# Keeps its mailboxes in the state directory, the way Maddy does.
MADDY = r"""#!/usr/bin/env python3
import os, signal, sys
state = os.environ["FAKE_STATE"]
os.makedirs(state, exist_ok=True)
def read(f):
    return open(f"{state}/{f}").read() if os.path.exists(f"{state}/{f}") else ""
a = sys.argv[1:]
if a == ["version"]: print("1")
elif a == ["run"]: signal.pause()
elif a[1] == "list": print(read(a[0]), end="")
elif a[1] == "create":
    if a[0] == "creds": sys.stdin.readline()
    open(f"{state}/{a[0]}", "a").write(a[-1] + "\n")
"""
DRAIN = f"""import importlib.util, os, time
s = importlib.util.spec_from_file_location("d", {str(REPO_ROOT / "scripts/email/mail-drain.py")!r})
d = importlib.util.module_from_spec(s); s.loader.exec_module(d)
open(os.environ["FAKE_ROOT"] + "/drain-saw", "w").write(" ".join(sorted(d.maddy_users())))
time.sleep(300)
"""


@pytest.fixture
def mail(phone):  # noqa: F811
    maddy = phone.root / "opt/maddy/maddy"
    maddy.parent.mkdir()
    maddy.write_text(MADDY)
    maddy.chmod(0o755)
    (phone.repo / "scripts/email/mail-drain.py").write_text(DRAIN)
    secrets = phone.data / "secrets"
    secrets.mkdir()
    (secrets / "mail-r2.env").write_text("R2_ACCOUNT_ID=x\nR2_ACCESS_KEY_ID=x\nR2_SECRET_ACCESS_KEY=x\n")
    (secrets / "mail-relay.env").write_text("RESEND_API_KEY=x\n")
    phone.imap = socket.create_server(("127.0.0.1", 0))
    phone.env.update(MADDY_VERSION="1", MAIL_IMAP_PORT=str(phone.imap.getsockname()[1]))
    phone.old, phone.new = phone.data / "mail/maddy-state", phone.home / ".pocket/maddy"
    phone.new.rmdir()
    return phone


def fill(store, text="mail"):
    (store / "messages").mkdir(parents=True)
    (store / "imapsql.db").write_text(text)
    (store / "messages/0a1b").write_text(text * 1000)


def v110(p):
    """A running v1.1.0 mail server: its store on the card, bound by the recorded command."""
    fill(p.old)
    p.bash(f'supervise maddy -- bash -c "sleep 300" x --bind "{p.old}{TARGET}"; supervise mail-drain -- sleep 300')
    p.pid("maddy"), p.pid("mail-drain")


def move(p, **env):
    return subprocess.run(["bash", str(p.repo / "scripts/ops/migrate-mail.sh")], env={**p.env, **env},
                          stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=60)


def in_use(p):
    return [x[:-len(TARGET)] for x in (p.state / "maddy.cmd").read_text().splitlines() if x.endswith(TARGET)]


def same(a, b):
    return subprocess.run(["diff", "-r", str(a), str(b)]).returncode == 0


def test_the_drain_and_webmail_see_the_servers_mailboxes(mail):
    mail.install("steps/85-install-email.sh")
    mail.install("steps/86-install-webmail.sh")
    saw = mail.root / "drain-saw"
    for _ in range(100):
        if saw.exists() and saw.read_text():
            break
        time.sleep(0.05)
    assert saw.read_text() == "admin inbox"
    session = (mail.state / "snappymail-fpm.cmd").read_text().split("\n--\n")[0].split("\n")
    out = subprocess.run([*session, "--", "bash", "-c", "cd /opt/maddy && ./maddy imap-acct list"],
                         env=mail.env, capture_output=True, text=True).stdout
    assert "admin@mail.my.example.org" in out


def test_the_installer_moves_a_v110_store_and_keeps_the_mail(mail):
    v110(mail)
    mail.install("steps/85-install-email.sh")
    assert (mail.new / "messages/0a1b").read_text() == "mail" * 1000
    assert (mail.old / "messages/0a1b").exists()                 # the old copy is the user's to delete
    assert in_use(mail) == [str(mail.new)]
    (mail.new / "messages/new").write_text("arrived later")
    mail.install("steps/85-install-email.sh")                    # a re-run leaves the store alone
    assert (mail.new / "messages/new").exists() and in_use(mail) == [str(mail.new)]


def test_moving_stops_the_writers_and_starts_them_again(mail):
    v110(mail)
    before = mail.pid("maddy"), mail.pid("mail-drain")
    assert move(mail).returncode == 0
    assert same(mail.old, mail.new) and in_use(mail) == [str(mail.new)]
    assert oct(mail.new.stat().st_mode & 0o777) == "0o700"
    assert mail.pid("maddy") != before[0] and mail.pid("mail-drain") != before[1]
    assert not list(mail.state.glob("*.held")) and not list(mail.new.parent.glob("maddy.*"))


@pytest.mark.parametrize("tool", ["cp", "mv"])
def test_an_interrupted_move_loses_nothing(mail, tmp_path, tool):
    """Killed while copying (cp), or with a complete copy that is not in use yet (mv)."""
    v110(mail)
    stub = tmp_path / "stub"
    stub.mkdir()
    real = subprocess.run(["bash", "-c", f"command -v {tool}"], capture_output=True, text=True).stdout.strip()
    (stub / tool).write_text(f'#!/bin/bash\n{real} "$@"\n' + ("" if tool == "mv" else
                             f'rm -f "{mail.new}.partial/imapsql.db"\n') + f"touch {stub}/reached\nsleep 60\n")
    (stub / tool).chmod(0o755)
    p = subprocess.Popen(["bash", str(mail.repo / "scripts/ops/migrate-mail.sh")], start_new_session=True,
                         env={**mail.env, "PATH": f"{stub}:{mail.env['PATH']}"},
                         stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    for _ in range(200):
        if (stub / "reached").exists():
            break
        time.sleep(0.05)
    os.killpg(p.pid, signal.SIGKILL)
    p.wait()
    assert in_use(mail) == [str(mail.old)]                       # what the watchdog would start
    mail.bash('mapfile -t c < "$POCKET_STATE_DIR/maddy.cmd"; supervise maddy -- "${c[@]}"')
    (mail.old / "messages/late").write_text("arrived in between")
    assert move(mail).returncode == 0
    assert same(mail.old, mail.new) and (mail.new / "messages/late").exists()
    assert in_use(mail) == [str(mail.new)]


def test_a_failed_copy_leaves_the_old_store_running(mail, tmp_path):
    v110(mail)
    stub = tmp_path / "stub"
    stub.mkdir()
    (stub / "cp").write_text("#!/bin/sh\nexit 1\n")
    (stub / "cp").chmod(0o755)
    r = move(mail, PATH=f"{stub}:{mail.env['PATH']}")
    assert r.returncode != 0 and not mail.new.exists()
    assert in_use(mail) == [str(mail.old)] and mail.bash("_supervisor_alive $POCKET_STATE_DIR/maddy.pid maddy").returncode == 0


def test_going_back_to_v110_and_forward_again_takes_the_newest_mail(mail):
    v110(mail)
    fill(mail.new, "older copy")
    assert move(mail).returncode == 0
    assert same(mail.old, mail.new)
    (kept,) = mail.new.parent.glob("maddy.replaced-*")
    assert (kept / "imapsql.db").read_text() == "older copy"


def test_no_empty_store_when_the_card_is_missing(mail):
    v110(mail)
    subprocess.run(["rm", "-r", str(mail.old)], check=True)
    r = move(mail)
    assert r.returncode != 0 and re.search("card", r.stderr) and not mail.new.exists()
