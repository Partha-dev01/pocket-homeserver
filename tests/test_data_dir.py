"""tests/test_data_dir.py: DATA_DIR is missing, or somebody can make it anew.

The pidfiles, a panic and the backups are in it. A script that made an empty one in its place found no pidfiles and
started everything a second time, and the backup saved the emptiness. A phone that works must never be refused.
"""
import os
import shutil
import subprocess

import pytest

from fake_userland import Userland

CORE = ("matrix", "caddy", "cloudflared")
NOT_THERE, ANOTHER = "is not there", "is not the folder of this server"


@pytest.fixture()
def phone(tmp_path):
    """State and logs are in DATA_DIR, as on every phone, and the chat has a database."""
    u = Userland(tmp_path)
    for name in ("POCKET_STATE_DIR", "POCKET_LOG_DIR"):
        del u.env[name]
    u.state.rmdir(), u.logs.rmdir()
    u.state, u.logs = u.data / "state", u.data / "logs"
    u.db = u.root / "var/lib/conduwuit/db"
    u.db.mkdir(parents=True)
    (u.db / "CURRENT").write_text("MANIFEST-1\n")
    memos = u.home / ".pocket/memos"
    memos.mkdir(parents=True)
    (memos / "memos_prod.db").write_bytes(b"SQLite format 3\0" + b"x" * 5000)
    yield u
    for line in supervisors(u):
        subprocess.run(["kill", "-KILL", "--", f"-{line.split()[0]}"], capture_output=True)
    u.stop_all()


def supervisors(u):
    """From the process list: the pidfiles are what is missing."""
    out = subprocess.run(["pgrep", "-af", " _sv "], capture_output=True, text=True).stdout.splitlines()
    return [line for line in out if str(u.tmp) in line]


def started(u):
    return sorted(line.split(" _sv ")[1].split()[0] for line in supervisors(u))


def files(u):
    return sorted(str(p.relative_to(u.data)) for p in u.data.rglob("*") if p.is_file())


@pytest.fixture()
def running(phone):
    phone.state.mkdir()
    (phone.state / "step-prereqs.done").touch()
    r = phone.run("start-stack.sh")
    assert r.returncode == 0, r.stderr
    assert started(phone) == sorted(CORE)
    return phone


def renamed(u):
    u.data.rename(u.tmp / "old")


def emptied(u):
    renamed(u)
    u.data.mkdir()


def emptied_while_the_panel_goes_on(u):
    """It writes its log, its key for the sessions and the wrong passwords, and the user filter its list, without asking anybody."""
    emptied(u)
    for name in ("logs/admin-audit.log", "secrets/adminweb-session.bin", "secrets/private-users.txt", "auth-gw/authgw-session-epoch", "state/adminweb-fails.json", "state/matrix.degraded"):
        (u.data / name).parent.mkdir(exist_ok=True)
        (u.data / name).write_text("x")


def all_but_the_hidden_files(u):
    """rm -rf DATA_DIR/*, or a file manager that doesn't show them."""
    renamed(u)
    u.data.mkdir()
    for f in (u.tmp / "old").glob(".*"):
        f.rename(u.data / f.name)
    (u.data / ".nomedia").touch()


def another_card(u):
    emptied(u)
    (u.data / "DCIM").mkdir()
    (u.data / "DCIM/photo.jpg").write_text("x")


def back(u):
    if u.data.exists():
        subprocess.run(["rm", "-rf", str(u.data)], check=True)
    (u.tmp / "old").rename(u.data)


@pytest.mark.parametrize("how,says", [(renamed, NOT_THERE), (emptied, ANOTHER), (all_but_the_hidden_files, ANOTHER), (emptied_while_the_panel_goes_on, ANOTHER), (another_card, ANOTHER)])
def test_without_the_folder_nothing_starts_and_nothing_is_made(running, how, says):
    how(running)
    before = files(running) if running.data.exists() else None
    for script, *args in (("start-stack.sh",), ("start-stack.sh", "--auto"), ("ops/backup-apps.sh",), ("ops/backup-db.sh",), ("ops/backup-all.sh",),
                          ("ops/restart.sh", "caddy"), ("ops/restore-app.sh", "memos", "--from=/dev/null"), ("steps/00-prereqs.sh",), ("apps/memos.sh",),
                          ("ops/rotate-registration-token.sh", "-q"), ("ops/rotate-authgw-rs.sh", "new"), ("ops/rotate-admin-password.sh",), ("sites/site-webhook-secret.sh", "blog")):
        r = running.run(script, *args)
        assert r.returncode != 0, script
        assert says in r.stderr or script == "ops/restore-app.sh", (script, r.stderr)
    assert started(running) == sorted(CORE)
    assert (files(running) if running.data.exists() else None) == before
    back(running)
    r = running.run("start-stack.sh", "--auto")
    assert r.returncode == 0 and r.stderr.count("already running") == len(CORE), r.stderr
    assert started(running) == sorted(CORE)


