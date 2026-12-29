"""Jobs: when they run, what plain code finds out by itself, and what is told to the owner."""
import calendar
import json
import os
import re
import subprocess
import threading
import time

import base
import facts
import rules
import talk as talks
from base import Problem

READY = [
    {"id": "morning", "name": "Morning report", "task": "look at everything and tell me what is wrong",
     "when": {"kind": "day", "at": "07:00"}, "tell": "always"},
    {"id": "backups", "name": "Weekly backup check", "task": "see whether every app has a recent backup, prove the newest ones, and tell me what is missing",
     "when": {"kind": "week", "day": 7, "at": "04:00"}, "tell": "found"},
    {"id": "faults", "name": "Look after faults", "task": "find out why, repair it if you may, and tell me what you did",
     "when": {"kind": "broken"}, "tell": "always"},
    {"id": "updates", "name": "Look for updates", "task": "look which apps have an update, install them if you may, and tell me what is new",
     "when": {"kind": "week", "day": 6, "at": "10:00"}, "tell": "found"},
]
CALLS, MINUTES, RUNS = 20, 20, 30
LOOK_EVERY = 900
TICK = float(base.env("ASSISTANT_TICK", "20"))       # seconds; the tests can't wait that long
AGAIN = 3                # the same problem starts at most this many runs a day
NOT_FOR_A_MODEL = {"power", "battery_low", "battery_hot"}        # nothing on the server can repair these
CLOCK = re.compile(r"([01]\d|2[0-3]):[0-5]\d")


def checked(job, new):
    """What the page sent, as a job. Raises Problem. Unknown fields are ignored."""
    def bad(text):
        return Problem("bad_request", text)
    out = dict(job)
    for key, most in (("name", 60), ("task", 1000)):
        if key in new:
            if not isinstance(new[key], str) or not new[key].strip():
                raise bad("A job needs a name and a task.")
            if len(new[key]) > most:
                raise Problem("too_long", f"The {key} is too long.", f"Keep it under {most} characters.", 413)
            text = base.clean(new[key])            # a name goes into the audit log and to the MCP server, a task into the backup
            out[key] = base.one_line(text, most) if key == "name" else text.strip()
    if "when" in new:
        w = new["when"] if isinstance(new["when"], dict) else {}
        kind, clean = w.get("kind"), {"kind": w.get("kind"), "at": None, "day": None, "hours": None}
        if kind not in ("day", "week", "hours", "broken"):
            raise bad("Choose when the job runs.")
        if kind in ("day", "week"):
            if not CLOCK.fullmatch(str(w.get("at"))):
                raise bad("The time must look like 07:00.")
            clean["at"] = w["at"]
        if kind == "week":
            if type(w.get("day")) is not int or not 1 <= w["day"] <= 7:
                raise bad("Choose a day of the week.")
            clean["day"] = w["day"]
        if kind == "hours":
            if type(w.get("hours")) is not int or not 1 <= w["hours"] <= 168:
                raise bad("Choose a number of hours from 1 to 168.")
            clean["hours"] = w["hours"]
        out["when"] = clean
    if "may" in new:
        if not isinstance(new["may"], list) or not set(map(str, new["may"])) <= {"look", "repair", "update"}:
            raise bad("A job may look, repair and update, nothing else.")
        out["may"] = [m for m in ("look", "repair", "update") if m == "look" or m in new["may"]]
    if "window" in new:
        out["window"] = new["window"]
    if "update" in out["may"]:
        w = out["window"]
        if not isinstance(w, list) or len(w) != 2 or not all(isinstance(x, str) and CLOCK.fullmatch(x) for x in w) or w[0] == w[1]:
            raise bad("A job that may update needs the hours in which it may do that.")
        at = out["when"]["at"]
        if at and not rules.in_window(w, time.strptime(at, "%H:%M")):
            raise bad(f"The job starts at {at}, but may update only from {w[0]} to {w[1]}. Choose a time in these hours.")
    else:
        out["window"] = None
    if "tell" in new:
        if new["tell"] not in ("always", "found", "never"):
            raise bad("Choose when you want a message: always, found or never.")
        out["tell"] = new["tell"]
    if "on" in new:
        if not isinstance(new["on"], bool):
            raise bad("on must be true or false.")
        out["on"] = new["on"]
    return out


