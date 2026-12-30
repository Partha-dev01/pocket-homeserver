"""tests/test_alerts.py — one message when something goes wrong, one when it is over.

ops/alerts.sh runs as it does from the watchdog. The channel writes into a file, the
battery command and the services are stand-ins.
"""
import http.server
import json
import os
import shutil
import subprocess
import threading
import time

import pytest

from fake_userland import REPO_ROOT, Userland

# What setup.sh writes for ntfy, and what the template suggested by hand.
NTFY = ('POCKET_ALERT_CMD=\'curl -fsS -m10 -H "Title: pocket-homeserver DEGRADED" -d "service $POCKET_ALERT_SERVICE crash-looping '
        '(rc=$POCKET_ALERT_RC, fails=$POCKET_ALERT_FAILS)" https://ntfy.example.org/my-secret-topic\'\n')
BY_HAND = 'POCKET_ALERT_CMD=\'curl -fsS -m10 -d "pocket: $POCKET_ALERT_SERVICE crash-looping (rc=$POCKET_ALERT_RC)" ntfy.example.org/my-secret-topic\'\n'
PING = "POCKET_ALERT_CMD='curl -fsS -m10 https://hc.example.org/my-secret-id/fail'\n"
FINE = {"plugged": "PLUGGED_AC", "percentage": 80, "temperature": 30.0}


class Phone(Userland):
    def __init__(self, tmp):
        super().__init__(tmp)
        self.sent, self.file = tmp / "sent", self.home / ".pocket/health/health.json"
        self.curl()
        self.battery(**FINE)
        self.config()
        self.env.update(ALERT_TUNNEL_WAIT="0", TERMUX_API_WAIT_SECS="1", FAKE_CONNECTIONS="4")
        self.backup("db", "db")
        self.processes = []

    def start(self, name):
        p = subprocess.Popen(["bash", "-c", "read -r _", "_sv", name], stdin=subprocess.PIPE)
        self.processes.append(p)
        (self.state / f"{name}.pid").write_text(f"{p.pid}\n")

    def stop(self, name):
        (self.state / f"{name}.pid").unlink()

    def curl(self, fails=False):
        """Local questions get an answer; everything else is a message and goes into `sent`."""
        self.stub("curl", f"""#!/bin/bash
case "$*" in
  *ready*) echo '{{"readyConnections":'"$FAKE_CONNECTIONS"'}}'; exit 0 ;;
  *127.0.0.1*) [ ! -e "{self.tmp}/silent" ] || exit 28; exit 0 ;;
esac
{'echo "curl: (22) https://ntfy.example.org/my-secret-topic said 404" >&2; exit 22' if fails else ''}
printf '%s\\n' "$*" >> "{self.sent}"
""")

    def config(self, *lines, cmd=NTFY, on="true"):
        self.dotenv(f"ENABLE_ALERTS={on}\nALERT_DISK_FULL=100.5\n" + cmd + "".join(line + "\n" for line in lines))

    def battery(self, **values):
        self.stub("termux-battery-status", f"#!/bin/sh\ncat <<'X'\n{json.dumps(values, indent=2)}\nX\n")

    def backup(self, folder, name, days=0):
        stamp = time.strftime("%Y-%m-%dT%H-%MZ", time.gmtime(time.time() - days * 86400))
        path = self.data / "backups" / folder
        path.mkdir(parents=True, exist_ok=True)
        (path / f"{name}-{stamp}.tar.zst").write_text("x")

    def check(self, **env):
        r = self.run("ops/alerts.sh", "check", **env)
        assert r.returncode == 0, r.stderr
        return r.stdout

    def messages(self):
        """What was sent since the last call."""
        text = self.sent.read_text() if self.sent.exists() else ""
        self.sent.unlink(missing_ok=True)
        return text

    def saved(self):
        return json.loads(self.file.read_text())

    def problems(self):
        return {p["id"] for p in self.saved()["problems"]}


