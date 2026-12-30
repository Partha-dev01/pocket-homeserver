"""tests/test_panel_assistant.py — the page Assistant: who may do what, and that a slow model never blocks the panel.

The service behind it is tests/fake_assistant.py. Uses the throwaway panel of test_panel_status.py.
"""
import io
import json
import re
import sys
import threading
import time
import zipfile

import pytest

pytest.importorskip("flask")
import test_panel_status as T  # noqa: E402
from fake_assistant import FakeAssistant  # noqa: E402
from test_panel_status import cloudflared, env, page, panel, signed_in, started  # noqa: E402,F401

A = T.A
KEY = "key-of-the-panel-4711"
JSON = {"Accept": "application/json"}
POSTS = ["/assistant/chat", "/assistant/answer", "/assistant/stop", "/assistant/chat/c-1/delete", "/assistant/jobs", "/assistant/jobs/morning/change",
         "/assistant/jobs/morning/switch", "/assistant/jobs/morning/run", "/assistant/jobs/morning/stop", "/assistant/jobs/morning/delete",
         "/assistant/pause", "/assistant/model", "/assistant/model/names", "/assistant/model/key", "/assistant/model/test/stop", "/assistant/connect/test", "/assistant/switch-on"]
GETS = ["/assistant", "/assistant/jobs", "/assistant/jobs/morning", "/assistant/runs/r-1", "/assistant/chat/c-1", "/assistant/skills", "/assistant/skills.zip",
        "/assistant/connect", "/assistant/model", "/assistant/model?way=provider"]


@pytest.fixture
def fake(env, tmp_path, monkeypatch, cloudflared):
    env("ENABLE_ASSISTANT=true")
    started("assistant")
    (tmp_path / "panel.key").write_text(KEY + "\n")
    f = FakeAssistant(key=KEY)
    monkeypatch.setattr(A, "ASSISTANT_PORT", f.port)
    monkeypatch.setattr(A, "ASSISTANT_KEY_FILE", str(tmp_path / "panel.key"))
    monkeypatch.setattr(A, "BACKUP_DIR", str(tmp_path / "backups"))
    A._LATER.clear()
    A._FAILS.clear()
    A._FAILS_LIFETIME.clear()
    yield f
    f.reset()
    f.close()


def post(path, headers=None, **form):
    page("/assistant")
    with signed_in().session_transaction() as s:
        form.setdefault("_csrf", s["csrf"])
    return signed_in().post(path, data=form, headers=headers or {})


def sent(fake, method, path):
    return [d for m, p, d in fake.seen if (m, p) == (method, path)]


def test_a_key_in_the_wrong_field_is_written_down_nowhere(fake):
    """Google's own examples write the key into the address. The audit log got all of it, and the page showed it again."""
    key = "AIzaSyD-0123456789" + "abcdefghijklmnopqrstu"
    for do in ("save", "test"):
        for address, name in ((f"https://api.example.com/v1?key={key}", "x"), (f"https://{key}@api.example.com/v1", "x"), ("https://api.example.com/v1", key), (f"https://api.example.com/{key}/v1", "x")):
            post("/assistant/model", where="provider", provider="other", agree="1", password=T.PW, do=do, key="", address=address, name=name)
            assert key[8:] not in audit() + page("/assistant/model?way=provider"), (do, address, name)
    post("/assistant/model", where="provider", provider="other", agree="1", password=T.PW, do="save", key="", address="https://api.example.com:8443/v1", name="meta-llama/Llama-4-Maverick-17B-128E-Instruct")
    assert "https://api.example.com:8443/v1" in audit() and "Llama-4-Maverick-17B-128E-Instruct" in audit()


def audit():
    return (T.LOGS / "admin-audit.log").read_text()


def ask(text="Is everything all right?", **form):
    r = post("/assistant/chat", JSON, text=text, **form)
    assert r.status_code == 202, r.data
    return r.get_json()["chat"]


def until(chat, what, seconds=20):
    end = time.time() + seconds
    while time.time() < end:
        d = signed_in().get(f"/assistant/chat/{chat}?after=0").get_json()
        if what(d):
            return d
        time.sleep(.03)
    raise AssertionError(d)


