"""tests/test_panel_dashboard.py — the dashboard's one list of services, restarts without a
page change, the live stream and the small charts.

Uses the throwaway panel of test_panel_status.py.
"""
import json
import re
import time

import pytest

pytest.importorskip("flask")
import test_panel_status as T  # noqa: E402
from test_panel_status import cloudflared, env, page, panel, signed_in, started  # noqa: E402,F401

A = T.A


def rows():
    A.refresh_switches()
    return {r["key"]: r for r in A.service_list(A.gather_stats())}


def csrf():
    with signed_in().session_transaction() as s:
        return s["csrf"]


# ── one list ─────────────────────────────────────────────────────────────────

def test_every_app_that_is_switched_on_is_in_the_list(env, cloudflared):
    env("ENABLE_MEMOS=true", "ENABLE_ITTOOLS=true", "ENABLE_SITES=true")
    started("memos")
    text = page("/")
    for name, address in (("memos", "https://notes.ci.example.org/"), ("ittools", "https://tools.ci.example.org/"),
                          ("sites", "/sites"), ("matrix", "https://chat.ci.example.org/")):
        assert f'id="s-{name}"' in text and f'href="{address}"' in text
    assert 'value="restart-memos"' in text and 'value="restart-ittools"' not in text      # it has no process
    env("ENABLE_MEMOS=false")
    assert 'id="s-memos"' not in page("/")


def test_every_known_service_has_a_name_and_an_icon(monkeypatch):
    for key in A.ENABLE:
        monkeypatch.setitem(A.ENABLE, key, True)
    monkeypatch.setenv("STICKER_BOT_TOKEN", "x")
    monkeypatch.setattr(A, "_switch", lambda name, default="false": "both")
    names = {p["name"] for p in A._build_health_procs()} | set(A._STATIC_APPS)
    assert names <= set(A.SERVICES)
    assert {v[1] for v in A.SERVICES.values()} <= set(A._ICONS)
    assert {{"tailscale": "tailscaled"}.get(k, k) for k in A.APP_CATALOG} <= set(A.SERVICES)


def test_the_list_says_what_is_wrong(env, panel, cloudflared):
    env("ENABLE_MEMOS=true", "ENABLE_FRESHRSS=true", "ENABLE_KAVITA=true")
    started("memos", "freshrss", "freshrss-refresh")
    panel.update({"memos", "Kavita"})
    (T.STATE / "freshrss.degraded").write_text("service=<b>\trc=1\tfails=5\tsince=2026-12-22T03:12:00Z\n")
    got = rows()
    assert got["memos"]["state"] == "down" and got["kavita"]["state"] == "new" and not got["kavita"]["cmd"]
    assert got["freshrss"]["state"] == "crash" and "5 failed starts" in got["freshrss"]["detail"]
    text = page("/")
    assert "2 problems" in text and "FreshRSS keeps crashing" in text and "memos is not running" in text
    assert "service=&lt;b&gt;" not in text and "service=<b>" not in text


def test_the_path_stops_where_the_check_failed(cloudflared, monkeypatch):
    def links():
        return re.findall(r"plink l\d\" data-l=(\w+)", page("/"))
    assert links() == ["ok", "ok", "ok"]
    monkeypatch.setattr(A, "_port_open", lambda port: str(port) != str(A.CADDY_PORT))
    assert links() == ["ok", "cut", "idle"]
    cloudflared.connections = 0
    assert links() == ["cut", "idle", "idle"]


def test_a_page_asks_for_all_processes_at_once(env, cloudflared, monkeypatch):
    env("ENABLE_MEMOS=true", "ENABLE_FRESHRSS=true", "ENABLE_VIKUNJA=true")
    ran, walks, listdir = [], [], A.os.listdir
    monkeypatch.setattr(A, "_proc_alive", T.PROC_ALIVE)
    monkeypatch.setattr(A.subprocess, "run", lambda cmd, **k: ran.append(cmd[0]) or (_ for _ in ()).throw(OSError()))
    monkeypatch.setattr(A.os, "listdir", lambda p=".": walks.append(p) or listdir(p))
    page("/")
    assert "pgrep" not in ran and walks.count("/proc") == 1


# ── restart in place ─────────────────────────────────────────────────────────

def restart(headers=None, **form):
    return signed_in().post("/action", data={"_csrf": csrf(), "cmd": "restart-matrix", **form}, headers=headers or {})


