"""tests/test_honeypot_actions.py — when the honeypot may touch Cloudflare.

A block rule covers the whole Cloudflare account, so the watcher must not be
talked into adding one for a real visitor. Cloudflare is a fake API on loopback;
any other address raises, so no test can reach the real one.
"""
import importlib.util
import io
import json
import sys
import time
import urllib.error
import urllib.parse
from pathlib import Path

import pytest

HP = Path(__file__).resolve().parents[1] / "scripts" / "honeypot"
API = "https://api.cloudflare.com/client/v4"
IP = "198.51.100.7"
DECOY = "nas.example.org"
LOGIN = "/webman/login.cgi"


class FakeCloudflare:
    """One access rule per IP, like the real API. `down` answers everything with 500."""
    def __init__(self):
        self.rules, self.calls, self.down = {}, [], False
        self.verify = (200, {"success": True, "result": {"status": "active"}})
        self.zones = (200, {"success": True, "result": []})

    def urlopen(self, req, timeout=None):
        url = req if isinstance(req, str) else req.full_url
        assert url.startswith(API), f"unexpected request to {url}"
        path, method = urllib.parse.urlparse(url[len(API):]).path, req.get_method()
        body = json.loads(req.data) if req.data else {}
        self.calls.append((method, path))
        code, answer = (500, {}) if self.down else self.answer(method, path, body)
        if code == "timeout":
            raise TimeoutError("timed out")
        if code >= 400:
            raise urllib.error.HTTPError(url, code, "error", {}, io.BytesIO(json.dumps(answer).encode()))
        return Reply(json.dumps(answer).encode())

    def answer(self, method, path, body):
        if path == "/user/tokens/verify":
            return self.verify
        if path == "/zones":
            return self.zones
        rule_id = path.partition("/access_rules/rules")[2].strip("/")
        if method == "GET":
            return 200, {"success": True, "result": list(self.rules.values()), "result_info": {"total_pages": 1}}
        if method == "PATCH":
            rule = next(r for r in self.rules.values() if r["id"] == rule_id)
            rule.update(mode=body["mode"], notes=body.get("notes", rule["notes"]))
            return 200, {"success": True, "result": rule}
        ip = body["configuration"]["value"]
        if ip in self.rules:
            return 400, {"success": False, "errors": [{"code": 10009, "message": "duplicate_of_existing"}]}
        self.rules[ip] = {**body, "id": f"r{len(self.rules)}"}
        return 200, {"success": True, "result": self.rules[ip]}

    def mode(self, ip=IP):
        return self.rules.get(ip, {}).get("mode")


class Reply(io.BytesIO):
    status = 200


class Watcher:
    def __init__(self, mod, cf, tmp):
        self.mod, self.cf, self.tmp = mod, cf, tmp
        self.blocked, self.state, self.fails, self.jailed = {}, {}, {}, {}

    def event(self, uri, method="GET", host="chat.example.org", status=404, ip=IP, **headers):
        """A request as Caddy logs it, through the watcher's own parser."""
        hdrs = {k.replace("_", "-"): [v] for k, v in headers.items()}
        return self.mod.parse_line(json.dumps({"status": status, "request": {
            "host": host, "uri": uri, "method": method, "client_ip": ip, "headers": hdrs}}))

    def hit(self, uri, mode="challenge", **kw):
        """Handle one request and return the action in the ledger, or None if it was no hit."""
        if not self.mod.handle_hit(self.event(uri, **kw), mode, self.mod.load_safelist(), {}, {}, self.blocked,
                                   live=True, ip_state=self.state):
            return None
        return json.loads((self.tmp / "honeypot.log").read_text().splitlines()[-1])["action"]


@pytest.fixture()
def watcher(tmp_path, monkeypatch):
    for name in ("LEDGER", "STATE", "IP_STATE", "MODE_FILE", "SAFELIST", "CF_ENV", "ALLOW_BLOCK_MARKER", "ALERT_ENV"):
        monkeypatch.setenv(f"HP_{name}", str(tmp_path / name.lower()))
    monkeypatch.setenv("HP_LEDGER", str(tmp_path / "honeypot.log"))
    monkeypatch.setenv("HP_LOG_GLOB", str(tmp_path / "access.log"))
    monkeypatch.setenv("HONEYPOT_DECOY_HOSTS", DECOY)
    monkeypatch.setenv("HP_ALLOW_BLOCKING", "true")
    (tmp_path / "cf_env").write_text("CF_API_TOKEN=t\nCF_ACCOUNT_ID=a\n")
    (tmp_path / "mode_file").write_text("challenge\n")
    monkeypatch.syspath_prepend(str(HP))
    monkeypatch.delitem(sys.modules, "cf_actions", raising=False)

    def load():
        spec = importlib.util.spec_from_file_location("honeypot_watcher", HP / "honeypot-watcher.py")
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        return mod
    cf = FakeCloudflare()
    mod = load()
    monkeypatch.setattr(mod.urllib.request, "urlopen", cf.urlopen)
    w = Watcher(mod, cf, tmp_path)
    w.load = load
    yield w
    sys.modules.pop("cf_actions", None)