@pytest.fixture()
def card(tmp_path):
    """State and logs are on the card, as on a phone, and nobody but Android can make a folder beside it."""
    p = Phone(tmp_path)
    storage = tmp_path / "storage"
    storage.mkdir()
    p.data = p.data.rename(storage / "CARD-1234")
    for name in ("POCKET_STATE_DIR", "POCKET_LOG_DIR"):
        del p.env[name]
    p.state, p.logs = p.data / "state", p.data / "logs"
    p.state.mkdir()
    p.config()
    for name in ("matrix", "caddy", "cloudflared"):
        p.start(name)
    yield p
    storage.chmod(0o755)
    for process in p.processes:
        process.communicate(b"\n")


@pytest.mark.skipif(os.geteuid() == 0, reason="root can write everywhere")
@pytest.mark.parametrize("how", ["gone", "gone, and anybody could make it anew", "read-only"])
def test_the_watchdog_reports_a_card_that_is_gone(card, how):
    """Its log is on the card, and bash doesn't start a command whose log can't be opened: the one message about it never went out."""
    card.run("watchdog.sh")
    assert card.messages() == ""
    storage = card.data.parent
    if how == "read-only":
        for d in (card.data, card.state, card.logs, *card.logs.iterdir(), *card.state.iterdir()):
            d.chmod(d.stat().st_mode & ~0o222)
    else:
        card.data.rename(card.tmp / "pulled")
        if how == "gone":
            storage.chmod(0o555)
    card.run("watchdog.sh")
    said = card.messages()
    assert ("Is the memory card loose" in said) if how != "read-only" else ("can't be written" in said), said
    assert how == "read-only" or not card.data.exists(), "nobody makes an empty one"
    log = card.home / ".pocket/health/watchdog.log"
    assert "[watchdog] done" in log.read_text() and "nothing was started" in log.with_name("watchdog-last.log").read_text()
    card.run("watchdog.sh")
    assert card.messages() == ""
    if how == "read-only":
        for d in (card.data, card.state, card.logs, *card.logs.iterdir(), *card.state.iterdir()):
            d.chmod(d.stat().st_mode | 0o200)
    else:
        storage.chmod(0o755)
        (card.tmp / "pulled").rename(card.data)
    card.run("watchdog.sh")
    assert "works again" in card.messages()


@pytest.mark.skipif(os.geteuid() == 0, reason="root can write everywhere")
@pytest.mark.parametrize("card_too", [False, True], ids=["phone full", "both full"])
def test_a_full_phone_still_sends(quick, card_too):
    """The state is saved before a message goes out. That failed, and with it the message "nearly full" itself."""
    quick.env["TERMUX_API_WAIT_SECS"] = "30"                # the battery decides here, also on a busy computer
    quick.check()
    folder = quick.file.parent
    folder.chmod(0o555)                                     # no new file, as on a full storage; the old ones can be opened
    if card_too:
        quick.state.chmod(0o555)
    try:
        quick.battery(**{**FINE, "plugged": "UNPLUGGED"})
        quick.check()
        assert "not charging" in quick.messages()
        for _ in range(3):
            quick.check()
        assert quick.messages() == "", "once, not every 15 minutes"
        if card_too:
            then = quick.file.stat().st_mtime - 7 * 3600
            os.utime(quick.file, (then, then))
            quick.check()
            assert "not charging" in quick.messages(), "again after six hours"
    finally:
        folder.chmod(0o755)
        quick.state.chmod(0o755)
    quick.battery(**FINE)
    quick.check()
    assert ("charging again" in quick.messages()) != card_too and not (quick.state / "health-spare.json").exists()
    assert quick.file.stat().st_mtime > 1.2e9 and quick.problems() == set()


@pytest.fixture()
def quick(tmp_path):
    """The core as bare supervisors: enough for everything that only looks at them."""
    p = Phone(tmp_path)
    for name in ("matrix", "caddy", "cloudflared"):
        p.start(name)
    yield p
    for process in p.processes:
        process.communicate(b"\n")


@pytest.fixture()
def phone(tmp_path):
    """The real stack."""
    p = Phone(tmp_path)
    r = p.run("start-stack.sh")
    assert r.returncode == 0, r.stderr
    yield p
    p.stop_all()