# ── doors ────────────────────────────────────────────────────────────────────

def test_nothing_opens_without_signing_in(fake):
    stranger = A.app.test_client()
    for path in GETS:
        assert stranger.get(path).headers["Location"] == "/login", path
    for path in POSTS:
        assert stranger.post(path, data={"text": "hello"}).headers["Location"] == "/login", path
    assert not fake.seen


def test_every_change_needs_the_token(fake):
    page("/assistant")
    fake.seen.clear()
    for path in POSTS:
        assert signed_in().post(path, data={"text": "x", "password": T.PW, "_csrf": "wrong"}).status_code == 403, path
    assert not [s for s in fake.seen if s[0] != "GET"]


def test_an_id_is_not_a_path(fake):
    for bad in ("..%2fstate", "a%2f..%2fb", "x?y", "-", "a" * 80):
        assert signed_in().get("/assistant/chat/" + bad).status_code == 404
        assert signed_in().get("/assistant/runs/" + bad).status_code == 404
    assert post("/assistant/answer", JSON, chat="../state", id="q1", allow="yes").status_code == 404
    assert not [p for _m, p, _d in fake.seen if ".." in p]


def test_the_key_stays_in_the_panel(fake):
    ask()
    everything = "".join(signed_in().get(p).get_data(as_text=True) for p in GETS[:2] + ["/assistant.js", "/assistant.css", "/assistant/model"]) + audit()
    assert KEY not in everything and fake.seen


# ── off, new, broken ─────────────────────────────────────────────────────────

def test_switched_off_it_explains_itself_and_asks_nobody(env, fake, monkeypatch):
    env("ENABLE_ASSISTANT=false")
    fake.seen.clear()
    for path in ("/assistant", "/assistant/jobs", "/assistant/connect", "/assistant/model", "/assistant/model?way=provider"):
        assert "Switch it on" in page(path)
    assert "Skills" in page("/assistant/skills")
    for path in [p for p in POSTS if p != "/assistant/switch-on"]:
        assert post(path, **{"password": T.PW}).status_code == 404, path
    assert not fake.seen
    assert '<a class="tab on" href="/assistant"' not in page("/assistant")          # in the menu, a tab once it is on


def test_switching_on_asks_for_the_password_and_runs_the_installer(env, fake, monkeypatch):
    env("ENABLE_ASSISTANT=false")
    ran = []
    monkeypatch.setattr(A, "_script_present", lambda key: True)
    monkeypatch.setattr(A, "run_script_detached", lambda key: ran.append(key) or (True, "log"))
    assert "Admin password" in page("/assistant")
    post("/assistant/switch-on", password="wrong")
    assert not ran and "true" not in T.ENVFILE.read_text().split("ENABLE_ASSISTANT=")[1]
    post("/assistant/switch-on", **{"password": T.PW})
    assert ran == ["install-assistant"] and "ENABLE_ASSISTANT=true" in T.ENVFILE.read_text()


def test_each_fault_has_its_own_words(fake):
    fake.model = {k: None for k in fake.model}
    text = page("/assistant")                       # without a model it answers what plain code can answer
    assert "No model is chosen" in text and 'href="/assistant/model">Choose<' in text and "id=say" in text and "Is everything all right?" in text
    fake.model = {"where": "network", "name": "m", "reachable": False, "error": "Nothing answers <there>.", "leaves": None}
    text = page("/assistant")
    assert "The model doesn&#x27;t answer" in text or "The model doesn't answer" in text
    assert "Nothing answers &lt;there&gt;." in text and "id=say" in text
    fake.mcp = {"ok": False, "error": "No MCP."}
    assert "It can't see your server" in page("/assistant")
    fake.close()
    for path in ("/assistant", "/assistant/jobs", "/assistant/connect", "/assistant/model"):
        text = page(path)
        assert "The assistant isn't running" in text and 'value="restart-assistant"' in text, path
    r = signed_in().get("/assistant/chat/c-1")
    assert r.status_code == 502 and r.get_json()["todo"]