def test_the_button_gets_the_result_of_the_script(monkeypatch):
    accept = {"Accept": "application/json"}
    page("/")
    assert restart(accept).get_json() == {"ok": True, "out": "ok"}
    monkeypatch.setattr(A, "run_script", lambda key, timeout=600: (1, "stopped while a backup runs\nADMIN_PASSWORD=leaked-value"))
    got = restart(accept).get_json()
    assert got["ok"] is False and "backup" in got["out"] and "leaked-value" not in got["out"]
    assert "exit=1" in restart().get_data(as_text=True)              # without the script: a page, as before


def test_asking_for_json_opens_no_other_door():
    accept = {"Accept": "application/json"}
    page("/")
    assert restart(accept, _csrf="wrong").status_code == 403
    assert restart(accept, cmd="install-dufs").status_code == 400
    assert restart(accept, cmd="panic-hard").status_code == 302
    assert A.app.test_client().post("/action", data={"cmd": "restart-matrix"}, headers=accept).status_code == 302


# ── the stream ───────────────────────────────────────────────────────────────

def first_message(query=""):
    A._STATS_CACHE["data"] = None
    r = signed_in().get("/events" + query)
    try:
        return json.loads(next(iter(r.response)).decode().split("data: ", 1)[1])
    finally:
        r.close()


def test_the_stream_sends_only_what_the_page_does_not_have(env, cloudflared):
    env("ENABLE_MEMOS=true")
    started("memos")
    text = page("/")
    sig = dict(re.findall(r'id=(alerts|path|svc)(?: class="[^"]*")? data-sig=(\w+)', text))
    sig["nav"] = re.search(r'<nav [^>]*data-sig=(\w+)', text)[1]
    assert set(sig) == {"alerts", "path", "svc", "nav"}
    query = "?" + "&".join(f"{k}={v}" for k, v in sig.items())
    quiet = first_message(query)
    assert quiet["check"] and not set(sig) & set(quiet)
    (T.STATE / "memos.degraded").write_text("service=memos\trc=1\tfails=5\tsince=2026-12-22T03:12:00Z\n")
    loud = first_message(query)
    assert loud["svc"]["all"]["memos"][0] == "crash" and "keeps crashing" in loud["alerts"]["html"] and loud["bad"] == 1
    assert "Problems" in loud["nav"]["html"] and "Problems" not in text      # the tab comes without a reload


# ── charts ───────────────────────────────────────────────────────────────────

def test_a_chart_shows_only_what_was_measured(env, monkeypatch):
    env("ENABLE_METRICS=true")
    now = time.time()
    monkeypatch.setattr(A, "_read_metrics", lambda limit=1500: [
        {"ts": now - age, "l1": 1.0, "deg": 0} for age in (86000, 85000, 3000, 2000, 1000)])
    A.refresh_switches()
    h = A._history()
    assert len(h["l1"]) == 96 and sum(v is not None for v in h["l1"]) < 7 and "temp" not in h
    chart = A._chart("c", h["l1"], h, 0, 2)
    assert re.search(r'class=ln d="([^"]*)"', chart)[1].count("M") == 2          # the hours between stay empty
    env()
    assert "since you opened this page" in page("/") and A._history() == {}


# ── the theme button, the catalog ────────────────────────────────────────────

@pytest.mark.parametrize("cookie,to,want", [("auto", None, "dark"), ("light", None, "auto"), ("auto", "light", "light"),
                                            ("dark", "auto", "auto"), ("dark", "x;y", "light"), ("nonsense", None, "auto")])
def test_the_theme_button(cookie, to, want):
    c = signed_in()
    c.set_cookie("theme", cookie)
    r = c.post("/theme", data={"_csrf": csrf(), **({"to": to} if to else {})})
    assert r.status_code == 302 and f"theme={want};" in " ".join(r.headers.getlist("Set-Cookie"))
    c.delete_cookie("theme")


def test_two_apps_on_one_address_are_not_both_offered(env):
    env("ENABLE_APP_CATALOG=true", "ENABLE_FILEBROWSER=true")
    started("filebrowser")
    card = {k: page("/catalog").split(f'id="app-{k}"', 1)[1].split("</li>", 1)[0] for k in ("dufs", "filebrowser", "kavita")}
    assert "<form" not in card["dufs"] and "only one of the two" in card["dufs"]
    assert "<form" in card["filebrowser"] and "<form" in card["kavita"]
