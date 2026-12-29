"""tests/test_panel_security.py — regressions from the v1.1.1 security review.

Each test failed on v1.1.0. The panel is imported against a throwaway tree; no
script is ever launched for real.
"""
import ast
import hashlib
import importlib.util
import json
import os
import sys
import tempfile
import threading
import time
import urllib.parse
from pathlib import Path

import pytest

pytest.importorskip("flask")
REPO_ROOT = Path(__file__).resolve().parents[1]
PW = "correct horse"


def _write_password(path, pw):
    salt = os.urandom(16)
    path.write_text(salt.hex() + ":" + hashlib.scrypt(pw.encode(), salt=salt, n=2 ** 14, r=8, p=1, dklen=32).hex())


_BASE = Path(tempfile.mkdtemp(prefix="panel-sec."))
_HASH = _BASE / "data/secrets/adminweb-password.hash"
_HASH.parent.mkdir(parents=True)
_write_password(_HASH, PW)
_SEAMS = {"DATA_DIR": str(_BASE / "data"), "POCKET_ROOT": str(REPO_ROOT), "DOMAIN": "ci.example.org",
          "POCKET_STATE_DIR": str(_BASE / "state"), "POCKET_ENV": str(_BASE / "env")}


def _import_app():
    saved = {k: os.environ.get(k) for k in _SEAMS}
    os.environ.update(_SEAMS)
    try:
        spec = importlib.util.spec_from_file_location("admin_app_security", REPO_ROOT / "admin/app.py")
        mod = importlib.util.module_from_spec(spec)
        sys.modules["admin_app_security"] = mod
        spec.loader.exec_module(mod)
        return mod
    finally:
        for k, v in saved.items():
            os.environ.pop(k, None) if v is None else os.environ.__setitem__(k, v)


A = _import_app()


@pytest.fixture(autouse=True)
def fresh(monkeypatch):
    A._FAILS.clear()
    A._FAILS_LIFETIME.clear()
    _write_password(_HASH, PW)
    launched = []
    monkeypatch.setattr(A, "run_script_detached", lambda key: (launched.append(key) or True, "log"))
    monkeypatch.setattr(A, "run_script", lambda key, timeout=600: (launched.append(key) or 0, "ok"))
    return launched


def login(client, pw=PW, ip="198.51.100.7"):
    client.get("/login")
    with client.session_transaction() as s:
        csrf = s["csrf"]
    return client.post("/login", data={"_csrf": csrf, "password": pw}, headers={"X-Forwarded-For": ip})


def signed_in():
    c = A.app.test_client()
    assert login(c).status_code == 302
    with c.session_transaction() as s:
        return c, s["csrf"]


# ── login lockout ────────────────────────────────────────────────────────────