def test_an_install_that_isnt_ready_yet(fake):
    fake.close()
    (T.STATE / "assistant.cmd").unlink()
    text = page("/assistant")
    assert "being set up" in text and "/logs/adminweb-async" in text and "isn't running" not in text


def test_during_an_emergency_stop(fake):
    (T.STATE / "panic").write_text("hard\n")
    text = page("/assistant")
    assert "The assistant is stopped too" in text and "id=say" not in text and "restart-assistant" not in text
    (T.STATE / "panic").write_text("soft\n")
    fake.paused = "panic"
    text = page("/assistant")
    assert "It only looks" in text and "id=say" in text


# ── the chat ─────────────────────────────────────────────────────────────────

def test_ask_look_allow(fake):
    mended = []
    fake.repair = lambda: mended.append(1)
    chat = ask("Why is my RSS reader down?")
    d = until(chat, lambda d: d["events"][-1]["type"] == "ask")
    assert d["running"] and not mended
    q = d["events"][-1]
    assert post("/assistant/answer", JSON, chat=chat, id=q["id"], allow="yes").get_json() == {"ok": True}
    d = until(chat, lambda d: not d["running"])
    assert mended and [e["allow"] for e in d["events"] if e["type"] == "answered"] == [True]
    assert '"action": "assistant-answer"' in audit() and "RSS reader" not in audit()       # who and what, never the question
    again = post("/assistant/answer", JSON, chat=chat, id=q["id"], allow="yes")
    assert again.status_code == 409 and again.get_json()["error"]


@pytest.mark.parametrize("word", ["no", "", "true", "Yes"])
def test_only_yes_is_a_yes(fake, word):
    chat = ask("FreshRSS is down")
    q = until(chat, lambda d: d["events"][-1]["type"] == "ask")["events"][-1]
    post("/assistant/answer", JSON, chat=chat, id=q["id"], allow=word)
    assert sent(fake, "POST", "/chat/answer")[-1]["allow"] is False


def test_a_slow_model_holds_no_request(fake):
    fake.pace = 30                          # minutes; whoever waited for the answer would find it finished
    chat = ask()
    assert signed_in().get(f"/assistant/chat/{chat}?after=0").get_json()["running"]
    assert post("/assistant/chat", JSON, text="Another one").status_code == 409
    assert f'data-chat="{chat}"' in page("/assistant")              # a page that is opened again finds the running answer
    post("/assistant/stop", JSON, chat=chat)
    assert until(chat, lambda d: not d["running"])["events"][-1]["reason"] == "stopped"


def test_text_from_outside_is_never_markup(fake):
    evil = '</script><img src=//evil.example.org/x onerror=alert(1)>" onload="x'
    fake.chats["c-1"] = {"id": "c-1", "title": evil, "at": 1, "running": False, "doing": None, "events": [
        {"n": 1, "t": 1, "type": "user", "text": evil}, {"n": 2, "t": 1, "type": "text", "text": evil},
        {"n": 3, "t": 1, "type": "tool", "id": "t", "name": evil, "title": evil, "args": {evil: evil}, "state": "done", "result": evil, "ms": 1},
        {"n": 4, "t": 1, "type": "done", "reason": "end", "text": None}]}
    fake.model["name"] = fake.model["leaves"] = evil
    job = fake.jobs["morning"]
    job.update(name=evil, task=evil)
    run = fake.was(job, "found", evil, 5, 5, fake.chats["c-1"]["events"], [{"id": "x", "ok": False, "text": evil}])
    for path in ("/assistant?chat=c-1", "/assistant/jobs", "/assistant/jobs/morning", f"/assistant/runs/{run}", "/assistant/model"):
        text = page(path)
        assert "<img" not in text and "evil.example.org" in text and '" onload="' not in text, path
    # the script writes text nodes; the only markup it takes is the panel's own: its icons and the menu
    into = re.findall(r"\.innerHTML\s*=\s*([^;]+);", A._ASSISTANT_JS)
    assert len(into) == 2 and into[0].endswith(")[name]") and into[1] == "d.nav.html"
    assert not re.search(r"insertAdjacentHTML|outerHTML|document\.write|\beval\(", A._ASSISTANT_JS)


