"""tests/test_panel_backups.py: the panel's page Backups. The job behind its buttons is in test_backup_job.py.

The panel runs against a throwaway tree and starts nothing. The rotation it is compared with is the real script.
"""
import json
import os
import re
import subprocess
import time
from pathlib import Path

import pytest

from test_panel_security import PW, signed_in as signed_in_with_csrf
from test_panel_status import A, LOGS, REPO_ROOT, STATE, page, panel, signed_in  # noqa: F401

NOW = int(time.time())          # each test takes it anew: the whole suite can run longer than the minutes the tests speak of


def utc(ts, form="%Y-%m-%dT%H-%MZ"):
    return time.strftime(form, time.gmtime(ts))


@pytest.fixture()
def store(tmp_path, monkeypatch):
    """store.add("chat", days_ago) makes an archive; store.health(name=result) says what the last test found."""
    monkeypatch.setitem(globals(), "NOW", int(time.time()))
    monkeypatch.setattr(A, "BACKUP_DIR", str(tmp_path / "backups"))
    monkeypatch.setattr(A, "HEALTH_FILE", str(tmp_path / "health.json"))
    monkeypatch.setattr(A, "ENV_FILE", str(tmp_path / "env"))
    monkeypatch.setattr(A, "refresh_switches", lambda: None)
    have = set()
    monkeypatch.setattr(A, "_app_has_data", lambda a: a in have)

    class Store:
        env, data, dir = tmp_path / "env", have, tmp_path / "backups"

        def add(self, name, days, end=".tar.zst"):
            bucket, pre = {"chat": ("db", "db"), "system": ("rootfs", "rootfs")}.get(name, ("apps", name))
            f = self.dir / bucket / f"{pre}-{utc(NOW - days * 86400)}{end}"
            f.parent.mkdir(parents=True, exist_ok=True)
            f.write_text("x" * 100)
            return f.name

        def health(self, details={}, older={}, **tests):
            proofs = {a: {"result": r, "detail": "", "checked": "2026-12-21T04:00:00Z", "proven": "2026-12-21T04:00:00Z"} for a, r in older.items()}
            (tmp_path / "health.json").write_text(json.dumps({"version": 1, "archive_test": {"items": proofs}, "checked": utc(NOW, "%Y-%m-%dT%H:%M:%SZ"), "problems": [], "restore_test": {"items": {
                k.replace("_", "-"): {"result": r, "archive": a, "detail": details.get(k, ""), "checked": "2026-12-20T04:00:00Z", **({"proven": "2026-12-20T04:00:00Z"} if r == "proven" else {})} for k, (r, a) in tests.items()}}}))
    (tmp_path / "env").write_text("DOMAIN=ci.example.org\nBACKUP_AGE_RECIPIENT=age1example\n")
    return Store()


def answer():
    m = re.search(r"<p class=ans>(.*?)</p>(?:<p>(.*?)</p>)?", page("/backups"))
    return m[1], m[2] or ""


# ── The answer on top ────────────────────────────────────────────────────────
def test_without_a_backup_the_answer_is_no(store):
    assert answer()[0] == "No."


def test_yes_only_if_everything_was_read_back(store):
    store.data.add("memos")
    chat, memos, keys = store.add("chat", 1), store.add("memos", 1), store.add("settings", 1, ".tar.zst.age")
    assert answer()[0] == "Probably."
    store.health(chat=("proven", chat), memos=("proven", memos))
    assert answer() == ("Probably.", "2 of 3 were read back as a test.")
    store.health(chat=("proven", chat), memos=("proven", memos), settings=("proven", keys))
    assert answer()[0] == "Yes."
    store.data.add("vaultwarden")                           # it has data and no backup
    assert answer()[0] == "Not everything." and "Vaultwarden" in page("/backups")


