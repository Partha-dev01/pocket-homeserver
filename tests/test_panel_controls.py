"""tests/test_panel_controls.py — a button or link of the panel does what its words say.

Each test failed before its fix. Found by using every control of every page in a browser.
"""
import html
import json
import re
import time
from urllib.parse import urljoin

import pytest

from test_panel_status import A, LOGS, STATE, page, panel, signed_in  # noqa: F401


@pytest.fixture
def scanners(monkeypatch, tmp_path):
    """Three probes in the honeypot's ledger, two of them with the rule "git", and an empty database."""
    monkeypatch.setenv("HP_DB", str(tmp_path / "honeypot.db"))
    monkeypatch.setenv("HP_LEDGER", str(LOGS / "honeypot.log"))
    monkeypatch.setattr(A, "_hp_mods", {})
    monkeypatch.setattr(A, "_hp_last_ingest", [0.0])
    now = time.strftime("%FT%TZ", time.gmtime())
    (LOGS / "honeypot.log").write_text("".join(json.dumps(
        {"ts": now, "ip": f"198.51.100.{i}", "host": "chat.example.org", "uri": uri, "method": "GET", "status": 404, "hit_rule": rule, "action": "alerted"}) + "\n"
        for i, (rule, uri) in enumerate((("git", "/.git/config"), ("git", "/.git/HEAD"), ("dotenv", "/.env")))))


def follow(path, link):
    """The page behind a link, as a browser resolves its address: an empty one is the same page again."""
    return page(urljoin("http://localhost" + path, html.unescape(link)).removeprefix("http://localhost"))


@pytest.mark.parametrize("query", ["rule=git", "q=.git", "host=chat.example.org&rule=git"])
def test_a_filter_of_the_scanner_list_can_be_taken_off_again(scanners, query):
    path = "/honeypot/hits?" + query
    shown = page(path)
    assert "2 match" in shown
    for _ in range(query.count("=")):
        off = re.findall(r'<a href="([^"]*)">✕</a>', shown)
        now = urljoin("http://localhost" + path, html.unescape(off[-1])).removeprefix("http://localhost")
        assert now != path
        path, shown = now, page(now)
    assert "3 match" in shown and "no filters" in shown


def test_the_bot_box_says_which_command_changes_something(monkeypatch):
    monkeypatch.setitem(A.ENABLE, "adminbot", True)
    box = re.search(r"Ask the admin bot</h2>.*?</section>", page("/"), re.S)[0]
    assert ">!invite-token</button>" in box         # it makes an invite: scripts/adminbot/bot.py runs user-invite.sh
    words = re.sub(r"<[^>]+>", "", box.split("</p>", 1)[1])
    assert "These only read" not in words and "!invite-token makes a new invite" in words


def test_without_a_token_there_is_nothing_to_reveal(monkeypatch, tmp_path):
    monkeypatch.setattr(A, "SECRETS", str(tmp_path))
    shown = page("/tokens")
    assert "reveal token" not in shown and "Token is masked" not in shown
    assert re.search(r'registration is closed.*?href="/confirm/rotate-reg-token"', shown, re.S)
    (tmp_path / "registration-token.txt").write_text("example-of-a-long-token\n")
    shown = page("/tokens")
    assert "reveal token" in shown and "example-of-a-long-token" not in shown


def press_theme(shown, **more):
    """The form of the button "Light or dark", sent as a browser without JavaScript does. The panel's pages send no Referer."""
    form = re.search(r"<form class=theme .*?</form>", shown, re.S)[0]
    fields = {k: html.unescape(v) for k, v in re.findall(r'<input type=hidden name=(\w+) value="([^"]*)"', form)}
    return signed_in().post("/theme", data={**fields, **more})


@pytest.mark.parametrize("path", ["/logs?h=6&level=bad", "/danger", "/"])
def test_the_theme_button_leaves_you_on_the_page(path):
    assert press_theme(page(path)).headers["Location"] == path


@pytest.mark.parametrize("back", ["//evil.example.net/", "/\\evil.example.net/", "https://evil.example.net/", "/\tx", ""])
def test_the_theme_button_leads_nowhere_else(back):
    assert press_theme(page("/danger"), back=back).headers["Location"] == "/"


@pytest.mark.parametrize("hour", range(0, 24, 3))
def test_on_a_phone_the_days_above_the_backups_have_room(monkeypatch, hour):
    """Seven days at 360 px, without JavaScript: the words ran into each other and into "now"."""
    now = 1798416000 + hour * 3600 + 60
    monkeypatch.setattr(A.time, "time", lambda: now)
    shown = [float(x) for cls, x in re.findall(r'<time class="([^"]*)" data-r=7 [^>]*style="--x:([\d.]+)"', A._backup_ticks(7, [7, 30])) if "is" in cls.split() and "odd" not in cls.split()]
    places = sorted(262 * (1 - x / 168) for x in shown)         # the line is 262 px long, a day like "28 Dec" 36 px, "now" begins 8 px before the end
    assert len(places) >= 2 and places[-1] + 18 + 4 <= 254
    assert all(b - a >= 36 + 4 for a, b in zip(places, places[1:]))
    assert re.search(r"max-width:480px\) and \(scripting:none\) \{ \.tk\.odd \{ visibility:hidden", A._pages_css())


# ── what is not there yet, and what comes back too early ──────────────────

def test_the_link_to_a_log_works_before_anything_is_written():
    """"Read the install log" on Apps led to "Not Found" until the first install."""
    (LOGS / "memos.log").write_text("2026-12-28T10:00:00Z INFO example\n")
    for path in ("/logs/adminweb-async", "/logs/gatus", "/logs/gatus?h=168"):
        shown = page(path)
        assert "Nothing is written here yet." in shown and "INFO example" not in shown
        assert re.search(r"<option[^>]* selected[^>]*>(Installs and updates|Gatus)", shown)
    assert "nothing written yet" in page("/logs/adminweb-async?plain=1")
    assert signed_in().get("/logs/no-such-log").status_code == 404


def test_a_page_with_a_script_does_not_obey_the_reload_for_pages_without():
    """The pages take new pieces of themselves with DOMParser. There a <noscript> has real elements, and Chrome obeyed the
    <meta http-equiv=refresh> in it: five seconds after a backup what you had typed or opened was gone."""
    js = A._pages_js()
    assert re.search(r'function parse\(html\) \{[^\n]*\$\$\("noscript", d\)\.forEach\(function \(n\) \{ n\.remove\(\); \}\)', js)
    assert js.count("new DOMParser()") == 1             # everything goes through it


@pytest.mark.parametrize("mode", ["soft", "hard"])
def test_a_panic_offers_no_restart_that_it_would_refuse(panel, mode):  # noqa: F811
    """Three questions on two pages, and then start-stack.sh says no."""
    panel.add("memos")
    for path in ("/danger", "/problems", "/"):
        assert "restart-stack" in page(path)
    (STATE / "panic").write_text(mode + "\n")
    for path in ("/danger", "/problems", "/"):
        shown = page(path)
        assert "restart-stack" not in shown and "full-stack restart" not in shown
    assert "/confirm/end-panic" in page("/danger")
