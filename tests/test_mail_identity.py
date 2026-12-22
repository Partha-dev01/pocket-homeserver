"""tests/test_mail_identity.py — who a Matrix account becomes in webmail, OIDC apps and inbound mail.

The gateway is driven over HTTP the way a client drives it: sign in, authorize,
redeem the code. No homeserver is involved; the session cookie is signed directly.
"""
import base64
import http.client
import importlib.util
import json
import os
import sys
import threading
import urllib.parse
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
BACK = "https://app.example.org/cb"
# Localparts a homeserver accepts that all used to become "bob".
LOOKALIKES = ["bob_", "bob.", "b=ob", "_bob", "b/ob", "b+ob", "Bob", "-bob-"]
CLEAN = ["bob", "jane_doe", "a.b-c", "x1"]


def _load(name, path, env):
    saved = {k: os.environ.get(k) for k in env}
    os.environ.update(env)
    try:
        spec = importlib.util.spec_from_file_location(name, REPO_ROOT / path)
        mod = importlib.util.module_from_spec(spec)
        sys.modules[name] = mod
        spec.loader.exec_module(mod)
        return mod
    finally:
        for k, v in saved.items():
            os.environ.pop(k, None) if v is None else os.environ.__setitem__(k, v)


@pytest.fixture(scope="module")
def gw():
    mod = _load("auth_gw_identity", "scripts/gateway/matrix-auth-gw.py", {
        "AUTHGW_SECRET": "test", "AUTHGW_SERVER_NAME": "example.org",
        "AUTHGW_OIDC_EXTRA_CLIENTS": "webmail=s1;app=s2", "AUTHGW_OIDC_MAIL_CLIENTS": "webmail",
        "AUTHGW_OIDC_REDIRECT_URIS": BACK, "AUTHGW_OIDC_EMAIL_DOMAIN": "example.org",
        "AUTHGW_OIDC_MAIL_DOMAIN": "mail.example.org", "AUTHGW_MAIL_IMAP_SECRET": "test",
        "AUTHGW_RATE_GLOBAL_MAX": "100000"})
    srv = mod.ThreadingHTTPServer(("127.0.0.1", 0), mod.Handler)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    mod.port = srv.server_address[1]
    yield mod
    srv.shutdown()


def sign_in(gw, localpart, client="webmail", secret="s1"):
    """The token response `client` gets for this Matrix user, with the id_token claims added."""
    c = http.client.HTTPConnection("127.0.0.1", gw.port, timeout=10)
    q = urllib.parse.urlencode({"client_id": client, "redirect_uri": BACK, "response_type": "code"})
    c.request("GET", "/authgw/oidc/authorize?" + q,
              headers={"Cookie": "authgw_session=" + gw.sign_session(localpart)})
    r = c.getresponse()
    r.read()
    code = urllib.parse.parse_qs(urllib.parse.urlsplit(r.getheader("Location")).query)["code"][0]
    c.request("POST", "/authgw/oidc/token", urllib.parse.urlencode({
        "grant_type": "authorization_code", "code": code, "redirect_uri": BACK,
        "client_id": client, "client_secret": secret}))
    r = c.getresponse()
    out = json.loads(r.read())
    body = out["id_token"].split(".")[1]
    out["claims"] = json.loads(base64.urlsafe_b64decode(body + "=" * (-len(body) % 4)))
    return out


# ── webmail: the mailbox address and its password ────────────────────────────

@pytest.mark.parametrize("localpart", CLEAN)
def test_webmail_gets_the_members_own_mailbox(gw, localpart):
    out = sign_in(gw, localpart)
    assert out["email"] == localpart + "@mail.example.org"
    assert len(out["imap_password"]) == 64


@pytest.mark.parametrize("localpart", LOOKALIKES + ["___", "user."])
def test_a_lookalike_name_gets_no_mailbox(gw, localpart):
    out = sign_in(gw, localpart)
    assert "email" not in out and "imap_password" not in out


# ── other OIDC apps: they match accounts by email or username ────────────────

def test_two_members_never_share_an_email_or_username(gw):
    people = CLEAN + LOOKALIKES + ["B=ob", "bo=b", "___", "user", "user_"]
    seen = [sign_in(gw, p, "app", "s2")["claims"] for p in people]
    assert len({c["sub"] for c in seen}) == len(people)
    for claim in ("email", "preferred_username", "name"):
        assert len({c[claim].lower() for c in seen}) == len(people), claim


@pytest.mark.parametrize("localpart", CLEAN)
def test_ordinary_names_keep_their_identity(gw, localpart):
    c = sign_in(gw, localpart, "app", "s2")["claims"]
    assert (c["email"], c["preferred_username"]) == (localpart + "@example.org", localpart)


def test_nobody_can_register_the_name_another_member_was_given(gw):
    given = sign_in(gw, "bob_", "app", "s2")["claims"]
    copycat = sign_in(gw, given["preferred_username"], "app", "s2")["claims"]
    assert copycat["email"] != given["email"]
    assert copycat["preferred_username"] != given["preferred_username"]


# ── inbound mail: which mailbox an address means ─────────────────────────────

@pytest.fixture(scope="module")
def drain():
    return _load("mail_drain_identity", "scripts/email/mail-drain.py", {
        "R2_ACCOUNT_ID": "x", "R2_ACCESS_KEY_ID": "x", "R2_SECRET_ACCESS_KEY": "x",
        "MAIL_DOMAIN": "mail.example.org"})


@pytest.mark.parametrize("to,box", [
    ("bob", "bob"), ("Bob", "bob"), ("jane_doe", "jane_doe"), ("abuse", "admin"), ("nobody", "inbox"),
    ("bob+by", "inbox"), ("bob_", "inbox"), ("b=ob", "inbox"), ("a+buse", "inbox"), ("", "inbox")])
def test_mail_goes_to_the_addressed_mailbox_or_the_catch_all(drain, to, box):
    users = {"bob", "bobby", "jane_doe", "admin"}
    assert drain.route_rcpt(f"{to}@mail.example.org", users) == f"{box}@mail.example.org"


def test_only_exact_addresses_count_as_mailboxes(drain, monkeypatch):
    listed = "Bob@mail.example.org\nb=ob2@mail.example.org\nx@other.example\njane_doe@mail.example.org\n"
    monkeypatch.setattr(drain.subprocess, "run", lambda *a, **k: type("R", (), {"stdout": listed}))
    assert drain.maddy_users() == {"bob", "jane_doe"}
