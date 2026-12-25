"""tests/test_panel_dashboard.py — the dashboard's one list of services, restarts without a
page change, the live stream and the small charts.

Uses the throwaway panel of test_panel_status.py.
"""
import json
import re
import socket
import threading
import time
from urllib.parse import unquote
from xml.etree import ElementTree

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
    assert "2 problems" in text and "FreshRSS keeps crashing" in text and "Memos is not running" in text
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


# ── "check now" ──────────────────────────────────────────────────────────────

STREAM = {"Accept": "text/event-stream"}


@pytest.fixture
def apps(env, cloudflared, monkeypatch):
    env("ENABLE_MEMOS=true", "ENABLE_FRESHRSS=true", "ENABLE_ITTOOLS=true")
    started("memos", "freshrss", "freshrss-refresh")
    monkeypatch.setattr(A, "_CHECK_LAST", 0.0)
    page("/")


def check(**form):
    r = signed_in().post("/check", data={"_csrf": csrf(), **form}, headers=STREAM)
    assert r.status_code == 200 and r.mimetype == "text/event-stream"
    return r.response


def messages(answer):
    got = [json.loads(m.decode().removeprefix("data: ")) for m in answer]
    return {m["k"]: m for m in got if "k" in m}, got[-1]


def test_a_check_brings_the_answer_of_every_app(apps, monkeypatch):
    def probe(p, timeout=5):
        code = {"notes.ci.example.org": 502, "rss.ci.example.org": 302}.get(p["host"], 200)
        error = "timed out" if p["host"].startswith("tools.") else ""
        return {"code": 0 if error else code, "latency_ms": 12, "ok": code == 200 and not error, "error": error}
    monkeypatch.setattr(A, "_probe_http", probe)
    got, last = messages(check())
    assert last == {"end": 1, "pause": A._CHECK_PAUSE_S}
    assert {k for k, r in got.items() if not r["ok"]} == {"memos", "ittools"}
    assert "502" in got["memos"]["say"] and got["ittools"]["say"] == "timed out"
    assert got["freshrss"] == {"k": "freshrss", "ok": True, "ms": 12, "say": ""} and got["cloudflared"]["ok"]


def test_only_the_owner_can_ask(apps, monkeypatch):
    monkeypatch.setattr(A, "_probe_http", lambda *a, **k: pytest.fail("asked"))
    c = signed_in()
    assert A.app.test_client().post("/check", headers=STREAM).status_code == 302
    assert c.post("/check", data={"_csrf": "wrong"}, headers=STREAM).status_code == 403
    assert c.post("/check", data={"_csrf": csrf(), "app": "../x"}, headers=STREAM).status_code == 400
    assert c.post("/check", data={"_csrf": csrf(), "app": "ittools"}, headers=STREAM).status_code == 400   # nothing to restart
    assert c.post("/check", data={"_csrf": csrf()}).headers["Location"] == "/health"                       # without the script
    assert c.get("/check").status_code == 405


def test_checks_do_not_pile_up(apps):
    first = check()
    next(first)                                              # it runs, and nobody has read the rest yet
    assert messages(check()) == ({}, {"wait": 3})
    single = check(app="memos")                              # a restarted app doesn't wait for that,
    next(single)
    assert messages(check(app="freshrss"))[1] == {"wait": 3} # but the next one does: the panel has four threads
    assert messages(single)[1]["end"]
    assert messages(first)[1]["end"]
    assert 0 < messages(check())[1]["wait"] <= A._CHECK_PAUSE_S


def test_a_closed_page_ends_its_check(apps, monkeypatch):
    first = check()
    next(first)
    first.close()
    monkeypatch.setattr(A, "_CHECK_LAST", 0.0)
    assert messages(check())[1].get("end")


def test_an_app_that_hangs_holds_up_nobody(apps, monkeypatch):
    with socket.create_server(("127.0.0.1", 0)) as s:       # takes the connection and says nothing
        monkeypatch.setattr(A, "CADDY_BIND", "127.0.0.1")
        monkeypatch.setattr(A, "CADDY_PORT", s.getsockname()[1])
        monkeypatch.setattr(A, "_ASK_TIMEOUT_S", .6)
        fine = A._probe_http
        monkeypatch.setattr(A, "_probe_http", lambda p, timeout=5: (T.PROBE if p["host"].startswith("notes.") else fine)(p, timeout))
        order = [json.loads(m.decode()[6:]) for m in check()]
    # Asked one after the other, the answers would come in the order of the list, and memos is not the last there.
    assert [r["key"] for r in A.service_list(A.gather_stats_cached()) if r["kind"] == "app" and r["state"] not in ("off", "new")][-1] != "memos"
    assert order[-1].get("end") and order[-2]["k"] == "memos" and not order[-2]["ok"] and "timed out" in order[-2]["say"]
    assert all(m["ok"] for m in order[:-2])