def test_one_message_at_the_start_and_one_at_the_end(quick):
    quick.check()
    assert quick.messages() == ""
    quick.battery(**{**FINE, "plugged": "UNPLUGGED", "percentage": 71})
    quick.check()
    text = quick.messages()
    assert "not charging" in text and "71 %" in text and "Title: pocket-homeserver " in text
    assert "crash" not in text and "DEGRADED" not in text
    quick.check()
    quick.check()
    assert quick.messages() == "" and quick.problems() == {"power"}
    quick.battery(**FINE)
    quick.check()
    assert "charging again" in quick.messages()
    quick.check()
    assert quick.messages() == "" and quick.problems() == set()


def test_low_and_hot_have_a_gap_between_start_and_end(quick):
    quick.battery(plugged="PLUGGED_USB", percentage=20, temperature=45.0)
    quick.check()
    text = quick.messages()
    assert "20 %" in text and "45 °C" in text and text.count("Title") == 1      # one message for both
    quick.battery(plugged="PLUGGED_USB", percentage=29, temperature=42.5)
    quick.check()
    assert quick.messages() == ""
    quick.battery(plugged="PLUGGED_USB", percentage=30, temperature=42.0)
    quick.check()
    text = quick.messages()
    assert "no longer low" in text and "cooled down" in text


def test_a_battery_command_that_never_answers(quick):
    quick.battery(**{**FINE, "plugged": "UNPLUGGED"})
    quick.check()
    quick.messages()
    quick.stub("termux-battery-status", "#!/bin/bash\nsleep 300 & wait\n")
    began = time.time()
    quick.check()
    assert time.time() - began < 20
    assert quick.messages() == "" and quick.problems() == {"power"}             # unknown is not "over"
    assert quick.saved()["phone"]["battery"] is None
    assert subprocess.run(["pgrep", "-f", str(quick.bin / "termux-battery-status")], capture_output=True).returncode != 0


def test_a_full_disk_and_a_missing_card(quick):
    quick.config("ALERT_DISK_FULL=0")
    quick.check()
    assert "nearly full" in quick.messages()
    quick.config("ALERT_DISK_FULL=100.5")
    quick.check()
    assert "enough free storage" in quick.messages()
    quick.data.rename(quick.tmp / "elsewhere")
    quick.check()
    assert "memory card" in quick.messages()
    quick.check()
    assert quick.messages() == ""
    (quick.tmp / "elsewhere").rename(quick.data)
    quick.check()
    assert "works again" in quick.messages()


def test_a_card_that_can_only_be_read(quick):
    """Then no service can be started. An empty folder in place of the state folder's parent: also root can't write there."""
    quick.state.rename(quick.tmp / "state.real")
    quick.state.write_text("not a folder")
    quick.check()
    text = quick.messages()
    assert "can't be written" in text and "can't be started again" in text
    quick.state.unlink()
    (quick.tmp / "state.real").rename(quick.state)
    quick.check()
    assert "storage for your data works again" in quick.messages()


def test_a_restore_that_was_cut_off(quick):
    """start-stack.sh starts nothing then. That is one message, not one for each service."""
    (quick.state / "restore-unfinished").write_text("rm x\n")
    for name in ("matrix", "caddy", "cloudflared"):
        (quick.state / f"{name}.pid").rename(quick.state / f"{name}.old")
    quick.check()
    text = quick.messages()
    assert "restore was cut off" in text and "ops/restore.sh" in text and "Doesn't run" not in text
    assert not quick.saved()["healthy"] and quick.problems() == {"interrupted"}
    (quick.state / "restore-unfinished").unlink()
    for name in ("matrix", "caddy", "cloudflared"):
        (quick.state / f"{name}.old").rename(quick.state / f"{name}.pid")
    quick.check()
    assert "that was cut off is done" in quick.messages() and quick.problems() == set()