def test_the_page_says_what_was_looked_at(store):
    """An app without a database: its files are there, more nobody knows."""
    store.data.add("radicale")
    chat, dav, keys = store.add("chat", 1), store.add("radicale", 1), store.add("settings", 1, ".tar.zst.age")
    details = {"chat": "all 7 data files of the database are complete, 1 uploaded file", "radicale": "9 files, users.htpasswd among them. This app keeps no database, and nobody looked into the files"}
    store.health(details, chat=("proven", chat), radicale=("proven", dav), settings=("proven", keys))
    text = page("/backups")
    assert answer()[0] == "Yes." and re.search(r"<li data-s=no>.*?#bk-radicale.*?keeps no database. The files are there, and nobody has looked into them", text) and "#bk-chat" not in re.search(r"<ul class=pts>.*?</ul>", text, re.S)[0]
    assert details["radicale"] in signed_in().get(f"/backups?part=more&at=apps/{dav}").text and "all 7 data files" in signed_in().get(f"/backups?part=more&at=db/{chat}").text


def test_a_proof_belongs_to_one_archive(store):
    """After the next backup the panel must not say that the newest one was tested."""
    old = store.add("chat", 2)
    store.add("settings", 1, ".tar.zst.age")
    store.health(chat=("proven", old), settings=("checksum only", "x"))
    assert "an older one was, " not in page("/backups")
    new = store.add("chat", 1)
    text = page("/backups")
    assert "an older one was, " in text
    state = dict(re.findall(r'data-s="(\w*)"[^>]*href="/backups\?at=db%2F([^"#]+)', text))
    assert {v: k for k, v in state.items()} == {old: "ok", new: ""}
    store.health(chat=("failed", old), settings=("checksum only", "x"))
    assert "can&#39;t be read back" not in answer()[1] and answer()[0] == "Probably."


def test_the_tested_one_was_deleted(store):
    store.add("settings", 1, ".tar.zst.age")
    old, new = store.add("chat", 3), store.add("chat", 1)
    store.health(chat=("proven", old), settings=("checksum only", "x"))
    assert "an older one was, " in page("/backups")
    (store.dir / "db" / old).unlink()
    text = page("/backups")
    assert "is no longer there" in text and "an older one was, " not in text and answer()[1].startswith("0 of 2")


def test_a_site_that_is_in_no_backup(store, monkeypatch):
    chat, keys = store.add("chat", 1), store.add("settings", 1, ".tar.zst.age")
    store.health(chat=("proven", chat), settings=("proven", keys))
    monkeypatch.setitem(A.ENABLE, "sites", True)
    monkeypatch.setattr(A, "_sites_known", lambda: [])
    assert answer()[0] == "Yes."
    monkeypatch.setattr(A, "_sites_known", lambda: [{"versions": [{"ts": NOW - 5 * 86400, "on": True}, {"ts": NOW, "on": False}]}])
    assert answer()[0] == "Almost everything." and "1 site: in no backup. Only a backup of the" in page("/backups")
    store.add("system", 9)
    assert answer()[0] == "Almost everything." and "1 site: what is newer than " in page("/backups")
    store.add("system", 2)
    assert answer()[0] == "Yes."
    monkeypatch.setitem(A.ENABLE, "pingvin", True)
    assert answer()[0] == "Yes."


@pytest.mark.parametrize("there", [True, False])
def test_a_key_without_the_program_that_uses_it(store, monkeypatch, there):
    monkeypatch.setattr(A.shutil, "which", lambda name: "/bin/age" if there else None)
    text = page("/backups")
    assert ("Every new backup is encrypted" in text) == there and ("The program <code>age</code> is missing" in text) != there


def test_settings_without_a_key_are_named(store):
    store.env.write_text("DOMAIN=ci.example.org\n")
    store.add("chat", 0)
    assert answer()[0] == "Almost everything." and "only saved encrypted" in page("/backups")


