"""tests/test_panel_sites_page.py: the panel's page Sites: its answer, the versions and visits through time, the form without
the script. The routes behind it (upload, going back, deleting) have their tests in test_panel_sites.py.

Where a test publishes, the real scripts/sites/site-deploy.sh runs in a throwaway folder.
"""
import io
import json
import os
import re
import time
import zipfile

import pytest

from test_panel_status import A, LOGS, PROC_ALIVE, PW, REPO_ROOT, STATE, page, panel, signed_in  # noqa: F401

NOW = int(time.time())          # each test takes it anew: the whole suite can run longer than the minutes the tests speak of


def iso(ts):
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(ts))


def ident(ago, tail="a1b2"):
    return time.strftime("%Y%m%dT%H%M%SZ", time.gmtime(NOW - ago)) + "-" + tail


@pytest.fixture(autouse=True)
def store(tmp_path, monkeypatch):
    """store.add("blog", [ages in days], on=index) makes a site with real folders."""
    monkeypatch.setitem(globals(), "NOW", int(time.time()))
    root = tmp_path / "sites"
    (root / ".staging").mkdir(parents=True)
    for k, v in {"SITES_ROOT": root, "SITES_STAGING": root / ".staging", "SITES_REGISTRY": root / ".registry.json", "SITES_FORMS_DB": tmp_path / "forms.db"}.items():
        monkeypatch.setattr(A, k, str(v))
    for k in ("sites", "sites-analytics", "sites-forms", "sites-webhooks"):
        monkeypatch.setitem(A.ENABLE, k, True)
    monkeypatch.setattr(A, "refresh_switches", lambda: None)
    monkeypatch.setattr(A, "tunnel_status", lambda: (True, "connected to Cloudflare, 4 connections"))
    monkeypatch.setitem(A._SITE_HEALTH_CACHE, "ts", 0.0)
    A._SITE_VISITS.clear()
    A._SITE_TREES.clear()
    signed_in()

    class Store:
        reg = {"version": 1, "sites": {}}
        dir = root

        def add(self, name, ages, on=-1, files=None):
            ids = [ident(int(a * 86400), f"{i + 1:04x}") for i, a in enumerate(ages)]
            for i, rel in enumerate(ids):
                for f, text in (files[i] if files else {"index.html": f"v{i}"}).items():
                    p = root / name / "releases" / rel / f
                    p.parent.mkdir(parents=True, exist_ok=True)
                    p.write_text(text)
            self.reg["sites"][name] = {"active_release": ids[on], "releases": ids, "url": f"https://{name}.ci.example.org", "build": "none", "bytes": 5}
            self.save()
            return ids

        def save(self):
            (root / ".registry.json").write_text(json.dumps(self.reg))
    Store.reg = {"version": 1, "sites": {}}
    return Store()


def job(site, ago, state, error=None, log="", kind="deploy"):
    i = ident(ago)
    (STATE / f"site-job-{i}.json").write_text(json.dumps({"job": i, "kind": kind, "site": site, "state": state, "release": None, "started": iso(NOW - ago), "ended": iso(NOW - ago + 2) if state != "running" else None, "error": error}))
    (LOGS / f"site-deploy-{i}.log").write_text(log)
    return i


def answer(path="/sites?ask=1"):
    return re.sub(r"<[^>]+>", "", re.search(r"<p class=ans>(.*?)</p>", page(path))[1])


# ── the answer ───────────────────────────────────────────────────────────────
def test_the_answer(store, monkeypatch):
    assert answer("/sites") == "Nothing is published yet."
    store.add("blog", [3])
    assert answer("/sites") == "Asking them…"               # the page doesn't wait for the sites
    assert answer() == "Yes."
    store.add("shop", [3])
    monkeypatch.setitem(A._SITE_HEALTH_CACHE, "ts", 0.0)
    assert answer() == "Yes, all 2."
    monkeypatch.setitem(A._SITE_HEALTH_CACHE, "ts", 0.0)
    monkeypatch.setattr(A, "_probe_http", lambda p, timeout=5: {"ok": p["name"] == "blog", "code": 200 if p["name"] == "blog" else 404, "latency_ms": 3, "error": ""})
    assert answer() == "Not all: 1 of 2." and "there is no page at its address (404)" in page("/sites?ask=1")


