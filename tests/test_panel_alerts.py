"""tests/test_panel_alerts.py: what the panel says about the state file of ops/alerts.sh (docs/ALERTS.md).

The file is written by the real scripts/ops/alerts.py where that matters, else by hand after the guide.
"""
import html
import json
import re
import subprocess
import sys
import time

import pytest

from test_panel_status import A, REPO_ROOT, cloudflared, env, page, panel, signed_in  # noqa: F401


def stamp(ago=0):
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(time.time() - ago))


HEAT = {"id": "battery_hot", "kind": "battery_hot", "name": "", "value": 47, "since": "2026-12-20T09:45:01Z",
        "text": "The battery is hot: 47 °C.", "told": True, "muted": False}
OPEN = {"id": "exposed:tools.example.org", "kind": "exposed", "name": "tools.example.org", "value": None, "since": "2026-12-21T09:45:01Z",
        "text": "Open to everybody on the internet, without a sign-in: tools.example.org.", "told": True, "muted": False}


@pytest.fixture()
def health(tmp_path, monkeypatch, env, cloudflared):  # noqa: F811
    """health(checked=seconds ago, **fields) writes the state file; alerts are on."""
    env("ENABLE_ALERTS=true")
    f = tmp_path / "health.json"
    monkeypatch.setattr(A, "HEALTH_FILE", str(f))

    def write(checked=60, **fields):
        f.write_text(json.dumps({"version": 1, "checked": stamp(checked), "problems": [], "ended": [], **fields}), encoding="utf-8")
    write.file = f
    return write