def test_suggested_questions_come_from_the_real_state(fake, panel, env):
    env("ENABLE_ASSISTANT=true", "ENABLE_MEMOS=true", "ENABLE_FRESHRSS=true")
    started("memos", "freshrss", "freshrss-refresh", "assistant")
    panel.add("memos")
    (T.STATE / "freshrss.degraded").write_text("service=freshrss\trc=1\tfails=5\tsince=2026-12-22T03:12:00Z\n")
    A._STATS_CACHE["data"] = None
    text = page("/assistant")
    assert "Memos is not running: why?" in text and "FreshRSS keeps crashing: why?" in text and "Make a backup of all apps" in text


def test_every_suggestion_is_understood_without_a_model(monkeypatch):
    """For each service that the panel can show, broken in each way, and for each age of the backups."""
    monkeypatch.syspath_prepend(str(T.REPO_ROOT / "scripts/assistant"))
    monkeypatch.setenv("DATA_DIR", "/nowhere")
    mine = ("base", "rules", "jobs", "talk", "model", "facts")
    before = {n: sys.modules.pop(n) for n in mine if n in sys.modules}
    try:
        import facts
        full = {"storage": [{"pct": 91}]}
        for days in (None, 0, 9):
            monkeypatch.setattr(A, "_newest_backup", lambda days=days: days)
            for _, _, text in A._questions([], full) + A._questions([], {}):
                known = facts.understand(text, ("memos",))
                assert known and known.whole, text
        for key, (name, icon, *_) in A.SERVICES.items():
            for state, words in (("crash", "keeps crashing"), ("down", "not running"), ("down", "not connected"), ("down", "not confirmed")):
                text = A._questions([{"key": key, "name": name, "icon": icon, "state": state, "words": words}], {})[0][2]
                if key in ("cloud-bots", *A._STATIC_APPS):          # no service of that name, or never down
                    continue
                known = facts.understand(text, tuple(A.SERVICES))
                assert known and known.whole and known.kinds == ["app"] and known.app == key, text
    finally:
        for n in mine:
            sys.modules.pop(n, None)
        sys.modules.update(before)


# ── jobs: a sentence, and the password for what may change things ────────────

NEW = {"kind": "day", "at": "7:00", "task": "look at everything and tell me what is wrong.", "tell": "found"}


def job(**x):
    return {"task": "t", "when": {"kind": "day", "at": "07:00", "day": None}, "may": ["look"], "window": None, "on": True, **x}


REPAIR, UPDATE = {"may": ["look", "repair"]}, {"may": ["look", "update"], "window": ["02:00", "05:00"]}


@pytest.mark.parametrize("new,old,needs", [
    (job(), None, False), (job(**REPAIR), None, True), (job(**UPDATE), None, True),
    (job(**REPAIR), job(), True), (job(), job(**REPAIR), False), (job(**REPAIR), job(**REPAIR), False),
    (job(**REPAIR, task="other"), job(**REPAIR), True), (job(**REPAIR, when={"kind": "hours", "hours": 1}), job(**REPAIR), True),
    (job(task="other"), job(), False),
    (job(**REPAIR), job(**REPAIR, on=False), True), (job(**REPAIR, on=False), job(**REPAIR), False), (job(), job(on=False), False),
    (job(may=["look", "update"], window=["01:00", "05:00"]), job(**UPDATE), True), (job(may=["look", "update"], window=["03:00", "04:00"]), job(**UPDATE), False),
    (job(may=["look", "update"], window=["23:00", "05:00"]), job(**UPDATE), True), (job(may=["look", "update"], window=["23:30", "01:00"]), job(may=["look", "update"], window=["23:00", "02:00"]), False),
    (job(may=["look", "repair"]), job(may=["look", "repair", "update"], window=["02:00", "05:00"]), False),
])
def test_when_a_job_needs_the_password(new, old, needs):
    assert A._needs_password(new, old) is needs