def test_the_assistants_chats_without_a_key_are_not_called_missing(store):
    """They are only saved encrypted, as the settings are. Red would be wrong: nothing is broken."""
    store.env.write_text("DOMAIN=ci.example.org\n")
    store.add("chat", 0)
    store.data.add("assistant")
    head, why = answer()
    text = page("/backups")
    assert head == "Almost everything." and "there is no backup yet" not in text
    assert re.search(r'<a href="#bk-assistant">[^<]+</a>, <a href="#bk-settings">[^<]+</a>: in no backup, because they are only saved encrypted', text)
    store.env.write_text("DOMAIN=ci.example.org\nBACKUP_AGE_RECIPIENT=age1example\n")
    assert "there is no backup yet" in page("/backups"), "with a key it is missing until the next backup"


def test_a_key_that_was_taken_away(store, monkeypatch):
    """An old backup of the chats is there, and no new one can be made. "Older than 8 days" was the only word about it, and the button ended with an error."""
    def row(kind):
        return re.search(rf'id="bk-{kind}".*?</li>', page("/backups"), re.S)[0]
    monkeypatch.setattr(A.shutil, "which", lambda name: "/bin/age")
    store.data.update({"assistant", "memos"})
    monkeypatch.setattr(A, "_app_gone", lambda a, mine, until=None: a == "vaultwarden")
    chat = store.add("chat", 0)
    for name, days in (("settings", 1), ("assistant", 20), ("memos", 0)):
        store.add(name, days, ".tar.zst.age")
    store.health(chat=("proven", chat))
    assert "days old" in row("assistant") and "Back up" in row("assistant") and "Back up" in row("settings"), "with a key"
    store.env.write_text("DOMAIN=ci.example.org\n")
    for kind in ("assistant", "settings"):
        assert "nothing new is saved" in row(kind) and "there is no key any more" in row(kind) and "Back up" not in row(kind)
    text = page("/backups")
    assert re.search(r'<a href="#bk-assistant">[^<]+</a>, <a href="#bk-settings">[^<]+</a>: nothing new is saved, because they are only saved encrypted', text)
    assert "is older than" not in text and "Back up" in row("memos") and "Back up" not in row("vaultwarden"), "nothing is left there that could be saved"
    (store.dir / "apps" / store.add("assistant", 20, ".tar.zst.age")).unlink()
    assert "in no backup" in row("assistant") and "Back up" not in row("assistant")
    store.env.write_text("BACKUP_AGE_RECIPIENT=age1example\n")
    monkeypatch.setattr(A.shutil, "which", lambda name: None)
    assert "Back up" not in row("assistant") and "Back up" not in row("settings") and "Back up" in row("memos"), "age is missing"


def test_an_old_backup_is_not_called_fine(store):
    store.env.write_text("BACKUP_AGE_RECIPIENT=age1x\nALERT_BACKUP_DAYS=3\n")
    store.health(chat=("proven", store.add("chat", 5)), settings=("proven", store.add("settings", 1, ".tar.zst.age")))
    assert answer()[0] == "Not the last days." and "5 days old" in page("/backups")


@pytest.mark.skipif(os.geteuid() == 0, reason="root can read every folder")
def test_a_folder_that_cannot_be_read_is_not_an_empty_one(store):
    store.dir.mkdir()
    store.dir.chmod(0)
    try:
        assert answer()[0] == "Not now."
    finally:
        store.dir.chmod(0o755)


