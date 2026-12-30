#!/usr/bin/env python3
"""alerts.py: the part of ops/alerts.sh that compares, sends and remembers.

    check              read the facts from stdin, send at most one message, send the heartbeat
    test               send a test message
    send               send the text on stdin
    status [--json]    print the state
    doctor             lines for ops/doctor.sh: ok, warn or fail, a tab, the text
    record NAME [all]  put JSON from stdin into the state (verify-backup.sh, exposure-check.py)

The state is one JSON file, POCKET_HEALTH_FILE. docs/ALERTS.md describes its fields.
It never holds an address or a token of a channel.
"""
import calendar
import contextlib
import fcntl
import json
import os
import re
import shlex
import signal
import subprocess
import sys
import time
import urllib.error
import urllib.request

ENV = os.environ
FILE = ENV.get("POCKET_HEALTH_FILE") or os.path.expanduser("~/.pocket/health/health.json")
SPARE = os.path.join(ENV.get("POCKET_STATE_DIR") or "/nowhere", "health-spare.json")      # on the card, for when the phone's own storage is full
SEND_SECS = 30
DAY = 86400
KINDS = ("power", "battery_low", "battery_hot", "card", "disk", "interrupted", "service", "tunnel", "lost", "smaller", "backup", "restore", "exposed")
LABELS = {"matrix": "chat (Matrix)", "caddy": "the web server (Caddy)", "adminweb": "the admin panel",
          "phone": "the internal storage", "card": "the storage for your data", "system": "the whole system",
          "settings": "the settings and keys", "snappymail": "the webmail", "sites-forms": "messages from site forms"}


def iso(t):
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(t))


def epoch(text):
    try:
        return calendar.timegm(time.strptime(text, "%Y-%m-%dT%H:%M:%SZ"))
    except (TypeError, ValueError):
        return 0


def ago(seconds):
    for size, unit in ((DAY, "day"), (3600, "hour"), (60, "minute")):
        if seconds >= size * (1 if unit == "minute" else 2):
            n = int(seconds // size)
            return f"{n} {unit}{'' if n == 1 else 's'}"
    return "a moment"


def limit(name, default):
    try:
        return float(ENV.get(name) or default)
    except ValueError:
        print(f"alerts: {name} in .env is not a number, using {default}")
        return float(default)


# ── The state file ───────────────────────────────────────────────────────────
@contextlib.contextmanager
def locked():
    lock = None
    try:
        os.makedirs(os.path.dirname(FILE), mode=0o700, exist_ok=True)
        lock = open(FILE + ".lock", "w")
        fcntl.flock(lock, fcntl.LOCK_EX)
    except OSError:                                         # a full storage: better without the lock than without a message
        pass
    try:
        yield
    finally:
        if lock:
            lock.close()


def load():
    found = []
    for path in (FILE, SPARE):
        try:
            with open(path) as f:
                state = json.load(f)
            if isinstance(state, dict):
                found.append(state)
        except (OSError, ValueError):
            pass
    return max(found, key=lambda s: str(s.get("saved", "")), default={})


def save(state):
    state["saved"] = f"{time.time():.3f}"
    for path in (FILE, SPARE):
        tmp = path + ".tmp"
        try:
            with open(os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), "w") as f:
                json.dump(state, f, indent=1, sort_keys=True)
                f.flush()
                os.fsync(f.fileno())
            os.replace(tmp, path)
        except OSError as e:
            error = e
            with contextlib.suppress(OSError):
                os.unlink(tmp)                              # half a file that takes the last room
            continue
        if path == FILE:
            with contextlib.suppress(OSError):
                os.unlink(SPARE)
        return
    raise error


def may_send_unsaved():
    """Nothing can be written, so nobody will know in the next round what was sent. Then a message goes out every six hours, not
    every 15 minutes. The time of the last one is kept as the date of the state file, which needs no room: 1e9 seconds
    too early, so that it can't be mistaken for a real one."""
    now = time.time()
    try:
        date = os.stat(FILE).st_mtime
        if date < 1.2e9 and 0 <= now - (date + 1e9) < 6 * 3600:
            return False
        os.utime(FILE, (now, now - 1e9))
        return True
    except OSError:
        return now % (6 * 3600) < 960


