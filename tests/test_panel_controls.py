"""tests/test_panel_controls.py — a button or link of the panel does what its words say.

Each test failed before its fix. Found by using every control of every page in a browser.
"""
import html
import json
import re
import subprocess
import time
from urllib.parse import urljoin

import pytest

from fake_userland import Userland
from test_panel_status import A, LOGS, REPO_ROOT, STATE, page, panel, signed_in  # noqa: F401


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


@pytest.mark.parametrize("number", ["99999999999999999999", "-99999999999999999999", "9" * 5000, "\u0663", "1e9", ""])
def test_no_page_number_ends_in_an_error(scanners, number):
    """SQLite takes no number that large, and Python reads none of 5000 digits."""
    assert "3 match" in page("/honeypot/hits?page=" + number)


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
    assert re.search(r'Registration is closed.*?href="/confirm/rotate-reg-token"', shown, re.S)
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


# ── which version this is ─────────────────────────────────────────────────

LOG = "# Changelog\n\n## [Unreleased]\n\n## [1.3.0] - 2027-01-02\n\n- something\n\n## [1.2.0] - 2026-12-29\n"
MORE = LOG.replace("## [Unreleased]\n", "## [Unreleased]\n\n### Fixed\n\n- see [1.9.9]\n")


@pytest.fixture
def folder(monkeypatch, tmp_path):
    """An installed panel: `folder.there` is admin/app.py in the folder, `folder.copy` the one step 70 has put into place and that runs."""
    class F:
        there, copy = tmp_path / "there.py", tmp_path / "copy.py"
    F.there.write_text("print(1)\n")
    F.copy.write_text("print(1)\n")
    monkeypatch.setattr(A, "_FOLDER_FILE", str(F.there))
    monkeypatch.setattr(A, "_OWN_FILE", str(F.copy))
    monkeypatch.setattr(A, "_SUMS", {})
    monkeypatch.setattr(A, "_RUNS", A._sum_of(str(F.copy)))
    monkeypatch.setattr(A, "VERSION", "1.2.0")
    return F


def end(path):
    return re.sub(r"<[^>]+>", "", re.search(r"<p class=\"?[^>]*\bver\b.*?</p>", page(path), re.S)[0])


def test_every_page_ends_with_the_version_and_the_sign_in_does_not(folder):
    for path in ("/", "/logs", "/backups", "/danger", "/tokens"):
        assert end(path) == "pocket-homeserver 1.2.0"
    stranger = A.app.test_client().get("/login").get_data(as_text=True)
    assert "1.2.0" not in stranger and "class=ver" not in stranger


def test_an_old_panel_says_how_the_new_one_comes(folder):
    """By the file itself: after `git pull` of a few changes the version is often still the same."""
    folder.there.write_text("print(2)  # new\n")
    said = end("/danger")
    assert "This panel is version 1.2.0" in said and "newer than this panel" in said
    way = "What this version needs stands in CHANGELOG.md under Update. If you are not sure, bash scripts/install.sh --force"
    assert way in said and way in (REPO_ROOT / "scripts/ops/doctor.sh").read_text(encoding="utf-8")         # the same advice in both
    folder.copy.write_text("print(2)  # new\n")                 # step 70 has run, the old program still does
    said = end("/danger")
    assert "newer than this panel" in said and "bash scripts/ops/restart.sh adminweb" in said and "install.sh" not in said
    folder.there.unlink()
    assert end("/danger") == "pocket-homeserver 1.2.0"


def test_the_files_are_read_again_only_when_they_have_changed(folder, monkeypatch):
    end("/danger")
    monkeypatch.setattr(A, "_sum_of", lambda path: pytest.fail("read again for a request"))
    assert end("/danger") == "pocket-homeserver 1.2.0"


def test_scripts_and_panel_read_the_same_version(tmp_path):
    u = Userland(tmp_path)
    for text, want in ((LOG, "1.3.0"), (MORE, "1.3.0 and newer changes"), ((REPO_ROOT / "CHANGELOG.md").read_text(encoding="utf-8"), None)):
        (u.repo / "CHANGELOG.md").write_text(text)
        said = u.lib("pocket_version").stdout.strip()
        assert re.fullmatch(r"\d+\.\d+\.\d+\S*( and newer changes)?", said) and said == A._released(str(u.repo / "CHANGELOG.md")) and want in (None, said)
    step = (REPO_ROOT / "scripts/steps/70-install-admin.sh").read_text(encoding="utf-8")
    assert 'pocket_version > "${ADMIN_DIR}/version"' in step


@pytest.fixture
def phone(tmp_path):
    """The doctor beside an installed panel."""
    u = Userland(tmp_path, env="ENABLE_ADMIN=true\n")
    for d in ("repo/admin", "home/pocket-admin"):
        (tmp_path / d).mkdir()
        (tmp_path / d / "app.py").write_text("print(1)\n")
    (u.repo / "CHANGELOG.md").write_text(LOG)
    (u.home / "pocket-admin/version").write_text("1.3.0\n")
    return u


