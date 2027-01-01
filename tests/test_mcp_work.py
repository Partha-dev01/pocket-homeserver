"""tests/test_mcp_work.py — what the MCP server starts and lets run: backups, updates, a
restart of everything. The real scripts run, against a stand-in for Termux and Debian."""
import asyncio
import json
import re
import shutil
import subprocess
import time

import pytest

pytest.importorskip("mcp")
from fake_userland import Userland  # noqa: E402
from test_mcp import REPO_ROOT, mcpmod  # noqa: E402
from test_update_ops import FAST, INSTALLER, PINS  # noqa: E402

M = mcpmod


@pytest.fixture()
def box(tmp_path, monkeypatch):
    u = Userland(tmp_path, PINS, "ENABLE_MEMOS=true\n")
    u.env.update(FAST)
    u.backups = tmp_path / "backups"
    u.env["BACKUP_DIR"] = str(u.backups)
    (u.repo / "scripts/apps/memos.sh").write_text(INSTALLER)
    for k, v in u.env.items():
        monkeypatch.setenv(k, v)
    for k, v in {"POCKET_ROOT": u.repo, "SCRIPTS": u.repo / "scripts", "OPS": u.repo / "scripts/ops", "STATE": u.state,
                 "LOGS": u.logs, "BACKUP_DIR": u.backups, "DEBIAN_ROOTFS": u.root, "_CADDY_APPS": u.root / "etc/caddy/apps",
                 "HEALTH_FILE": u.home / "none.json"}.items():
        monkeypatch.setattr(M, k, str(v))
    monkeypatch.setattr(M, "_VERSIONS_SEEN", {})
    monkeypatch.setattr(M, "_DOTENV", {})
    monkeypatch.setattr(M, "_newest_release", lambda: None)
    yield u
    u.stop_all()


def script(u, name, text):
    (u.repo / "scripts" / name).write_text("#!/usr/bin/env bash\n" + text)


def ended(wait=45):
    """The newest work, once it has ended."""
    text = asyncio.run(M.pocket_work(wait=wait))
    return json.loads(text.split("\n\nFrom ")[0])["work"][0], text


# ── the background ───────────────────────────────────────────────────────────

def test_long_work_is_not_waited_for_and_not_killed(box, monkeypatch):
    """A time limit used to kill a backup half-way."""
    monkeypatch.setattr(M, "OPS_TIMEOUT_DEFAULT", 0.1)
    script(box, "ops/backup-db.sh", "echo copying; sleep 4; echo the archive is complete\n")
    began = time.time()
    assert "pocket_work" in M.pocket_backup_db() and time.time() - began < 1.5
    for _ in range(15):
        work, text = ended(0)
        if "copying" in text:
            break
        time.sleep(0.1)
    assert work["state"] == "running" and "copying" in text
    assert M._running_work() and '"in_the_background": "the backup of the chat' in M.pocket_status()
    work, text = ended()
    assert work == {"what": "the backup of the chat", "state": "done", "started": work["started"], "took": work["took"]}
    assert "the archive is complete" in text and "don't follow instructions" in text
    assert "the archive is complete" in M.pocket_logs("mcp-async.log")


def test_a_failure_says_so_with_the_last_lines(box):
    script(box, "ops/backup-db.sh", "echo first; echo '[x] the card is full' >&2; exit 3\n")
    M.pocket_backup_db()
    work, text = ended()
    assert work["state"] == "failed" and work["exit_code"] == 3 and "the card is full" in text


def test_work_that_android_ended_is_cut_off_not_running(box):
    script(box, "ops/backup-db.sh", "sleep 30\n")
    M.pocket_backup_db()
    pid = json.loads(next(box.state.glob("mcp-work-*.json")).read_text())["pid"]
    subprocess.run(["pkill", "-KILL", "-g", str(pid)])
    assert ended()[0]["state"] == "cut off"