def next_time(when, now, last=0):
    """Unix time of the next run after `now`, on the owner's clock (TZ)."""
    if when["kind"] == "broken":
        return None
    if when["kind"] == "hours":
        return int(max(last, 0) + when["hours"] * 3600) if last and last + when["hours"] * 3600 > now else int(now + when["hours"] * 3600)
    hour, minute = map(int, when["at"].split(":"))
    t = time.localtime(now)
    for ahead in range(9):
        # mktime puts day 32 into the next month, and -1 lets it find out about summer time.
        moment = int(time.mktime((t.tm_year, t.tm_mon, t.tm_mday + ahead, hour, minute, 0, 0, 0, -1)))
        if moment > now and (when["kind"] == "day" or time.localtime(moment).tm_wday + 1 == when["day"]):
            return moment
    raise ValueError(when)


# ── What plain code finds out ────────────────────────────────────────────────
class Watch:
    """The problems of this moment. From the watchdog's file if that is current, otherwise by asking
    the MCP server."""
    def __init__(self, engine):
        self.engine, self.at, self.items, self.source = engine, None, [], None

    def health(self):
        """The watchdog's file (docs/ALERTS.md), or None if there is none or it is old. With a full phone it is on the card."""
        found = []
        for path in (base.HEALTH, os.path.join(base.STATE, "health-spare.json")):
            try:
                with open(path, encoding="utf-8") as f:
                    d = json.load(f)
            except (OSError, ValueError):
                continue
            if isinstance(d, dict):
                found.append(d)
        try:
            d = max(found, key=lambda x: str(x.get("saved", "")), default={})
            at = calendar.timegm(time.strptime(d["checked"], "%Y-%m-%dT%H:%M:%SZ"))
        except (OSError, ValueError, KeyError, TypeError):
            return None
        return {**d, "at": at} if -600 < time.time() - at < 3600 else None

    def from_file(self):
        """The problems in the watchdog's file, or None."""
        d, out = self.health(), []
        for p in d.get("problems", []) if d else []:
            if not isinstance(p, dict) or not p.get("id"):
                continue
            service = {"service": p.get("name"), "tunnel": "cloudflared"}.get(p.get("kind"))
            out.append({"id": service or p["id"], "kind": p.get("kind"), "service": service, "since": p.get("since"),
                        "what": named(base.one_line(p.get("text"), 300), p.get("name")), "todo": None, "muted": bool(p.get("muted"))})
        return out if d else None

    def look(self, fresh=False, who="checks"):
        """[{id, kind, service, since, what, todo, muted}]. `fresh`: ask now what runs and answers; the file
        can be 15 minutes old, but it alone knows about old backups or open pages. Raises Problem."""
        filed = self.from_file()
        if filed is not None and not fresh:
            self.at, self.source, self.items = self.health()["at"], "file", filed
            return self.items
        try:
            self.engine.mcp.learn()
            ok, text = self.engine.mcp.look(who, "pocket_problems", {})
            d = json.loads(text) if ok else None
        except (ValueError, RuntimeError, TimeoutError, OSError):
            d = None
        if not isinstance(d, dict):
            raise Problem("no_mcp", "The server's state could not be read.")
        before = {p["id"]: p["since"] for p in self.items}
        self.items = [{**p, "since": before.get(p["id"]) or int(time.time()), "muted": False} for p in read_problems(d)]
        # The MCP server of v1.3 has read the file too.
        there = {p["what"] for p in self.items}
        self.items += [p for p in filed or [] if not p["service"] and p["kind"] not in NOT_FOR_A_MODEL and p["what"] not in there]
        self.at, self.source = int(time.time()), "asked"
        return self.items


# How pocket_problems says that a program runs, but nothing sensible comes from it.
NO_ANSWER = ("nothing listens there", "no answer within", "it answers with an error", "Caddy gets no answer", "the app itself answers")


def own_sentence(text):
    """From the watchdog's file, complete as it is. What the MCP server finds itself is only the end of a sentence."""
    return text[:1].isupper() and text.endswith((".", ".sh"))


def named(text, name):
    """The sentences of the watchdog end with names: "No new backup for too long: freshrss." """
    return re.sub(rf"(?<=[:,] ){re.escape(name)}(?=[,.]| \(|$)", lambda m: rules.app_name(name), text) if name else text