# ── The list ─────────────────────────────────────────────────────────────────
def test_the_panel_foretells_what_the_real_rotation_deletes(store, tmp_path):
    for i in range(9):
        store.add("chat", i, ".tar.zst.age" if i % 2 else ".tar.zst")
        store.add("memos", i)
        store.add("settings", i, ".tar.zst.age")
    for i in range(3):
        store.add("system", i * 30)
    twin = store.add("chat", 0, ".tar.zst.age")             # readable and encrypted: one backup
    store.add("somebody-elses", 40)
    env = tmp_path / "real-env"
    env.write_text(f"DOMAIN=ci.example.org\nDATA_DIR={tmp_path}\nBACKUP_DIR={store.dir}\nPOCKET_STATE_DIR={tmp_path}/state\nPOCKET_LOG_DIR={tmp_path}/logs\n"
                   "BACKUP_KEEP_DB=4\nBACKUP_KEEP_APPS=0\n")
    store.env.write_text(env.read_text())
    cfg, before = A._backup_settings(), A._backup_files()
    now, after = A._backup_rotation(before, cfg["keep"])
    subprocess.run(["bash", str(REPO_ROOT / "scripts/ops/rotate-backups.sh")], check=True, capture_output=True,
                   env={"PATH": os.environ["PATH"], "HOME": str(tmp_path), "POCKET_ENV": str(env)})
    left = {f["id"] for f in A._backup_files()}
    assert {f["id"] for f in before} - left == now and now < after
    assert f"db/{twin}" in left and any("somebody-elses" in f for f in left)


def test_the_settings_never_hand_out_the_key(store):
    cfg = A._backup_settings()
    assert cfg["key"] is True and "age1" not in json.dumps(cfg) and "age1example" not in page("/backups")


def test_the_details_of_one_archive(store):
    name = store.add("memos", 1)
    store.data.add("memos")
    c = signed_in()
    r = c.get(f"/backups?part=more&at=apps%2F{name}")
    assert r.status_code == 200 and "<html" not in r.text
    assert f"restore-app.sh memos --from={store.dir}/apps/{name}</pre>" in r.text and "--confirm=RESTORE-APP" in r.text
    for bad in ("apps%2Fnothing-here.tar.zst", "..%2F..%2Fetc%2Fpasswd", ""):
        assert c.get(f"/backups?part=more&at={bad}").status_code == 404
    assert name in page(f"/backups?at=apps%2F{name}")       # and without the script


def test_two_hundred_backups_and_strange_names(store):
    for i in range(200):
        store.add("chat", i)
    (store.dir / "apps").mkdir()
    (store.dir / "apps/<img src=x>.tar.zst").write_text("")
    (store.dir / "apps/hand+made:copy.tar.zst").write_text("")
    began, text = time.process_time(), page("/backups")
    assert text.count('class="bp') == 201 and "<img" not in text and "hand+made:copy.tar.zst" in text
    assert time.process_time() - began < 3


# ── Deleting ─────────────────────────────────────────────────────────────────
def delete_pages(store, bucket, name):
    c, _ = signed_in_with_csrf()
    return [c.get("/backups/delete", query_string={"bucket": bucket, "file": name, "stage": s}).text for s in (1, 2)]


def test_the_last_good_backup_is_not_deleted_without_a_warning(store, monkeypatch):
    import test_panel_security as S
    monkeypatch.setattr(S.A, "BACKUP_DIR", str(store.dir))
    monkeypatch.setattr(S.A, "HEALTH_FILE", A.HEALTH_FILE)
    old = store.add("chat", 2)
    assert all("This is the only backup of Chat." in t for t in delete_pages(store, "db", old))
    new = store.add("chat", 1)
    assert not any("the only backup" in t for t in delete_pages(store, "db", new))
    store.health(chat=("proven", new))
    assert all("the only backup of Chat that was read back" in t for t in delete_pages(store, "db", new))
    store.health(chat=("failed", new))
    assert all("may be the last good one" in t for t in delete_pages(store, "db", old))