def test_it_doesnt_promise_what_the_tunnel_doesnt_keep(store, monkeypatch):
    store.add("blog", [3])
    monkeypatch.setattr(A, "tunnel_status", lambda: (False, "running, but not connected to Cloudflare"))
    assert answer() == "Not from outside." and "They answer on this phone. The tunnel is running, but not connected to Cloudflare." in page("/sites")
    monkeypatch.setattr(A, "tunnel_status", lambda: (False, "running, but it doesn't say whether it is connected"))
    assert answer() == "Probably."
    (STATE / "panic").write_text("hard")
    assert answer() == "No." and "stopped on purpose" in page("/sites")


def test_what_was_stopped_on_purpose_is_not_a_fault(store, monkeypatch):
    """On top it said "on purpose", and below each site was red with "doesn't answer"."""
    store.add("blog", [3])
    monkeypatch.setattr(A, "_probe_http", lambda p, timeout=5: {"ok": False, "code": 0, "latency_ms": 3, "error": "connection refused"})
    text = page("/sites?ask=1")
    assert 'data-b="down"' in text and "doesn't answer" in text
    (STATE / "panic").write_text("hard")
    text = page("/sites?ask=1")
    assert 'data-b="down"' not in text and "doesn't answer" not in text and "<b>stopped on purpose</b>" in text


def test_a_version_that_was_not_published_is_told(store):
    store.add("blog", [3])
    job("blog", 600, "failed", "publish root has no index.html (pass --allow-no-index to publish anyway): /secret/path")
    text = page("/sites")
    assert "the last new version was not published" in text and "There is no index.html at the top of the zip file" in text and "/secret/path" not in text


def test_a_job_that_android_killed_is_not_shown_as_running(store, monkeypatch):
    monkeypatch.setattr(A, "_proc_alive", lambda pattern: (False, 0))
    store.add("blog", [3])
    i = job("blog", 600, "running")
    assert "cut off before the end" in page("/sites") and signed_in().get(f"/sites/job/{i}?html=1").get_json()["state"] == "stopped"
    assert signed_in().get(f"/sites/job/{i}").get_json()["state"] == "running"      # the plain answer stays what the file says
    assert A._site_refused("blog") == ""                    # and it doesn't block the next one


def test_a_deleted_site_is_not_called_online(store):
    job("shop", 60, "done", kind="delete")
    assert "shop was deleted" in page("/sites") and "shop is online" not in page("/sites")


# ── versions and visits ──────────────────────────────────────────────────────
def test_what_a_version_changed(store):
    same = "x" * 100
    a, b = store.add("blog", [9, 2], files=[{"index.html": "one", "keep.css": same, "size.txt": "aaaa", "old/gone.html": "x"}, {"index.html": "three", "keep.css": same, "size.txt": "bbbb", "new.html": "y"}])
    text = page(f"/sites?site=blog&v={b}")
    assert "2 changed, 1 new, 1 gone" in text and re.findall(r"<li data-c=(\w+)>([^<]+)", text) == [("changed", "index.html"), ("changed", "size.txt"), ("new", "new.html"), ("gone", "old/gone.html")]
    assert "nothing to compare it with" in page(f"/sites?site=blog&v={a}")


def test_two_versions_of_the_same_second_keep_their_order(store):
    store.add("blog", [2, 2])
    same = [re.sub(r"-\w{4}$", t, store.reg["sites"]["blog"]["releases"][0]) for t in ("-ffff", "-0000")]
    for i, rel in enumerate(same):                          # the names say nothing, the folders do
        os.makedirs(store.dir / "blog/releases" / rel)
        os.utime(store.dir / "blog/releases" / rel, (NOW + i, NOW + i))
    store.reg["sites"]["blog"].update(releases=sorted(same), active_release=same[1])
    store.save()
    assert [v["id"] for v in A._sites_known()[0]["versions"]] == [same[1], same[0]]