# ── What is wrong? ───────────────────────────────────────────────────────────
# Each check yields (id, answer, value). The id is "kind" or "kind:name". The answer is
# True (wrong), False (fine), None (can't tell now: leave it as it was) or "maybe" (wrong
# only if the next round says so too). The value goes into the text.
def past(value, at, back, was):
    """A problem starts at the limit and ends `back` before it, so it doesn't flutter."""
    return value >= at or (was and value > at - back)


def check_phone(facts, was, phone):
    try:
        b = json.loads(facts["battery"][0][0])
        b = b if isinstance(b, dict) else {}
    except (IndexError, KeyError, ValueError):
        b = {}
    level, heat = b.get("percentage"), b.get("temperature")
    plugged = None if not isinstance(b.get("plugged"), str) else b["plugged"] != "UNPLUGGED"
    level, heat = (v if isinstance(v, (int, float)) else None for v in (level, heat))
    phone.update(battery=level, plugged=plugged, temperature=heat, disks={})
    low, hot = limit("ALERT_BATTERY_LOW", 20), limit("ALERT_BATTERY_HOT", 45)
    yield "power", None if plugged is None else not plugged, level
    yield "battery_low", None if level is None else past(-level, -low, 10, "battery_low" in was), level
    yield "battery_hot", None if heat is None else past(heat, hot, 3, "battery_hot" in was), heat

    full, seen = limit("ALERT_DISK_FULL", 90), set()
    for name, path in facts.get("disk", []):
        try:
            st, dev = os.statvfs(path), os.stat(path).st_dev
        except OSError:
            if name == "card":
                yield "card", True, None
                yield "disk:card", None, None
            continue
        if name == "card":
            yield "card", "unwritable" in facts, "another" if ["another"] in facts.get("unwritable", []) else "unwritable"
        if dev in seen or not st.f_blocks:
            continue
        seen.add(dev)
        used, free = round(100 * (1 - st.f_bavail / st.f_blocks), 1), round(st.f_bavail * st.f_frsize / 1e9, 1)
        phone["disks"][name] = {"used": used, "free_gb": free}
        yield f"disk:{name}", past(used, full, 2, f"disk:{name}" in was), f"{used:.0f} % used, {free} GB free"


def check_services(facts, services):
    answer = {"running": False, "stopped": None, "silent": "maybe"}
    for name, state in facts.get("service", []):
        services[name] = state.removesuffix("-told")
        yield f"service:{name}", answer.get(state, True), state


def check_tunnel(facts):
    for (state,) in facts.get("tunnel", []):
        connected = state.isdigit() and int(state) > 0
        yield "tunnel", None if state == "stopped" else "maybe" if state == "unknown" else not connected, state


def made(path):
    found = re.search(r"-(\d{4}-\d\d-\d\dT\d\d)-(\d\d)Z\.tar", os.path.basename(path))
    return f"{found[1]}:{found[2]}:00Z" if found else None


def check_backups(facts, state, now):
    days = {"weekly": 8, "monthly": 32}.get(ENV.get("BACKUP_DB_CADENCE") or "daily", 2)
    if ENV.get("ENABLE_BACKUP_DAEMON") != "true":
        days = 8
    days = limit("ALERT_BACKUP_DAYS", days)
    before, state["backups"] = state.get("backups", {}), {}
    for name, path, *inside in facts.get("backup", []):
        last = made(path)
        if inside:                                      # yes, no and why, none: see lib/backup.sh. Empty: nobody has looked
            holds, why, good = (*inside, "", "")[:3]
            yield f"lost:{name}", {"no": True, "gone": True, "": None}.get(holds, False), why + (f". Kept: the backup of {made(good)[:10]}" if made(good) else ". No older backup has it")
            # Only a guess, see "much smaller" in ops/backup-apps.sh. It ends when the database is as large again, or the owner deletes what was kept for it.
            yield f"smaller:{name}", None if holds in ("no", "gone") else bool(made(good)), (made(good) or "")[:10]
        # Without any backup the time runs from the first round that missed it.
        since = last or before.get(name, {}).get("missing_since") or iso(now)
        state["backups"][name] = {"file": os.path.basename(path), "time": last} if last else {"missing_since": since}
        age = now - epoch(since)
        late = age > DAY * (35 if name == "system" else days)
        # A hard panic has stopped the scheduled backups as well.
        yield f"backup:{name}", None if facts["panic"][0][0] == "hard" or inside[:1] == ["gone"] else late, last


