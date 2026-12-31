"""tests/test_panel_logs.py: the panel's page Logs, one view over all logs through time.

The panel runs against a throwaway tree. The lines are the ones the programs really write, as far as they are known to this project.
"""
import html
import json
import os
import re
import threading
import time

import pytest

from test_panel_status import A, LOGS, STATE, page, panel, signed_in  # noqa: F401

NOW = int(time.time())          # each test takes it anew: the whole suite can run longer than the minutes the tests speak of


def utc(ts, form="%Y-%m-%dT%H:%M:%SZ"):
    return time.strftime(form, time.gmtime(ts))


@pytest.fixture(autouse=True)
def empty(monkeypatch):
    monkeypatch.setitem(globals(), "NOW", int(time.time()))
    signed_in()
    (LOGS / "admin-audit.log").unlink(missing_ok=True)
    A._LOGS_SEEN.clear()
    monkeypatch.setattr(A, "LOG_LOOK_S", 20.0)


def write(name, *lines, ago=0):
    f = LOGS / f"{name}.log"
    with open(f, "a", encoding="utf-8") as h:
        h.writelines(x + "\n" for x in lines)
    os.utime(f, (NOW - ago, NOW - ago))
    return f


def info(ago, text="fine"):
    return f"{utc(NOW - ago)} INFO {text}"


def error(ago, text="database is locked"):
    return f"{utc(NOW - ago)} ERROR {text}"


def known_work():
    """How long this computer needs now for 20,000 lines, each split, searched and changed: about 0.05 s on a fast one."""
    text, began = f"2026-12-31T00:00:00Z INFO request 5 finished {'x' * 60}\n" * 1000, time.process_time()
    for _ in range(20):
        sum(len(re.sub(r"\d+", "0", x)) for x in text.splitlines())
    return time.process_time() - began


class Work:
    """What this process does meanwhile: megabytes read, and its computing, as a multiple of known_work. Seconds say
    nothing: the same page took 0.8 s, and 16 s on the same computer when that was hot and busy."""
    def __enter__(self):
        self.one = known_work()
        self.read, self.cpu = self.so_far()
        return self

    def __exit__(self, *a):
        read, cpu = self.so_far()
        self.read, self.cpu = read - self.read, cpu - self.cpu
        self.times = 2 * self.cpu / (self.one + known_work())
        print(f"read {self.read:.1f} MB, computed {self.cpu:.2f} s, {self.times:.1f} times the known work")

    @staticmethod
    def so_far():
        with open("/proc/self/io") as f:
            return int(re.search(r"rchar: (\d+)", f.read())[1]) / (1 << 20), time.process_time()


def shown(path):
    """The lines of the list: [(log:place, level, text)]."""
    return [(i, lv, re.sub(r"<[^>]+>", "", t)) for i, lv, t in re.findall(r'<li class="ln[^"]*" data-id="([^"]+)" data-l="(\w*)"[^>]*>.*?<span class=lt>(.*?)</span>(?:<span class=lx|</a>)', page(path))]


def answer(path="/logs"):
    return re.sub(r"<[^>]+>", "", re.search(r"<p class=ans>(.*?)</p>", page(path))[1])


def strip(name, path="/logs"):
    """What one strip says: {bar: [lines, warnings, errors, ends]}."""
    m = re.search(rf'id="lg-{name}"[^>]*data-v="([^"]*)"', page(path))
    return {b[0]: b[1:] for b in json.loads(m[1].replace("&#34;", '"').replace("&quot;", '"'))} if m else None


# ── time and level of a line ─────────────────────────────────────────────────
T = 1766567553                                              # 2025-12-24 09:12:33 UTC


@pytest.mark.parametrize("line, says_zone", [
    ("2025-12-24T09:12:33Z INF Registered tunnel connection connIndex=0", True),
    ("2025-12-24T09:12:33.123456Z  INFO conduwuit::router: GET /", True),
    ('{"level":"error","ts":1766567553.123,"logger":"http","msg":"x"}', True),
    ('{"ts": "2025-12-24T09:12:33Z", "user": "admin"}', True),
    ("[2025-12-24 09:12:33 +0000] [123] [INFO] Starting gunicorn", True),
    ("2025-12-24T14:42:33+05:30: WEB x", True),
    ('127.0.0.1 - - [24/Dec/2025:09:12:33 +0000] "GET / HTTP/1.1" 200', True),
    ("[24-Dec-2025 09:12:33] NOTICE: fpm is running", False),
    ("2025/12/24 09:12:33 cmd/web.go:242:runWeb() [I] Starting", False),
    ("[2025-12-24 09:12:33.123][vaultwarden::api][INFO] x", False),
    ("2025-12-24 09:12:33,123 ERROR:searx.engines: x", False),
    ("[pid: 12|app: 0|req: 3/3] 127.0.0.1 () {44 vars in 800 bytes} [Wed Dec 24 09:12:33 2025] GET / => 200", False)])