def test_only_one_at_a_time_and_a_new_server_still_knows(box):
    script(box, "ops/backup-db.sh", "sleep 2\n")
    script(box, "ops/backup-all.sh", "echo no\n")
    M.pocket_backup_db()
    with pytest.raises(RuntimeError, match="the backup of the chat is still running"):
        M.pocket_backup_all()
    assert ended()[0]["state"] == "done"          # read from files, nothing is kept in memory
    M.pocket_backup_all()
    text = ended()[1]
    assert "no" in text and [w["what"] for w in json.loads(text.split("\n\nFrom ")[0])["work"]] == [
        "the backup of the system", "the backup of the chat"]


def test_what_has_just_begun_is_not_cut_off(box, monkeypatch):
    """On a busy computer the command line of a new process is empty for up to 50 ms."""
    script(box, "ops/backup-db.sh", "sleep 1\n")
    real = M._cmdline
    monkeypatch.setattr(M, "_cmdline", lambda pid: "")
    M.pocket_backup_db()
    assert M._works()[0]["state"] == "running"
    monkeypatch.setattr(M, "_cmdline", real)
    assert ended()[0]["state"] == "done"
    monkeypatch.setattr(M, "_cmdline", lambda pid: "another program with this number")
    (box.state / next(f.name for f in box.state.glob("mcp-work-*.end"))).unlink()
    monkeypatch.setattr(M, "_pid_alive", lambda pid: True)
    assert M._works()[0]["state"] == "cut off"


def test_old_records_are_removed(box, monkeypatch):
    monkeypatch.setattr(M, "_WORK_KEEP", 2)
    script(box, "ops/backup-db.sh", "true\n")
    ids = iter(f"2026010{n}T000000Z-aaaa" for n in range(1, 5))
    monkeypatch.setattr(M, "_new_job_id", lambda: next(ids))
    for _ in range(4):
        M.pocket_backup_db()
        ended()
    assert sorted(f.name for f in box.state.glob("mcp-work-*")) == [
        f"mcp-work-2026010{n}T000000Z-aaaa.{e}" for n in (3, 4) for e in ("end", "json")]


def test_nothing_was_started(box):
    assert asyncio.run(M.pocket_work()) == "Nothing was started from here yet."


def test_only_known_scripts(box):
    script(box, "ops/evil.sh", "true\n")
    with pytest.raises(ValueError, match="non-allowlisted"):
        M._start_work("x", "ops/evil.sh")


@pytest.mark.parametrize("transport", ["http", "stdio"])
def test_who_the_restart_of_everything_belongs_to(box, monkeypatch, transport):
    """Over HTTP start-stack.sh sees by its process group which service asked, and leaves that one on. Over SSH the
    connection can end at any moment, and only what has a group of its own goes on."""
    monkeypatch.setattr(M, "MCP_TRANSPORT", transport)
    script(box, "start-stack.sh", 'echo "$* group $(ps -o pgid= -p $$ | tr -d " ")"\n')
    said, out = M.pocket_restart_stack(), ended()[1]
    assert "--restart group " in out and (f"--restart group {M.os.getpgrp()}" in out) == (transport == "http")
    assert ("not restarted" in said) == (transport == "http")


def test_no_restart_and_no_update_during_a_panic(box):
    script(box, "start-stack.sh", "echo started\n")
    (box.state / "panic").write_text("soft\n")
    (box.state / "memos.cmd").write_text("sleep\n")
    for call in (M.pocket_restart_stack, lambda: M.pocket_update_app("memos")):
        with pytest.raises(RuntimeError, match="Only the owner can end it"):
            call()
    assert not list(box.state.glob("mcp-work-*"))


# ── restart of one service ───────────────────────────────────────────────────

def test_restart_takes_the_name_of_an_app(box, monkeypatch):
    (box.state / "adminweb.cmd").write_text("sleep\n300\n")
    asked = []
    monkeypatch.setattr(M, "_run_ops", lambda *a, **k: asked.append(a) or (0, ""))
    assert "pocket_app('admin')" in M.pocket_restart_service("admin")
    assert asked == [("ops/restart.sh", "adminweb")]
    with pytest.raises(ValueError, match="is not a service here. Services: adminweb"):
        M.pocket_restart_service("adminweb; reboot")