def test_what_a_program_can_read(quick):
    """docs/ALERTS.md promises these fields."""
    quick.config("ENABLE_ASSISTANT=true", "ALERT_SKIP=power", on="false")
    quick.battery(**{**FINE, "plugged": "UNPLUGGED"})
    quick.stop("caddy")
    quick.check()
    state = quick.saved()
    assert quick.messages() == "" and state["version"] == 1 and state["alerts_on"] is False
    power, caddy = state["problems"]
    assert (power["id"], power["kind"], power["name"], power["muted"]) == ("power", "power", "", True)
    assert (caddy["id"], caddy["kind"], caddy["name"], caddy["muted"], caddy["value"]) == ("service:caddy", "service", "caddy", False, "down")
    assert "web server" in caddy["text"] and state["ended"] == []
    quick.check()
    assert [(p["id"], p["since"]) for p in quick.saved()["problems"]] == [(p["id"], p["since"]) for p in state["problems"]]
    quick.start("caddy")
    quick.check()
    (over,) = quick.saved()["ended"]
    assert over["id"] == "service:caddy" and over["since"] == caddy["since"] and over["over"] and "waiting" not in over
    assert "web server" in over["text"] and quick.problems() == {"power"}
    quick.stop("caddy")                                                         # a second time is a new problem
    quick.file.write_text(json.dumps({**quick.saved(), "ended": [{**over, "id": f"service:{i}"} for i in range(60)]}))
    quick.check()
    quick.start("caddy")
    quick.check()
    assert len(quick.saved()["ended"]) == 50 and quick.saved()["ended"][-1]["id"] == "service:caddy"


def test_other_programs_can_use_the_channel(quick):
    def send(text):
        return quick.run("ops/alerts.sh", "send", stdin=text)
    assert send("Morning report:\nall is well\n").returncode == 0
    assert "all is well" in quick.messages()
    assert send("@/etc/passwd").returncode == 0
    assert "-d  @/etc/passwd" in quick.messages()                               # text, not the file of that name
    assert send("  \n").returncode == 1
    quick.config(cmd=PING)
    r = send("Morning report")
    assert r.returncode == 1 and "can't carry text" in r.stdout and quick.messages() == ""


def test_a_service_that_is_down_and_comes_back(quick):
    quick.stop("caddy")
    quick.check()
    assert "Doesn't run: the web server (Caddy)." in quick.messages()
    quick.start("caddy")
    quick.check()
    assert "Works again: the web server (Caddy)." in quick.messages()


def crash(quick, name, alert_cmd):
    """A supervisor that has seen `name` crash too often, and the program still running."""
    (quick.tmp / "bad.sh").write_text("exit 3\n")
    env = {"POCKET_HEALTHY_SECS": "60", "POCKET_RESPAWN_MIN": "1", "POCKET_RESPAWN_MAX": "1", "POCKET_CRASHLOOP_FAILS": "1"}
    quick.lib(f"POCKET_ALERT_CMD='{alert_cmd}'; supervise {name} -- bash '{quick.tmp}/bad.sh'", **env)
    end = time.time() + 10
    while not (quick.state / f"{name}.degraded").exists() and time.time() < end:
        time.sleep(0.05)


def test_a_crash_loop_is_told_once_by_whoever_can(quick):
    crash(quick, "vaultwarden", f'echo "supervisor $POCKET_ALERT_SERVICE" >> "{quick.sent}"')
    crash(quick, "memos", "")
    quick.check()
    text = quick.messages()
    assert "supervisor vaultwarden" in text
    assert "again and again: memos." in text                                    # not vaultwarden a second time
    for name in ("vaultwarden", "memos"):
        quick.lib(f"unsupervise {name}; supervise {name} -- sleep 30")
    quick.check()
    assert "Works again: memos, vaultwarden." in quick.messages()
    quick.lib("POCKET_STOP_SECS=1 unsupervise vaultwarden memos")


def test_a_service_that_runs_and_does_not_answer_needs_two_rounds(quick):
    (quick.tmp / "silent").touch()
    quick.check()
    assert quick.messages() == ""
    quick.check()
    assert "doesn't answer: chat (Matrix), the web server (Caddy)." in quick.messages()
    (quick.tmp / "silent").unlink()
    quick.check()
    assert "Works again" in quick.messages()