def test_a_job_that_only_looks_needs_no_password(fake):
    r = post("/assistant/jobs", **NEW)
    assert r.status_code == 302 and "#job-j-" in r.headers["Location"]
    got = sent(fake, "POST", "/jobs")[0]
    assert got["when"] == {"kind": "day", "at": "07:00"} and got["may"] == ["look"] and got["task"] == "look at everything and tell me what is wrong"
    text = page("/assistant/jobs")
    assert "<b>Every morning at 7:00</b>, look at everything and tell me what is wrong." in text and "only look" in text


def test_a_job_that_repairs_needs_it(fake):
    form = {**NEW, "may_repair": "1", "task": "repair <what> is broken"}
    for pw, words in (("", "needs your admin password"), ("wrong", "Wrong admin password")):
        r = post("/assistant/jobs", password=pw, **form)
        assert r.status_code == 400 and words in r.get_data(as_text=True) and "repair &lt;what&gt; is broken</textarea>" in r.get_data(as_text=True)
    assert not sent(fake, "POST", "/jobs")
    assert post("/assistant/jobs", **{"password": T.PW}, **form).status_code == 302 and sent(fake, "POST", "/jobs")[0]["may"] == ["look", "repair"]
    assert "wrong" not in audit() and T.PW not in audit()


def test_guessing_the_password_here_locks_like_the_sign_in(fake):
    for _ in range(5):
        post("/assistant/jobs", password="wrong", may_repair="1", **NEW)
    assert post("/assistant/jobs", **{"password": T.PW}, may_repair="1", **NEW).status_code == 429 and not sent(fake, "POST", "/jobs")


def test_switching_on_a_job_with_rights_needs_it_and_off_does_not(fake):
    fake.change(fake.jobs["faults"], REPAIR)
    post("/assistant/jobs/faults/switch", on="1")
    post("/assistant/jobs/faults/switch", on="1", password="wrong")
    assert not fake.jobs["faults"]["on"]
    post("/assistant/jobs/faults/switch", on="1", **{"password": T.PW})
    assert fake.jobs["faults"]["on"]
    post("/assistant/jobs/faults/switch", on="")
    assert not fake.jobs["faults"]["on"]
    post("/assistant/jobs/morning/switch", on="1")
    assert fake.jobs["morning"]["on"]
    post("/assistant/pause", on="1")
    assert fake.paused == "owner" and "All jobs are paused" in page("/assistant/jobs")


def test_taking_a_right_away_needs_nothing(fake):
    fake.change(fake.jobs["faults"], {**UPDATE, "on": True})
    old = fake.jobs["faults"]
    form = {"kind": "broken", "task": old["task"], "name": old["name"], "tell": "found"}
    assert post("/assistant/jobs/faults/change", may_update="1", win_from="1:00", win_to="5:00", **form).status_code == 400
    assert post("/assistant/jobs/faults/change", may_update="1", win_from="3:00", win_to="4:00", **form).status_code == 302 and old["window"] == ["03:00", "04:00"]
    assert post("/assistant/jobs/faults/change", **form).status_code == 302 and old["may"] == ["look"]


@pytest.mark.parametrize("form,words", [
    ({"task": " "}, "Say what the job should do"), ({"at": "25:00"}, "The time isn"), ({"kind": "hours", "hours": "0"}, "The time isn"),
    ({"kind": "week", "at_week": "4:00", "day": "9"}, "The time isn"), ({"kind": "always"}, "The time isn"),
    ({"may_update": "1", "win_from": "2:00", "win_to": "2:00"}, "between which hours"), ({"may_update": "1", "win_from": "2:00", "win_to": "5:00"}, "Choose hours that fit together"),
    ({"task": "please fail"}, "The task is not clear."),
])
def test_what_is_wrong_with_a_job_is_said_and_nothing_typed_is_lost(fake, form, words):
    r = post("/assistant/jobs", **{**NEW, "name": "My own name", "password": T.PW, **form})
    text = r.get_data(as_text=True)
    assert r.status_code == 400 and words in text and "My own name" in text and T.PW not in text