def words(path):
    return html.unescape(re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", page(path).split("<main", 1)[1])))


def test_a_problem_of_the_phone_is_on_the_dashboard_and_in_the_menu(health):
    health(problems=[HEAT])
    text = page("/")
    assert "The battery is hot: 47 °C." in text and '<time datetime="2026-12-20T09:45:01Z">' in text
    assert re.search(r'href="/problems"[^>]*>.*?Problems <span class=count>1</span>', text)
    text = page("/problems")
    assert "No problems" not in text and "The battery is hot" in text and '<time datetime="2026-12-20T09:45:01Z">' in text


def test_without_a_problem_the_page_says_how_old_the_check_is(health):
    health(checked=12 * 60)
    assert "Problems <span class=count>" not in page("/")
    text = words("/problems")
    assert "No problems" in text and "checked 12m ago" in text and "Nothing is wrong." in text


def test_the_state_file_on_the_card_counts_when_the_phone_is_full(health, tmp_path, monkeypatch):
    """The checks went on and wrote it there. The page read the old one, and said after an hour that nothing checks any more."""
    monkeypatch.setattr(A, "STATE", str(tmp_path))
    spare = tmp_path / "health-spare.json"
    new = {"version": 1, "saved": "1798000100.000", "checked": stamp(60), "problems": [HEAT], "ended": []}
    health(checked=5 * 3600, saved="1798000000.000")
    spare.write_text(json.dumps(new), encoding="utf-8")
    assert "The battery is hot" in words("/problems") and "Nothing is wrong." not in words("/problems")
    health(checked=30, saved="1798000200.000")
    assert "Nothing is wrong." in words("/problems"), "the newer one counts, wherever it is"
    for broken in ("{", "[]", "3"):
        spare.write_text(broken, encoding="utf-8")
        assert "Nothing is wrong." in words("/problems")
    health.file.write_text("")
    spare.write_text(json.dumps(new), encoding="utf-8")
    assert "The battery is hot" in words("/problems")


def test_a_battery_nobody_read_is_not_called_fine(health):
    """Without the Termux:API app the phone says nothing about its battery."""
    health(phone={"battery": None, "plugged": None, "temperature": None, "disks": {"phone": {"used": 7.7, "free_gb": 90}}})
    text = words("/problems")
    assert "Power, battery, storage" not in text and "Storage and the age of your backups" in text and "could not be read" in text
    health(phone={"battery": 80, "plugged": True, "temperature": 30, "disks": {}})
    assert "Power, battery, storage and the age of your backups" in words("/problems")


def test_an_old_file_is_not_trusted(health):
    health(checked=2 * 3600, problems=[HEAT])
    for path in ("/", "/problems"):
        text = words(path)
        assert "battery is hot" not in text and "Nothing is wrong." not in text and "The checks don't run" in text
    assert "75-install-boot.sh" in words("/problems")


def test_a_problem_the_owner_left_out_makes_no_noise(health):
    health(problems=[{**HEAT, "muted": True}])
    assert "battery is hot" not in page("/")
    assert "battery is hot" in page("/problems") and "ALERT_SKIP" in page("/problems")


def test_a_service_that_is_down_says_since_when(health, cloudflared):  # noqa: F811
    cloudflared.connections = 0
    health(problems=[{"id": "tunnel", "kind": "tunnel", "name": "", "value": "down", "since": "2026-12-19T01:02:03Z", "text": "The tunnel ...", "told": True, "muted": False}])
    text = page("/problems")
    assert '<time datetime="2026-12-19T01:02:03Z">' in text and "The tunnel ..." not in text      # once, from the live look
    cloudflared.connections = 4
    assert "2026-12-19T01:02:03Z" not in page("/problems")                                       # it works again: the file is older


def test_open_addresses(health):
    where = {"tools.example.org": {"app": "ittools", "result": "open", "detail": ""}, "music.example.org": {"app": "navidrome", "result": "app", "detail": ""},
             "my.example.org": {"app": "byo-my", "result": "unsure", "detail": ""}}
    health(problems=[OPEN], exposure={"time": "2026-12-22T04:00:00Z", "addresses": where})
    text = page("/problems")
    assert "tools.example.org" in text and "docs/APP_AUTH.md" in text and "2026-12-22T04:00:00Z" in text
    assert "my.example.org" in text and "music.example.org" not in text
    assert text.count("tools.example.org") == 1 and '<time datetime="2026-12-21T09:45:01Z">' in text      # once, with its beginning
    health(exposure={"time": "2026-12-22T04:00:00Z", "addresses": {"music.example.org": where["music.example.org"]}})
    assert "None of 1 address is open to everybody" in words("/problems")
    health()
    assert "never asked" in words("/problems").lower()


def test_no_answer_is_no_all_clear(health):
    """The page said "None of 4 addresses is open to everybody" when the phone was offline and nobody had answered."""
    def see(problems=(), **results):
        health(problems=list(problems), exposure={"time": "2026-12-22T04:00:00Z", "addresses": {f"{k}.example.org": {"app": "a", "detail": "", **({"result": v} if isinstance(v, str) else v)} for k, v in results.items()}})
        return words("/problems").split("Who can reach your apps?")[1]
    text = see(a="no answer", b="no answer", c="no answer")
    assert "Nobody knows. Not one of 3 addresses answered" in text and "None of" not in text and "is open to everybody" not in text
    text = see(a="no answer", b="access", c="app")
    assert "None of the 2 addresses that answered is open to everybody." in text and "No answer from a.example.org" in text
    text = see(**{x: "no answer" for x in "abcdef"}, g="access")
    assert "The 1 address that answered is not open to everybody." in text and "No answer from a.example.org, b.example.org, c.example.org and 3 more" in text
    kept = {"result": "open", "unanswered": True, "seen": "2026-12-20T04:00:00Z", "detail": "no connection"}
    text = see([{**OPEN, "id": "exposed:a.example.org", "name": "a.example.org"}], a=kept, b="access")
    assert "a.example.org since 2026-12-21, 09:45 UTC . It was open to everybody when it last answered, 2026-12-20, 04:00 UTC . Since then nobody knows" in text and "None of" not in text and "No answer from" not in text
    assert "None of 2 addresses is open to everybody." in see(a="access", b="app")


@pytest.mark.parametrize("test, want", [
    ({"result": "proven", "proven": "2026-12-20T04:00:00Z", "checked": "2026-12-20T04:00:00Z", "detail": ""}, "can be read back"),
    ({"result": "failed", "proven": "2026-12-01T04:00:00Z", "checked": "2026-12-20T04:00:00Z", "detail": "<b>db.sqlite</b> is damaged"}, "can't be read back"),
    ({"result": "checksum only", "checked": "2026-12-20T04:00:00Z", "detail": ""}, "only its checksum was compared"),
    ({"result": "no space", "checked": "2026-12-20T04:00:00Z", "detail": "needs 900 MB"}, "needs 900 MB"),
    (None, "never proven"),
])
def test_is_a_backup_proven(health, test, want):
    health(backups={"vaultwarden": {"file": "vaultwarden-2026-12-20T03-00Z.tar.zst", "time": "2026-12-20T03:00:00Z"}},
           restore_test={"time": "2026-12-20T04:00:00Z", "items": {"vaultwarden": test} if test else {}})
    assert "Vaultwarden" in words("/backups") and want in words("/backups")
    text = page("/backups")
    assert "<b>db.sqlite" not in text and '<time datetime="2026-12-20T03:00:00Z">' in text
    assert ("2026-12-01T04:00:00Z" in text) is bool(test and test["result"] == "failed")          # and when it last worked
    assert 'value="verify-backups"' in text


def test_a_backup_that_was_never_made(health):
    health(backups={"chat": {"missing_since": "2026-12-20T03:00:00Z"}})
    assert "no backup yet" in words("/backups")


def test_without_alerts_the_page_says_how_to_get_them(tmp_path, monkeypatch, cloudflared):  # noqa: F811
    monkeypatch.setattr(A, "HEALTH_FILE", str(tmp_path / "none.json"))
    text = words("/problems")
    assert "No problems" in text and "docs/ALERTS.md" in text and "The checks don't run" not in text
    assert 'value="alerts-check"' not in page("/problems") and "The checks don't run" not in words("/")


@pytest.mark.parametrize("content", ["", "[]", "{", '{"checked": 5, "problems": 7, "backups": [], "exposure": {"addresses": 3}, "restore_test": "x"}',
                                     '{"checked": "NOW", "problems": [3, {}, {"id": 1, "text": null, "since": []}], "backups": {"chat": 1}, "restore_test": {"items": {"chat": []}}, "exposure": {"addresses": {"a": 1}}}',
                                     '{"checked": "NOW", "problems": [{"id": "exposed:x", "kind": "exposed", "name": ["x"], "text": "t", "since": "s"}]}'])
def test_a_damaged_file_breaks_no_page(health, content):
    health.file.write_text(content.replace("NOW", stamp()))
    for path in ("/", "/problems", "/backups"):
        page(path)


def test_strange_text_stays_text(health):
    bad = "<script>x()</script>"
    health(problems=[{**HEAT, "text": bad, "since": bad}], exposure={"time": bad, "addresses": {bad: {"app": bad, "result": "open", "detail": bad}}},
           backups={bad: {"file": bad, "time": bad}}, restore_test={"items": {bad: {"result": bad, "detail": bad, "proven": bad}}})
    for path in ("/", "/problems", "/backups"):
        assert bad not in page(path)


def click(cmd, monkeypatch, answer):
    ran = []
    monkeypatch.setattr(A, "run_script", lambda key, timeout=600: ran.append(key) or answer)
    c = signed_in()
    with c.session_transaction() as s:
        csrf = s["csrf"]
    r = c.post("/action", data={"_csrf": csrf, "cmd": cmd})
    return ran, r


@pytest.mark.parametrize("answer, want, kind", [((0, "Sent. The alert command reported success.\n"), "Sent. The alert command", "ok"),
                                                ((1, "NOT sent: no channel is set\n"), "NOT sent: no channel is set", "err")])
def test_the_test_message_says_whether_it_went_out(health, monkeypatch, answer, want, kind):
    health()
    assert 'value="alerts-test"' in page("/problems")
    ran, r = click("alerts-test", monkeypatch, answer)
    assert ran == ["alerts-test"] and r.status_code == 302 and r.headers["Location"].endswith("/problems")
    assert re.search(rf'class="flash {kind}"[^>]*>{want}', page("/problems"))


def test_check_now_runs_one_round_at_a_time(health, monkeypatch):
    health()
    assert 'value="alerts-check"' in page("/problems")
    ran, r = click("alerts-check", monkeypatch, (0, ""))
    assert ran == ["alerts-check"] and r.status_code == 302 and "Checked." in words("/problems")
    with A._ALERTS_LOCK:
        ran, r = click("alerts-check", monkeypatch, (0, ""))
    assert ran == [] and "already" in words("/problems")


@pytest.mark.parametrize("out, want, kind", [
    ("exposure: found no address in Caddy's configuration\nalerts: 2 new, 0 over, sent\n", "Checked.", "ok"),
    ("alerts: 1 new, 0 over, NOT sent: the alert command failed with exit code 22\n", "Checked. The message was not sent: the alert command failed with exit code 22", "err")])
def test_check_now_speaks_to_people(health, monkeypatch, out, want, kind):
    health()
    click("alerts-check", monkeypatch, (0, out))
    text = page("/problems")
    assert re.search(rf'class="flash {kind}"[^>]*>{want}</div>', text) and "0 over" not in text and "exposure:" not in text


def test_the_buttons_run_scripts_that_exist():
    for cmd, args in (("alerts-check", ["ops/alerts.sh", "check"]), ("alerts-test", ["ops/alerts.sh", "test"]), ("verify-backups", ["ops/verify-backup.sh"])):
        assert A.SCRIPTS_OK[cmd]["argv"] == args and (REPO_ROOT / "scripts" / args[0]).is_file()


def test_the_panel_reads_what_the_real_program_writes(health, monkeypatch):
    """alerts.py makes the file from facts, the panel shows them: battery at 12 %, no backup of the chat for ten days."""
    health.file.unlink(missing_ok=True)
    facts = 'battery\t{"percentage": 12, "plugged": "UNPLUGGED", "temperature": 30}\npanic\t\ninterrupted\tno\nservice\tcaddy\trunning\ntunnel\t4\n' \
            f'backup\tchat\t/x/db-{time.strftime("%Y-%m-%dT%H-%M", time.gmtime(time.time() - 864000))}Z.tar.zst\n'
    r = subprocess.run([sys.executable, str(REPO_ROOT / "scripts/ops/alerts.py"), "check"], input=facts, text=True, capture_output=True,
                       env={"POCKET_HEALTH_FILE": str(health.file), "ENABLE_ALERTS": "true", "PATH": "/usr/bin:/bin"})
    assert r.returncode == 0, r.stderr
    text = words("/problems")
    assert "The battery is at 12 %." in text and "The phone is not charging" in text and "No new backup for too long: chat. The last one is from" in text
    assert "Problems <span class=count>3</span>" in page("/")
    assert "Chat" in words("/backups") and "never proven" in words("/backups")