def test_deleting_still_asks_three_questions(store, monkeypatch):
    import test_panel_security as S
    monkeypatch.setattr(S.A, "BACKUP_DIR", str(store.dir))
    f = store.dir / "db" / store.add("chat", 1)
    (f.parent / (f.name + ".sha256")).write_text("0")
    c, csrf = signed_in_with_csrf()
    form = {"_csrf": csrf, "bucket": "db", "file": f.name, "phrase": "delete backup", "yes": "yes", "password": PW}
    for wrong in ({"phrase": "delete"}, {"yes": "no"}, {"password": "guess"}):
        assert c.post("/backups/delete", data={**form, **wrong}).status_code == 302 and f.exists()
    assert c.post("/backups/delete", data={**form, "_csrf": "x"}).status_code == 403 and f.exists()
    c.post("/backups/delete", data=form)
    assert not f.exists() and not (f.parent / (f.name + ".sha256")).exists()
    S.A._FAILS.clear()


# ── Starting a job from the page ─────────────────────────────────────────────
@pytest.fixture()
def starts(store, monkeypatch):
    """What the panel starts. The stand-in writes the state file as the script does in its first moment."""
    ran = []

    def go(script, argv, logname):
        ran.append((script, argv[1:]))
        (STATE / "backup-job.json").write_text(json.dumps({"job": argv[0][6:], "pid": 1, "state": "done", "step": "", "started": "2026-12-24T04:00:00Z", "ended": "2026-12-24T04:00:09Z",
                                                           "steps": [{"step": s, "rc": 0} for s in argv[1:]]}))
        return True, logname
    monkeypatch.setattr(A, "run_script_detached_argv", go)
    monkeypatch.setitem(A.ENABLE, "offsite", False)
    signed_in()                                             # its line in the audit log belongs to no test
    (LOGS / "admin-audit.log").unlink(missing_ok=True)
    return ran


def ask(cmd, target="", csrf=None, **headers):
    c = signed_in()
    with c.session_transaction() as s:
        given = s["csrf"]
    return c.post("/backups/run", data={"_csrf": given if csrf is None else csrf, "cmd": cmd, "target": target}, headers=headers)


def audit():
    return [json.loads(x) for x in (LOGS / "admin-audit.log").read_text().splitlines()]


@pytest.mark.parametrize("cmd, target, steps", [("backup-everything", "", ["chat", "apps"]), ("backup-now", "", ["chat"]), ("backup-apps", "", ["apps"]), ("backup-apps", "memos", ["app:memos"]),
                                                ("backup-apps", "settings", ["settings"]), ("full-backup", "", ["system"]), ("verify-backups", "", ["prove"]), ("verify-backups", "chat", ["prove:chat"])])
def test_each_button_starts_its_steps(starts, cmd, target, steps):
    r = ask(cmd, target)
    assert r.status_code == 302 and r.headers["Location"] == "/backups#bk-job"
    assert starts == [("ops/backup-job.sh", steps)]
    assert [(x["action"], x["cmd"], x["target"], x["ok"]) for x in audit()] == [("backup-job", cmd, target, True)]


def test_the_page_proves_the_archive_that_is_chosen(store, starts):
    store.data.add("memos")
    old, new = store.add("memos", 3), store.add("memos", 1)
    more = lambda f: signed_in().get(f"/backups?part=more&at=apps/{f}").text  # noqa: E731
    assert f'name=target value="apps/{old}"' in more(old) and "Prove this one" in more(old) and "Not tested yet" in more(old)
    assert 'name=target value="memos"' in more(new) and "Prove it now" in more(new)
    assert ask("verify-backups", f"apps/{old}").status_code == 302 and starts == [("ops/backup-job.sh", [f"prove:apps/{old}"])]
    assert "Reading back: Memos of " in page("/backups")
    starts.clear()
    system = store.add("system", 1)
    for bad in ("apps/nothing.tar.zst", f"apps/../apps/{old}", f"db/{old}", f"rootfs/{system}", "apps/"):
        assert ask("verify-backups", bad).status_code == 400 and starts == []
    assert ask("backup-apps", f"apps/{old}").status_code == 400