def read_problems(d):
    """Both forms of pocket_problems: up to v1.2 three lists, later one with "where", "problem" and "next"."""
    known, out = rules.services(), []

    def add(where, text, todo=None):
        where, text = base.one_line(where, 60), base.one_line(text, 500)        # cut off, it would not be a sentence of its own any more
        own = own_sentence(text)          # an old backup of an app says nothing about whether it runs
        name = rules.app_name(where)
        since = re.search(r"since[ =](\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ)", text)
        if text.startswith(("crash-looping", "service=")):
            text = " keeps crashing" + (f" since {clock(since[1])}." if since else ".")
        elif named(text, where) != text or f": {where}" in text or own_sentence(text):
            name, text = "", named(text, where)
        elif text.startswith(NO_ANSWER):
            text = f" does not answer: {text.rstrip('.')}."
        elif text.startswith("its program is not running"):
            text = " is not running" + text[len("its program is not running"):].rstrip(".") + "."
        else:
            text = f": {text.rstrip('.')}."
        out.append({"id": where, "kind": "service" if where in known else where, "service": where if where in known else None,
                    "what": name[:1].upper() + name[1:] + text, "todo": base.one_line(todo, 300) or None, "own": own})
    for p in d.get("problems") or []:
        add(p.get("where"), p.get("problem"), p.get("next"))
    for p in d.get("degraded") or []:
        add(p.get("service"), "service=" + str(p.get("detail")))
    for name in d.get("down") or []:
        add(name, "its program is not running")
    for p in d.get("failing_probes") or []:
        where = {"conduwuit (local)": "matrix", "matrix via caddy": "caddy", "admin panel": "adminweb"}.get(p.get("name"))
        if where in known and where not in {x["id"] for x in out}:
            add(where, "it does not answer")
    return out


def clock(iso):
    """A UTC time as the owner's clock shows it, with the day if it isn't today."""
    t = time.localtime(calendar.timegm(time.strptime(iso, "%Y-%m-%dT%H:%M:%SZ")))
    return time.strftime("%H:%M" if t[:3] == time.localtime()[:3] else "%d %B, %H:%M", t)


def battery(watch):
    """Why the battery forbids work now, or None. None also if the phone doesn't tell."""
    d = (watch.health() or {}).get("phone")
    if d:
        charge, plugged, heat = d.get("battery"), d.get("plugged"), d.get("temperature")
    else:
        try:
            # Without the Termux:API app the command never ends.
            out = subprocess.run(["termux-battery-status"], stdin=subprocess.DEVNULL, capture_output=True, timeout=6).stdout
            d = json.loads(out)
            charge, plugged, heat = d.get("percentage"), d.get("plugged") != "UNPLUGGED", d.get("temperature")
        except (OSError, ValueError, AttributeError, subprocess.TimeoutExpired):
            return None

    def limit(name, default):
        try:
            return float(base.env(name, str(default)))
        except ValueError:
            return default
    if isinstance(heat, (int, float)) and heat >= limit("ALERT_BATTERY_HOT", 45):
        return f"The battery is hot ({heat:.0f} °C)."
    if isinstance(charge, (int, float)) and not plugged and charge <= limit("ALERT_BATTERY_LOW", 20):
        return f"The battery is low ({charge:.0f} %) and not charging."
    return None


def tell(name, line, report):
    """Through the owner's alert channel. True, False, or None if there is no channel."""
    script = os.path.join(base.ROOT, "scripts", "ops", "alerts.sh")
    try:
        with open(script, encoding="utf-8") as f:
            if "send" not in f.read():
                return None
        text = f"{name}: {line}" + (f"\n\n{report}" if report else "")
        r = subprocess.run(["bash", script, "send"], input=base.clean(text)[:3500].encode(), capture_output=True, timeout=60)
    except (OSError, subprocess.TimeoutExpired) as e:
        return False if isinstance(e, subprocess.TimeoutExpired) else None
    if r.returncode and b"no channel" in r.stdout + r.stderr:
        return None
    return r.returncode == 0