def test_the_details_offer_to_go_back(store):
    a, b = store.add("blog", [9, 2])
    c = signed_in()
    old, now = c.get(f"/sites?part=more&site=blog&v={a}").text, c.get("/sites?part=more&site=blog").text
    assert "<html" not in old and f'name=release value="{a}"' in old and "Put this version online" in old
    assert "This is what visitors see." in now and "Put this version online" not in now
    assert c.get("/sites?part=more&site=nothing").status_code == 404 and c.get("/sites?site=../x&v=../../y").status_code == 200


def visit(site, ago, ip="192.0.2.1", agent="Mozilla/5.0", uri="/"):
    return json.dumps({"ts": NOW - ago + .5, "status": 200, "size": 10, "request": {"host": f"{site}.ci.example.org", "method": "GET", "client_ip": "127.0.0.1", "uri": uri, "headers": {"Cf-Connecting-IP": [ip], "User-Agent": [agent]}}}) + "\n"


def test_visitors_for_each_day(store):
    store.add("blog", [9])
    day = 86400
    (LOGS / "sites-access.log").write_text("".join([visit("blog", 3 * day, "192.0.2.1"), visit("blog", 3 * day, "192.0.2.77"), visit("blog", 3 * day, "198.51.100.1"), visit("blog", 60), visit("other", 60), "junk\n", '{"request": 5}\n']))
    v = A._site_visits(0)["days"]
    assert sorted(v["blog"].values()) == [[1, 1], [3, 2]]
    text = page("/sites?ask=1")
    assert text.count("class=vb") == 2 and "3 visitors in 7 days" in text