def test_an_older_one_that_can_be_read_back(store):
    store.data.add("memos")
    older, old, new = store.add("memos", 5), store.add("memos", 3), store.add("memos", 1)
    store.health(older={old: "proven", older: "failed"}, memos=("failed", new))
    text = page("/backups")
    row = re.search(r'id="bk-memos".*?</li>', text, re.S)[0]
    assert "can't be read back" in row and "The one of" in row and answer()[0] == "Not everything."
    more = lambda f: signed_in().get(f"/backups?part=more&at=apps/{f}").text  # noqa: E731
    assert "Read back without a fault" in more(old) and "Can't be read back" in more(older) and "Can't be read back" in more(new)
    assert "This is the only backup of Memos that was read back as a test" in more(old) and "only backup" not in more(new)
    store.health(older={old: "proven", older: "proven"}, memos=("failed", new))
    assert "the only backup" not in more(old)


@pytest.mark.parametrize("cmd, target", [("restore", ""), ("", ""), ("rotate-backups", ""), ("backup-apps", "../x"), ("backup-apps", "memos;id"), ("backup-apps", "chat"), ("backup-now", "memos"), ("offsite-push", "")])
def test_nothing_else_can_be_started(starts, cmd, target):
    assert ask(cmd, target).status_code == 400 and starts == []


def test_a_job_needs_the_session_and_its_token(starts):
    assert ask("backup-now", csrf="wrong").status_code == 403
    r = A.app.test_client().post("/backups/run", data={"cmd": "backup-now"})
    assert r.status_code == 302 and "/login" in r.headers["Location"] and starts == []


@pytest.mark.parametrize("mode", ["soft", "hard", ""])
def test_no_job_during_an_emergency_stop(starts, mode):
    (STATE / "panic").write_text(mode)
    r = ask("backup-now", Accept="application/json")
    assert r.status_code == 409 and "emergency stop" in r.get_json()["error"] and starts == []
    assert audit()[-1]["ok"] is False
    assert 'disabled title="Not during an emergency stop"' in page("/backups")


@pytest.fixture()
def process():
    """process("name") runs a program with this name in its command line."""
    some = []

    def run(name):
        p = subprocess.Popen(["bash", "-c", "sleep 60; true", name])
        some.append(p)
        until = time.monotonic() + 30
        while name.encode() not in Path(f"/proc/{p.pid}/cmdline").read_bytes():      # for a moment after the start it is empty
            assert p.poll() is None and time.monotonic() < until, "the program did not begin"
            time.sleep(0.01)
        return p.pid
    yield run
    for p in some:
        p.kill()
        p.wait()


def test_one_job_at_a_time(starts, process):
    state = {"job": "a", "pid": process("backup-job.sh"), "state": "running", "step": "chat", "started": "2026-12-24T04:00:00Z", "ended": "", "steps": [{"step": "chat", "rc": None}]}
    (STATE / "backup-job.json").write_text(json.dumps(state))
    r = ask("backup-now", Accept="application/json")
    assert r.status_code == 409 and "running" in r.get_json()["error"] and starts == []
    assert signed_in().get("/backups/job.json").get_json()["state"] == "running"
    assert '<noscript><meta http-equiv=refresh content="5;url=/backups"></noscript>' in page("/backups"), "with the # of the address it would only scroll"


def test_not_beside_a_backup_that_was_started_elsewhere(starts, process):
    (STATE / ".backup.lock").write_text(f"{process('backup-db.sh')} backup-db.sh\n")
    r = ask("backup-apps", Accept="application/json")
    assert r.status_code == 409 and "backup-db.sh" in r.get_json()["error"] and starts == []
    (STATE / ".backup.lock").write_text("1 backup-db.sh\n")                      # left behind, Android killed its owner
    assert ask("backup-apps").status_code == 302 and len(starts) == 1