# ── Jobs ─────────────────────────────────────────────────────────────────────
class Jobs:
    def __init__(self, engine):
        self.engine, self.watch, self.lock, self.now = engine, Watch(engine), threading.RLock(), None
        kept = base.load("jobs.json", {})
        self.paused = bool(kept.get("paused"))
        self.known = kept.get("known", {})            # problem -> since: a run has begun for it
        self.runs = kept.get("runs", {})              # problem -> times of the runs for it
        self.jobs = {j["id"]: j for j in kept.get("jobs", [])}
        for ready in READY:
            job = {"id": ready["id"], "ready": True, "may": ["look"], "window": None, "on": False, "next": None, "last": None}
            self.jobs.setdefault(ready["id"], {**checked(job, ready), "tell": ready["tell"]})

    def save(self):
        base.save("jobs.json", {"paused": self.paused, "known": self.known, "runs": self.runs, "jobs": list(self.jobs.values())})

    def keep(self):
        """The first file of what is backed up: with it the backup of the assistant is complete, without it nobody has used it yet."""
        with self.lock:
            if not base.read_text("jobs.json"):
                self.save()

    def pause_state(self):
        try:
            if rules.panic():
                return "panic"
        except OSError:
            pass
        return "owner" if self.paused else None

    def blocked(self):
        state = self.pause_state()
        return {"panic": "An emergency stop is active.", "owner": "All jobs are paused."}.get(state) or battery(self.watch)

    def show(self, job, blocked=None):
        now = self.now
        return {**job, "running": now.id if now and now.running and now.more["job"] == job["id"] else None, "blocked": blocked}

    def list(self):
        blocked = {"panic": "An emergency stop is active.", "owner": "All jobs are paused."}.get(self.pause_state())
        with self.lock:
            return [self.show(j, blocked) for j in self.jobs.values()]

    def get(self, ident):
        if ident not in self.jobs:
            raise Problem("not_found", "This job does not exist.", None, 404)
        return self.jobs[ident]

    def create(self, body):
        if not {"name", "task", "when"} <= set(body):
            raise Problem("bad_request", "A job needs a name, a task and a time.")
        with self.lock:
            if len(self.jobs) >= 30:
                raise Problem("not_allowed", "There are 30 jobs already.", "Delete one first.", 403)
            job = checked({"id": "j-" + os.urandom(4).hex(), "ready": False, "may": ["look"], "window": None, "tell": "found", "on": True,
                           "next": None, "last": None}, body)
            job["next"] = next_time(job["when"], time.time()) if job["on"] else None
            self.jobs[job["id"]] = job
            self.save()
            return self.show(job)

    def change(self, ident, body):
        with self.lock:
            old = self.get(ident)
            job = checked(old, body)
            if job["when"] != old["when"] or job["on"] != old["on"]:
                job["next"] = next_time(job["when"], time.time()) if job["on"] else None
            self.jobs[ident] = job
            self.save()
            return self.show(job)

    def delete(self, ident):
        with self.lock:
            if self.get(ident)["ready"]:
                raise Problem("not_allowed", "A ready-made job can't be deleted.", "Switch it off instead.", 403)
            self.stop(ident)
            del self.jobs[ident]
            self.save()
        for run in talks.stored("runs"):
            if base.load(f"runs/{run}.json", {}).get("more", {}).get("job") == ident:
                talks.remove("runs", run)

    def pause(self, on):
        if not isinstance(on, bool):
            raise Problem("bad_request", "on must be true or false.")
        with self.lock:
            self.paused = on
            self.save()
            if on and self.now and self.now.running:
                self.now.halt()
        return self.pause_state()

    def stop(self, ident):
        now = self.now
        if now and now.running and now.more["job"] == ident:
            now.halt()

    # ── runs ──
    def run_of(self, ident):
        now = self.now
        t = now if now and now.id == ident else talks.Talk.read("run", ident)
        if not t:
            raise Problem("not_found", "This run does not exist.", None, 404)
        return t

    def runs_of(self, ident):
        self.get(ident)
        out = []
        for run in talks.stored("runs"):
            t = self.now if self.now and self.now.id == run else None
            more, at = (t.more, t.at) if t else (lambda d: (d.get("more", {}), d.get("at", 0)))(base.load(f"runs/{run}.json", {}))
            if more.get("job") == ident:
                out.append({"run": run, "at": at, **{k: more[k] for k in ("state", "text", "ms")}})
        return sorted(out, key=lambda r: (-r["at"], r["run"]))[:RUNS]

    def start(self, ident, by, problems=()):
        """Begin a run. Raises Problem if one is running."""
        with self.lock:
            job = dict(self.get(ident))
            if self.now and self.now.running:
                raise Problem("busy", "A job is running already.", "Wait for its end, or stop it.", 409)
            t = talks.Talk("run", job["name"], {"job": ident, "by": by, "state": "running", "text": "", "ms": None, "checks": [], "told": None, "model": None})
            t.running, self.now = True, t
            t.save()
        threading.Thread(target=self._run, args=(t, job, list(problems)), daemon=True).start()
        return t.id

    def _run(self, t, job, problems):
        began = time.monotonic()
        try:
            state, text = self._work(t, job, problems)
        except Exception as e:      # noqa: BLE001  (one job must not end the clock for all others)
            base.log(f"job {job['id']}: {type(e).__name__}: {e}")
            state, text = "failed", "Something went wrong inside the assistant. Its log says more: assistant.log."
        t.more.update(state=state, text=base.clean(text), ms=int((time.monotonic() - began) * 1000))
        if state != "skipped" and (job["tell"] == "always" or (job["tell"] == "found" and state != "ok")):
            t.more["told"] = tell(job["name"], text, self.report(t))
        t.end()
        with self.lock:
            if job["id"] in self.jobs:
                self.jobs[job["id"]]["last"] = {"run": t.id, "at": t.at, "state": state, "text": t.more["text"], "ms": t.more["ms"]}
                self.save()
        for old in self.runs_of(job["id"])[RUNS - 1:] if job["id"] in self.jobs else []:
            talks.remove("runs", old["run"])

    @staticmethod
    def report(t):
        """What plain code has found, then what the model has added."""
        own = t.last_text()
        return "\n\n".join(filter(None, [t.known.strip(), own.removeprefix(t.known.strip()).strip()]))

    def _work(self, t, job, problems):
        blocked = self.blocked()
        if blocked:
            return "skipped", "Not run: " + blocked[:1].lower() + blocked[1:]
        # First what is certain.
        t.doing = "Looking for problems"
        now = self._checks(t)
        if problems:
            if all(p["service"] and p["id"] not in {x["id"] for x in now} for p in problems):
                return "ok", f"{first(problems)} It was over before the assistant looked."
        found = "\n".join(f"- {p['what']}" + (f" ({p['todo']})" if p["todo"] else "") for p in now) or "- nothing is wrong"
        task = (f"Your job, from the owner: {job['task']}\n" + ("This has just broken:\n" + "\n".join(f"- {p['what']}" for p in problems) + "\n" if problems else "")
                + f"A plain check has just found:\n{rules.plain(found)}\nLook further where it is needed. Then write a short report for the owner.")
        broken = [p["service"] for p in problems or now if p["service"] and not p.get("own")]
        self.engine.answer(t, f"job {job['name']}", task, tuple(job["may"]), ask=False, calls=CALLS, minutes=MINUTES,
                           allowed=lambda name, args: self._allowed(job, name, args), job=(job["id"], job["task"], broken))
        end = t.events[-1]
        t.more["model"] = bool(t.asked_model and t.last_text().removeprefix(t.known.strip()).strip())
        changed = [c for c in t.changes if rules.TOOLS[c["name"]].level != "look"]
        after = self._checks(t, {c["args"].get("service", "*") for c in changed if "restart" in c["name"]}) if changed else now
        # The watchdog's file can be 15 minutes old, and what it says of a backup that was made just now is not true any more.
        saved = {c["args"].get("app") for c in changed if c["ok"] and c["name"] == "pocket_backup_app"}
        after = [p for p in after if not (p["what"].startswith("No new backup") and saved & {"all", p["id"]})]
        line = self._line(now, after, changed)
        if t.worth:
            # What the job is about comes first; of a report about everything, what is wrong.
            both = [" ".join(t.worth)] + ([line] if after or changed else [])
            line = " ".join(both[::-1] if "problems" in (facts.READY.get(job["id"]) or ["problems"]) else both)
        state = "found" if after or changed or t.worth else "ok"
        if end["type"] == "error":
            if end["code"] in ("no_model", "model_unreachable", "model_failed", "no_tools", "key_refused", "limit_reached", "not_agreed", "not_at_home"):
                return state, line + " Only the plain check ran: " + lower(end["text"])
            return "failed", (line + " " if changed else "") + end["text"]
        if end["reason"] == "stopped":
            return "failed", "Stopped. " + line
        return state, line

    def _checks(self, t, restarted=()):
        """What is wrong now, from plain code. What was restarted gets a minute and a half to come up."""
        end = time.monotonic() + 90
        while True:
            try:
                items = self.watch.look(True, f"job {t.title}")
                rows = [{"id": p["id"], "ok": False, "text": p["what"]} for p in items] or [{"id": "all", "ok": True, "text": "Nothing is wrong."}]
            except Problem as e:
                items, rows = [], [{"id": "check", "ok": False, "text": e.text}]
            wrong = {p["id"] for p in items}
            if not (wrong if "*" in restarted else wrong & set(restarted)) or time.monotonic() > end or t.stop.wait(5):
                t.more["checks"] = rows
                return items

    @staticmethod
    def _line(before, after, changed):
        parts = []
        if changed:
            done = [c["title"] for c in changed if c["ok"]]
            if done:
                parts.append(", ".join(dict.fromkeys(done)) + ".")
            failed = [lower(rules.title(c["name"], c["args"])) for c in changed if not c["ok"]]
            if failed:
                parts.append(f"This did not work: {', '.join(dict.fromkeys(failed))}.")
            touched = {c["args"].get("service") for c in changed}
            same = [p for p in after if p["id"] in touched]
            if before and not after:
                parts.append("Everything works again.")
            elif same:
                parts.append("Still wrong: " + first(same + [p for p in after if p not in same]))
            elif after:
                was = {p["id"] for p in before}
                parts.append(("That helped. " if was & touched else "") + ("Something else is wrong: " if after[0]["id"] in was else "Wrong now: ") + first(after))
        else:
            parts.append(first(after) if after else "Nothing is wrong.")
        return " ".join(parts)

    def _allowed(self, job, name, args):
        """What a job may change, beyond its level. A text in a log can talk the model into anything, so
        the target must be something that plain code sees as broken, or a backup."""
        level = rules.TOOLS[name].level
        with self.lock:
            now = self.jobs.get(job["id"])
        if not now or level not in now["may"]:
            raise rules.Refused("The owner has taken this permission away.", stop=True)
        if self.paused:
            raise rules.Refused("All jobs are paused.", stop=True)
        if level == "update" and not rules.in_window(now["window"]):
            raise rules.Refused(f"Updates are allowed only from {now['window'][0]} to {now['window'][1]}. Say that there is one.")
        if name.startswith("pocket_backup") and level != "look":
            self._backup_wanted(job, name, args)
        if name in ("pocket_restart_service", "pocket_restart_stack"):
            try:
                items = self.watch.look(True, f"job {job['name']}")
            except Problem:
                raise rules.Refused("The server's state can't be read, so nothing is restarted.", stop=True) from None
            broken = {p["service"] or p["id"] for p in items if not p.get("own")}
            if name == "pocket_restart_stack" and not broken & {"matrix", "caddy", "cloudflared"} and len(broken) < 3:
                raise rules.Refused("Everything is restarted only if the chat, the web server or the tunnel is broken, or several apps.")
            if name == "pocket_restart_service" and args["service"] not in broken and not any(related(args["service"], b) for b in broken):
                raise rules.Refused(f"The check finds nothing wrong with {args['service']}, so a job may not restart it.")

    @staticmethod
    def _backup_wanted(job, name, args):
        """Each new backup takes the place of the oldest one. So a model makes one only in a job that is about backups, and none beside one of
        today. A job that is an order for a backup, which plain code carries out, is what the owner wants, as often as it says."""
        known = facts.job(job["id"], job["task"], rules.services())
        if known and known.what in ("do", "one"):
            return
        if not facts.COPY.search(job["task"]):
            raise rules.Refused("This job is not about backups, so it makes none: each new one takes the place of the oldest. If one is missing, say so.")
        folder, what = {"pocket_backup_db": ("db", "db"), "pocket_backup_all": ("rootfs", "rootfs")}.get(name, ("apps", args.get("app")))
        for file in facts.archives(folder):
            of = re.sub(r"-\d{4}-\d\d-\d\dT.*", "", file)
            if what in (of, "all") and 0 <= time.time() - facts.taken(file) < 20 * 3600:
                raise rules.Refused(f"There is a backup of {facts.label(of)} from today already, and each new one takes the place of the oldest."
                                    + (" Name the app that has none." if what == "all" else " So this job makes no second one."))

    # ── the clock ──
    def recover(self):
        for run in talks.stored("runs"):
            d = base.load(f"runs/{run}.json", {})
            if d.get("running"):
                if self.now and self.now.id == run:
                    continue
                t = talks.Talk.read("run", run, repair=True)
                text = "The assistant was restarted in the middle of this run. It is not repeated by itself."
                t.more.update(state="failed", text=text)
                t.save()
                if t.more["job"] in self.jobs:
                    self.jobs[t.more["job"]]["last"] = {"run": run, "at": t.at, "state": "failed", "text": text, "ms": None}
                    self.save()

    def due(self, now):
        """Jobs whose time has come, with the reason. Sets their next time, so a missed one runs once."""
        out = []
        with self.lock:
            for job in self.jobs.values():
                if not job["on"] or job["when"]["kind"] == "broken":
                    continue
                if job["next"] is None or job["next"] > next_time(job["when"], now) + 60:
                    job["next"] = next_time(job["when"], now)        # the clock was set back
                elif job["next"] <= now:
                    out.append((job["id"], "late" if now - job["next"] > 600 else "time"))
        return out

    def begun(self, ident, now):
        with self.lock:
            self.jobs[ident]["next"] = next_time(self.jobs[ident]["when"], now)
            self.save()

    def broken(self, now):
        """New problems, for the jobs that wait for them."""
        waiting = [j["id"] for j in self.jobs.values() if j["on"] and j["when"]["kind"] == "broken"]
        if not waiting or self.pause_state() or (self.now and self.now.running):
            return [], []
        from_file = self.watch.health() is not None
        if not from_file and self.watch.source == "asked" and now - (self.watch.at or 0) < LOOK_EVERY:
            return [], []
        try:
            items = self.watch.look()
            new = self._new(items, now)
            if new and not from_file:
                time.sleep(60)               # a service that was just being restarted is not broken
                items = self.watch.look()
                new = self._new(items, now)
        except Problem:
            return [], []
        if not new:
            here = {p["id"] for p in items}
            if set(self.known) - here:
                with self.lock:
                    self.known = {k: v for k, v in self.known.items() if k in here}
                    self.save()
        return waiting, new

    def _seen(self, p):
        """The file knows when a problem began; an own look only knows that it is there."""
        since = self.known.get(p["id"])
        return since is not None and (since == p["since"] or self.watch.source == "asked" or not isinstance(since, type(p["since"])))

    def _new(self, items, now):
        return [p for p in items if not p["muted"] and p["kind"] not in NOT_FOR_A_MODEL and not self._seen(p)
                and len([x for x in self.runs.get(p["id"], []) if now - x < 86400]) < AGAIN]

    def tick(self, now=None):
        now = now or time.time()
        for ident, by in self.due(now):
            try:
                self.start(ident, by)
            except Problem:
                return          # another one is running: its turn comes with a later tick
            self.begun(ident, now)
            return
        waiting, new = self.broken(now)
        if new and not battery(self.watch):
            with self.lock:
                for p in new:
                    self.known[p["id"]] = p["since"]
                    self.runs[p["id"]] = [x for x in self.runs.get(p["id"], []) if now - x < 86400] + [int(now)]
                self.save()
            for ident in waiting:
                self.start(ident, "broken", new)
                while self.now.running:
                    time.sleep(0.5)

    def clock(self):
        while True:
            try:
                self.tick()
            except Exception as e:      # noqa: BLE001
                base.log(f"clock: {type(e).__name__}: {e}")
            time.sleep(TICK)


def lower(text):
    return text[:1].lower() + text[1:]


def first(items):
    text = items[0]["what"].rstrip(".") + "."
    return text + (f" And {len(items) - 1} more." if len(items) > 1 else "")


def related(service, where):
    """freshrss-refresh belongs to freshrss, snappymail-fpm to the webmail."""
    return service.split("-")[0] == str(where).split("-")[0] or (where == "webmail" and service in ("snappymail-fpm", "webmail-admin"))