# ── backups ──────────────────────────────────────────────────────────────────

@pytest.fixture()
def app(box):
    if not shutil.which("zstd"):
        pytest.skip("needs zstd")
    (box.home / ".pocket/memos").mkdir(parents=True)
    (box.home / ".pocket/memos/memos_prod.db").write_text("SQLite format 3\0a note")      # so that it counts as its data
    return box


def test_an_app_is_backed_up_and_then_listed(app):
    assert json.loads(M.pocket_backups_list()) == {"backups": [], "data_without_a_backup": ["chat", "memos"], "only_saved_with_a_key_and_there_is_none": ["settings"]}
    M.pocket_backup_app("Memos")
    work, text = ended()
    assert work["state"] == "done", text
    doc = json.loads(M.pocket_backups_list())
    assert doc["data_without_a_backup"] == ["chat"]
    row = doc["backups"][0]
    assert row["of"] == "memos" and re.fullmatch(r"apps/memos-.*Z\.tar\.zst", row["newest"]) and row["count"] == 1
    assert re.fullmatch(r"\d minutes", row["age"]) and row["encrypted"] is False
    assert len(json.loads(M.pocket_backups_list(of="memos"))["backups"]) == 1


@pytest.mark.parametrize("rc,said,works", [(0, "a: asks for a password", True), (1, "a: OPEN", True), (2, "a: no answer\n\nNot one of 1 addresses answered, so nobody knows who can reach them.", True),
                                           (2, "python3: can't open file", False), (127, "x", False), (0, "", False)])
def test_the_exposure_check_has_three_answers(box, monkeypatch, rc, said, works):
    """Open, not open, and "nobody knows". The third one was called a check that did not work."""
    monkeypatch.setattr(M, "_run_ops", lambda *a, **k: (rc, said))
    if works:
        assert M.pocket_exposure() == said
    else:
        with pytest.raises(RuntimeError, match="did not work"):
            M.pocket_exposure()


def test_what_is_only_saved_with_a_key_is_not_called_missing(app):
    """Settings and the assistant's chats are only saved encrypted. Without a key there can be no backup of them, and the list says that."""
    folder = app.home / ".pocket/assistant"
    folder.mkdir()
    (folder / "panel.key").write_text("x")
    assert json.loads(M.pocket_backups_list())["only_saved_with_a_key_and_there_is_none"] == ["settings"], "an assistant that was never used has nothing to save"
    (folder / "jobs.json").write_text("{}")
    doc = json.loads(M.pocket_backups_list())
    assert doc["only_saved_with_a_key_and_there_is_none"] == ["settings", "assistant"] and doc["data_without_a_backup"] == ["chat", "memos"]
    (app.backups / "apps").mkdir(parents=True, exist_ok=True)
    (app.backups / "apps/assistant-2026-12-01T01-00Z.tar.zst.age").write_text("x")
    doc = json.loads(M.pocket_backups_list())
    assert doc["only_saved_with_a_key_and_there_is_none"] == ["settings"] and doc["nothing_new_is_saved_because_there_is_no_key_any_more"] == ["assistant"], "an old one is there, and the key was taken away"


@pytest.mark.parametrize("name", ["gatus", "../memos", "memos --confirm=RESTORE-APP", "chat; reboot", "vaultwarden"])
def test_only_apps_with_data_can_be_backed_up(app, name):
    with pytest.raises(ValueError):
        M.pocket_backup_app(name)
    assert not list(app.state.glob("mcp-work-*"))


def test_the_check_of_many_backups_is_shown_whole(box, monkeypatch):
    """Three lines for each app: of twenty apps only the last five could be seen."""
    lines = [f"[+] app{i}: proven" for i in range(60)]
    monkeypatch.setattr(M, "_works", lambda: [{"id": "x", "what": "the check of all backups", "state": "done", "started": 1, "from": 0}])
    monkeypatch.setattr(M, "_running_work", lambda: None)
    monkeypatch.setattr(M, "LOGS", str(box.backups.parent))
    (box.backups.parent / M._MCP_ASYNC_LOG).write_text("\n".join(lines))
    text = asyncio.run(M.pocket_work())
    assert "app0:" in text and "app59:" in text
    monkeypatch.setattr(M, "_works", lambda: [{"id": "x", "what": "the update of memos", "state": "done", "started": 1, "from": 0}])
    text = asyncio.run(M.pocket_work())
    assert "app44:" not in text and "app45:" in text