def test_a_day_begins_where_the_browser_is(store):
    midnight = NOW // 86400 * 86400
    (LOGS / "sites-access.log").write_text(visit("blog", NOW - midnight + 3600))      # 23:00 UTC
    assert list(A._site_visits(0)["days"]["blog"]) == [NOW // 86400 - 1] and list(A._site_visits(330)["days"]["blog"]) == [NOW // 86400]


def test_the_panels_own_question_is_no_visit(store):
    """The page asks every site whether it answers. That stood in the visits until now."""
    (LOGS / "sites-access.log").write_text(visit("blog", 60, "127.0.0.1", "pocket-homeserver-admin-health/1") + visit("blog", 60))
    assert sum(n[0] for n in A._site_visits(0)["days"]["blog"].values()) == 1
    mod = A._analytics_mod()
    assert mod.aggregate(mod.iter_log_lines(str(LOGS), 30), "ci.example.org")["sites"]["blog"]["requests"] == 1


def test_a_long_log_of_visits_is_read_from_its_end(store, monkeypatch):
    monkeypatch.setattr(A, "SITES_VISITS_BYTES", 40000)
    (LOGS / "sites-access.log").write_text("".join(visit("blog", 20 * 86400 - i * 400) for i in range(4000)))
    v = A._site_visits(0)
    assert v["since"] > NOW - 6 * 86400 and max(v["days"]["blog"]) >= (NOW - 5 * 86400) // 86400


# ── a registry and texts that somebody else wrote ────────────────────────────
def test_a_strange_registry_breaks_nothing(store):
    store.add("blog", [3])
    store.reg["sites"].update({"<b>x": {}, "shop": {"url": "javascript:alert(1)", "releases": ["../../etc", "x", ident(50)], "active_release": "../../etc", "bytes": "many"}, "none": 5, "empty": {}})
    store.save()
    text = page("/sites?ask=1&site=shop")
    assert "javascript:" not in text and "<b>x" not in text and "../../etc" not in text and 'id="w-empty"' in text
    for junk in ("", "[]", "{", '{"sites": []}', '{"sites": {"a": {"releases": 7}}}'):
        (store.dir / ".registry.json").write_text(junk)
        assert signed_in().get("/sites").status_code == 200, junk


def test_names_and_messages_are_only_text(store):
    store.add("blog", [9, 2], files=[{"index.html": "1"}, {"index.html": "22", "<img src=x>\u202e.html": "1"}])
    text = page("/sites?site=blog")
    assert "<img src=x" not in text and "&lt;img src=x&gt;" in text and "\u202e" not in text


def test_strange_wishes_break_nothing(store):
    store.add("blog", [400, 3])
    for q in ("days=x", "days=-5", "days=99999999", "zone=x", "zone=99999&ask=1", "site=%00", "v=x", "site=blog&v=" + "a" * 500, "job=../x", "job=" + ident(5), "new=../x", "new=chat", "part=zzz"):
        assert signed_in().get("/sites?" + q).status_code == 200, q


def test_new_site_begins_with_an_empty_name(store):
    store.add("blog", [3])
    link = re.search(r'id=st-open href="([^"#]+)', page("/sites"))[1]
    assert re.search(r'id=st-name [^>]*value=""', page(link)) and "<details class=\"box fold\" id=st-new open>" in page(link)
    assert re.search(r'id=st-name [^>]*value="1"', page("/sites?new=1"))        # "1" is a name like any other


# ── the form without the script ──────────────────────────────────────────────
def zipped(**files):
    f = io.BytesIO()
    with zipfile.ZipFile(f, "w") as z:
        for name, text in files.items():
            z.writestr(name.replace("_", "."), text)
    return f.getvalue()


@pytest.fixture()
def starts(monkeypatch):
    ran = []
    monkeypatch.setattr(A, "run_script_detached_argv", lambda script, argv, logname: ran.append((script, argv, open(argv[1], "rb").read())) or (True, logname))
    A._FAILS.clear()
    yield ran
    A._FAILS.clear()


def send(store, name="shop", pw=PW, body=None, filename="site.zip", csrf=None, **more):
    c = signed_in()
    with c.session_transaction() as s:
        given = s["csrf"]
    data = {"_csrf": given if csrf is None else csrf, "name": name, "password": pw, **more}
    if body is not False:
        data["file"] = (io.BytesIO(zipped(index_html="hello") if body is None else body), filename)
    return c.post("/sites/new", data=data, content_type="multipart/form-data")


def staged(store):
    return sorted(p.name for p in (store.dir / ".staging").iterdir())


def test_the_form_starts_the_same_script(store, starts):
    r = send(store)
    (script, argv, body), = starts
    assert r.status_code == 302 and r.headers["Location"] == f"/sites?job={argv[3]}#st-job"
    assert script == A.SITES_DEPLOY_SCRIPT and argv[0] == "shop" and argv[1] == str(store.dir / ".staging" / f"upload-{argv[3]}.zip") and argv[2] == "--job" and body.startswith(b"PK")
    said = [json.loads(x) for x in (LOGS / "admin-audit.log").read_text().splitlines()][-1]
    assert (said["action"], said["name"], said["started"]) == ("sites-upload", "shop", True)


def test_without_the_script_the_page_loads_again_by_itself(store):
    """The form leads to /sites?job=...#st-job. A refresh of an address with a # only scrolls, so it needs one without."""
    ident = time.strftime("%Y%m%dT%H%M%SZ", time.gmtime()) + "-abcd"
    assert f'<noscript><meta http-equiv=refresh content="5;url=/sites?job={ident}"></noscript>' in page(f"/sites?job={ident}")


@pytest.mark.parametrize("wrong", [{"pw": "guess"}, {"pw": ""}, {"name": "chat"}, {"name": "../x"}, {"name": ""}, {"name": "Shop"}, {"filename": "site.tar"}, {"body": b""}, {"body": False}])
def test_the_form_refuses_and_leaves_nothing_behind(store, starts, wrong):
    r = send(store, **wrong)
    assert r.status_code == 302 and "/sites?new=" in r.headers["Location"] and starts == [] and staged(store) == []
    assert "Nothing was published" in page("/sites")


def test_the_form_needs_the_session_and_its_token(store, starts):
    assert send(store, csrf="x").status_code == 403 and send(store, csrf="").status_code == 403
    r = A.app.test_client().post("/sites/new", data={"name": "shop", "password": PW, "file": (io.BytesIO(zipped(index_html="x")), "a.zip")}, content_type="multipart/form-data")
    assert r.status_code == 302 and "/login" in r.headers["Location"] and starts == [] and staged(store) == []


def test_the_form_has_the_same_lockout(store, starts):
    for _ in range(12):
        r = send(store, pw="guess")
    assert r.status_code == 429 and send(store).status_code == 429 and starts == [] and staged(store) == []


def test_a_file_over_the_limit_is_refused_before_it_is_read(store, starts, monkeypatch):
    monkeypatch.setattr(A, "SITES_MAX_UPLOAD_MB", 0)
    r = send(store, body=b"PK" + b"x" * 100000)
    assert r.status_code == 302 and starts == [] and staged(store) == [] and "larger than" in page("/sites")


def finished(site, began, state="done", kind="deploy"):
    i = ident(5, "beef")
    (STATE / f"site-job-{i}.json").write_text(json.dumps({"job": i, "kind": kind, "site": site, "state": state, "started": iso(NOW - 5), "ended": iso(NOW), "error": None, "began": began}))


@pytest.mark.parametrize("way", ["form", "upload"])
@pytest.mark.parametrize("kind, state", [("deploy", "done"), ("rollback", "done"), ("delete", "done"), ("deploy", "failed")])
def test_the_newest_version_wins(store, starts, monkeypatch, way, kind, state):
    """While a large file arrives, a newer version is published. The large one used to replace it, and both said "done"."""
    real = A.confirm_password
    # Somewhere between the beginning of the request and its end.
    monkeypatch.setattr(A, "confirm_password", lambda pw: finished("shop", time.time_ns() // 1000, state, kind) or real(pw))
    if way == "form":
        send(store)
        told = page("/sites")
    else:
        c = signed_in()
        with c.session_transaction() as s:
            given = s["csrf"]
        r = c.post("/sites/upload?name=shop", data=b"PK", headers={"X-CSRF-Token": given, "X-Admin-Password": PW})
        assert r.status_code == (409 if state == "done" else 200)
        told = r.text
    assert ("a newer one went online" in told) == (state == "done") and len(starts) == int(state != "done") and len(staged(store)) == len(starts)


def test_a_job_is_there_from_the_first_moment(store, starts):
    """The program needs a second to begin. Until then a second click found nothing that runs."""
    send(store)
    j = json.loads((STATE / f"site-job-{starts[0][1][3]}.json").read_text())
    assert (j["site"], j["state"]) == ("shop", "running") and abs(j["began"] / 1e6 - time.time()) < 30
    send(store)
    assert len(starts) == 1 and "being published right now" in page("/sites")


def test_a_program_that_never_began_is_not_publishing_for_ever(store, monkeypatch):
    monkeypatch.setattr(A, "_proc_alive", PROC_ALIVE)     # the real one
    old = ident(40)
    text = re.search(r"<div id=st-job.*?</article>|<div id=st-job.*", page(f"/sites?job={old}"), re.S)[0][:900]
    assert "cut off before the end" in text and "http-equiv=refresh" not in text


def test_what_is_online_counts_not_the_list(store):
    """Android killed the script after the new version went online and before the list was written."""
    ids = store.add("shop", [3, 1], on=0)
    (store.dir / "shop/current").symlink_to(f"releases/{ids[1]}")
    (store.dir / "blog/releases" / ids[0]).mkdir(parents=True)
    (store.dir / "blog/current").symlink_to(f"releases/{ids[0]}")
    (store.dir / "half/releases" / (ids[0] + ".tmp")).mkdir(parents=True)
    assert {s["name"]: (s["active"], len(s["versions"])) for s in A._sites_known()} == {"shop": (ids[1], 2), "blog": (ids[0], 1)}


def test_a_failure_after_it_went_online_is_told_as_such(store):
    store.add("shop", [3])
    job("shop", 30, "failed", "registry update failed. The new version is online all the same, but not in the list of sites")
    text = page("/sites?ask=1")
    assert "Nothing that was online has changed" not in text and "The one before is still online" not in text


def test_one_version_at_a_time(store, starts, monkeypatch):
    store.add("shop", [3])
    monkeypatch.setattr(A, "_proc_alive", lambda pattern: (True, 1))
    job("shop", 30, "running")
    assert send(store).status_code == 302 and starts == [] and "being published right now" in page("/sites")
    c = signed_in()
    with c.session_transaction() as s:
        given = s["csrf"]
    r = c.post("/sites/upload?name=shop", data=b"PK", headers={"X-CSRF-Token": given, "X-Admin-Password": PW})
    assert r.status_code == 409 and starts == []
    assert send(store, name="blog").status_code == 302 and len(starts) == 1


def test_a_password_with_letters_that_no_header_carries(store, starts, monkeypatch):
    asked = []
    monkeypatch.setattr(A, "confirm_password", lambda pw: asked.append(pw))
    c = signed_in()
    with c.session_transaction() as s:
        given = s["csrf"]
    c.post("/sites/upload?name=shop", data=b"PK", headers={"X-CSRF-Token": given, "X-Admin-Password": "%D0%BF%D0%B0%D1%80 100%25", "X-Password-Encoded": "1"})
    c.post("/sites/upload?name=shop", data=b"PK", headers={"X-CSRF-Token": given, "X-Admin-Password": "100%25"})
    assert asked == ["пар 100%", "100%25"]


def test_publishing_for_real(store, tmp_path, monkeypatch):
    """The form, the panel and scripts/sites/site-deploy.sh together: twice, and once without an index.html."""
    (tmp_path / "env").write_text(f"DOMAIN=ci.example.org\nDATA_DIR={tmp_path}\n")
    monkeypatch.setattr(A, "_proc_alive", lambda pattern: (True, 1))
    for k, v in {"POCKET_ENV": tmp_path / "env", "POCKET_SITES_ROOT": store.dir, "POCKET_STATE_DIR": STATE, "POCKET_LOG_DIR": LOGS, "DOMAIN": "ci.example.org", "DATA_DIR": tmp_path, "HOME": tmp_path}.items():
        monkeypatch.setenv(k, str(v))
    ends = []
    for body in (zipped(index_html="one"), zipped(index_html="two", more_html="x"), zipped(home_html="x")):
        i = re.search(r"job=([^#]+)", send(store, body=body).headers["Location"])[1]
        for _ in range(150):
            j = signed_in().get(f"/sites/job/{i}?html=1").get_json()
            if j["state"] != "running":
                break
            time.sleep(.1)
        ends.append((j["state"], re.findall(r"<li data-s=(\w+)>", j["html"])))
    assert ends[0] == ends[1] == ("done", ["ok"] * 4) and ends[2][0] == "failed" and ends[2][1][1:] == ["bad", "wait", "wait"]
    text = page("/sites?site=shop")
    assert len(A._sites_known()[0]["versions"]) == 2 and "1 changed, 1 new" in text and (store.dir / "shop/current/index.html").read_text() == "two"
    assert (REPO_ROOT / A.SITES_DEPLOY_SCRIPT.replace("sites/", "scripts/sites/")).exists() and os.environ["DOMAIN"] == "ci.example.org"


def test_only_for_the_owner_and_only_if_switched_on(store, monkeypatch):
    for path in ("/sites", "/sites?part=1&ask=1", "/sites?part=more&site=blog"):
        assert "/login" in A.app.test_client().get(path).headers["Location"]
    monkeypatch.setitem(A.ENABLE, "sites", False)
    assert signed_in().post("/sites/new").status_code == 404 and signed_in().get("/sites?part=1").status_code == 404


# ── the pages below ──────────────────────────────────────────────────────────
def test_the_pages_below_stand_and_lead_back(store):
    store.add("blog", [3])
    (LOGS / "sites-access.log").write_text(visit("blog", 60, uri="/<img src=x>?q=private"))
    monkey = A._SITES_ANALYTICS_CACHE
    monkey.update(ts=0.0, agg=None)
    for path in ("/sites/blog/analytics", "/sites/blog/forms", "/sites/blog/webhook"):
        text = page(path)
        assert "/sites?site=blog#st-more" in text and "<img src=x" not in text and "private" not in text, path