def test_the_time_of_a_line(line, says_zone):
    t = A._log_time(line)
    assert t[:2] == (T, says_zone)


@pytest.mark.parametrize("line", ["Listening on port 8080", "the certificate of example.org, which was made for the web server of this phone, ends on 2027-01-01 00:00:00", "2025-13-45 09:12:33 x", "", "[+] started: caddy"])
def test_a_line_without_a_time_gets_none(line):
    assert A._log_time(line) is None


@pytest.mark.parametrize("line, level", [
    ('{"level":"error","ts":1766567553.1,"msg":"INFO"}', 2), ('{"level":"info","ts":1766567553.1,"msg":"ERROR"}', 0), ("2025-12-24T09:12:33Z ERR Failed", 2), ("2025-12-24T09:12:33Z WRN x", 1),
    ("2025/12/24 09:12:33 a.go:1:b() [E] x", 2), ("2025/12/24 09:12:33 a.go:1:b() [I] ERROR x", 0), ('time="x" level=warning msg="y"', 1), ("[x] no room", 2), ("[!] careful", 1), ("[+] done", 0),
    ("PHP Fatal error:  Uncaught", 2), ("Traceback (most recent call last):", 2), ("panic: runtime error", 2), ("nothing said here, 0 errors", None), ("GET /ERROR/x", None),
    # Kavita. While it brings its database up to date it calls each step fatal, so that people see it.
    ("[Kavita] [2026-12-25 10:14:16.251 +00:00  15] [Error] Kavita.Server.Program There is no such table", 2), ("[Kavita] [2026-12-25 10:14:16.251 +00:00  1] [Warning] x", 1),
    ("[Kavita] [2026-12-25 10:14:16.251 +00:00  1] [Information] x", 0), ("[Kavita] [2026-12-25 10:14:16.251 +00:00  9] [Fatal] Host terminated unexpectedly", 2),
    ("[Kavita] [2026-12-25 10:14:16.251 +00:00  9] [Fatal] Kavita.Server.ManualMigrations.MigrationService Running MigrateMangaFilePath migration - Completed. This is not an error", 0),
    ("[2025-12-24T09:12:33Z] supervise:memos exited rc=1 after 2s (rapid fail #1) — retry in 5s", 2)])
def test_the_level_of_a_line(line, level):
    again = A._LOG_RESPAWN.match(line)
    got = next(A._log_lines_of(line.encode(), 0, 0, 1 << 40))[2]
    assert got == level and bool(again) == ("supervise" in line)


@pytest.mark.parametrize("zone", ["UTC", "Asia/Kolkata", "America/New_York"])
def test_a_time_without_a_zone_is_utc_or_the_phones_own(zone, monkeypatch):
    """Programs in Debian write UTC, those of Termux the phone's time, and neither says so. The last change of the file decides."""
    monkeypatch.setenv("TZ", zone)
    time.tzset()
    try:
        for form in (time.gmtime, time.localtime):
            raw = time.strftime("%Y/%m/%d %H:%M:%S x\n", form(NOW - 30)).encode()
            zone_ = A._log_zone(raw, NOW)
            assert [x[1] for x in A._log_lines_of(raw, 0, zone_, NOW + 120)][0] == NOW - 30
    finally:
        monkeypatch.undo()
        time.tzset()


# ── the answer ───────────────────────────────────────────────────────────────
def test_the_answer_follows_the_logs():
    assert answer() == "Nothing yet."
    write("memos", info(300))
    assert answer() == "Nothing went wrong."
    write("memos", error(3 * 3600))
    assert answer().startswith("Quiet since ")
    write("vikunja", error(240, "no mail server"))
    assert answer() == "Vikunja has errors." and "no mail server" in page("/logs")
    write("memos", error(60))
    assert answer() == "2 logs have errors."
    (STATE / "memos.degraded").write_text(f"service=memos\trc=1\tfails=6\tsince={utc(NOW - 3000)}\n")
    assert answer() == "Memos keeps crashing."
    (STATE / "panic").write_text("hard")                    # then it is stopped, not crashing
    assert answer() == "2 logs have errors."