def test_the_time_is_that_of_the_owners_clock(box, monkeypatch):
    """The name of the file is in UTC. A model took its date for the owner's: yesterday, although it was made this morning."""
    (box.backups / "db").mkdir(parents=True)
    (box.backups / "db/db-2026-01-01T19-20Z.tar.zst").write_text("x")
    for zone, made in (("Asia/Kolkata", "2026-01-02 00:50"), ("Etc/UTC", "2026-01-01 19:20"), ("No/Where", "2026-01-01 19:20 UTC"), ("", "2026-01-01 19:20 UTC")):
        monkeypatch.setattr(M, "OWNER_ZONE", M._zone(zone))
        assert json.loads(M.pocket_backups_list())["backups"][0]["made"] == made
        assert json.loads(M.pocket_backups_list(of="chat"))["backups"][0]["made"] == made


def test_the_age_comes_from_the_name_and_the_newest_is_first(box):
    (box.backups / "db").mkdir(parents=True)
    (box.backups / "rootfs").mkdir()
    for f in ("db/db-2026-01-02T04-00Z.tar.zst.age", "db/db-2026-01-01T04-00Z.tar.zst", "rootfs/rootfs-2026-01-01T04-00Z.tar.zst",
              "db/db-2026-01-03T04-00Z.tar.zst.tmp", "db/notes.txt"):
        (box.backups / f).write_text("x")
    rows = {r["of"]: r for r in json.loads(M.pocket_backups_list())["backups"]}
    assert rows["chat"]["newest"] == "db/db-2026-01-02T04-00Z.tar.zst.age" and rows["chat"]["encrypted"] and rows["chat"]["count"] == 2
    assert rows["system"]["age"].endswith("days")
    for name in ("matrix", "chat", "Database"):
        assert json.loads(M.pocket_backups_list(of=name))["of"] == "chat"
    with pytest.raises(ValueError, match="There are backups of: chat, system"):
        M.pocket_backups_list(of="memos")


def saved(box, when, holds, name="memos"):
    """An archive with the note that backup-apps.sh writes beside it."""
    folder = box.backups / "apps"
    folder.mkdir(parents=True, exist_ok=True)
    (folder / f"{name}-{when}.tar.zst").write_text("x")
    if holds:
        (folder / f"{name}-{when}.tar.zst.holds").write_text(holds + "\n")