def test_run_stop_and_read_a_run(fake):
    post("/assistant/jobs/morning/run")
    run = until_job(fake, "morning")
    text = page(f"/assistant/runs/{run}")
    assert "FreshRSS does not answer." in text and "Checked without the AI" in text and "I may only look" in text
    assert run in page("/assistant/jobs/morning")
    assert post("/assistant/jobs/morning/delete").status_code == 302 and "morning" in fake.jobs         # a ready-made one stays
    assert post("/assistant/jobs/nothere/run").status_code == 404 and post("/assistant/jobs/morning/explode").status_code == 404


def test_a_report_says_each_problem_once(fake):
    said = [{"n": 1, "t": 1, "type": "text", "text": "One thing is wrong:\n- Memos is not running."}, {"n": 2, "t": 1, "type": "done", "reason": "end", "text": None}]
    for text, shown in (("Memos is not running.", False), ("Gatus is not running.", True)):
        run = fake.was(fake.jobs["morning"], "found", "x", 5, 5, said, [{"id": "memos", "ok": False, "text": text}])
        assert ("Checked without the AI" in page(f"/assistant/runs/{run}")) is shown


def until_job(fake, ident):
    for _ in range(400):
        if not fake.jobs[ident]["running"] and fake.jobs[ident]["last"]:
            return fake.jobs[ident]["last"]["run"]
        time.sleep(.03)
    raise AssertionError("the run did not end")


# ── model, skills, other clients ─────────────────────────────────────────────

def test_the_model_changes_only_with_the_password(fake):
    form = {"where": "provider", "provider": "other", "address": "https://api.example.com/v1", "name": "big", "key": "sk-secret-value", "agree": "1", "do": "save"}
    for pw in ("", "wrong"):
        post("/assistant/model", password=pw, **form)
        assert post("/assistant/model/names", JSON, **{"password": pw}, **form).status_code == 403
    assert not [s for s in fake.seen if s[1].startswith("/model")]
    post("/assistant/model", **{"password": T.PW}, **form)
    assert sent(fake, "POST", "/model")[0]["key"] == "sk-secret-value"
    assert post("/assistant/model/names", JSON, **{"password": T.PW}, **form).get_json()["names"] == ["model-large-2", "model-small-2"]
    text = page("/assistant/model") + page("/assistant") + audit()
    assert "sk-secret-value" not in text and "api.example.com" in text and "One is stored" in text
    post("/assistant/model", **{"password": T.PW}, **{**form, "key": ""})
    assert sent(fake, "POST", "/model")[1]["key"] is None                  # empty keeps the stored one
    assert "Remove the key" in page("/assistant/model") and "Remove the key" not in page("/assistant/model?way=network")
    post("/assistant/model/key")
    assert sent(fake, "DELETE", "/model/key") and not fake.model["key_set"] and "Remove the key" not in page("/assistant/model") and "assistant-model-key-removed" in audit()


def saved(fake, **form):
    """What the engine gets when the form is saved."""
    fake.seen.clear()
    post("/assistant/model", **{"password": T.PW, "do": "save"}, **form)
    got = sent(fake, "POST", "/model")
    return got[0] if got else None


def test_four_ways_side_by_side_and_none_chosen_beforehand(fake):
    fake.model = {k: None for k in fake.model}
    text = page("/assistant/model")
    ways = re.findall(r'<li class="way glass settle( on)?"[^>]*>(.*?)</li>', text, re.S)
    assert len(ways) == 4 and not any(on for on, _ in ways) and "<form method=post class" not in text
    for _, way in ways:                         # the same seven questions for each
        assert re.findall(r"<dt>(.*?)</dt>", way) == ["Good at", "Not good at", "What leaves the phone", "What it costs", "How fast", "What you need", "When it is away"]
        assert all(re.findall(r"<dd>(.*?)</dd>", way))
    for way in ("none", "phone", "network", "provider"):
        text = page(f"/assistant/model?way={way}")
        assert text.count('<li class="way glass settle on"') == 1 and not re.search(r"<input[^>]* checked", text)
    assert page("/assistant/model?way=nonsense").count("settle on") == 0
    assert text.count("<span>Read more</span>") == 4 and ">Choose<" not in text.split("<ul class=ways>")[1].split("</ul>")[0], "looking at one does not choose it"
    assert not sent(fake, "POST", "/model")