def test_the_same_error_is_told_once_with_its_number():
    write("memos", *(error(7200 + i, f"request {i} failed after {i * 3} ms") for i in range(40, 0, -1)))
    text = page("/logs")
    assert "40 times, last" in text and text.count("class=said") == 1
    assert strip("memos") and sum(b[2] for b in strip("memos").values()) == 40


def test_an_old_error_doesnt_count_today():
    write("memos", error(30 * 3600), info(60))
    assert answer() == "Nothing went wrong." and answer("/logs?h=168").startswith("Quiet since ") and answer("/logs?h=6") == "Nothing went wrong."


def test_visits_of_strangers_are_no_errors_of_the_phone():
    write("sites-access", json.dumps({"ts": NOW - 60, "level": "error", "status": 502, "request": {"method": "GET", "host": "blog.ci.example.org", "uri": "/?key=abc"}}))
    write("memos", info(90))
    text = page("/logs")
    assert answer() == "Nothing went wrong." and "Without Visits to your sites" in text and "sites-access:0" not in text
    assert shown("/logs/sites-access") == [("sites-access:0", "bad", "error: GET blog.ci.example.org/: 502")]


@pytest.mark.parametrize("line", ["ERROR: can't open the database", "panic: runtime error: index out of range", "Traceback (most recent call last):", "[x] missing required command: proot-distro"])
def test_an_error_in_a_log_without_any_time(line):
    """The log of installs has no times, and a failed install was no error at all."""
    write("adminweb-async", "[*] checking what is needed", line, ago=600)
    write("memos", info(300))
    text = page("/logs")
    assert answer() == "Installs and updates has 1 error without a time." and re.search(r"The log was last written 1\d min ago", text)      # minutes can pass between NOW and here
    assert "Nothing went wrong" not in text and "Quiet since" not in text and re.search(r"<li data-s=no>.*?Installs and updates", text) and "class=said" in text
    assert "1 error without a time" in re.search(r'id="lg-adminweb-async".*?</li>', text, re.S)[0] and re.search(r"<dt>Errors</dt><dd>1</dd>", text)
    write("memos", error(8000))                             # one with a time, but the other can be newer
    assert answer() == "Installs and updates has 1 error without a time." and "database is locked" in page("/logs")
    write("vikunja", error(60), line)                       # and one that is certain to be new
    assert answer() == "Vikunja has errors."


def test_an_install_that_fails_after_forty_minutes():
    """The only time in the log is that of its start, so the page said "Quiet since" then."""
    write("adminweb-async", f"[{utc(NOW - 2400)}] started: apps/audiobookshelf.sh", *["npm notice"] * 50, "[x] the build failed")
    write("memos", error(8000))
    assert answer() == "Installs and updates has 1 error without a time."
    write("adminweb-async", f"[{utc(NOW - 5)}] started: sites/site-deploy.sh", "[+] deploy done")     # now it stands between two times
    assert answer().startswith("Quiet since")
    A._LOGS_SEEN.clear()                                    # the same for a panel that was started again
    assert answer().startswith("Quiet since")


def test_errors_before_the_time_you_look_at_dont_count():
    """A line without a time that stands before one from last week is older than that."""
    write("memos", "ERROR: no room", info(6 * 86400), info(60))
    assert answer() == "Nothing went wrong." and answer("/logs?h=168") == "Memos has 1 error without a time."


def test_what_was_only_read_in_part_is_no_all_clear(monkeypatch):
    monkeypatch.setattr(A, "LOG_TAIL", 4096)
    write("memos", error(7200), *(info(7000 - i * 7) for i in range(1000)))
    text = page("/logs")
    assert answer() == "No error in what was read." and "Of Memos only the end was read, back to <span class=sh>" in text and "Nothing went wrong" not in text
    assert "none read" in re.search(r'id="lg-memos".*?</li>', text, re.S)[0]
    write("vikunja", error(3600))                           # later than the oldest line that was read of Memos: something may stand between
    write("kavita", *(info(3000 - i) for i in range(500)))
    assert answer().startswith("Quiet since ") and answer().endswith(", in what was read.") and "Of Kavita and Memos only the end was read." in page("/logs")