@pytest.fixture()
def clock(monkeypatch):
    real, ahead = time.time, [0.0]
    monkeypatch.setattr(time, "time", lambda: real() + ahead[0])

    def forward(seconds):
        ahead[0] += seconds
    return forward


# ── Nobody can get a visitor blocked ────────────────────────────────────────
def test_a_scanner_is_still_actioned(watcher):
    assert watcher.hit("/.env").startswith("cf-managed_challenge:")
    assert watcher.cf.mode() == "managed_challenge"


@pytest.mark.parametrize("mode", ["challenge", "block"])
@pytest.mark.parametrize("site", ["cross-site", "same-site", "none", "same-origin", "Cross-Site"])
def test_a_visitors_browser_is_never_actioned_for_an_address(watcher, mode, site):
    """An <img> or a link to /.env on any page, or in a chat message."""
    assert watcher.hit("/.env", mode, Sec_Fetch_Site=site) == "skipped-browser"
    assert watcher.hit("/?x=$%7Bjndi:ldap://x%7D", mode, Sec_Fetch_Site=site) == "skipped-browser"
    assert watcher.cf.calls == []


def test_plain_http_is_not_actioned(watcher):
    """Browsers send Sec-Fetch-Site over https only, so http cannot be told apart."""
    assert watcher.hit("/.env", X_Forwarded_Proto="http") == "skipped-http"
    assert watcher.cf.calls == []
    assert watcher.hit("/.env", X_Forwarded_Proto="https").startswith("cf-")


def test_a_login_posted_to_a_decoy_blocks_only_who_posted_it(watcher):
    login = dict(method="POST", host=DECOY)
    assert watcher.hit(LOGIN, Sec_Fetch_Site="cross-site", **login) == "skipped-browser"   # a form on another page
    assert watcher.cf.calls == []
    assert watcher.hit(LOGIN, Sec_Fetch_Site="same-origin", **login).startswith("cf-block:")
    assert watcher.hit(LOGIN, ip="198.51.100.8", **login).startswith("cf-block:")


@pytest.mark.parametrize("name", ["dump.sql", "backup.zip", ".env", "wp-login.php", "shell.php"])
def test_matrix_file_names_are_not_probes(watcher, name):
    assert watcher.hit(f"/_matrix/media/v3/download/example.org/abc/{name}") is None


def test_matrix_requests_are_never_actioned(watcher):
    """Another member picks room and user names, and the visitor's client asks for them."""
    assert watcher.hit("/_matrix/client/v3/profile/%40x..%2Fy%3Aexample.org", "block") == "skipped-matrix"
    assert watcher.cf.calls == []


def test_many_path_hits_stay_a_challenge(watcher):
    for i in range(20):
        watcher.hit(f"/a{i}/.env")
    assert watcher.cf.mode() == "managed_challenge"
    assert watcher.state[IP]["actioned"] == "challenge"
    assert [c for c in watcher.cf.calls if c[0] != "GET"] == [("POST", "/accounts/a/firewall/access_rules/rules")]


# ── The recorded action is the real one ─────────────────────────────────────
def test_a_failed_action_is_tried_again(watcher, clock):
    watcher.cf.down = True
    assert watcher.hit("/.env") == "cf-error"
    watcher.hit("/.git/config")
    assert len(watcher.cf.calls) == 1, "one attempt per minute, so that an outage does not stall the log"
    assert watcher.state[IP]["actioned"] == ""
    watcher.cf.down = False
    clock(61)
    assert watcher.hit("/.env").startswith("cf-managed_challenge:")
    assert watcher.state[IP]["actioned"] == "challenge"


@pytest.mark.parametrize("restarted", [False, True])
def test_a_challenge_can_become_a_block(watcher, restarted):
    watcher.hit("/.env")
    if restarted:
        watcher.blocked.clear()
    assert watcher.hit(LOGIN, method="POST", host=DECOY).startswith("cf-block:")
    assert watcher.cf.mode() == "block"
    assert watcher.state[IP]["actioned"] == "block"
    assert watcher.hit("/.env").startswith("cf-block:")       # a weaker one does not undo it
    assert watcher.cf.mode() == "block"


