"""tests/test_limits_by_address.py: what counts as one visitor where tries are counted by address.

The panel's sign-in is in test_panel_security.py. Here: the sign-in gateway, over HTTP with
X-Real-IP as Caddy sets it, and the forms of the hosted sites. The chat server is a stand-in.
"""
import http.client
import importlib.util
import os
import sys
import threading
import urllib.parse
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]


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


@pytest.fixture
def gw():
    mod = _load("auth_gw_limits", "scripts/gateway/matrix-auth-gw.py", {"AUTHGW_SECRET": "test", "AUTHGW_SERVER_NAME": "example.org"})
    mod.matrix_login = lambda user, pw: user if pw == "right" else None
    srv = mod.ThreadingHTTPServer(("127.0.0.1", 0), mod.Handler)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    mod.port = srv.server_address[1]
    yield mod
    srv.shutdown()


def attempt(gw, address, pw="guess", cookie="", user="alice"):
    c = http.client.HTTPConnection("127.0.0.1", gw.port, timeout=10)
    c.request("POST", "/authgw/login", urllib.parse.urlencode({"username": user, "password": pw}),
              {"Host": "app.example.org", "Origin": "https://app.example.org", "X-Real-IP": address, "Cookie": cookie})
    r = c.getresponse()
    r.read()
    return r


def known(gw, address, cookie=""):
    """The cookie of a browser in which alice has signed in just now."""
    cookies = [v for k, v in attempt(gw, address, "right", cookie=cookie).getheaders() if k == "Set-Cookie"]
    return next(c for c in cookies if c.startswith("authgw_browser=")).split(";")[0]


def tries(gw, addresses, **k):
    return [attempt(gw, a, **k).status for a in addresses]


def test_the_gateway_counts_an_ipv6_line_as_one_visitor(gw):
    assert tries(gw, [f"2001:db8:1:1::{i:x}" for i in range(1, 22)]) == [401] * 20 + [429]
    assert tries(gw, ["2001:db8:1:1:ffff::1", "2001:db8:1:2::1"], pw="right") == [429, 302]


def test_the_gateway_reads_an_ipv4_address_written_as_ipv6(gw):
    assert tries(gw, ["::ffff:198.51.100.7"] * 20) == [401] * 20
    assert tries(gw, ["198.51.100.7", "::ffff:198.51.100.8"]) == [429, 401]


def test_changing_the_line_inside_a_48_ends_at_the_gateway_too(gw):
    assert tries(gw, [f"2001:db8:1:{i:x}::1" for i in range(61)]) == [401] * 60 + [429]
    assert tries(gw, ["2001:db8:2:1::1", "198.51.100.7"]) == [401, 401], "other customers"


def test_a_member_who_has_signed_in_before_is_not_kept_out_by_the_neighbours(gw):
    cookie = known(gw, "2001:db8:1:aaaa::1")
    tries(gw, [f"2001:db8:1:{i:x}::1" for i in range(60)])
    assert tries(gw, ["2001:db8:1:bbbb::1"], pw="right") == [429]
    assert tries(gw, ["2001:db8:1:bbbb::1"], pw="right", cookie=cookie) == [302]
    assert tries(gw, ["2001:db8:1:bbbc::1"], pw="right", cookie=cookie, user="@Alice:example.org") == [302]
    # Copied, it gives twenty tries like any other visitor, not a new twenty per address.
    assert tries(gw, [f"2001:db8:1:c{i:x}::1" for i in range(256, 276)], cookie=cookie).count(429) == 2


def test_a_member_gets_no_more_guesses_at_others_by_signing_in_again(gw):
    """Each sign-in gave a new cookie, and each cookie twenty tries at any name: 540 in one window."""
    guessed, line, cookie = 0, iter(range(65536)), ""
    for _ in range(30):
        cookie = known(gw, f"2001:db8:1:{next(line):x}::1", cookie=cookie)        # alice herself may always sign in
        guessed += tries(gw, [f"2001:db8:1:{next(line):x}::1" for _ in range(18)], user="bob", cookie=cookie).count(401)
    assert guessed <= 60


def test_the_two_cookies_of_the_gateway_are_not_interchangeable(gw):
    assert gw.verify_session(gw.sign_browser("alice")) is None
    assert gw.browser_key(gw.sign_session("alice"), "alice") is None
    assert gw.browser_key(gw.sign_browser("a.l=i/ce"), "a.l=i/ce")
    assert not [c for c in ("a.0.b\xe4", "", None, "...", gw.sign_browser("bob")) if gw.browser_key(c, "alice")]