def test_the_tunnel(quick):
    quick.check(FAKE_CONNECTIONS="0")
    assert "tunnel to Cloudflare is not connected" in quick.messages()
    quick.check()
    assert "connected again" in quick.messages() and quick.saved()["tunnel"] == "4"
    quick.stop("cloudflared")
    quick.check()
    assert "tunnel to Cloudflare is not connected" in quick.messages()


def test_a_panic_is_quiet_about_what_it_stopped(phone):
    for level in ("soft", "hard"):
        assert phone.run(f"ops/panic-{level}.sh").returncode == 0
        phone.check()
        phone.check()
        assert phone.messages() == ""
    phone.battery(**{**FINE, "temperature": 51})
    phone.check()
    assert "hot" in phone.messages()                                            # the phone itself is not stopped


def test_a_backup_is_quiet_about_what_it_stopped(quick):
    holder = quick.tmp / "scripts/ops/backup-db.sh"
    holder.parent.mkdir(parents=True)
    holder.write_text("sleep 60\n")
    p = subprocess.Popen(["bash", str(holder)])
    try:
        quick.stop("matrix")
        (quick.state / "matrix.held").write_text(f"{p.pid}\n")
        quick.check()
        assert quick.messages() == "" and quick.saved()["services"]["matrix"] == "stopped"
        assert quick.saved()["healthy"]
        (quick.state / "matrix.held").rename(quick.state / "_everything.held")
        quick.check()
        assert quick.messages() == "" and not quick.saved()["healthy"]
    finally:
        p.kill()
        p.wait()
    quick.check()
    assert "Doesn't run: chat (Matrix)." in quick.messages()


def test_a_backup_that_is_too_old_or_missing(quick):
    db = quick.data / "backups/db"
    for f in db.iterdir():
        f.unlink()
    (quick.home / ".pocket/memos").mkdir(parents=True)
    (quick.home / ".pocket/memos/memos.db").write_text("x")
    quick.config("ENABLE_BACKUP_DAEMON=true")
    quick.start("backup-daemon")
    quick.check()
    assert quick.messages() == ""                                               # nothing yet, but only since now
    state = quick.saved()
    for b in state["backups"].values():
        b["missing_since"] = "2026-01-01T00:00:00Z"
    quick.file.write_text(json.dumps(state))
    quick.backup("db", "db", days=3)
    (quick.state / "panic").write_text("hard\n")                                # it stopped the scheduled backups too
    quick.check()
    assert quick.messages() == ""
    (quick.state / "panic").unlink()
    quick.check()
    said = quick.messages()
    assert "No new backup for too long: chat, memos, the whole system. The oldest is that of chat, from " in said and " There is none yet of memos, the whole system." in said
    quick.backup("db", "db")
    quick.backup("apps", "memos")
    quick.backup("rootfs", "rootfs", days=30)                                   # monthly, so 30 days are fine
    quick.check()
    assert "There is a new backup again: chat, memos, the whole system." in quick.messages()


@pytest.mark.parametrize("result, words", [("no space", "not enough free space"), ("checksum only", "--key=FILE"), ("missing", "there is none"), ("not checked", "it was not tested")])
def test_only_a_proof_ends_the_problem_of_a_failed_test(quick, result, words):
    """After a failed test, one that could not run was reported as "passed again"."""
    def tested(result):
        state = quick.saved() if quick.file.exists() else {}
        state["restore_test"] = {"items": {"memos": {"result": result}}}
        quick.file.parent.mkdir(parents=True, exist_ok=True)
        quick.file.write_text(json.dumps(state))
        quick.check()
        return quick.messages()
    assert tested(result) == "" and quick.problems() == set()                   # it never failed
    assert "The last test of a backup failed: memos." in tested("failed")
    assert tested(result) == "" and quick.problems() == {"restore:memos"}
    (text,) = [p["text"] for p in quick.saved()["problems"]]
    assert "nobody knows whether the newest one is good" in text and words in text
    assert "The test of the backup passed again: memos." in tested("proven")