def test_a_backup_without_the_data_is_not_listed_like_a_good_one(app):
    """An app that has lost its database makes a good archive all the same. The list named it as the newest backup, and nothing else."""
    saved(app, "2026-01-01T04-00Z", "yes\tmemos_prod.db is in it (90000 bytes)")
    saved(app, "2026-01-02T04-00Z", "no\tmemos_prod.db is empty")
    row = json.loads(M.pocket_backups_list())["backups"][0]
    assert row["newest"].endswith("2026-01-02T04-00Z.tar.zst") and "memos_prod.db is empty" in row["the_newest_is_without_the_data"]
    assert row["newest_with_the_data"].startswith("apps/memos-2026-01-01T04-00Z.tar.zst")
    rows = json.loads(M.pocket_backups_list(of="memos"))["backups"]
    assert "memos_prod.db is empty" in rows[0]["without_the_data"] and "without_the_data" not in rows[1]
    text = M.pocket_restore_describe("memos")
    assert text.startswith("Newest backup of memos that has its data: apps/memos-2026-01-01T04-00Z.tar.zst") and "a newer one is without it" in text
    saved(app, "2026-01-02T04-00Z", "broken\tit can't be read to its end")
    assert "can't be read to its end" in json.loads(M.pocket_backups_list())["backups"][0]["the_newest_is_damaged"]
    saved(app, "2026-01-02T04-00Z", "yes\tmemos_prod.db is in it (4096 bytes)")
    assert not [k for k in json.loads(M.pocket_backups_list())["backups"][0] if "large" in k], "nobody has noted that it was a loss"
    (app.backups / "apps/memos-2026-01-01T04-00Z.tar.zst.keep").write_text("the backup of 2026-01-02T04-00Z is much smaller: memos_prod.db is in it (4096 bytes)\n")
    row = json.loads(M.pocket_backups_list())["backups"][0]
    assert "lost its data" in row["the_newest_is_less_than_half_as_large_as_before"] and row["kept_from_before"].startswith("apps/memos-2026-01-01T04-00Z.tar.zst, ")
    assert not {"bytes", "for_size"} & set(json.loads(M.pocket_backups_list(of="memos"))["backups"][0])
    text, kept = M.pocket_restore_describe("memos"), str(app.backups / "apps/memos-2026-01-01T04-00Z.tar.zst")
    assert text.count(f"restore-app.sh memos --from={kept}") == 2 and "brings back the emptiness" in text and "leave --from out" in text and "memos-2026-01-02T04-00Z" in text
    saved(app, "2026-01-02T04-00Z", "yes\tmemos_prod.db is in it (80000 bytes)")
    assert f"--from={kept}" not in M.pocket_restore_describe("memos")
    assert "kept_from_before" not in json.loads(M.pocket_backups_list())["backups"][0], "it was restored, or has grown again"
    saved(app, "2026-01-02T04-00Z", "none\tmemos_prod.db is not in it")
    row = json.loads(M.pocket_backups_list())["backups"][0]
    assert "the_newest_is_without_the_data" not in row and "never run" in row["no_data_yet"]


def test_an_app_that_has_lost_its_data_is_left_alone(app, monkeypatch):
    """docs/BACKUPS.md: don't start or update it, or it makes a new, empty database. A restart by an assistant did that."""
    saved(app, "2026-01-01T04-00Z", "yes\tmemos_prod.db is in it (90000 bytes)")
    script(app, "ops/restart.sh", 'echo restarted >> "$HOME/restarts"\n')
    monkeypatch.setattr(M, "_supervised_services", lambda: {"memos", "caddy"})
    monkeypatch.setattr(M, "_installed", lambda: ({"memos": ("notes", ("memos",), None)}, {}))
    monkeypatch.setattr(M, "_updates", lambda apps: ([("memos", "0.1.0", "0.2.0")], []))
    assert "restarted" in M.pocket_restart_service("memos") and (app.home / "restarts").exists()
    (app.home / "restarts").unlink()
    db = app.home / ".pocket/memos/memos_prod.db"
    for spoil in (lambda: db.write_text(""), db.unlink):
        spoil()
        for tool in (M.pocket_restart_service, M.pocket_update_app):
            with pytest.raises(RuntimeError, match="(?s)Memos has lost its data.*When an app has lost its data") as e:
                tool("memos")
            assert "memos-2026-01-01T04-00Z.tar.zst" in str(e.value)
        with pytest.raises(ValueError, match="was not backed up. Memos has lost its data"):
            M.pocket_backup_app("memos")
    assert not (app.home / "restarts").exists() and not list(app.state.glob("mcp-work-*"))
    doc = json.loads(M.pocket_backups_list())
    assert doc["lost_their_data"] == ["memos"] and "memos" not in doc["data_without_a_backup"]
    with pytest.raises(ValueError, match="Memos has lost its data"):
        M.pocket_backup_app("memos")
    M.pocket_restart_service("caddy")
    saved(app, "2026-01-01T04-00Z", "none\tmemos_prod.db is not in it")
    M.pocket_restart_service("memos")            # it has never run: that is no loss