def doctor(u, **env):
    r = u.run("ops/doctor.sh", timeout=25, FAKE_SERVICE="exit 0", **env)
    assert "== Summary ==" in r.stdout and "unbound" not in r.stderr, r.stderr
    return r.stdout


@pytest.mark.parametrize("copied,runs,alive,want", [
    (True, "same", True, None), (True, "old", True, "bash scripts/ops/restart.sh adminweb"), (True, None, True, "bash scripts/ops/restart.sh adminweb"),
    (True, None, False, None), (False, "old", True, "bash scripts/install.sh --force"), (False, None, True, "bash scripts/install.sh --force")])
def test_the_doctor_names_the_version_and_an_old_panel(phone, copied, runs, alive, want):
    if not copied:
        (phone.repo / "admin/app.py").write_text("print(2)  # after git pull, the version is still 1.3.0\n")
    if runs:
        (phone.state / "adminweb.sum").write_text(A._sum_of(str(phone.home / "pocket-admin/app.py")) + "\n" if runs == "same" else "0123\n")
    program = subprocess.Popen(["bash", "-c", "sleep 60; :", "adminweb"]) if alive else None
    if alive:
        (phone.state / "adminweb.pid").write_text(str(program.pid))
    try:
        said = doctor(phone)
    finally:
        if alive:
            program.kill()
    assert "pocket-homeserver 1.3.0" in said
    about = [line for line in said.splitlines() if "admin panel" in line and "bash scripts/" in line]
    assert (len(about) == 1 and want in about[0]) if want else not about


def test_the_doctor_reaches_its_end_without_an_env_file(phone):
    """Then nobody has set POCKET_STATE_DIR, and the doctor stopped at "unbound variable" after the first section."""
    (phone.repo / ".env").unlink()
    phone.env.pop("POCKET_STATE_DIR")
    assert ".env not found" in doctor(phone)


def test_the_installed_panel_leaves_its_checksum_for_the_doctor(tmp_path):
    """The real app.py, copied as step 70 does it, writes what it runs; started from the folder itself it writes nothing."""
    import hashlib
    import os
    import sys
    code = (REPO_ROOT / "admin/app.py").read_bytes()
    for where, writes in ((tmp_path / "pocket-admin", True), (REPO_ROOT / "admin", False)):
        state = tmp_path / where.parent.name / "state"
        for d in (state, tmp_path / "data/secrets", *([where] if writes else [])):
            d.mkdir(parents=True, exist_ok=True)
        (tmp_path / "data/secrets/adminweb-password.hash").write_text("00:00\n")
        if writes:
            (where / "app.py").write_bytes(code)
        env = {k: v for k, v in os.environ.items() if not k.startswith(("ENABLE_", "POCKET_"))}
        env.update(DATA_DIR=str(tmp_path / "data"), POCKET_ROOT=str(REPO_ROOT), POCKET_STATE_DIR=str(state), POCKET_LOG_DIR=str(state), POCKET_ENV=str(tmp_path / "env"), DOMAIN="example.org", PYTHONDONTWRITEBYTECODE="1")
        r = subprocess.run([sys.executable, "-c", "import app"], cwd=where, env=env, capture_output=True, text=True, timeout=60)
        assert r.returncode == 0, r.stderr
        assert (state / "adminweb.sum").exists() == writes
    assert (tmp_path / tmp_path.name / "state/adminweb.sum").read_text().strip() == hashlib.sha256(code).hexdigest()


# ── numbers that the phone doesn't give ───────────────────────────────────

def test_number_cards_without_a_number(monkeypatch):
    nothing = {**A.gather_stats(), "uptime": "?", "load": "?", "mem_used": 0, "mem_total": 0, "mem_pct": 0, "battery": None, "max_temp": None, "thermal": [],
               "device": "?", "android": "?", "cpu_model": "?", "cpu_cores": 0, "cpu_freq": "?"}
    monkeypatch.setattr(A, "_history", lambda: {})
    cards = [re.sub(r"<[^>]+>|\s+", " ", x).strip() for x in re.findall(r"<div class=val>(.*?)</div>", A._tiles_html(nothing), re.S)]
    assert [c.split()[0] for c in cards] == ["unknown"] * 4 and "0.0" not in " ".join(cards)
    assert "?" not in re.sub(r"<[^>]+>", "", A._readings_html({**nothing, "storage": [], "net": []}))
    css = signed_in().get("/admin.css").get_data(as_text=True)
    assert "white-space:nowrap" not in re.search(r"\.tile \.val \{[^}]*\}", css)[0]           # "battery not readable" ran out of its card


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


def test_an_installer_names_the_backup_that_holds_its_app():
    """Three said "back up first" and named backup-db.sh, which saves the chat and nothing of the app."""
    for script in sorted((REPO_ROOT / "scripts/apps").glob("*.sh")):
        text = script.read_text(encoding="utf-8")
        assert "backup-db.sh" not in text, script.name
        for app in re.findall(r"backup-apps\.sh (\w+)", text):
            assert app == script.stem and app in A._data_apps(), script.name