# The last test of a backup failed, and the next one could not say whether the newer backup is good.
NOT_TESTED = {"no space": "there is not enough free space to unpack it", "missing": "there is none",
              "checksum only": "it is encrypted, so only its checksum was compared. Once with your private key: bash scripts/ops/verify-backup.sh --key=FILE"}


def check_results(state, lost, was):
    for name, item in state.get("restore_test", {}).get("items", {}).items():
        # If the app's data is not even in it, one message is enough.
        pid, result = f"restore:{name}", item.get("result")
        if name in lost:
            item["lost"] = item.get("checked")              # so this test is no news when there is data again
        old = item.get("lost", 0) == item.get("checked")
        yield pid, None if name in lost or old else result == "failed" or (result != "proven" and pid in was), None if result == "failed" else NOT_TESTED.get(result, "it was not tested")
    for host, item in state.get("exposure", {}).get("addresses", {}).items():
        yield f"exposed:{host}", {"open": True, "no answer": None}.get(item.get("result"), False), None


# ── What to say ──────────────────────────────────────────────────────────────
def names_of(problems):
    return ", ".join(LABELS.get(p["name"], p["name"]) for p in problems)


def start_text(kind, problems):
    who, value = names_of(problems), problems[0].get("value")
    if kind == "power":
        return "The phone is not charging: it was unplugged, or the power is out." + (f" Battery: {value:.0f} %." if value is not None else "")
    if kind == "battery_low":
        return f"The battery is at {value:.0f} %. When it is empty, the phone switches off."
    if kind == "battery_hot":
        return f"The battery is hot: {value:.0f} °C. Give the phone air and shade, and unplug it for a while."
    if kind == "card":
        if value == "unwritable":
            return "The storage for your data (DATA_DIR) can't be written: it is full, read-only or broken. A service that stops can't be started again."
        if value == "another":
            return ("The folder for your data (DATA_DIR) is empty. Was it emptied or renamed, or is it another card? What runs goes on running, but nothing is started "
                    "and nothing is saved until the old folder is back. More: bash scripts/ops/doctor.sh")
        return "The storage for your data (DATA_DIR) is gone. Is the memory card loose or broken? Backups and logs are there too."
    if kind == "interrupted":
        return "A restore was cut off in the middle, so nothing starts. Run it again: bash scripts/ops/restore.sh"
    if kind == "disk":
        return "Storage is nearly full: " + "; ".join(f"{names_of([p])}, {p['value']}" for p in problems) + "."
    if kind == "service":
        texts = []
        for state, text in (("crashing", "Starts and crashes again and again"), ("silent", "Runs, but doesn't answer"), ("down", "Doesn't run")):
            some = [p for p in problems if p["value"] == state]
            if some:
                texts.append(f"{text}: {names_of(some)}.")
        return " ".join(texts)
    if kind == "tunnel":
        return "The tunnel to Cloudflare is not connected. Your addresses can't be reached from outside."
    if kind == "backup":
        some, none = [p for p in problems if p["value"]], [p for p in problems if not p["value"]]
        text = f"No new backup for too long: {who}. "
        if not some:
            return text + "There is none yet."
        old = min(some, key=lambda p: p["value"])
        day = time.strftime("%Y-%m-%d", time.localtime(epoch(old["value"])))
        return (text + (f"The last one is from {day}." if len(problems) == 1 else f"The oldest is that of {names_of([old])}, from {day}.")
                + (f" There is none yet of {names_of(none)}." if none else ""))
    if kind == "lost":
        return ("An app has lost its data: " + "; ".join(f"{names_of([p])} ({p['value']})" for p in problems)
                + ". Before you start or update the app: docs/BACKUPS.md, \"When an app has lost its data\".")
    if kind == "smaller":
        return ("The database of an app is less than half as large as before: " + "; ".join(f"{names_of([p])} (kept: the backup of {p['value']})" for p in problems)
                + ". Look into the app. If your data is missing: docs/BACKUPS.md, \"When an app has lost its data\". If all is well, delete the backup that is kept, on the page Backups.")
    if kind == "restore":
        failed, open_ = ([p for p in problems if bool(p.get("value")) == later] for later in (False, True))
        return " ".join(([f"The last test of a backup failed: {names_of(failed)}. For the reason: bash scripts/ops/verify-backup.sh"] if failed else [])
                        + [f"A backup of {names_of([p])} failed the test, and nobody knows whether the newest one is good: {p['value']}." for p in open_])
    return f"Open to everybody on the internet, without a sign-in: {who}."