def test_a_restarted_app_is_asked_until_it_answers(apps, monkeypatch):
    asked, real = [], time.sleep
    monkeypatch.setattr(A, "_probe_http", lambda p, timeout=5: asked.append(p["host"]) or {
        "code": 200 if len(asked) > 2 else 502, "latency_ms": 5, "ok": len(asked) > 2, "error": ""})
    monkeypatch.setattr(A.time, "sleep", lambda s: real(.01))
    got, last = messages(check(app="memos"))
    assert got["memos"]["ok"] and last["end"] and asked == ["notes.ci.example.org"] * 3
    monkeypatch.setattr(A, "_CHECK_WAIT_S", 0)
    monkeypatch.setattr(A, "_probe_http", lambda p, timeout=5: {"code": 0, "latency_ms": 1, "ok": False, "error": "connection refused"})
    assert messages(check(app="memos"))[0]["memos"]["say"] == "connection refused"


@pytest.mark.parametrize("mode", ["soft", "hard"])
def test_a_check_in_a_panic_asks_only_what_runs(apps, monkeypatch, mode):
    asked = []
    monkeypatch.setattr(A, "_probe_http", lambda p, timeout=5: asked.append(p["host"]) or {
        "code": 0 if mode == "hard" else 200, "latency_ms": 1, "ok": mode == "soft", "error": "connection refused" if mode == "hard" else ""})
    monkeypatch.setattr(A, "tunnel_status", lambda: (False, "not running"))
    (T.STATE / "panic").write_text(mode + "\n")
    try:
        assert ("action=/check" in page("/")) == (mode == "soft")
        got, last = messages(check())
    finally:
        (T.STATE / "panic").unlink()
    assert last["end"] and not got["cloudflared"]["ok"]
    if mode == "soft":
        assert got["memos"]["ok"] and got["freshrss"]["ok"]
    else:
        assert asked == ["localhost"] and set(got) == {"cloudflared", "caddy"}


def test_apps_that_hang_delay_the_health_page_only_once(cloudflared, monkeypatch):
    monkeypatch.setattr(A, "HEALTH_HTTP_PROBES", [{**A.HEALTH_HTTP_PROBES[0], "name": f"app {i}"} for i in range(6)])
    monkeypatch.setattr(A, "_probe_http", lambda p, timeout=5: time.sleep(.4) or {"code": 0, "latency_ms": 400, "ok": False, "error": "timed out"})
    t0 = time.time()
    got = A.gather_health()["http"]
    assert time.time() - t0 < 1.8 and [r["name"] for r in got[:6]] == [f"app {i}" for i in range(6)]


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
    assert loud["svc"]["all"]["memos"][0] == "crash" and "keeps crashing" in loud["path"]["html"] and loud["bad"] == 1
    assert "Problems" in loud["nav"]["html"] and "Problems" not in text      # the tab comes without a reload


def test_the_problems_tab_counts_what_the_dashboard_counts(cloudflared, monkeypatch):
    monkeypatch.setattr(A, "_SEEN_BAD", [0, 0.0])
    cloudflared.connections = 0
    assert "Problems <span class=count>1<" in page("/") and "Problems <span class=count>1<" in page("/logs")
    monkeypatch.setattr(A, "_SEEN_BAD", [1, time.time() - 61])          # nobody looked for a minute
    assert "Problems" not in page("/logs")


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


def test_the_icon_is_the_mark():
    svg = signed_in().get("/icon.svg").get_data(as_text=True)
    ElementTree.fromstring(svg)
    ElementTree.fromstring(unquote(re.search(r'rel="icon"[^>]* href="data:image/svg\+xml,([^"]+)"', page("/"))[1]))
    shape = re.search(r' d="([^"]+)"', A.LOGO_MARK_SVG)[1]
    assert "var(" not in svg and 'color="#40c8a0"' in svg and shape in svg and shape in page("/")


# ── the theme button, the catalog ────────────────────────────────────────────

@pytest.mark.parametrize("cookie,to,want", [("auto", None, "dark"), ("light", None, "auto"), ("auto", "light", "light"),
                                            ("dark", "auto", "auto"), ("dark", "x;y", "light"), ("nonsense", None, "auto")])
def test_the_theme_button(cookie, to, want):
    c = signed_in()
    c.set_cookie("theme", cookie)
    r = c.post("/theme", data={"_csrf": csrf(), **({"to": to} if to else {})})
    assert r.status_code == 302 and f"theme={want};" in " ".join(r.headers.getlist("Set-Cookie"))
    c.delete_cookie("theme")


def test_a_click_right_after_a_page_opens_is_not_lost():
    """While the mark in the menu slides, the browser showed a picture of the page, and a click landed on the picture:
    "Publish" pressed in the first third of a second sent nothing."""
    css = signed_in().get("/admin.css").get_data(as_text=True)
    assert re.search(r":root\s*\{[^}]*view-transition-name:\s*none", css) and re.search(r"::view-transition\s*\{[^}]*pointer-events:\s*none", css)


def test_two_apps_on_one_address_are_not_both_offered(env):
    env("ENABLE_APP_CATALOG=true", "ENABLE_FILEBROWSER=true")
    started("filebrowser")
    card = {k: page("/catalog").split(f'id="app-{k}"', 1)[1].split("</li>", 1)[0] for k in ("dufs", "filebrowser", "kavita")}
    assert "<form" not in card["dufs"] and "only one of the two" in card["dufs"]
    assert "<form" in card["filebrowser"] and "<form" in card["kavita"]