@pytest.mark.parametrize("late", [0, 1])
def test_a_test_of_the_model_can_be_stopped(fake, late):
    """On a phone it takes minutes, and the only way out was to ask something else. `late`: the tap comes before the test has begun."""
    fake.test_takes, fake.test_late = 30, late
    began = time.time()
    post("/assistant/model", **{"password": T.PW, "do": "test", "where": "network", "program": "ollama", "address": "192.168.1.20", "name": "m"})
    text = page("/assistant/model?way=network")
    assert "The model is being tested" in text and "Stop the test" in text and "data-fresh=2" in text
    r = post("/assistant/model/test/stop")
    assert r.status_code == 302 and r.headers["Location"].endswith("/assistant/model?way=network#test")
    text = page("/assistant/model?way=network")
    assert "You stopped the test." in text and "Stop the test" not in text and 'value="m"' in text and time.time() - began < 25
    assert "assistant-model-test-stop" in audit() and post("/assistant/model/test/stop").status_code == 302, "a second tap is no error"


def test_without_a_model_is_a_choice(fake):
    assert saved(fake, where="none")["where"] == "none"
    text = page("/assistant")
    assert "It works without a model, as you chose" in text and "Plain code answers, without a model. Nothing leaves the phone." in text and "The model doesn" not in text
    assert not sent(fake, "POST", "/model/test"), "there is nothing to test"


def test_the_address_of_a_computer_is_completed(fake):
    for program, typed, whole in (("ollama", "192.168.1.20", "http://192.168.1.20:11434/v1"), ("lmstudio", "pc.local", "http://pc.local:1234/v1"), ("llamacpp", "192.168.1.20:9931", "http://192.168.1.20:9931/v1"),
                                  ("ollama", "http://192.168.1.20:11434/v1", "http://192.168.1.20:11434/v1"), ("other", "192.168.1.20", "192.168.1.20")):
        assert saved(fake, where="network", program=program, address=typed, name="m")["address"] == whole
    text = page("/assistant/model")
    assert "OLLAMA_CONTEXT_LENGTH=8192" in text and "Serve on Local Network" in text and "--host 0.0.0.0" in text


def test_what_leaves_the_phone_is_said_before_it_leaves(fake):
    text = page("/assistant/model?way=provider")
    said, button = text.index("What leaves your phone"), text.index("value=save>")
    assert said < text.index("name=agree") < button and all(w in text[said:button] for w in ("lines of logs", "IP addresses", "your files, photos, mails", "who has a chat account"))
    from fake_assistant import listed
    for p in listed()["PROVIDERS"]:
        assert all(A.e(p[k]) in text for k in ("name", "company", "says", "prices", "data"))
    assert saved(fake, where="provider", provider="mistral", name="m", key="sk-secret-value")["agree"] is False
    assert not sent(fake, "POST", "/model/test") and "before you have agreed" in page("/assistant/model?way=provider")
    got = saved(fake, where="provider", provider="mistral", name="m", key="sk-secret-value", agree="1", limit="50.000")
    assert (got["agree"], got["limit"], got["provider"]) == (True, 50000, "mistral")
    text = page("/assistant")
    assert "go to <b>Mistral AI</b>, model <b>m</b>" in text and "Today: 12,400 tokens of 50,000." in text
    assert text.index("go to <b>Mistral AI") < text.index("Its model"), "at the field for the question"
    fake.model["count_lost"] = True
    text = page("/assistant")
    assert "Until midnight the limit counts as reached" in text and "tokens of 50,000" not in text