def end_text(kind, problems, now):
    who, value = names_of(problems), problems[0].get("value")
    lasted = ago(max(now - epoch(p["since"]) for p in problems))
    level = f" Battery: {value:.0f} %." if kind.startswith(("power", "battery_low")) and value is not None else ""
    return {
        "power": f"The phone is charging again, after {lasted}.{level}",
        "battery_low": f"The battery is no longer low.{level}",
        "battery_hot": f"The battery has cooled down, after {lasted}.",
        "card": f"The storage for your data works again, after {lasted}.",
        "interrupted": "The restore that was cut off is done.",
        "disk": f"There is enough free storage again: {who}.",
        "service": f"Works again: {who}. It was broken for {lasted}.",
        "tunnel": f"The tunnel to Cloudflare is connected again, after {lasted}.",
        "backup": f"There is a new backup again: {who}.",
        "lost": f"There is data again: {who}. If the app looks empty, it began anew, and what you had is in the older backup, which is kept.",
        "smaller": f"The database is no longer much smaller than before, or the backup that was kept for it was deleted: {who}.",
        "restore": f"The test of the backup passed again: {who}.",
        "exposed": f"No longer open to everybody: {who}.",
    }[kind]


def by_kind(problems):
    for kind in KINDS:
        some = [p for p in problems if p["kind"] == kind]
        if some:
            yield kind, some


# ── Sending ──────────────────────────────────────────────────────────────────
def command(still_wrong):
    """POCKET_ALERT_CMD, made for crash loops up to v1.1, so that it can carry any text."""
    cmd = (ENV.get("POCKET_ALERT_CMD") or "").strip()
    if "POCKET_ALERT_TEXT" in cmd:
        return cmd
    # What setup.sh and .env.example wrote for ntfy: "service $POCKET_ALERT_SERVICE crash-looping ...".
    cmd = re.sub(r'-d "[^"\\]*\$\{?POCKET_ALERT_SERVICE\b[^"\\]*"', lambda _: '-d "$POCKET_ALERT_TEXT"', cmd)
    cmd = cmd.replace('"Title: pocket-homeserver DEGRADED"', '"Title: pocket-homeserver"')
    # A healthchecks.io address can't carry text: /fail means wrong, without it means fine.
    if "POCKET_ALERT" not in cmd and not still_wrong:
        cmd = re.sub(r"/fail(['\"]?)$", r"\1", cmd)
    return cmd


def is_ping():
    cmd = ENV.get("POCKET_ALERT_CMD") or ""
    return "POCKET_ALERT" not in cmd and bool(re.search(r"/fail['\"]?\s*$", cmd))


def without_address(text, cmd):
    """Topics and ping addresses are secrets: whoever knows one can read or fake messages."""
    text = re.sub(r"\w+://\S+", "<address>", text)
    with contextlib.suppress(ValueError):
        for word in shlex.split(cmd):
            if "/" in word and " " not in word and not os.path.exists(word):
                text = text.replace(word, "<address>")
    return text


def send(text, still_wrong=True):
    """Return "" if the command reported success, else the reason."""
    cmd = command(still_wrong)
    text = text.replace("\0", "")
    if text.startswith("@"):
        text = " " + text                               # curl -d @name would send the file of that name
    if not cmd:
        return "no channel is set: POCKET_ALERT_CMD in .env is empty"
    env = {**ENV, "POCKET_ALERT_TEXT": text, "POCKET_ALERT_SERVICE": text, "POCKET_ALERT_RC": "0", "POCKET_ALERT_FAILS": "0"}
    p = subprocess.Popen(["sh", "-c", cmd], env=env, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                         stderr=subprocess.STDOUT, start_new_session=True)
    try:
        out = p.communicate(timeout=SEND_SECS)[0].decode("utf-8", "replace").strip()
    except subprocess.TimeoutExpired:
        with contextlib.suppress(OSError):
            os.killpg(p.pid, signal.SIGKILL)
        p.wait()
        return f"the alert command didn't finish within {SEND_SECS} seconds"
    if p.returncode == 0:
        return ""
    last = without_address(out.splitlines()[-1], cmd)[:200] if out else "it printed no reason"
    return f"the alert command failed with exit code {p.returncode}: {last}"