def test_the_sites_are_listed_but_not_changed(running):
    """They are in the Debian system. Only the jobs and the lock are in DATA_DIR."""
    index = running.root / "var/www/sites/blog/releases/20260101T000000Z-abcd/index.html"
    index.parent.mkdir(parents=True)
    index.write_text("blog")
    (running.root / "var/www/sites/blog/current").symlink_to("releases/20260101T000000Z-abcd")
    renamed(running)
    assert running.run("sites/site-list.sh").returncode == 0
    for script, *args in (("site-delete.sh", "blog", "--yes"), ("site-rollback.sh", "blog"), ("site-deploy.sh", "blog", "/dev/null"), ("site-gc.sh",)):
        r = running.run(f"sites/{script}", *args)
        assert r.returncode != 0 and NOT_THERE in r.stderr, (script, r.stderr)
    assert index.exists() and not running.data.exists()
    back(running)


@pytest.mark.parametrize("how", [renamed, emptied, all_but_the_hidden_files])
def test_a_panic_is_not_forgotten(running, how):
    assert running.run("ops/panic-hard.sh").returncode == 0
    how(running)
    running.run("watchdog.sh")
    assert started(running) == []
    back(running)
    running.run("watchdog.sh")
    assert started(running) == []


@pytest.mark.parametrize("how", [renamed, emptied])
@pytest.mark.parametrize("level,left", [("hard", ["adminweb"]), ("soft", ["adminweb", "caddy", "matrix"])])
def test_an_emergency_stop_without_the_folder(running, how, level, left):
    """The pidfiles are gone with it. The stop still holds when the folder is back, until somebody starts the server."""
    assert running.lib("supervise adminweb -- sleep 300").returncode == 0
    other = subprocess.Popen(["setsid", "bash", "-c", "sleep 300; :", "_sv", "matrix", str(running.tmp)], env={**running.env, "POCKET_ROOT": "/another/server"})
    try:
        how(running)
        r = running.run(f"ops/panic-{level}.sh", POCKET_STOP_SECS="5")
        assert r.returncode == 0 and "restart the phone" in r.stderr, r.stderr
        assert started(running) == sorted([*left, "matrix"]) and other.poll() is None, "only what this folder has started"
        assert not running.data.exists() or files(running) == []
    finally:
        os.killpg(other.pid, 9)
        other.wait()
    assert running.run("start-stack.sh").returncode != 0
    back(running)
    r = running.run("start-stack.sh", "--auto")
    assert r.returncode == 0 and started(running) == left and running.lib("panic_mode").stdout == f"{level}\n", r.stderr
    assert running.run("start-stack.sh").returncode == 0 and started(running) == sorted([*CORE, "adminweb"])
    assert running.run("start-stack.sh", "--auto").returncode == 0 and running.lib("panic_mode").stdout == ""


def test_a_start_ends_such_a_stop_also_beside_the_watchdog(running):
    """The watchdog had read the record and wrote it down in its place, after the owner's start had taken both away: the next reboot started nothing."""
    aside = running.home / ".pocket/panic-without-data-dir"
    aside.mkdir(parents=True)
    (aside / "panic").write_text("hard\n")
    r = running.lib('panic_mode; echo then; cat() { command cat "$@"; panic_clear; }; state_writable; panic_mode >/dev/null; unset -f cat; panic_mode')
    assert r.stdout == "hard\nthen\n", r.stdout


@pytest.mark.parametrize("here,aside,mode", [("soft", "hard", "hard"), ("hard", "soft", "hard"), ("", "hard", "hard"), ("soft", "", "soft"), (None, "", "soft"), (None, None, "")])
def test_of_two_emergency_stops_the_harder_one_holds(running, here, aside, mode):
    for folder, text in ((running.state, here), (running.home / ".pocket/panic-without-data-dir", aside)):
        folder.mkdir(parents=True, exist_ok=True)
        if text is not None:
            (folder / "panic").write_text(text)
    assert running.lib("panic_mode").stdout.strip() == mode
    assert running.run("start-stack.sh").returncode == 0 and running.lib("panic_mode").stdout == ""