def test_logs_there_was_no_time_for_are_named(monkeypatch):
    for name in ("memos", "vikunja"):
        write(name, *[error(60)] * 5)
    monkeypatch.setattr(A, "LOG_LOOK_S", -1)
    text = page("/logs")
    assert answer() == "Not read yet." and "There was no time for Memos and Vikunja." in re.sub("Vikunja and Memos", "Memos and Vikunja", text) and "Nobody wrote anything" not in text and "data-rest=2" in text
    monkeypatch.setattr(A, "LOG_LOOK_S", 20)
    page("/logs")
    monkeypatch.setattr(A, "LOG_LOOK_S", -1)                # these two are known now, a third one isn't
    write("kavita", error(20))
    assert answer() == "2 logs have errors." and "There was no time for Kavita." in page("/logs")


@pytest.mark.skipif(os.geteuid() == 0, reason="root can read everything")
def test_a_log_that_cannot_be_read_is_named():
    f = write("memos", error(60))
    f.chmod(0)
    try:
        assert answer() == "Not read." and "Memos can't be read." in page("/logs")
        write("vikunja", info(60))
        assert answer() == "No error in what was read." and "Memos can't be read." in page("/logs")
    finally:
        f.chmod(0o600)
        f.unlink()


def test_what_is_started_from_the_panel_says_when(monkeypatch, tmp_path):
    """The scripts write no times, so the panel writes one before them."""
    monkeypatch.setattr(A, "SCRIPTS", str(tmp_path))
    (tmp_path / "x.sh").write_text("echo '[x] it did not work'\n")
    assert A.run_script_detached_argv("x.sh", ["secret-argument"], "x.log")[0]
    for _ in range(200):
        text = (LOGS / "adminweb-async.log").read_text()
        if "[x]" in text:
            break
        time.sleep(0.05)
    assert re.fullmatch(r"\[\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ\] started: x\.sh\n\[x\] it did not work\n", text)
    assert answer() == "Installs and updates has errors." and "shortly after" in page("/logs")


def test_red_means_now():
    """What is over gets a quieter mark, with its time, so that it doesn't contradict "Quiet since"."""
    write("memos", error(5 * 3600))
    write("vikunja", error(120))
    state = dict(re.findall(r'id="lg-(\w+)"[^>]*? data-b=(\w+)', page("/logs")))
    assert state == {"memos": "over", "vikunja": "down"}
    text = page("/logs")
    assert text.count('class="chip bad"') == 1 and re.search(r"<li data-s=no>.*?Memos", text) and re.search(r"<li data-s=down>.*?Vikunja", text)


def test_an_error_without_a_time_is_said_so():
    write("memos", info(7200), "panic: runtime error", ago=7190)
    assert "shortly after <span class=sh><time" in page("/logs")
    write("memos", "goodbye")                               # the log was written two hours later, so nobody knows any more
    A._LOGS_SEEN.clear()
    assert answer() == "Memos has 1 error without a time."


def test_ends_that_stand_together_are_one_sign_with_words():
    write("memos", *(f"[{utc(NOW - 6000 + i * 120)}] supervise:memos exited rc=1 after 2s (rapid fail #{i}) — retry in 5s" for i in range(20)), f"[{utc(NOW - 30000)}] x")
    signs = re.findall(r'<a class=rs [^>]*aria-label="([^"]+)"', page("/logs"))
    assert signs == ["Memos ended 20 times and was started again"]