def heartbeat():
    """Nobody else may know the address: it is on no command line, and errors become a code."""
    url = (ENV.get("HEARTBEAT_URL") or "").strip()
    try:
        if not url.lower().startswith(("https://", "http://")):
            return "HEARTBEAT_URL is not an http(s) address"
        with urllib.request.urlopen(urllib.request.Request(url, headers={"User-Agent": "pocket-homeserver"}), timeout=10):
            return ""
    except urllib.error.HTTPError as e:
        return f"the address answered with an error ({e.code})"
    except Exception:
        return "the address can't be reached"


# ── Commands ─────────────────────────────────────────────────────────────────
def read_facts():
    facts = {}
    for line in sys.stdin:
        name, *fields = line.rstrip("\n").split("\t")
        facts.setdefault(name, []).append(fields)
    return facts


def compare(state, facts, now, alerts):
    """Bring state["problems"] and state["ended"] up to date. An ended one is "waiting" until
    the message about its end is out."""
    old = {p["id"]: p for p in state.get("problems", [])}
    was, ended, problems = set(old), state.get("ended", []), []
    muted = set((ENV.get("ALERT_SKIP") or "").replace(",", " ").split())
    state["phone"], state["services"], state["tunnel"] = {}, {}, "unknown"
    checks = [*check_phone(facts, was, state["phone"])]
    known = "service" in facts                          # not without the card or during a restore
    if known:
        checks += [*check_services(facts, state["services"]), *check_tunnel(facts), *check_backups(facts, state, now)]
        state["tunnel"] = facts["tunnel"][0][0]
    for (answer,) in facts.get("interrupted", []):
        checks.append(("interrupted", answer == "yes", None))
    checks += check_results(state, {pid[5:] for pid, wrong, _ in checks if wrong and pid.startswith("lost:")}, was)
    suspects, state["suspects"] = set(state.get("suspects", [])), []
    for pid, wrong, value in checks:
        p = old.pop(pid, None)
        if wrong == "maybe":
            if pid not in was:
                state["suspects"].append(pid)
            wrong = pid in was or pid in suspects
        if wrong is None:
            if p:
                problems.append(p)
        elif wrong:
            back = next((e for e in ended if e["id"] == pid and e.get("waiting")), None)
            if back:                                    # nobody has heard that it was over
                ended.remove(back)
                p = {k: v for k, v in back.items() if k not in ("over", "waiting")}
            kind, _, name = pid.partition(":")
            p = p or {"id": pid, "kind": kind, "name": name, "since": iso(now), "told": value == "crashing-told"}
            p["value"] = value.removesuffix("-told") if isinstance(value, str) else value
            problems.append({**p, "text": start_text(kind, [p])})
        elif p:
            ended.append({**p, "over": iso(now), "value": value, **({"waiting": True} if alerts and p["kind"] not in muted else {})})
    if not known:
        problems += [p for p in old.values() if p["kind"] in ("service", "tunnel", "backup", "lost", "smaller", "interrupted")]
    # The rest of `old` belongs to apps and addresses that are not there any more.
    for p in problems:
        p["muted"] = p["kind"] in muted
    state["healthy"] = known and not facts["panic"][0][0] and not any(p["kind"] in ("service", "tunnel") for p in problems)
    state["problems"], state["ended"] = problems, ended[-50:]