def test_an_emergency_stop_through_a_link_to_the_repository(running):
    """The boot launcher has started everything by the real path."""
    link = running.tmp / "link"
    link.symlink_to(running.repo)
    renamed(running)
    r = subprocess.run(["bash", str(link / "scripts/ops/panic-hard.sh")], env=running.env, capture_output=True, text=True, timeout=60)
    assert r.returncode == 0 and started(running) == [], r.stderr
    back(running)


@pytest.mark.parametrize("level", ["hard", "soft"])
def test_an_emergency_stop_that_finds_nothing_says_so(running, level):
    for line in supervisors(running):
        if level == "hard" or "_sv cloudflared " in line:
            subprocess.run(["kill", "-KILL", "--", f"-{line.split()[0]}"], check=True)
    renamed(running)
    r = running.run(f"ops/panic-{level}.sh")
    assert r.returncode != 0 and "NOTHING was stopped" in r.stderr and "restart the phone" in r.stderr
    assert "PANIC done" not in r.stderr and "survives" not in r.stderr
    back(running)
    running.run("watchdog.sh")
    assert "cloudflared" not in started(running), "it holds all the same"


# What 1.0.0, 1.1.0 and 1.1.1 leave there, each on its own: also a phone where most of it was cleaned away.
@pytest.mark.parametrize("left", ["state/step-prereqs.done", "state/userland-apt.done", "state/matrix.cmd", "binaries/cloudflared-linux-arm64",
                                  "backups/apps/memos-2026-01-01T04-00Z.tar.zst", "state/matrix.pid"])
def test_a_phone_of_an_older_version_is_not_refused(phone, left):
    (phone.data / left).parent.mkdir(parents=True, exist_ok=True)
    (phone.data / left).write_text("sleep\n300\n")
    r = phone.run("start-stack.sh", "--auto")
    assert r.returncode == 0, r.stderr
    assert set(CORE) <= set(started(phone))


def test_state_alone_may_be_deleted(running):
    (running.data / "binaries").mkdir()
    (running.data / "binaries/cloudflared-linux-arm64").write_text("x")
    subprocess.run(["rm", "-rf", str(running.state)], check=True)
    assert running.lib("state_writable").returncode == 0


@pytest.mark.parametrize("there", [True, False])
def test_a_fresh_phone_is_not_refused(phone, there):
    """Nothing to lose yet. Somebody may also run single steps by hand, in any order."""
    (phone.db / "CURRENT").unlink()
    if not there:
        phone.data.rmdir()
    r = phone.lib('supervise adminweb -- sleep 300')
    assert r.returncode == 0 and "started: adminweb" in r.stderr, r.stderr
    assert started(phone) == ["adminweb"] and phone.lib("data_dir_wrong").returncode == 1


@pytest.mark.skipif(not shutil.which("zstd"), reason="zstd not installed")
@pytest.mark.parametrize("there", [True, False])
@pytest.mark.parametrize("only", ["everything", "the chat"])
def test_a_new_phone_that_was_restored_is_not_refused(phone, there, only):
    """From archives somewhere else. Then the chat has a database, and nothing else has been in DATA_DIR."""
    (phone.root / "opt/conduwuit").mkdir(parents=True)
    (phone.root / "opt/conduwuit/conduwuit").write_text("#!/bin/sh\n")
    (phone.root / "opt/conduwuit/conduwuit").chmod(0o755)
    usb = phone.tmp / "usb"
    usb.mkdir()
    subprocess.run(["tar", "--zstd", "-cf", str(usb / "db.tar.zst"), "-C", str(phone.db.parent), "db"], check=True)
    shutil.rmtree(phone.db)
    subprocess.run(["tar", "--zstd", "-cf", str(usb / "rootfs.tar.zst"), "-C", str(phone.root.parent), "debian"], check=True)
    args = ["--db-only"] if only == "the chat" else [f"--rootfs={usb / 'rootfs.tar.zst'}"]
    if only == "everything":
        shutil.rmtree(phone.root)
    if not there:
        phone.data.rmdir()
    r = phone.run("ops/restore.sh", *args, f"--db={usb / 'db.tar.zst'}", "--confirm=ERASE-AND-RESTORE")
    assert r.returncode == 0 and (phone.db / "CURRENT").exists(), r.stderr
    for _ in range(2):
        r = phone.run("start-stack.sh", "--auto")
        assert r.returncode == 0 and started(phone) == sorted(CORE), r.stderr


def test_a_state_folder_somewhere_else_is_safe(phone):
    state = phone.home / "state"
    phone.data.rmdir()
    phone.env.update(POCKET_STATE_DIR=str(state), POCKET_LOG_DIR=str(phone.home / "logs"))
    r = phone.run("start-stack.sh", "--auto")
    assert r.returncode == 0, r.stderr
    assert started(phone) == sorted(CORE) and not phone.data.exists()