def test_a_job_that_android_killed_is_not_shown_as_running(store):
    state = {"job": "a", "pid": 1, "state": "running", "step": "chat", "started": "2026-12-24T04:00:00Z", "ended": "", "steps": [{"step": "chat", "rc": None}]}
    (STATE / "backup-job.json").write_text(json.dumps(state))
    assert "Cut off before the end" in page("/backups")
    for junk in ("", "[]", "{", '{"job": 1}', '{"job":"a","pid":"x","state":"running","step":"","started":"","ended":"","steps":[]}'):
        (STATE / "backup-job.json").write_text(junk)
        assert "data-state=\"\" hidden" in page("/backups")


def test_the_log_of_a_job_is_short_masked_and_only_text(store, monkeypatch):
    monkeypatch.setattr(A, "_secret_values", lambda: ["hunter2secret"])
    (STATE / "backup-job.json").write_text(json.dumps({"job": "a", "pid": 1, "state": "failed", "step": "", "started": "2026-12-24T04:00:00Z", "ended": "2026-12-24T04:00:09Z", "steps": [{"step": "chat", "rc": 1}]}))
    (LOGS / "backup-job.log").write_text("old line\n" * 300000 + "<script>x()</script>\nkey hunter2secret end\n[x] no room\n")
    j = signed_in().get("/backups/job.json").get_json()
    assert len(j["log"]) <= 6000 and j["log"].endswith("[x] no room") and "hunter2" not in json.dumps(j) and "<script>" not in j["html"]


def test_an_empty_panic_file_is_an_emergency_stop_everywhere(store):
    """The card was full when it was written. scripts/lib/common.sh takes it for a soft one, and keeps the tunnel off."""
    (STATE / "panic").write_text("")
    assert A.panic_mode() == "soft" and "A soft panic is active" in page("/")
    (STATE / "panic").unlink()
    assert A.panic_mode() == "" and "panic is active" not in page("/")


def test_an_emergency_stop_without_the_data_folder_is_shown_too(store, monkeypatch, tmp_path):
    """scripts/lib/common.sh records it beside the folder, on the phone's own storage."""
    aside = tmp_path / "home/.pocket/panic-without-data-dir"
    aside.mkdir(parents=True)
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    assert A.panic_mode() == "" and "panic is active" not in page("/")
    (aside / "panic").write_text("hard\n")
    assert A.panic_mode() == "hard" and "A hard panic is active" in page("/")
    try:
        (STATE / "panic").write_text("soft\n")
        assert A.panic_mode() == "hard"
        (aside / "panic").write_text("")
        assert A.panic_mode() == "soft"
    finally:
        (STATE / "panic").unlink()


def test_backups_close_together_are_thin_marks(store):
    for i in range(100):
        store.add("chat", i)
    for days in (0, 1, 60):
        store.add("memos", days)
    thin = re.findall(r'class="bp([^"]*)"[^>]*href="/backups\?at=(db|apps)', page("/backups?days=104"))
    assert [k for c, k in thin if "thin" not in c] == ["apps"] and len(thin) == 103


def test_empty_folders_are_no_data(tmp_path, monkeypatch):
    """What an installer leaves that broke off."""
    monkeypatch.setenv("HOME", str(tmp_path))
    (tmp_path / ".pocket" / "linkding" / "favicons").mkdir(parents=True)
    assert not A._app_has_data("linkding") and not A._app_has_data("memos")
    (tmp_path / ".pocket" / "linkding" / "favicons" / "x").write_text("x")
    assert A._app_has_data("linkding")
    for name in ("run.sh", "panel.key"):                # an assistant that nobody has used yet
        (tmp_path / ".pocket" / "assistant").mkdir(exist_ok=True)
        (tmp_path / ".pocket" / "assistant" / name).write_text("x")
    assert not A._app_has_data("assistant")
    monkeypatch.setenv("ASSISTANT_HOME", str(tmp_path / "elsewhere"))
    (tmp_path / "elsewhere").mkdir()
    (tmp_path / "elsewhere/jobs.json").write_text("{}")
    assert A._app_has_data("assistant")