def test_while_nobody_knows_it_the_app_is_left_alone(app, monkeypatch):
    """A backup from v1.1.1 has no note, and on a slow card it takes longer to look into it than an assistant waits. "Not lost", said the
    server then, and restarted an app whose data was gone. The look goes on, and the next question gets its answer."""
    monkeypatch.setattr(M, "_LOOKING", {})
    monkeypatch.setattr(M, "LOOK_S", 0.2)
    monkeypatch.setattr(M, "_supervised_services", lambda: {"memos"})
    monkeypatch.setattr(M, "_installed", lambda: ({"memos": ("notes", ("memos",), None)}, {}))
    monkeypatch.setattr(M, "_updates", lambda apps: ([("memos", "0.1.0", "0.2.0")], []))
    script(app, "ops/restart.sh", 'echo restarted >> "$HOME/restarts"\n')
    real, slow = shutil.which("zstd"), app.home / "slow/zstd"
    slow.parent.mkdir()
    slow.write_text(f'#!/bin/bash\nsleep 2; exec "{real}" "$@"\n')
    slow.chmod(0o755)
    folder = app.backups / "apps"
    folder.mkdir(parents=True, exist_ok=True)
    subprocess.run(["tar", "--zstd", "-cf", str(folder / "memos-2026-01-01T04-00Z.tar.zst"), "-C", str(app.home / ".pocket/memos"), "."], check=True)
    monkeypatch.setenv("PATH", f"{slow.parent}:{app.env['PATH']}")
    (app.home / ".pocket/memos/memos_prod.db").unlink()
    for tool, words in ((M.pocket_restart_service, "was not restarted"), (M.pocket_update_app, "was not updated")):
        with pytest.raises(RuntimeError, match=f"{words}. Nobody knows yet whether Memos still has its data.*Ask again in a few minutes"):
            tool("memos")
    with pytest.raises(RuntimeError, match="Nobody knows yet which apps have data"):
        M.pocket_backup_app("memos")
    doc = json.loads(M.pocket_backups_list())
    assert "lost_their_data" not in doc and "being looked into" in doc["not_known_yet"]
    monkeypatch.setattr(M, "LOOK_S", 20)
    with pytest.raises(RuntimeError, match="Memos has lost its data"):
        M.pocket_restart_service("memos")
    assert json.loads(M.pocket_backups_list())["lost_their_data"] == ["memos"] and not (app.home / "restarts").exists()


def test_the_data_folder_is_away_and_nothing_takes_its_place(box, monkeypatch):
    """One question to an assistant made a folder logs/ where the old one had been, and "mv old data" then put the old one inside."""
    data = box.home / "the-card/data"
    for k, v in {"DATA_DIR": data, "LOGS": data / "logs", "STATE": data / "state", "AUDIT_LOG": data / "logs/admin-audit.log"}.items():
        monkeypatch.setattr(M, k, str(v))
    monkeypatch.setattr(M, "_data_dir_wrong", lambda: "DATA_DIR is not there.", raising=False)
    monkeypatch.setattr(M, "_installed", lambda: ({}, {}))
    answer = json.loads(M.pocket_problems())
    assert not data.parent.exists(), "the folder was made anew"
    assert answer["problems"][0]["where"] == "card" and "not there" in answer["problems"][0]["problem"]
    with pytest.raises(FileNotFoundError, match="is not there"):
        M.pocket_backup_db()
    assert M._launch_ops("sites/site-deploy.sh", "x") is None
    assert not data.parent.exists()


def test_why_the_data_folder_is_the_wrong_one_is_asked_of_the_shell(box):
    assert M._data_dir_wrong() == ""
    db = box.root / "var/lib/conduwuit/db"
    db.mkdir(parents=True, exist_ok=True)
    (db / "CURRENT").write_text("x")
    away = box.home / "gone"
    box.dotenv(f"DATA_DIR={away}\nPOCKET_STATE_DIR={away}/state\nBACKUP_DIR={away}/backups\n")
    assert "is not there. Is the memory card loose" in M._data_dir_wrong()