def test_the_age_of_the_other_backups(quick):
    """The webmail, the messages from site forms, and the settings, which exist only with a key."""
    (quick.data / "snappymail").mkdir()
    (quick.data / "snappymail/x").write_text("x")
    (quick.state / "sites-forms.db").write_text("x")
    quick.check()
    assert set(quick.saved()["backups"]) == {"chat", "snappymail", "sites-forms"}
    quick.config("BACKUP_AGE_RECIPIENT=age1x")
    for name in ("snappymail", "sites-forms", "settings"):
        quick.backup("apps", name, days=9)
    (settings,) = (quick.data / "backups/apps").glob("settings-*")
    settings.rename(f"{settings}.age")
    quick.check()
    assert "No new backup for too long: messages from site forms, the webmail, the settings and keys." in quick.messages()
    quick.config("BACKUP_AGE_RECIPIENT=age1x", "BACKUP_APPS_SKIP=settings")
    quick.check()
    assert "settings" not in quick.saved()["backups"]
    quick.config("BACKUP_AGE_RECIPIENT=age1x")
    (quick.repo / "scripts/ops/backup-settings.sh").unlink()                    # a version that can't save them yet
    quick.check()
    assert "settings" not in quick.saved()["backups"]


def test_a_message_that_could_not_be_sent_goes_out_later(quick):
    quick.curl(fails=True)
    quick.battery(**{**FINE, "plugged": "UNPLUGGED"})
    out = quick.check()
    assert "NOT sent" in out and "my-secret" not in out + quick.file.read_text()
    quick.curl()
    quick.check()
    assert "not charging" in quick.messages()
    quick.curl(fails=True)
    quick.battery(**FINE)
    quick.check()
    quick.check()
    quick.curl()
    quick.check()
    assert "charging again" in quick.messages()
    quick.check()
    assert quick.messages() == ""


def test_what_cannot_be_remembered_is_not_sent_every_round(quick):
    """Up to v1.1.1 nothing was sent then, not even that the storage is full."""
    quick.env["TERMUX_API_WAIT_SECS"] = "30"
    quick.check()
    quick.battery(**{**FINE, "plugged": "UNPLUGGED"})
    for f in (quick.file, quick.state / "health-spare.json"):
        f.with_name(f.name + ".tmp").mkdir()                                    # can't be written, also not by root
    assert "the state can't be saved" in quick.check() and "not charging" in quick.messages()
    quick.check()
    assert quick.messages() == ""


def test_skipped_kinds_and_a_wrong_number(quick):
    quick.config("ALERT_SKIP='power battery_hot'", "ALERT_BATTERY_LOW=twenty")
    quick.battery(plugged="UNPLUGGED", percentage=15, temperature=60)
    out = quick.check()
    text = quick.messages()
    assert "ALERT_BATTERY_LOW" in out and "15 %" in text and "hot" not in text and "not charging" not in text


def test_everything_is_off_by_default(quick):
    quick.dotenv(NTFY)
    quick.battery(**{**FINE, "plugged": "UNPLUGGED"})
    quick.stop("caddy")
    quick.check()
    assert quick.messages() == "" and not quick.file.exists()


def test_the_watchdog_repairs_first_and_reports_what_is_left(phone):
    phone.lib("unsupervise caddy")
    phone.battery(**{**FINE, "plugged": "UNPLUGGED"})
    assert phone.run("watchdog.sh").returncode == 0
    text = phone.messages()
    assert "not charging" in text and "Caddy" not in text
    log = (phone.logs / "watchdog.log").read_text()
    assert "alerts: 1 new, 0 over, sent" in log and "my-secret" not in log


@pytest.mark.parametrize("cmd", [NTFY, BY_HAND, 'POCKET_ALERT_CMD=\'curl -d "$POCKET_ALERT_TEXT" https://x.example.org\'\n'])
def test_the_test_command(quick, cmd):
    quick.config(cmd=cmd)
    quick.check()
    r = quick.run("ops/alerts.sh", "test")
    assert r.returncode == 0 and r.stdout.startswith("Sent.") and "Note" not in r.stdout
    text = quick.messages()
    assert "This is a test." in text and "crash" not in text