# ── the strips ───────────────────────────────────────────────────────────────
def test_lines_stand_in_the_bar_of_their_time():
    write("memos", info(5 * 3600), info(5 * 3600 - 1), error(100), "[" + utc(NOW - 90) + "] supervise:memos exited rc=1 after 2s (rapid fail #1) — retry in 5s", ago=80)
    step, bars = 900, strip("memos")
    end = (int(time.time()) // step + 1) * step
    at = lambda ago: 95 - (end - 1 - (NOW - ago)) // step  # noqa: E731
    assert bars[at(5 * 3600)][0] >= 1 and sum(b[0] for b in bars.values()) == 4
    assert sum(b[2] for b in bars.values()) == 2 and bars[at(90)][3] == 1


def test_lines_without_a_time_are_not_guessed_into_a_bar():
    """Between two lines of the same five minutes they are certain; otherwise the row says that they have no time."""
    base = NOW // 300 * 300 - 3600
    stamp = lambda t: utc(t) + " INFO x"  # noqa: E731
    write("memos", stamp(base), "goroutine 1 [running]:", stamp(base + 200), "PHP Fatal error:  no time", stamp(base + 1800))
    os.utime(LOGS / "memos.log", (base + 1900, base + 1900))
    bars = strip("memos", "/logs?h=6")
    assert sorted(b[0] for b in bars.values()) == [1, 3] and sum(b[2] for b in bars.values()) == 0
    assert "1 error without a time" in page("/logs")
    write("vikunja", stamp(base), "one", "two")             # at the end of the file its last change says when
    os.utime(LOGS / "vikunja.log", (base + 100, base + 100))
    assert [b[0] for b in strip("vikunja").values()] == [3]
    os.utime(LOGS / "vikunja.log", (base + 1900, base + 1900))
    assert [b[0] for b in strip("vikunja").values()] == [1]


def test_a_time_to_come_is_not_the_lines_own():
    write("memos", info(100), utc(NOW + 90000) + " INFO the certificate ends then")
    assert "This line has no time of its own" in page("/logs/memos") and answer() == "Nothing went wrong."


def test_a_log_that_goes_on_is_read_on_from_there(monkeypatch):
    f = write("memos", info(600), info(500))
    page("/logs")
    size = f.stat().st_size
    read = []
    real = A._log_lines_of
    monkeypatch.setattr(A, "_log_lines_of", lambda raw, start, *a: read.append(start) or real(raw, start, *a))
    with open(f, "a") as h:
        h.write(error(20) + "\n" + "half a li")
    with A._LOGS_LOCK:
        seen = A._log_scan(str(f), os.stat(f))
    assert read == [size] and sum(b[0] for b in seen["slots"].values()) == 3 and seen["end"] < f.stat().st_size
    f.write_text(info(10) + "\n")                           # begun again from nothing
    with A._LOGS_LOCK:
        assert sum(b[0] for b in A._log_scan(str(f), os.stat(f))["slots"].values()) == 1


def test_what_was_not_read_is_said(monkeypatch):
    monkeypatch.setattr(A, "LOG_TAIL", 4096)
    write("memos", *(info(20 * 3600 - i * 60) for i in range(1000)))
    assert "class=unread" in page("/logs")
    monkeypatch.setattr(A, "LOG_LOOK_S", -1)                # no time at all
    A._LOGS_SEEN.clear()
    text = page("/logs")
    assert 'data-rest=1' in text and "1 log not read yet" in text and answer() == "Not read yet."


# ── the list ─────────────────────────────────────────────────────────────────
def test_the_lines_of_all_logs_newest_first():
    write("memos", info(300, "a"), "  a line without a time", info(100, "c"))
    write("vikunja", info(200, "b"), error(50, "d"))
    write("boot", "no time at all")
    assert [x[2] for x in shown("/logs")] == ["error: d", "c", "b", "a line without a time", "a"]
    text = page("/logs")
    assert "Start of the phone: no line says when it was written" in text and "This line has no time of its own" in text
    assert [x[2] for x in shown("/logs/boot")] == ["no time at all"]


def test_filters_by_log_level_text_and_time():
    write("memos", info(7200, "old one"), error(3000, "bad one"), f"{utc(NOW - 2000)} WARN odd one", info(100, "new one"))
    write("vikunja", error(2500, "other one"))
    assert [x[2] for x in shown("/logs/memos")] == ["new one", "warning: odd one", "error: bad one", "old one"]
    assert [x[2] for x in shown("/logs?level=bad")] == ["error: other one", "error: bad one"]
    assert [x[2] for x in shown("/logs/memos?level=warn")] == ["warning: odd one", "error: bad one"]
    assert [x[2] for x in shown("/logs?q=BAD")] == ["error: bad one"] == [x[2] for x in shown("/logs/memos?grep=bad")]
    assert [x[2] for x in shown(f"/logs?from={NOW - 3100}&to={NOW - 2400}")] == ["error: other one", "error: bad one"]
    r = signed_in().get("/logs?s=memos&q=x&level=bad")      # the form without the script
    assert r.status_code == 302 and r.headers["Location"] == "/logs/memos?q=x&level=bad"


def test_twenty_to_two_thousand_lines():
    write("memos", *(info(9000 - i, "word " + "abcdefghij"[i % 10] * (i % 7 + 1)) for i in range(2500)))
    assert len(shown("/logs/memos?n=5")) == 20 and len(shown("/logs/memos?n=300")) == 300 and len(shown("/logs/memos?n=99999")) == 2000
    assert "Show older lines" in page("/logs/memos")
    plain = page("/logs/memos?plain=1&n=30")
    assert plain.count(" INFO word ") == 30 and "2500 lines" in plain


def test_the_same_line_again_is_one_with_a_number():
    write("memos", *(info(1000 - i, f"sync {i} done") for i in range(30)), info(5, "other"))
    assert [x[2] for x in shown("/logs/memos")] == ["other", "sync 29 done"] and "30 times since" in page("/logs/memos")


def test_a_line_opens_with_its_neighbours():
    write("memos", *(info(1000 - i * 10, f"line {i}") for i in range(40)))
    at = next(i for i, _, t in shown("/logs/memos?q=line+20") if t == "line 20")
    html = signed_in().get(f"/logs/memos?part=around&at={at}").text
    lines = re.findall(r"<li([^>]*)>(.*?)</li>", html)
    assert [t.split()[-1] for _, t in lines] == [str(i) for i in range(13, 28)] and [t.split()[-1] for a, t in lines if "class=it" in a] == ["20"]
    assert "class=it" in page(f"/logs/memos?at={at}")       # and without the script
    c, off = signed_in(), int(at.split(":")[1])
    for bad in (f"memos:{off + 1}", "memos:99999999", "nothing:0", "../x:0", "memos:-1", "memos:x", "x"):
        assert c.get("/logs", query_string={"part": "around", "at": bad}).status_code == 404


def test_a_part_of_a_long_log_is_found_without_reading_it_all(monkeypatch):
    """50 MB are searched in some looks, because a log is in order."""
    f = LOGS / "matrix.log"
    step, n = 3, 600000
    with open(f, "w") as h:
        h.writelines(f"{utc(NOW - (n - i) * step)} INFO number {i} {'x' * 60}\n" for i in range(n))
    os.utime(f, (NOW, NOW))
    assert f.stat().st_size > 50 << 20
    at = NOW - n * step // 2
    with Work() as one:
        got = [x[2] for x in shown(f"/logs/matrix?from={at}&to={at + 30}")]
    assert len(got) == 1 and got[0].startswith("number 300009 ") and one.read < 3 and one.times < 15
    with Work() as search:
        assert "were looked through" in page("/logs/matrix?q=nowhere-to-be-found")
    assert search.read < 10 and search.times < 60


# ── strangers write logs ─────────────────────────────────────────────────────
def test_lines_are_text_shortened_and_masked(monkeypatch):
    monkeypatch.setattr(A, "_secret_values", lambda: ["hunter2secret"])
    write("memos", error(100, "<script>alert(1)</script> hunter2secret " + "y" * 5000), f"{utc(NOW - 90)} INFO SOME_TOKEN=", "abcdef123456 behind it", f"{utc(NOW - 80)} INFO Authorization: Bearer abcdefghijkl", "\x1b[31mred\x1b[0m " + "z" * 100000)
    for path in ("/logs", "/logs/memos", "/logs/memos?plain=1", "/logs/memos?part=around&at=memos:0"):
        text = signed_in().get(path).text
        assert "<script>alert" not in text and "&lt;script&gt;alert" in text and "\x1b" not in text, path
        assert "hunter2" not in text and "abcdef123456" not in text and "abcdefghijkl" not in text, path
        if "plain" not in path:
            assert "y" * 5000 not in text and "z" * 9000 not in text


@pytest.mark.parametrize("where", [390, 3990, 8180])
def test_a_secret_at_the_place_where_a_line_is_cut(monkeypatch, where):
    """Cut first and masked then, its first letters could be read."""
    secret = "Zq7!pine-Apple_42-Kiwi"
    monkeypatch.setattr(A, "_secret_values", lambda: [secret])
    head = f"{utc(NOW - 9)} ERROR "
    write("memos", head + ("lorem " * 2000)[:where - len(head)] + secret + " after")
    for path in ("/logs", "/logs/memos", "/logs/memos?plain=1", "/logs?part=around&at=memos:0", "/logs/memos?q=lorem"):
        assert "Zq7" not in signed_in().get(path).text, path


def test_a_long_word_costs_no_time():
    """A stranger can ask for an address of any length. The masking took the square of a word's length: 19 s for 16,000 letters."""
    began = time.process_time()
    assert A.redact_secrets("GET /" + "z" * 400000) == "GET /" + "z" * 400000
    write("memos", error(50, "GET /" + "Aa1_" * 100000), "PASSWORD" * 5000, "a=" * 5000, "msg=\"" * 1500, " (A" * 3000, "[" * 9000)
    for path in ("/logs", "/logs/memos", "/logs/memos?q=GET", "/logs/memos?plain=1", "/logs/memos?part=around&at=memos:0"):
        assert signed_in().get(path).status_code == 200
    assert time.process_time() - began < 5


@pytest.mark.parametrize("line, shown_as", [
    ("API_TOKEN§=abc", "API_TOKEN§=***"), ("my_password§: abc next", "my_password§: *** next"), ("x-api-key§ = abc", "x-api-key§ = ***"), ("TOKEN_COUNT§=5", "TOKEN_COUNT§=5"),
    ("SECRET_TOKEN§=a SECRET§=b", "SECRET_TOKEN§=*** SECRET§=***"), ("no tokens here", "no tokens here")])
def test_the_masking_hides_these(line, shown_as):       # the § keeps tools/leak-scan.sh from taking the examples for real ones
    assert A.redact_secrets(line.replace("§", ""), []) == shown_as.replace("§", "").replace("***", "***REDACTED***")


def test_control_characters_change_nothing_around_them():
    """Not the direction of the text, not the line, not the terminal of somebody who copies it."""
    write("memos", error(100, "a\x07b\x00c \u202egnp.exe\u202c \x9b31m \x1b[2J\x1b]0;title\x07 end"), error(90, "one\rtwo"))
    for path in ("/logs", "/logs/memos", "/logs/memos?plain=1", "/logs/memos?part=around&at=memos:0"):
        text = signed_in().get(path).text
        assert not re.search("[\x00-\x08\x0b-\x1f\x7f-\x9f\u202a-\u202e]", text) and "gnp.exe" in text and "one two" in text, path


def test_what_json_hides_is_masked_too(monkeypatch):
    """In a JSON line a quote or a control character stands as an escape. The line was masked first and unpacked then."""
    monkeypatch.setattr(A, "_secret_values", lambda: ['Kiwi"42/pine'])
    said = json.dumps({"ts": NOW - 60, "level": "error", "logger": "x", "msg": 'sent Kiwi"42/pine \u202egnp\x1b[31m\x9b'})
    assert "\\u001b" in said and 'Kiwi\\"42' in said
    write("caddy", said)
    for path in ("/logs", "/logs/caddy", "/logs/caddy?q=sent", "/logs/caddy?level=bad"):
        text = html.unescape(signed_in().get(path).text)
        assert "gnp" in text and 'Kiwi"42' not in text, path
        assert not (odd := re.findall("[\x00-\x08\x0b-\x1f\x7f-\x9f\u202a-\u202e]", text)), (path, odd)


def test_four_at_once_on_fifty_megabytes():
    """The panel has four threads. While all of them look at a long log, somebody else must still get an answer soon."""
    f = LOGS / "matrix.log"
    line = f" INFO GET /_matrix/client/v3/sync {'x' * 90}\n"
    with open(f, "w") as h:
        h.writelines(utc(NOW - (400000 - i)) + line for i in range(400000))
    assert f.stat().st_size > 50 << 20
    slow, waited = [], []

    def look(path):
        c = A.app.test_client()
        c.set_cookie("session", signed_in().get_cookie("session").value)
        began = time.monotonic()
        assert c.get(path).status_code == 200
        slow.append(time.monotonic() - began)
    some = [threading.Thread(target=look, args=(p,)) for p in ("/logs", "/logs/matrix?q=nowhere", "/logs/matrix?level=bad", f"/logs?from={NOW - 200000}&to={NOW - 199000}")]
    for t in some:
        t.start()
    while any(t.is_alive() for t in some):
        began = time.monotonic()
        A.app.test_client().get("/login")
        waited.append(time.monotonic() - began)
    for t in some:
        t.join()
    assert len(slow) == 4 and max(slow) < 20 and max(waited) < 2


def test_a_search_doesnt_tell_what_is_masked(monkeypatch):
    monkeypatch.setattr(A, "_secret_values", lambda: ["hunter2secret"])
    write("memos", info(100, "the key is hunter2secret"))
    assert shown("/logs/memos?q=hunter2") == [] and len(shown("/logs/memos?q=the+key")) == 1


def test_strange_names_are_refused():
    write("memos", info(1))
    (LOGS / "<img src=x>.log").write_text("x\n")
    (LOGS / "sites-access-2026-12-01T00-00-00.000.log").write_text("x\n")
    c = signed_in()
    for name in ("..", "a b", "%2e%2e%2fenv", "a%00", ".hidden", "a..b", "x%0a", "<b>", "%3Cimg%20src=x%3E"):
        assert c.get("/logs/" + name).status_code in (400, 404), name
        assert c.get("/logs/" + name + "?plain=1").status_code in (400, 404), name
    assert c.get("/logs/nothing-here").status_code == 404 and c.get("/logs?s=a/b").status_code == 400
    text = page("/logs")
    assert "<img" not in text and "&lt;img src=x&gt;" in text and c.get("/logs/sites-access-2026-12-01T00-00-00.000").status_code == 200


def test_only_for_the_owner():
    write("memos", info(1, "private"))
    for path in ("/logs", "/logs/memos", "/logs?part=1", "/logs?part=around&at=memos:0", "/logs/memos?plain=1"):
        r = A.app.test_client().get(path)
        assert r.status_code == 302 and "/login" in r.headers["Location"] and "private" not in r.text


def test_strange_wishes_break_nothing():
    write("memos", info(100), "\x00\xff" * 50, "{", '{"request": 5, "msg": ["x"]}', '{"ts":99999999999}', "[" * 3000)
    for q in ("h=5", "h=x", "n=-1", "n=1e9", "from=5&to=1", "from=x", "from=1&to=9999999999999999", "level=../x", "at=:", "q=" + "a" * 5000, "q=%5B%28", "part=zzz", "sig=x&part=1"):
        assert signed_in().get("/logs/memos?" + q).status_code == 200, q


def test_nothing_new_is_told_in_one_word():
    write("memos", info(100))
    sig = re.search(r"id=lg-answer data-s=\w+ data-sig=(\w+)", page("/logs"))[1]
    assert signed_in().get(f"/logs?part=1&sig={sig}").status_code == 204
    write("memos", info(1))
    assert signed_in().get(f"/logs?part=1&sig={sig}").status_code == 200


def test_many_logs_in_a_moment():
    """Thirty logs of 2 MB: the page reads only their ends."""
    block = "".join(f"{utc(NOW - 86400 + i * 4)} INFO request {i} finished {'x' * 60}\n" for i in range(20000))
    for i in range(30):
        (LOGS / f"service-{i}.log").write_text(block)
    with Work() as first:
        page("/logs")
    with Work() as second:
        page("/logs")
    assert first.read < 20 and first.times < 60 and second.read < 10 and second.times < 35


def test_the_own_domain_is_no_secret():
    """create-admin.sh writes the name of the chat server next to the token of the account, in a file of secrets."""
    os.makedirs(A.SECRETS, exist_ok=True)
    path = os.path.join(A.SECRETS, "admin-credentials.env")
    with open(path, "w") as f:
        f.write(f"ADMIN_USER=partha\nADMIN_MXID=@partha:{A.DOMAIN}\nADMIN_TOKEN=syt_abcdef§123456\nSERVER_NAME={A.DOMAIN}\n".replace("§", ""))
    try:
        said = A.redact_secrets(f"GET https://garden.{A.DOMAIN}/ by syt_abcdef§123456".replace("§", ""))
    finally:
        os.unlink(path)
    assert said == f"GET https://garden.{A.DOMAIN}/ by ***REDACTED***"


def test_visits_to_the_chat_stand_with_the_other_visits():
    """caddy-access.log is what strangers asked the chat's address for, not what a service of the owner says."""
    write("caddy-access", json.dumps({"ts": NOW - 60, "level": "error", "status": 502, "request": {"method": "GET", "host": "chat.example.org", "uri": "/x"}}))
    write("memos", info(50))
    assert answer() == "Nothing went wrong." and "Without Visits to the chat: choose one above to see it." in page("/logs")
    assert shown("/logs/caddy-access") == [("caddy-access:0", "bad", "error: GET chat.example.org/x: 502")]


def test_an_empty_log_is_called_empty():
    """A new phone has logs that nobody has written to yet, and rotation leaves empty ones behind."""
    write("sites-access", ago=60)
    text = page("/logs")
    row = re.search(r'id="lg-sites-access".*?</li>', text, re.S)[0]
    assert "nothing is in it" in row and "<b>empty</b>" in row
    assert "last line" not in row and "says no" not in row
    assert "<dt>Last line</dt>" not in text
    write("memos", info(7200), ago=7200)
    assert "<dt>Last line</dt>" in page("/logs")