def check():
    now, facts = int(time.time()), read_facts()
    alerts = ENV.get("ENABLE_ALERTS") == "true"
    with locked():
        state = load()
        compare(state, facts, now, alerts)
        new = [p for p in state["problems"] if alerts and not p["told"] and not p["muted"]]
        over = [p for p in state["ended"] if p.get("waiting")]
        if not alerts:
            for p in over:
                del p["waiting"]
            over = []
        state.update(version=1, checked=iso(now), panic=facts["panic"][0][0], alerts_on=alerts)
        # Before sending: if this can't be written, every round would send the same again.
        saved = True
        try:
            save(state)
        except OSError as e:
            saved = False
            print(f"alerts: the state can't be saved: {e.strerror}")
        if (new or over) and (saved or may_send_unsaved()):
            lines = [start_text(k, ps) for k, ps in by_kind(new)] + [end_text(k, ps, now) for k, ps in by_kind(over)]
            error = send("\n".join(lines), still_wrong=any(not p["muted"] for p in state["problems"]))
            state["message"] = {"time": iso(now), "sent": not error, "error": error}
            if not error:
                for p in new:
                    p["told"] = True
                for p in over:
                    del p["waiting"]
            print(f"alerts: {len(new)} new, {len(over)} over, " + (f"NOT sent: {error}" if error else "sent"))
        if ENV.get("HEARTBEAT_URL"):
            error = heartbeat() if state["healthy"] else "not everything runs"
            beat = state.setdefault("heartbeat", {})
            beat.update(sent=not error, error=error, **({} if error else {"last": iso(now)}))
            if error:
                print(f"alerts: heartbeat not sent: {error}")
        else:
            state.pop("heartbeat", None)
        with contextlib.suppress(OSError):
            save(state)


def last_round(state):
    age = time.time() - epoch(state.get("checked"))
    if age < 3600:
        return ""
    wanted = ENV.get("ENABLE_ALERTS") == "true" or ENV.get("HEARTBEAT_URL") or ENV.get("ENABLE_ASSISTANT") == "true"
    return ("the checks don't run. They need the watchdog: install the Termux:API app, open it once, then run\n"
            "  bash scripts/steps/75-install-boot.sh") if wanted else \
        "alerts are off. To turn them on, set ENABLE_ALERTS=true in .env"


def test():
    error = send("This is a test. Alerts from pocket-homeserver reach you.")
    if not error and is_ping():
        error = send("", still_wrong=False)
    if error:
        print(f"NOT sent: {error}")
    elif is_ping():
        print("Sent: first 'something is wrong', then 'fine again', to your ping address. It can't carry text.")
    else:
        print("Sent. The alert command reported success; now look whether the message arrived.")
    failed = bool(error)
    if ENV.get("HEARTBEAT_URL"):
        error = heartbeat()
        print(f"Heartbeat NOT sent: {error}" if error else "Heartbeat sent.")
        failed = failed or bool(error)
    note = last_round(load())
    if note:
        print(f"Note: {note}")
    return 1 if failed else 0


def send_text():
    """For other programs, for example a report that a script of your own makes."""
    text = sys.stdin.read(4000).strip()
    if not text:
        error = "there is no text on stdin"
    elif is_ping():
        error = "a ping address can't carry text"        # and it would report a fault
    else:
        error = send(text)
    print(f"NOT sent: {error}" if error else "Sent.")
    return 1 if error else 0


def unanswered(addresses):
    """Those that gave no answer when they were last asked. Nobody knows who can reach them."""
    return [host for host, a in addresses.items() if a["result"] == "no answer" or a.get("unanswered")]


def status(as_json):
    state = load()
    if as_json:
        print(json.dumps(state, indent=1, sort_keys=True))
        return 0
    note = last_round(state)
    if note:
        print(f"Note: {note}")
    if state.get("checked"):
        print(f"Last check: {state['checked']}")
        now = state.get("problems", [])
        print("Nothing is wrong." if not now else "Wrong now:")
        for p in now:
            print(f"  since {p['since']}: {p['text']}")
    for key, text in (("message", "Last message"), ("heartbeat", "Heartbeat")):
        if key in state:
            print(f"{text}: " + (f"sent {state[key].get('time') or state[key].get('last')}" if state[key]["sent"] else f"NOT sent: {state[key]['error']}"))
    backups, tests = state.get("backups", {}), state.get("restore_test", {}).get("items", {})
    for name in sorted({*backups, *tests}):
        test = tests.get(name, {})
        print(f"Backup of {LABELS.get(name, name)}: {backups.get(name, {}).get('time') or test.get('archive') or 'none'}, "
              + (f"last proven {test['proven']}" if "proven" in test else "never proven"))
        if test.get("result") == "failed":
            print(f"  the last test failed: {test['detail']}")
    if "exposure" in state:
        where = state["exposure"]["addresses"]
        hosts, silent = [host for host, a in where.items() if a["result"] == "open"], unanswered(where)
        text = ", ".join(hosts) or ("no address" if not silent else f"no address of the {len(where) - len(silent)} that answered")
        text += f". No answer from {', '.join(silent)}" if silent else ""
        if len(silent) == len(where) and not hosts:
            text = f"nobody knows, not one of {len(where)} answered"
        print(f"Open to everybody without a sign-in: {text} (asked {state['exposure']['time']})")
    return 0