@pytest.mark.skipif(os.geteuid() == 0, reason="root can read and write everywhere")
@pytest.mark.parametrize("mode", [0o555, 0o000])
def test_a_card_that_fails_is_not_called_another_one(running, mode):
    for folder in (running.state, running.data):
        folder.chmod(mode)
    r = running.lib('data_dir_wrong && echo wrong; state_writable || echo "$STATE_UNWRITABLE"')
    for folder in (running.data, running.state):
        folder.chmod(0o755)
    assert "wrong" not in r.stdout.split() and "can't be written" in r.stdout


def stand_ins(u):
    for step in (*(u.repo / "scripts/steps").glob("*.sh"), u.repo / "scripts/render-config.sh", u.repo / "scripts/ops/doctor.sh"):
        step.write_text("exit 0\n")
    u.env["ADMIN_PASSWORD"] = "x"


def test_the_installer_asks_before_it_begins_anew(running):
    stand_ins(running)
    emptied(running)
    for args in ((), ("--force",)):
        r = running.run("install.sh", *args)
        assert r.returncode != 0 and ANOTHER in r.stderr and "install.sh --new-data-dir" in r.stderr
    assert running.run("install.sh", "--check").returncode == 0
    r = running.run("install.sh", "--new-data-dir")
    assert r.returncode != 0 and "still runs with the old folder" in r.stderr
    assert files(running) == [] and started(running) == sorted(CORE)
    for line in supervisors(running):                      # the phone is restarted
        subprocess.run(["kill", "-KILL", "--", f"-{line.split()[0]}"], check=True)
    assert running.run("start-stack.sh", "--auto").returncode != 0
    r = running.run("install.sh", "--new-data-dir")
    assert r.returncode == 0, r.stderr
    assert started(running) == sorted(CORE) and running.run("install.sh").returncode == 0
    assert "data-dir" not in running.run("install.sh", "--status").stdout
    assert running.run("install.sh", "--reset").returncode == 0 and running.lib("data_dir_wrong").returncode == 1


def test_a_new_path_on_purpose_is_told_how(running):
    """The folder of a new path doesn't exist yet. The message named only --force, which gave the same answer again."""
    stand_ins(running)
    new = running.tmp / "new/pocket"
    env = running.repo / ".env"
    env.write_text(env.read_text().replace(str(running.data), str(new)))
    r = running.run("install.sh", "--force")
    assert r.returncode != 0 and NOT_THERE in r.stderr and "install.sh --new-data-dir" in r.stderr and not new.exists(), r.stderr
    for line in supervisors(running):                      # the phone is restarted
        subprocess.run(["kill", "-KILL", "--", f"-{line.split()[0]}"], check=True)
    r = running.run("install.sh", "--new-data-dir")
    assert r.returncode == 0 and started(running) == sorted(CORE) and (new / "state/data-dir.done").exists(), r.stderr
    assert running.run("start-stack.sh", "--auto").returncode == 0


def test_a_first_install_that_broke_off_goes_on(phone):
    stand_ins(phone)
    (phone.db / "CURRENT").unlink()
    phone.data.rmdir()
    (phone.repo / "scripts/steps/10-install-userland.sh").write_text("exit 1\n")
    assert phone.run("install.sh").returncode != 0        # broken off
    (phone.db / "CURRENT").write_text("x")
    (phone.repo / "scripts/steps/10-install-userland.sh").write_text("exit 0\n")
    r = phone.run("install.sh")
    assert r.returncode == 0, r.stderr


def test_the_message_and_the_doctor_say_what_is_wrong(running):
    sent = running.tmp / "sent"
    running.stub("curl", f'#!/bin/bash\nprintf "%s\\n" "$*" >> "{sent}"\n')
    running.dotenv("ENABLE_ALERTS=true\nPOCKET_ALERT_CMD='curl -fsS -d \"$POCKET_ALERT_SERVICE\" https://ntfy.example.org/x'\n")
    emptied(running)
    running.run("ops/alerts.sh", "check", TERMUX_API_WAIT_SECS="1")
    assert "(DATA_DIR) is empty" in sent.read_text()
    assert ANOTHER in running.run("ops/doctor.sh", FAKE_SERVICE="exit 0").stdout
    back(running)
    sent.unlink()
    running.run("ops/alerts.sh", "check", TERMUX_API_WAIT_SECS="1")
    assert "works again" in sent.read_text()