def test_the_test_command_when_it_fails(quick):
    quick.curl(fails=True)
    r = quick.run("ops/alerts.sh", "test")
    assert r.returncode == 1 and r.stdout.startswith("NOT sent:") and "22" in r.stdout and "my-secret" not in r.stdout
    assert "the checks don't run" in r.stdout                                   # no watchdog has been here
    quick.config(cmd="")
    r = quick.run("ops/alerts.sh", "test")
    assert r.returncode == 1 and "POCKET_ALERT_CMD in .env is empty" in r.stdout


def test_a_ping_address_goes_down_and_up(quick):
    quick.config(cmd=PING)
    quick.battery(**{**FINE, "plugged": "UNPLUGGED"})
    quick.check()
    assert quick.messages().strip().endswith("my-secret-id/fail")
    quick.battery(**FINE)
    quick.check()
    assert quick.messages().strip().endswith("my-secret-id")
    r = quick.run("ops/alerts.sh", "test")
    assert r.returncode == 0 and quick.messages().count("my-secret-id") == 2 and "my-secret" not in r.stdout


def test_an_alert_command_that_hangs(quick):
    code = f"import runpy, sys; m = runpy.run_path({str(quick.repo / 'scripts/ops/alerts.py')!r}); m['send'].__globals__['SEND_SECS'] = 1; print(m['send']('x'))"
    r = subprocess.run(["python3", "-c", code], env={**quick.env, "POCKET_ALERT_CMD": "sleep 300 & wait"}, capture_output=True, text=True, timeout=20)
    assert "didn't finish" in r.stdout


class Monitor:
    """The place on the internet that expects a heartbeat."""

    def __init__(self):
        self.paths, self.code = [], 200
        outer = self

        class Handler(http.server.BaseHTTPRequestHandler):
            def do_GET(self):
                outer.paths.append(self.path)
                self.send_response(outer.code)
                self.end_headers()

            def log_message(self, *args):
                pass

        self.server = http.server.HTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.url = f"http://127.0.0.1:{self.server.server_port}/my-secret-id"


def test_the_heartbeat_stops_when_something_does_not_run(quick):
    monitor = Monitor()
    quick.config(f"HEARTBEAT_URL={monitor.url}", on="false")
    quick.battery(**{**FINE, "plugged": "UNPLUGGED"})
    out = quick.check()
    assert monitor.paths == ["/my-secret-id"] and quick.messages() == ""        # no message, alerts are off
    out += quick.check(FAKE_CONNECTIONS="0")
    (quick.state / "panic").write_text("soft\n")
    out += quick.check()
    assert len(monitor.paths) == 1 and "heartbeat not sent: not everything runs" in out
    (quick.state / "panic").unlink()
    monitor.code = 500
    out += quick.check()
    assert len(monitor.paths) == 2 and "(500)" in out
    monitor.server.shutdown()
    monitor.server.server_close()
    out += quick.check()
    assert "can't be reached" in out
    assert "my-secret" not in out + quick.file.read_text() + quick.argv.read_text()


@pytest.mark.skipif(not shutil.which("jq"), reason="jq not installed")
def test_the_matrix_channel_says_whether_the_message_was_accepted(quick):
    quick.config(cmd=f"POCKET_ALERT_CMD='bash \"{quick.repo}/scripts/ops/alert-matrix.sh\"'\n")
    r = quick.run("ops/alerts.sh", "test")
    assert r.returncode == 1 and "alert-matrix.env missing" in r.stdout
    (quick.data / "secrets").mkdir()
    (quick.data / "secrets/alert-matrix.env").write_text("ALERT_MATRIX_TOKEN=tok-1\nALERT_MATRIX_ROOM='!r:example.org'\n")
    quick.stub("curl", f"#!/bin/bash\nwhile [ $# -gt 0 ]; do [ \"$1\" != --data-binary ] || cat \"${{2#@}}\" >> \"{quick.sent}\"; shift; done\n")
    r = quick.run("ops/alerts.sh", "test")
    assert r.returncode == 0 and "This is a test." in json.loads(quick.messages())["body"]
    subprocess.run(["bash", str(quick.repo / "scripts/ops/alert-matrix.sh")], check=True,       # as the supervisor calls it
                   env={**quick.env, "POCKET_ALERT_SERVICE": "memos", "POCKET_ALERT_RC": "3", "POCKET_ALERT_FAILS": "5"})
    assert "service 'memos' is crash-looping (rc=3, 5 rapid" in json.loads(quick.messages())["body"]
    quick.stub("curl", "#!/bin/bash\nexit 22\n")
    r = quick.run("ops/alerts.sh", "test")
    assert r.returncode == 1 and "did not accept" in r.stdout