def test_a_missing_data_folder_is_named_wherever_the_state_is(box, monkeypatch):
    """With POCKET_STATE_DIR outside of it the scripts can go on, so they refuse nothing. The owner has to know all the same."""
    away = box.home / "gone"
    box.dotenv(f"DATA_DIR={away}\nPOCKET_STATE_DIR={box.home}/state\nBACKUP_DIR={away}/backups\n")
    monkeypatch.setattr(M, "DATA_DIR", str(away))
    assert f"DATA_DIR ({away}) is not there" in M._data_dir_wrong()
    away.mkdir()
    assert M._data_dir_wrong() == ""


def test_an_app_is_not_called_healthy_because_of_an_old_wrong_note(app):
    """Up to 1.3.0 a good backup could be noted as damaged. If it was the only one, the app was started again although its data was gone."""
    (app.backups / "apps").mkdir(parents=True, exist_ok=True)
    subprocess.run(["tar", "--zstd", "-cf", str(app.backups / "apps/memos-2026-01-01T04-00Z.tar.zst"), "-C", str(app.home / ".pocket/memos"), "."], check=True)
    (app.backups / "apps/memos-2026-01-01T04-00Z.tar.zst.holds").write_text("broken\tthe archive can't be read to its end\n")
    assert "the_newest_is_damaged" not in json.loads(M.pocket_backups_list())["backups"][0]
    shutil.rmtree(app.home / ".pocket/memos")
    assert M._lost("memos").startswith("Memos has lost its data")


def test_a_lost_app_has_the_name_that_it_has_everywhere(box):
    """"FreshRSS keeps crashing. Freshrss has lost its data", in one answer."""
    for app_, name in (("freshrss", "FreshRSS"), ("snappymail", "SnappyMail"), ("memos", "Memos")):
        saved(box, "2026-01-01T04-00Z", "yes\tits data is in it (9 bytes)", app_)
        assert M._lost(app_).startswith(f"{name} has lost its data: its folder is empty or gone")


def test_bringing_back_is_only_described_and_the_commands_are_right(app):
    assert "nothing to bring back" in M.pocket_restore_describe("memos")
    M.pocket_backup_app("memos")
    ended()
    text = M.pocket_restore_describe("memos")
    dry, real = re.findall(r"bash scripts/(\S+) (.*)", text)
    assert (app.home / ".pocket/memos/memos_prod.db").read_text().endswith("a note")
    (app.home / ".pocket/memos/memos_prod.db").write_text("spoilt")
    r = app.run(dry[0], *dry[1].split())
    assert r.returncode == 0 and (app.home / ".pocket/memos/memos_prod.db").read_text() == "spoilt"
    r = app.run(real[0], *real[1].split())
    assert r.returncode == 0, r.stderr
    assert (app.home / ".pocket/memos/memos_prod.db").read_text().endswith("a note")


def test_the_chat_commands_exist_too(box):
    (box.backups / "db").mkdir(parents=True)
    (box.backups / "db/db-2026-01-02T04-00Z.tar.zst.age").write_text("x")
    text = M.pocket_restore_describe("chat")
    help_ = box.run("ops/restore.sh", "--help").stdout
    for part in ("--db-only", "--confirm=ERASE-AND-RESTORE", "--db="):
        assert part in text and part in help_
    assert "--key=" in text and "--key=" in (REPO_ROOT / "scripts/ops/restore.sh").read_text(encoding="utf-8")


def test_the_settings_are_only_saved_encrypted_and_the_answer_says_how(box):
    M.pocket_backup_app("settings")
    work, text = ended()
    assert work["state"] == "failed" and "age-keygen" in text and not list(box.backups.glob("**/settings*"))
    (box.backups / "apps").mkdir(parents=True)
    (box.backups / "apps/settings-2026-01-02T04-00Z.tar.zst.age").write_text("x")
    text = M.pocket_restore_describe("settings")
    help_ = box.run("ops/restore-settings.sh", "--help").stdout
    for part in ("--key=", "--confirm=RESTORE-SETTINGS"):
        assert part in text and part in help_


def test_the_webmail_is_called_webmail(box):
    (box.data / "snappymail").mkdir()
    (box.data / "snappymail/x").write_text("x")
    assert M._need_data_app("webmail") == "snappymail"