def test_a_draft_comes_back_without_the_key(fake):
    """Something was wrong: what was typed is there again, the key is not."""
    saved(fake, where="provider", provider="other", address="http://api.example.com", name="big", key="sk-secret-value", agree="1", limit="70000")
    text = page("/assistant/model?way=provider")
    assert 'value="big"' in text and 'value="http://api.example.com"' in text and 'value="70,000"' in text and "sk-secret-value" not in text and "must begin with https" in text


def test_the_limit_is_a_number(fake):
    for typed, number in (("200 000", 200000), ("1,000,000", 1000000), ("", None), ("many", "many")):
        assert saved(fake, where="provider", provider="groq", name="m", key="sk-secret-value", agree="1", limit=typed)["limit"] == number


def test_whether_this_phone_has_the_memory(fake):
    for verdict, words in (("none", "This phone is too small"), ("tight", "It will be tight"), ("fits", "has the memory for it"), ("unknown", "does not tell")):
        fake.phone["verdict"] = verdict
        text = page("/assistant/model?way=phone")
        assert words in text and "298fcb5fe7a77ccc79745ae24751560c5ac56874caff4bb39b1f2055bd72b8bb" in text and "Apache 2.0" in text
        assert "not found" in text and "value=save" not in text, "without the program and the file there is nothing to choose"
    fake.phone.update(program=True, model="m.gguf", size=2_583_221_408)
    assert "value=save" in page("/assistant/model?way=phone")


def test_a_slow_test_holds_no_request_and_runs_once(fake, monkeypatch):
    go = threading.Event()
    monkeypatch.setattr(fake, "more", lambda method, path, d, real=fake.more: (path == "/connect/test" and go.wait(20), real(method, path, d))[1])
    post("/assistant/connect/test")
    post("/assistant/connect/test")
    text = page("/assistant/connect")
    assert not go.is_set() and "being started" in text and "data-fresh" in text
    go.set()
    for _ in range(200):
        if not A._LATER["connect"]["busy"]:
            break
        time.sleep(.05)
    assert "It works." in page("/assistant/connect") and len(sent(fake, "POST", "/connect/test")) == 1


def test_connect_shows_lines_to_copy_and_what_is_missing(fake):
    text = page("/assistant/connect")
    assert text.count("data-copy ") == 3 and "claude mcp add pocket" in text and "Other AI programs can only look." in text and "MCP_TRANSPORT=http" in text


def test_skills_can_be_read_and_taken_along(fake, tmp_path, monkeypatch):
    root = tmp_path / "repo/skills"
    (root / "app-down").mkdir(parents=True)
    (root / "app-down/SKILL.md").write_text("---\nname: app-down\ndescription: >\n  An app does not\n  open.\n---\n\n# Find out <why>\n\n1. Look.\n")
    (root / "empty").mkdir()
    (root / ".hidden").mkdir()
    (root / ".hidden/SKILL.md").write_text("---\nname: x\ndescription: y\n---\nno")
    monkeypatch.setattr(A, "POCKET_ROOT", str(tmp_path / "repo"))
    text = page("/assistant/skills")
    assert "Find out &lt;why&gt;" in text and "An app does not open." in text and "1. Look." in text
    with zipfile.ZipFile(io.BytesIO(signed_in().get("/assistant/skills.zip").data)) as z:
        assert z.namelist() == ["skills/app-down/SKILL.md"] and z.read("skills/app-down/SKILL.md").startswith(b"---\nname: app-down")


def test_the_page_uses_only_icons_that_exist():
    used = set(re.findall(r'_ico\("(\w+)"', open(A.__file__).read())) | set(re.findall(r'ico\("(\w+)"', A._ASSISTANT_JS)) | {"terminal", "globe", "plug", "calendar", "clock"}
    assert used <= set(A._ICONS)
    drawn = json.loads(re.search(r"s\.innerHTML = \((\{.*?\})\)\[name\];", A._ASSISTANT_JS)[1])
    assert set(re.findall(r'ico\("(\w+)"', A._ASSISTANT_JS)) | set(re.findall(r'\["(\w+)"(?:, "\w\w-ic")?\]', A._ASSISTANT_JS)) <= set(drawn)