def test_the_doctor_tells_about_alerts_and_backups(quick):
    def doctor():
        r = quick.run("ops/doctor.sh", FAKE_SERVICE="exit 0")
        return r.stdout[r.stdout.index("== Alerts and backups"):r.stdout.index("== Health")]
    quick.config(on="false")
    out = doctor()
    assert "alerts are off" in out and "no backup was ever read back" in out and "settings and keys are in no new backup" in out and "chats with" not in out
    quick.config("ENABLE_ASSISTANT=true", on="false")
    assert "your settings and keys, and the chats with the assistant, are in no new backup" in doctor()
    quick.config("BACKUP_AGE_RECIPIENT=age1x", on="false")
    assert "settings and keys" not in doctor()
    quick.config(cmd="")
    out = doctor()
    assert "nobody gets them" in out and "haven't run for an hour" in out
    quick.config()
    quick.check()
    state = quick.saved()
    state["restore_test"] = {"items": {"memos": {"result": "failed", "detail": "it is damaged"}, "chat": {"result": "proven", "proven": "2026-12-01T00:00:00Z"}}}
    state["exposure"] = {"addresses": {"tools.example.org": {"result": "open"}, "notes.example.org": {"result": "app"}}}
    quick.file.write_text(json.dumps(state))
    out = doctor()
    assert "the checks for alerts run" in out and "read back successfully on 2026-12-01" in out
    assert "[FAIL] the backup of memos can't be read back: it is damaged" in out
    assert "[FAIL] tools.example.org is open" in out and "notes.example.org" not in out


def test_the_menu(quick):
    shutil.copy(REPO_ROOT / "pocket.sh", quick.repo)
    r = subprocess.run(["bash", str(quick.repo / "pocket.sh")], env=quick.env, input="13\n2\n\n1\n\n3\n\nb\n6\n12\n\nb\nq\n",
                       capture_output=True, text=True, timeout=60)
    assert r.returncode == 0 and "This is a test." in quick.messages()
    assert "Sent. The alert command" in r.stdout and "found no address" in r.stdout
    assert "Backup of" not in r.stdout and "chat: NOT proven" in r.stderr           # the archive here is not a real one


def test_status(quick):
    out = quick.run("ops/alerts.sh", "status").stdout
    assert "the checks don't run" in out and "Nothing is wrong" not in out
    for section, new in (("exposure", {"time": "T", "addresses": {"tools.example.org": {"result": "open"}}}),
                         ("restore_test", {"items": {"memos": {"result": "failed", "detail": "it is damaged", "archive": "a", "proven": "P"}}})):
        subprocess.run(["python3", str(quick.repo / "scripts/ops/alerts.py"), "record", section], input=json.dumps(new), text=True,
                       env={**quick.env, "POCKET_HEALTH_FILE": str(quick.file)}, check=True)
    out = quick.run("ops/alerts.sh", "status").stdout
    assert "Open to everybody without a sign-in: tools.example.org" in out
    assert "Backup of memos: a, last proven P" in out and "the last test failed: it is damaged" in out
    quick.battery(**{**FINE, "plugged": "UNPLUGGED"})
    quick.check()
    out = quick.run("ops/alerts.sh", "status").stdout
    assert "Wrong now:" in out and "not charging" in out and "Backup of chat (" not in out and "Backup of chat: " in out
    state = json.loads(quick.run("ops/alerts.sh", "status", "--json").stdout)
    assert state["problems"][0]["id"] == "power" and state["services"]["caddy"] == "running" and state["version"] == 1
    assert quick.file.stat().st_mode & 0o077 == 0