def doctor():
    state, on = load(), ENV.get("ENABLE_ALERTS") == "true"
    if not on:
        yield "ok", "alerts are off (optional: docs/ALERTS.md)"
    elif not command(True):
        yield "warn", "alerts are on, but POCKET_ALERT_CMD in .env is empty, so nobody gets them"
    if on or ENV.get("HEARTBEAT_URL"):
        current = time.time() - epoch(state.get("checked")) < 3600
        yield ("ok", "the checks for alerts run") if current else \
            ("warn", "the checks for alerts haven't run for an hour. They need the watchdog: bash scripts/steps/75-install-boot.sh")
    if state.get("message", {}).get("error"):
        yield "warn", f"the last alert was not sent: {state['message']['error']}"
    for p in state.get("problems", []):
        if p["kind"] == "lost":
            yield "fail", p["text"]
        elif p["kind"] == "smaller":
            yield "warn", p["text"]
    tests = state.get("restore_test", {}).get("items", {})
    for name, test in sorted(tests.items()):
        if test["result"] == "failed":
            yield "fail", f"the backup of {LABELS.get(name, name)} can't be read back: {test['detail']}"
    proven = min((test["proven"] for test in tests.values() if test["result"] == "proven"), default="")
    if proven:
        yield "ok", f"backups were read back successfully on {proven[:10]}"
    elif not tests:
        yield "warn", "no backup was ever read back. To prove yours: bash scripts/ops/verify-backup.sh"
    if not ENV.get("BACKUP_AGE_RECIPIENT"):
        chats = ", and the chats with the assistant," if ENV.get("ENABLE_ASSISTANT") == "true" else ""
        yield "warn", f"your settings and keys{chats} are in no new backup, because they are only saved encrypted and there is no key. How: bash scripts/ops/backup-settings.sh"
    where = state.get("exposure", {}).get("addresses", {})
    for host, item in where.items():
        if item["result"] == "open":
            seen = f"was open to everybody without a sign-in when it last answered, {str(item.get('seen'))[:10]}" if item.get("unanswered") else "is open to everybody without a sign-in"
            yield "fail", f"{host} {seen} (docs/APP_AUTH.md)"
    if where and len(unanswered(where)) == len(where):
        yield "warn", f"not one of your {len(where)} addresses answered on {str(state['exposure'].get('time'))[:10]}, so nobody knows who can reach them: bash scripts/ops/exposure-check.sh"


def record(section, everything):
    """Merge into state[section]. Its "items" are merged one by one, or replaced with `all`."""
    new = json.load(sys.stdin)
    with locked():
        state = load()
        old = state.get(section, {})
        if "items" in new:
            items, before = new["items"], old.get("items", {})
            merged = {name: {**before.get(name, {}), **item} for name, item in items.items()}
            items = merged if everything else {**before, **merged}
            newest = sorted(items, key=lambda name: str(items[name].get("checked")))[-100:]       # one for each archive that was proven by hand
            new["items"] = {name: items[name] for name in newest}
        state[section] = {**old, **new}
        save(state)


def main():
    args = sys.argv[1:]
    if args[:1] == ["check"]:
        return check()
    if args[:1] == ["test"]:
        return test()
    if args[:1] == ["send"]:
        return send_text()
    if args[:1] == ["status"]:
        return status("--json" in args)
    if args[:1] == ["doctor"]:
        return print(*("\t".join(line) for line in doctor()), sep="\n")
    if args[:1] == ["record"] and len(args) > 1:
        return record(args[1], "all" in args[2:])
    sys.exit(__doc__)


if __name__ == "__main__":
    try:
        sys.exit(main())
    except OSError as e:
        sys.exit(f"alerts: can't use {FILE}: {e.strerror}")