def test_the_operators_own_rule_is_left_alone(watcher):
    watcher.cf.rules[IP] = {"id": "mine", "mode": "whitelist", "notes": "office", "configuration": {"value": IP}}
    assert not watcher.hit(LOGIN, method="POST", host=DECOY).startswith("cf-block")
    assert watcher.cf.mode() == "whitelist"
    assert watcher.state[IP]["actioned"] == ""


# ── The token check ─────────────────────────────────────────────────────────
BROAD = (200, {"success": True, "result": [{"id": "z", "name": "example.org"}]})


@pytest.mark.parametrize("field,answer,ok", [
    ("zones", (200, {"success": True, "result": []}), True),
    ("zones", (403, {}), True),
    ("zones", BROAD, False),
    ("zones", (500, {}), False),
    ("zones", (429, {}), False),
    ("zones", ("timeout", {}), False),
    ("zones", (200, {"success": False}), False),
    ("verify", (401, {}), False),
    ("verify", (500, {}), False),
    ("verify", ("timeout", {}), False),
])
def test_the_token_check_passes_only_on_a_clear_answer(watcher, field, answer, ok):
    setattr(watcher.cf, field, answer)
    assert watcher.mod.cf_token_scope_ok("t", "a")[0] is ok


def test_a_token_added_later_is_checked_too(watcher, clock):
    env = watcher.tmp / "cf_env"
    env.unlink()
    assert watcher.mod.read_mode() == "alert"
    watcher.cf.zones = BROAD
    env.write_text("CF_API_TOKEN=broad\nCF_ACCOUNT_ID=a\n")
    assert watcher.mod.read_mode() == "alert"
    watcher.cf.zones = (200, {"success": True, "result": []})
    env.write_text("CF_API_TOKEN=narrow\nCF_ACCOUNT_ID=a\n")
    assert watcher.mod.read_mode() == "challenge"
    before = len(watcher.cf.calls)
    assert watcher.mod.read_mode() == "challenge" and len(watcher.cf.calls) == before


def test_blocking_starts_once_the_network_is_back(watcher, clock):
    watcher.cf.down = True
    assert watcher.mod.read_mode() == "alert"
    before = len(watcher.cf.calls)
    assert watcher.mod.read_mode() == "alert" and len(watcher.cf.calls) == before
    watcher.cf.down = False
    clock(301)
    assert watcher.mod.read_mode() == "challenge"


# ── Rate jail ───────────────────────────────────────────────────────────────
def jail(w, **headers):
    for _ in range(15):
        w.mod.rate_track(w.event("/_matrix/client/v3/login", status=403, **headers), [], w.fails, w.jailed, "enforce",
                         ip_state=w.state)
    return w.cf.mode()


def test_rate_jail_enforces_with_the_opt_in(watcher):
    assert jail(watcher) == "managed_challenge"


def test_rate_jail_needs_the_same_opt_in(watcher, monkeypatch):
    monkeypatch.delenv("HP_ALLOW_BLOCKING")
    watcher.mod = watcher.load()
    watcher.mod.RATE_JAIL_FAILS = 12
    assert jail(watcher) is None and watcher.cf.calls == []


def test_rate_jail_refuses_a_broad_token(watcher):
    watcher.cf.zones = BROAD
    assert jail(watcher) is None


def test_another_page_cannot_fill_the_rate_jail(watcher):
    assert jail(watcher, Sec_Fetch_Site="cross-site") is None
    assert not watcher.jailed


# ── The live loop ───────────────────────────────────────────────────────────
def test_safelisting_works_without_a_restart(watcher, monkeypatch):
    log = watcher.tmp / "access.log"
    log.write_text("")
    probe = json.dumps({"status": 404, "request": {"host": "chat.example.org", "uri": "/.env", "method": "GET",
                                                   "client_ip": IP, "headers": {}}}) + "\n"

    class Stop(BaseException):
        pass
    steps = iter([lambda: (watcher.tmp / "safelist").write_text(IP + "\n"),
                  lambda: log.write_text(probe)])

    def sleep(_):
        ahead[0] += 6
        try:
            next(steps)()
        except StopIteration:
            raise Stop from None
    real, ahead = time.time, [0.0]
    monkeypatch.setattr(time, "time", lambda: real() + ahead[0])
    monkeypatch.setattr(time, "sleep", sleep)
    with pytest.raises(Stop):
        watcher.mod.run_live()
    assert not (watcher.tmp / "honeypot.log").exists()
    assert watcher.cf.rules == {}