def test_lockout_doubles_up_to_a_day():
    minutes = [A._lockout_s(n, n) // 60 for n in (1, 4, 5, 6, 7, 11, 12, 5000)]
    assert minutes == [0, 0, 15, 30, 60, 960, 1440, 1440]


def test_backoff_outlasts_the_first_fifteen_minutes():
    now = time.time()
    A._FAILS["x"], A._FAILS_LIFETIME["x"] = (7, now - 16 * 60), 7
    assert not A.rate_limit_login("x")
    A._FAILS["x"] = (7, now - 61 * 60)
    assert A.rate_limit_login("x")


def test_one_visitor_cannot_lock_out_another():
    attacker, owner = A.app.test_client(), A.app.test_client()
    for _ in range(6):
        login(attacker, "guess", ip="203.0.113.9")
    assert b"too many failed" in login(attacker, "guess", ip="203.0.113.9").data
    assert login(owner, ip="198.51.100.7").status_code == 302


def test_signing_in_clears_the_history():
    c = A.app.test_client()
    for _ in range(4):
        login(c, "typo")
    assert login(c).status_code == 302
    assert not A._FAILS and not A._FAILS_LIFETIME


@pytest.mark.parametrize("peer,key", [("127.0.0.1", "192.0.2.1"),
                                      ("203.0.113.50", "untrusted:203.0.113.50")])
def test_only_a_loopback_peer_may_say_who_the_visitor_is(peer, key):
    c = A.app.test_client()
    c.environ_base["REMOTE_ADDR"] = peer
    login(c, "guess", ip="192.0.2.1")
    assert list(A._FAILS) == [key]


def guess(address, pw="guess", client=None):
    """What /login says to one visitor: "wrong", "wait" or "in"."""
    r = login(client or A.app.test_client(), pw, ip=address)
    return "in" if r.status_code == 302 else "wait" if b"too many failed" in r.data else "wrong"


def test_one_ipv6_line_counts_as_one_visitor():
    """Every device of a line has 2^64 addresses to choose from: each was a visitor of its own."""
    assert [guess(f"2001:db8:1:1::{i:x}") for i in range(1, 7)] == ["wrong"] * 5 + ["wait"]
    assert guess("2001:db8:1:1:ffff::1", PW) == "wait"
    assert guess("2001:db8:1:2::1", PW) == "in", "the neighbour's line"


def test_an_ipv4_address_written_as_ipv6_is_that_ipv4_address():
    assert [guess("::ffff:198.51.100.7") for _ in range(5)] == ["wrong"] * 5
    assert guess("198.51.100.7") == "wait" and guess("::ffff:198.51.100.8") == "wrong"


def test_changing_the_line_inside_a_48_does_not_help():
    """Many providers give each customer a /56 or a /48, so 256 or 65536 lines to guess from."""
    assert [guess(f"2001:db8:1:{i:x}::1") for i in range(20)] == ["wrong"] * 20
    assert guess("2001:db8:1:ffff::1", PW) == "wait"
    assert guess("2001:db8:2:1::1", PW) == "in", "another customer"


def test_one_bad_neighbour_does_not_lock_out_the_others():
    for i in range(5):
        guess("2001:db8:1:1::1")
    A._FAILS["2001:0db8:0001:0001::/64"] = (500, time.time())
    assert guess("2001:db8:1:1::1") == "wait"
    assert guess("2001:db8:1:2::1", PW) == "in"


def test_the_wait_for_a_whole_48_never_grows():
    for i in range(20):
        guess(f"2001:db8:1:{i:x}::1")
    A._FAILS.update({k: (c, t - 14 * 60) for k, (c, t) in A._FAILS.items()})
    assert guess("2001:db8:1:ffff::1") == "wait"
    A._FAILS.update({k: (c, t - 2 * 60) for k, (c, t) in A._FAILS.items()})
    assert guess("2001:db8:1:ffff::1") == "wrong"
    assert guess("2001:db8:1:fffe::1", PW) == "wait"                         # one more try, then 15 minutes again
    A._FAILS.update({k: (c, t - 16 * 60) for k, (c, t) in A._FAILS.items()})
    assert guess("2001:db8:1:fffe::1", PW) == "in"


def test_neighbours_cannot_keep_the_owner_out():
    """Whoever goes on guessing keeps the /48 locked. The owner's browser has signed in before."""
    owner, copy = A.app.test_client(), A.app.test_client()
    assert guess("2001:db8:1:aaaa::1", PW, owner) == "in"
    with owner.session_transaction() as s:
        csrf = s["csrf"]
    owner.post("/logout", data={"_csrf": csrf})
    copy.set_cookie("known_browser", owner.get_cookie("known_browser").value)
    for i in range(20):
        guess(f"2001:db8:1:{i:x}::1")
    assert guess("2001:db8:1:bbbb::1", PW) == "wait"
    assert guess("2001:db8:1:bbbb::1", PW, owner) == "in"
    # A stolen cookie is no way around the limit: five wrong ones and it counts for nothing.
    assert [guess(f"2001:db8:1:cc{i:x}0::1", "guess", copy) for i in range(6)] == ["wrong"] * 5 + ["wait"]


def test_a_new_password_forgets_the_known_browsers():
    c = A.app.test_client()
    guess("198.51.100.7", PW, c)
    with A.app.test_request_context(headers={"Cookie": "known_browser=" + c.get_cookie("known_browser").value}):
        assert A._browser_key()
        _write_password(_HASH, PW)
        assert not A._browser_key()


def test_an_owner_who_is_kept_out_by_a_neighbour_is_told_the_ways_in():
    for i in range(20):
        guess(f"2001:db8:1:{i:x}::1")
    new = A.app.test_client()
    said = login(new, PW, ip="2001:db8:1:aaaa::1").get_data(as_text=True)
    assert "too many failed" in said and all(way in said for way in ("a browser that has signed in", "mobile data", "SSH tunnel"))
    # Each of them works. Through the tunnel the request comes from the phone itself, without any address from Caddy.
    assert guess("2001:db8:2:1::1", PW) == guess("198.51.100.7", PW) == "in"
    new.get("/login")
    with new.session_transaction() as s:
        csrf = s["csrf"]
    assert new.post("/login", data={"_csrf": csrf, "password": PW}).status_code == 302
    # Whoever typed five wrong ones himself is not sent looking for a neighbour.
    [guess("203.0.113.9") for _ in range(5)]
    said = login(A.app.test_client(), PW, ip="203.0.113.9").get_data(as_text=True)
    assert "too many failed" in said and "provider" not in said


def test_the_browser_that_changes_the_password_stays_known(monkeypatch):
    c, csrf = signed_in()
    before = c.get_cookie("known_browser").value
    rotate(c, csrf, monkeypatch)
    assert c.get_cookie("known_browser").value != before
    with c.session_transaction() as s:
        csrf = s["csrf"]
    c.post("/logout", data={"_csrf": csrf})
    for i in range(20):
        guess(f"2001:db8:1:{i:x}::1")
    assert guess("2001:db8:1:aaaa::1", "brand new") == "wait"
    assert guess("2001:db8:1:aaaa::1", "brand new", c) == "in"


def test_the_tokens_page_counts_like_the_sign_in():
    c, csrf = signed_in()
    for i in range(5):
        c.post("/tokens", data={"_csrf": csrf, "password": "guess"}, headers={"X-Forwarded-For": f"2001:db8:1:1::{i + 1:x}"})
    r = c.post("/tokens", data={"_csrf": csrf, "password": PW}, headers={"X-Forwarded-For": "2001:db8:1:1::ff"})
    assert b"too many recent failed" in r.data


def test_the_right_password_while_the_data_folder_is_away():
    """It was called wrong, and after five times nobody could sign in for 15 minutes, also when the folder was back. And a new,
    empty folder was in its place, so that `mv` put the old one inside it."""
    known, data = A.app.test_client(), _BASE / "data"
    assert login(known).status_code == 302
    data.rename(_BASE / "away")
    try:
        new = A.app.test_client()
        assert "data folder (DATA_DIR) is missing" in new.get("/login").text and "doctor.sh" in new.get("/login").text
        for _ in range(6):
            assert login(A.app.test_client()).status_code == 302
        assert "wrong password" in login(new, "guess").text
        assert "/login" not in known.get("/danger").headers.get("Location", "")
        A._async_log("ops/x.sh").close()
        assert not data.exists()
    finally:
        (_BASE / "away").rename(data)
    assert "data folder" not in A.app.test_client().get("/login").text


@pytest.mark.parametrize("where", ["/login", "/tokens", "a password question"])
def test_guesses_at_the_same_moment_are_counted_too(where, monkeypatch):
    """Four wrong passwords, then four more at once: each was let in at the count of four, and all were tried."""
    asked, real = [], A.verify_password

    def slowly(pw):
        asked.append(pw)
        time.sleep(0.3)
        return real(pw)
    monkeypatch.setattr(A, "verify_password", slowly)
    there = {"X-Forwarded-For": "203.0.113.9"}
    if where == "/login":
        def attempt(pw="guess"):
            return b"too many" in login(A.app.test_client(), pw, ip="203.0.113.9").data
    else:
        ask = {"/tokens": lambda c, f: c.post("/tokens", data=f, headers=there), "a password question": lambda c, f: c.post("/confirm/panic-soft", data={**f, "phrase": A.DANGER_META["panic-soft"]["phrase"], "yes": "yes"}, headers=there)}[where]
        pairs = [signed_in() for _ in range(5)]
        asked.clear()

        def attempt(pw="guess"):
            c, csrf = pairs.pop()
            said = b"too many" in ask(c, {"_csrf": csrf, "password": pw}).data
            pairs.append((c, csrf))
            return said
    assert [attempt() for _ in range(4)] == [False] * 4
    said, together = [], [threading.Thread(target=lambda: said.append(attempt())) for _ in range(4)]
    [t.start() for t in together]
    [t.join() for t in together]
    assert len(asked) == 5 and sorted(said) == [False, True, True, True]
    assert attempt(PW) and len(asked) == 5, "the right one has to wait as well"


def test_the_right_password_at_the_same_moment_is_not_held_up(monkeypatch):
    """Whoever clicks twice is in twice."""
    real = A.verify_password
    monkeypatch.setattr(A, "verify_password", lambda pw: time.sleep(0.2) or real(pw))
    said, together = [], [threading.Thread(target=lambda: said.append(guess("198.51.100.7", PW))) for _ in range(4)]
    [t.start() for t in together]
    [t.join() for t in together]
    assert said == ["in"] * 4 and not A._FAILS and not A._FAILS_LIFETIME


def test_the_audit_log_has_the_whole_address(monkeypatch, tmp_path):
    monkeypatch.setattr(A, "AUDIT_LOG", str(tmp_path / "audit.log"))
    c, csrf = signed_in()
    from_there = {"X-Forwarded-For": "2001:db8:1:1::77"}
    for pw in ["guess"] * 4 + [PW] + ["guess"] * 6:
        c.post("/tokens", data={"_csrf": csrf, "password": pw}, headers=from_there)
    guess("2001:db8:1:1::77")
    lines = [json.loads(line) for line in (tmp_path / "audit.log").read_text().splitlines()]
    seen = {(x["action"], x.get("reason", x.get("ok"))): x["ip"] for x in lines if x["action"] in ("tokens-reveal", "login-blocked-ratelimit")}
    assert len(seen) == 4 and set(seen.values()) == {"2001:db8:1:1::77"}, seen


def test_vhost_sends_the_real_client_address():
    text = (REPO_ROOT / "scripts/steps/70-install-admin.sh").read_text(encoding="utf-8")
    assert "header_up X-Forwarded-For {client_ip}" in text


# ── password rotation and sessions ───────────────────────────────────────────

def rotate(client, csrf, monkeypatch):
    def fake(key, timeout=600):
        _write_password(_HASH, "brand new")
        return 0, "  new admin password:  " + "Zx81-shown-once\n"
    monkeypatch.setattr(A, "run_script", fake)
    return client.post("/confirm/rotate-admin-pass", data={
        "_csrf": csrf, "phrase": A.DANGER_META["rotate-admin-pass"]["phrase"], "yes": "yes", "password": PW})


def test_rotated_password_is_shown(monkeypatch):
    c, csrf = signed_in()
    assert b"Zx81-shown-once" in rotate(c, csrf, monkeypatch).data


def test_other_script_output_is_still_redacted(monkeypatch):
    c, csrf = signed_in()
    monkeypatch.setattr(A, "run_script", lambda key, timeout=600: (0, "ADMIN_PASSWORD=leaked-value"))
    assert b"leaked-value" not in c.post("/action", data={"_csrf": csrf, "cmd": "run-doctor"}).data


@pytest.mark.parametrize("piece", ["a", "a-", "TOKEN", "TOKEN  ", "tskey-", "://", "://a:", "a:", ":@"])
def test_a_long_word_in_a_log_does_not_hold_up_the_panel(piece):
    """Anybody can write a long address into the web server's log. Masking 8,000 letters took five seconds,
    twice as many four times as long, and nobody else got an answer meanwhile."""
    line = "GET /" + (piece * 8000)[:8000] + " ADMIN_TOKEN=leaked-value"
    begun = time.process_time()
    masked = A.redact_secrets(line)
    assert time.process_time() - begun < 1 and "leaked-value" not in masked


@pytest.mark.parametrize("line,secret", [
    ("fatal: could not read https://ada:Sesam-7@git.example.org/ada/blog.git", "Sesam-7"),
    ("connecting to redis://:Sesam-7@127.0.0.1:6379/0", "Sesam-7"),
    ('{"msg":"push failed","remote":"https://ada:Sesam-7@git.example.org/x"}', "Sesam-7"),
    ("https://ada:Se@sam-7@git.example.org/", "sam-7"),
    ("postgres://ada:a:b:Sesam-7@db", "Sesam-7")])
def test_a_password_in_an_address_is_masked(line, secret):
    masked = A.redact_secrets(line)
    assert secret not in masked and "ada:" not in masked and "***REDACTED***@" in masked
    assert masked.split("@")[-1] == line.split("@")[-1] and masked.split("://")[0] == line.split("://")[0]


@pytest.mark.parametrize("line", ["GET https://chat.example.org:443/@ada:example.org 200", "mail to ada@example.org: sent", "https://ada@git.example.org/x", "http://127.0.0.1:8082/a?b=c@d",
                                  '{"from":"https://blog.example.org:443","to":"ada@example.org"}'])
def test_an_address_without_a_password_stays_as_it_is(line):
    assert A.redact_secrets(line) == line


def test_a_password_is_masked_as_json_writes_it(monkeypatch, tmp_path):
    (tmp_path / "env").write_text('MY_PASSWORD=Kiwi"42\\pïne\nDOMAIN=ci.example.org\n', encoding="utf-8")
    monkeypatch.setattr(A, "ENV_FILE", str(tmp_path / "env"))
    for text in (json.dumps({"msg": 'sent Kiwi"42\\pïne'}), json.dumps({"msg": 'sent Kiwi"42\\pïne'}, ensure_ascii=False), 'sent Kiwi"42\\pïne'):
        assert "Kiwi" in text and "Kiwi" not in A.redact_secrets(text) and "sent " in A.redact_secrets(text)


def test_rotation_signs_out_other_sessions_only(monkeypatch):
    mine, csrf = signed_in()
    stolen, _ = signed_in()
    assert stolen.get("/tokens").status_code == 200
    rotate(mine, csrf, monkeypatch)
    assert mine.get("/tokens").status_code == 200
    assert stolen.get("/tokens").status_code == 302


def test_signing_out_ends_a_copy_of_the_session_too():
    c, csrf = signed_in()
    other, _ = signed_in()
    copy = A.app.test_client()
    copy.set_cookie("session", c.get_cookie("session").value)
    assert copy.get("/tokens").status_code == 200
    c.post("/logout", data={"_csrf": csrf})
    assert copy.get("/tokens").status_code == 302
    assert other.get("/tokens").status_code == 200


@pytest.mark.parametrize("why", ["the panel has started again", "signed out in another copy", "a new password"])
def test_an_old_cookie_shows_no_menu(monkeypatch, why):
    """The error pages looked only for a cookie that once was good. Their menu says which parts are switched on and how many services are broken."""
    c, csrf = signed_in()
    copy = A.app.test_client()
    copy.set_cookie("session", c.get_cookie("session").value)
    assert b"<nav" in copy.get("/nothing-here").data
    if why == "the panel has started again":
        monkeypatch.setattr(A, "BOOT_NONCE", "another")
    elif why == "a new password":
        _write_password(_HASH, "brand new")
    else:
        c.post("/logout", data={"_csrf": csrf})
    r = copy.get("/nothing-here")
    assert r.status_code == 404 and b"<nav" not in r.data and b"/backups" not in r.data


def test_visitors_of_the_published_sites_get_no_page_of_the_panel():
    """A form that doesn't exist answered with the panel's page and a link to its sign-in, on the address of the blog."""
    for path in ("/__pocket-forms__/submit/contact", "/sites/blog/webhook/forgejo"):
        r = A.app.test_client().post(path, data={"a": "b"})
        assert r.status_code == 404 and r.headers["Content-Type"].startswith("text/plain") and r.data == b"404 Not Found\n"


def test_one_live_stream_per_session(monkeypatch):
    """Each takes one of the panel's four threads. The cookie changes with every page, so
    each tab counted as a session of its own and the fourth one stopped the panel."""
    monkeypatch.setattr(A, "gather_stats_cached", lambda ttl=0: {"services": []})
    c, _ = signed_in()
    streams = []
    for _ in range(3):
        time.sleep(1.1)                                     # the cookie's time stamp counts seconds
        c.get("/tokens")
        r = c.get("/events", buffered=False)
        streams.append((r, next(iter(r.response))))
    assert [b"toomany" in (x if isinstance(x, bytes) else x.encode()) for _, x in streams] == [False, True, True]
    for r, _ in streams:
        r.close()


def test_a_strange_theme_cookie_is_no_error():
    """Any site on a neighbouring subdomain can set one."""
    c, csrf = signed_in()
    c.set_cookie("theme", "x")
    assert c.post("/theme", data={"_csrf": csrf}).status_code == 302


# ── .env ─────────────────────────────────────────────────────────────────────

@pytest.mark.skipif(os.geteuid() == 0, reason="root can read everything")
def test_an_env_file_that_cannot_be_read_is_not_replaced(tmp_path, monkeypatch):
    envf = tmp_path / ".env"
    monkeypatch.setattr(A, "ENV_FILE", str(envf))
    assert A.env_set("ENABLE_DUFS", True) and envf.read_text() == "ENABLE_DUFS=true\n"
    envf.write_text("DOMAIN=example.org\n")
    envf.chmod(0)
    assert not A.env_set("ENABLE_DUFS", True)
    envf.chmod(0o600)
    assert envf.read_text() == "DOMAIN=example.org\n"


def test_trilium_is_looked_for_under_the_name_it_runs_as(monkeypatch):
    """0.108 calls its program main.mjs. The panel looked for main.cjs and always said DOWN."""
    import re
    monkeypatch.setitem(A.ENABLE, "trilium", True)
    pattern = next(p["pattern"] for p in A._build_health_procs() if p["name"] == "trilium")
    text = (REPO_ROOT / "scripts/apps/trilium.sh").read_text(encoding="utf-8")
    program = re.search(r'^MAIN_JS="\$\{INSTALL_DIR\}/(.+)"', text, re.M)[1]
    assert re.search(pattern, f"/opt/trilium/node/bin/node /opt/trilium/{program}")


# ── danger zone ──────────────────────────────────────────────────────────────

@pytest.mark.parametrize("key", [k for k in A.DANGER_META if A._script_present(k)])
def test_confirmed_danger_action_runs(fresh, key):
    """All of these answered 500 before running anything, panic stops included."""
    c, csrf = signed_in()
    form = {"_csrf": csrf, "phrase": A.DANGER_META[key]["phrase"], "yes": "yes", "password": PW}
    assert c.post(f"/confirm/{key}", data={**form, "password": "wrong"}).status_code == 302
    assert c.post(f"/confirm/{key}", data={**form, "phrase": "nope"}).status_code == 302
    assert fresh == []
    assert c.post(f"/confirm/{key}", data=form).status_code == 200
    assert fresh == [key]


QUESTIONS = {
    "/confirm/panic-soft": {"phrase": "soft panic", "yes": "yes"},
    "/backups/delete": {"bucket": "db", "file": "x.tar.zst", "phrase": "delete backup", "yes": "yes"},
    "/catalog/install": {"module": "dufs"},
    "/sites/upload?name=blog": {},
    "/sites/blog/delete": {"phrase": "delete site", "yes": "yes"},
    "/users/op": {"op": "suspend", "value": "bob"},
    "/honeypot/act/safelist/192.0.2.9": {"phrase": "safelist", "yes": "yes"},
}


@pytest.mark.parametrize("url", QUESTIONS)
def test_a_stolen_session_cannot_guess_the_password(monkeypatch, tmp_path, url):
    for feature in ("app-catalog", "sites", "user-admin", "honeypot"):
        monkeypatch.setitem(A.ENABLE, feature, True)
    monkeypatch.setattr(A, "refresh_switches", lambda: None)
    monkeypatch.setattr(A, "BACKUP_DIR", str(tmp_path))
    monkeypatch.setattr(A, "_read_sites_registry", lambda: {"sites": {"blog": {"releases": []}}})
    (tmp_path / "db").mkdir()
    (tmp_path / "db/x.tar.zst").write_text("the only copy")
    done = []
    monkeypatch.setattr(A, "env_set", lambda *a: done.append(a) or True)
    monkeypatch.setattr(A, "run_script_detached", lambda *a: (done.append(a) or True, "log"))
    monkeypatch.setattr(A, "run_script_argv", lambda *a, **k: (done.append(a) or 0, ""))
    monkeypatch.setattr(A, "run_script_detached_argv", lambda *a: (done.append(a) or True, "log"))
    monkeypatch.setattr(A, "run_script", lambda *a, **k: (done.append(a) or 0, ""))
    monkeypatch.setattr(A, "SITES_STAGING", str(tmp_path / "staging"))
    monkeypatch.setattr(A, "run_user_op", lambda *a, **k: (done.append(a) or 0, ""))
    monkeypatch.setattr(A, "_hp_execute", lambda *a: (done.append(a) or True, "ok", {}))
    c, csrf = signed_in()

    def ask(pw):
        return c.post(url, data={**QUESTIONS[url], "_csrf": csrf, "password": pw},
                      headers={"X-CSRF-Token": csrf, "X-Admin-Password": pw}).status_code
    assert [ask(f"guess {i}") for i in range(5)].count(429) == 0
    assert ask(PW) == 429, "the right password must not tell the guesser that it is right"
    assert not done and (tmp_path / "db/x.tar.zst").exists()
    A._FAILS.clear()
    A._FAILS_LIFETIME.clear()
    assert ask(PW) in (200, 302) and (done or "/backups/" in url)       # and it works again after the wait


def test_a_typo_in_a_password_question_is_forgiven(fresh):
    c, csrf = signed_in()
    form = {"_csrf": csrf, "phrase": "soft panic", "yes": "yes"}
    for _ in range(3):
        for _ in range(4):
            c.post("/confirm/panic-soft", data={**form, "password": "typo"})
        assert c.post("/confirm/panic-soft", data={**form, "password": PW}).status_code == 200
    assert fresh == ["panic-soft"] * 3


# ── /action ──────────────────────────────────────────────────────────────────

def test_action_never_starts_an_installer(fresh):
    c, csrf = signed_in()
    installers = [k for k in A.SCRIPTS_OK if k.startswith("install-")]
    assert installers
    for key in installers:
        assert c.post("/action", data={"_csrf": csrf, "cmd": key}).status_code == 400
    assert fresh == []


@pytest.mark.parametrize("cmd,feature", sorted(A.ACTION_NEEDS.items()))
def test_action_respects_feature_flags(fresh, monkeypatch, cmd, feature):
    c, csrf = signed_in()
    monkeypatch.setitem(A.ENABLE, feature, False)
    assert c.post("/action", data={"_csrf": csrf, "cmd": cmd}).status_code == 400
    assert fresh == []
    monkeypatch.setitem(A.ENABLE, feature, True)
    assert c.post("/action", data={"_csrf": csrf, "cmd": cmd}).status_code == 200
    assert fresh == [cmd]


# ── auth gateway: where a sign-in may send you ───────────────────────────────

def _safe_next():
    src = REPO_ROOT / "scripts/gateway/matrix-auth-gw.py"
    fn = next(n for n in ast.parse(src.read_text(encoding="utf-8")).body
              if isinstance(n, ast.FunctionDef) and n.name == "safe_next")
    ns = {"urllib": urllib}
    exec(compile(ast.Module([fn], []), str(src), "exec"), ns)
    return ns["safe_next"]


@pytest.mark.parametrize("query", [
    "https://evil.example", "//evil.example", "/%5Cevil.example", "/%09/evil.example", "/%2509/evil.example",
    "%2F%2Fevil.example", "/%0d%0aSet-Cookie:%20a=b", "/%250d%250aSet-Cookie:%20a=b", "/%0a/evil.example", ""])
def test_sign_in_link_cannot_leave_the_site(query):
    """Checked the way a browser reads a Location header: tabs and newlines are dropped."""
    value = urllib.parse.parse_qs("next=" + query).get("next", ["/"])[0]
    out = _safe_next()(value)
    seen = "".join(c for c in out if c not in "\t\r\n").replace("\\", "/")
    assert out.isprintable()
    assert seen.startswith("/") and not seen.startswith("//")


def test_sign_in_link_keeps_the_page_and_its_query():
    page = "/search?q=a%26b&lang=en"
    value = urllib.parse.parse_qs("next=" + urllib.parse.quote(page))["next"][0]
    assert _safe_next()(value) == page


def test_the_panel_offers_to_end_a_panic_only_during_one(tmp_path, monkeypatch):
    c, _ = signed_in()
    monkeypatch.setattr(A, "STATE", str(tmp_path))
    assert "/confirm/end-panic" not in c.get("/danger").get_data(as_text=True)
    (tmp_path / "panic").write_text("soft\n")
    page = c.get("/danger").get_data(as_text=True)
    assert "/confirm/end-panic" in page
    assert A.SCRIPTS_OK["end-panic"]["argv"] == ["start-stack.sh"]      # the only command that ends a panic
