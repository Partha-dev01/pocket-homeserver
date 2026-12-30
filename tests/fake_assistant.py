"""tests/fake_assistant.py — a stand-in for the assistant's service, for the tests of the panel and for its demo.

It speaks the contract of scripts/assistant over HTTP on the loopback and has no model: its answers are
written down here. `pace` stretches them to the speed of a phone (1) or lets them come at once (0).
"""
import json
import os
import re
import runpy
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

LEVELS = {
    "look": [{"name": "pocket_problems", "title": "See what is broken"}, {"name": "pocket_status", "title": "See the state of the phone"},
             {"name": "pocket_logs", "title": "Read a log"}, {"name": "pocket_health", "title": "Ask every app if it answers"},
             {"name": "pocket_backups_list", "title": "List the backups"}],
    "repair": [{"name": "pocket_restart_service", "title": "Restart a service"}, {"name": "pocket_backup_now", "title": "Make a backup"}],
    "update": [{"name": "pocket_update_app", "title": "Update an app"}],
}
NEVER = ["emergency stop", "deleting", "restoring a backup", "users", "passwords and tokens", "sites", "settings", "shell commands"]
SKILLS = [{"id": "look-at-everything", "title": "Look at everything", "when": "Somebody asks if the server is all right"},
          {"id": "app-is-down", "title": "Find out why an app is down", "when": "An app doesn't answer or keeps crashing"}]
LOG = """2026-12-23 20:41:07 [php-fpm] WARNING: failed to open the feeds database
2026-12-23 20:41:07 [php-fpm] ERROR: unable to bind listening socket for address '127.0.0.1:9112': Address already in use (98)
2026-12-23 20:41:07 [php-fpm] ERROR: FPM initialization failed
2026-12-23 20:41:12 freshrss: exit 1, start 5 of 5 failed"""


READY = (("morning", "Morning report", "look at everything and tell me what is wrong", {"kind": "day", "at": "07:00"}),
         ("backups", "Backup check", "check that the last backups are complete and can be brought back", {"kind": "week", "at": "04:00", "day": 7}),
         ("faults", "Look after faults", "find out why, repair it if you may, and tell me what you did", {"kind": "broken"}),
         ("updates", "Look for updates", "look which apps have a new version and tell me what changes", {"kind": "week", "at": "09:00", "day": 1}))
CLIENTS = [
    {"id": "claude-code", "name": "Claude Code", "steps": ["Run this on the computer where Claude Code is installed."],
     "copy": "claude mcp add pocket -- ssh -p 8022 phone.example.org pocket-homeserver/scripts/mcp/run-mcp.sh"},
    {"id": "claude-desktop", "name": "Claude Desktop", "steps": ["Open Settings, then Developer, then Edit Config.", "Add this and start Claude Desktop again."],
     "copy": '{\n  "mcpServers": {\n    "pocket": {\n      "command": "ssh",\n      "args": ["-p", "8022", "phone.example.org", "pocket-homeserver/scripts/mcp/run-mcp.sh"]\n    }\n  }\n}'},
    {"id": "claude-ai", "name": "claude.ai", "steps": ["It needs an address on the internet. Set MCP_TRANSPORT=http in .env and run scripts/steps/87-install-mcp.sh first."], "copy": None},
    {"id": "other", "name": "Any other AI program", "steps": ["It has to support MCP over stdio. Give it this command."],
     "copy": "ssh -p 8022 phone.example.org pocket-homeserver/scripts/mcp/run-mcp.sh"}]


def listed():
    """The real list of providers and programs, from the checkout beside this file or, in the demo, from its copy."""
    here = os.path.dirname(os.path.abspath(__file__))
    for root in (os.path.dirname(here), os.path.join(here, "repo")):
        path = os.path.join(root, "scripts", "assistant", "providers.py")
        if os.path.exists(path):
            return runpy.run_path(path)
    raise FileNotFoundError("scripts/assistant/providers.py")


class FakeAssistant:
    def __init__(self, port=0, key="test-key", pace=0.0, broken=lambda: True, repair=lambda: None, zone=0):
        self.key, self.pace, self.broken, self.repair, self.zone = key, pace, broken, repair, zone      # zone: seconds before UTC, the panel's process runs in UTC
        self.lock, self.stopped, self.answers, self.patience = threading.RLock(), set(), {}, 600
        self.paused, self.mcp = None, {"ok": True, "error": ""}
        self.model = {"where": "network", "name": "qwen3:4b", "address": "http://192.168.1.20:11434/v1", "key_set": False, "reachable": True,
                      "tools": True, "seconds": 6.4, "error": None, "leaves": None, "checked": int(time.time())}
        self.chats, self.runs, self.jobs, self.seen, self.problems = {}, {}, {}, [], []
        self.test = {"ok": True, "reachable": True, "tools": True, "name": "qwen3:4b", "names": ["qwen3:4b", "gemma3:1b"], "ms": 3100,
                     "text": "It answers and can use tools.", "todo": None}
        self.test_takes, self.test_late, self.testing, self.test_ends = float(os.environ.get("FAKE_TEST_SECS", 0)), 0, False, threading.Event()
        self.names = 200, {"names": ["model-large-2", "model-small-2"]}
        self.phone = {"total": 7_900_000_000, "free": 3_100_000_000, "program": False, "model": None, "size": None, "bot": False, "verdict": "tight"}
        for ident, name, task, when in READY:
            self.jobs[ident] = {"id": ident, "name": name, "task": task, "ready": True, "when": {"at": None, "day": None, "hours": None, **when},
                                "may": ["look"], "window": None, "tell": "found", "on": False, "next": None, "running": None, "blocked": None, "last": None}
        self.server = ThreadingHTTPServer(("127.0.0.1", port), self._handler())
        self.server.daemon_threads = True
        self.port = self.server.server_address[1]
        threading.Thread(target=self.server.serve_forever, args=(.02,), daemon=True).start()

    def close(self):
        self.server.shutdown()
        self.server.server_close()

    def reset(self):
        """Ends what is running and forgets every chat."""
        self.stopped.update(self.chats)
        time.sleep(.1)
        self.chats.clear()

    # ---- a chat ----
    def add(self, c, kind, **x):
        with self.lock:
            c["events"].append({"n": (c["events"][-1]["n"] if c["events"] else 0) + 1, "t": int(time.time()), "type": kind, **x})

    def nap(self, c, s):
        end = time.time() + s * self.pace
        while time.time() < end and c["id"] not in self.stopped:
            time.sleep(.02)
        if c["id"] in self.stopped:
            raise InterruptedError

    def tool(self, c, name, title, args, result, s=1.2, state="done"):
        ident = f"t{len(c['events'])}"
        now = re.sub(r"^(Look|Read|Restart|Ask|Updat|Tri)(ed|e?d)?\b", lambda m: {"Updat": "Update", "Tri": "Try"}.get(m[1], m[1]), title)
        c["doing"] = None
        self.add(c, "tool", id=ident, name=name, title=now, args=args, state="running", result=None, ms=None)
        self.nap(c, s)
        c["doing"] = "Thinking"
        self.add(c, "tool", id=ident, name=name, title=title, args=args, state=state, result=result, ms=int(s * 640) + 12)

    def say(self, c, text):
        for piece in re.findall(r"\S+\s*", text):
            self.add(c, "text", text=piece)
            self.nap(c, .07)

    def ask(self, c, title, what, why):
        ident = f"q{len(c['events'])}"
        self.add(c, "ask", id=ident, title=title, what=what, why=why, expires=int(time.time()) + self.patience)
        self.answers[ident], c["doing"] = None, "Waits for your answer"
        while self.answers[ident] is None:
            if c["id"] in self.stopped:
                self.add(c, "answered", id=ident, allow=False, by="stop")
                raise InterruptedError
            time.sleep(.02)
        c["doing"] = "Thinking"
        self.add(c, "answered", id=ident, allow=self.answers[ident], by="owner")
        return self.answers[ident]

    def by(self):
        m = self.model
        return None if m["where"] in (None, "none") else {"where": m["where"], "name": m["name"], "at": m.get("company") or re.sub(r"^https?://|[:/].*$", "", m["address"] or "")}

    def play(self, c, text):
        try:
            self.nap(c, 1.6)
            if not self.model["reachable"]:
                self.add(c, "error", text="The model doesn't answer: " + self.model["error"], todo="Switch the other computer on, or choose another model.")
            elif re.search(r"rss|down|crash", text, re.I) and self.broken():
                self.fault(c)
            elif re.search(r"backup", text, re.I):
                self.tool(c, "pocket_backups_list", "Looked at the backups", {}, "db    2026-12-23 03:00   212 MB\napps  2026-12-21 03:30   1.4 GB")
                self.nap(c, 1)
                self.say(c, "The newest backup of the chat was made **today at 03:00** (212 MB). The one of your apps is two days old (1.4 GB).\n\nBoth are on this phone. A phone that breaks takes them along, so copy them to another device now and then.")
            else:
                self.tool(c, "pocket_problems", "Looked for problems", {}, "no problems" if not self.broken() else "freshrss: keeps crashing, 5 failed starts")
                self.tool(c, "pocket_status", "Looked at the phone", {}, "uptime 41 d 6 h\nload 1.42\nmemory 2.4 of 3.7 GB\nstorage 52 of 119 GB\nbattery 79 %, charging")
                self.tool(c, "pocket_backups_list", "Looked at the backups", {}, "db    2026-12-23 03:00   212 MB")
                self.nap(c, 1)
                if self.broken():
                    self.say(c, "Almost everything is fine. One thing is not:\n\n- **FreshRSS** keeps crashing since this evening\n\nThe phone has enough memory and storage, and the last backup is from today. Shall I look at FreshRSS?")
                else:
                    self.say(c, "Everything is fine.\n\n- All apps are running\n- The phone has 1.3 GB of memory and 67 GB of storage left\n- The last backup is from today, 03:00")
            self.add(c, "done", reason="end", text="", by=self.by())
        except InterruptedError:
            self.add(c, "done", reason="stopped", text="")
        with self.lock:                     # as the service does it: the pieces of a finished answer become one, with the number of the last
            events = []
            for ev in c["events"]:
                if ev["type"] == "text" and events and events[-1]["type"] == "text":
                    ev = {**ev, "text": events.pop()["text"] + ev["text"]}
                events.append(ev)
            c.update(events=events, running=False, doing=None)

    def fault(self, c):
        self.tool(c, "pocket_problems", "Looked for problems", {}, "freshrss: keeps crashing, 5 failed starts, since 20:41")
        self.tool(c, "pocket_logs", "Read the log of FreshRSS", {"log": "freshrss", "lines": 40}, LOG, 1.6)
        self.tool(c, "pocket_status", "Looked at the phone", {}, "uptime 41 d 6 h\nload 1.42\nmemory 2.4 of 3.7 GB\nstorage 52 of 119 GB", .8)
        self.nap(c, 1.2)
        self.say(c, "FreshRSS can't start because an old copy of it still holds its port, `9112`. It tried five times and then gave up. Your feeds are not damaged.\n\nA restart ends the old copy first and should fix it.")
        self.nap(c, .6)
        if not self.ask(c, "Restart FreshRSS?", "FreshRSS can't be used for about half a minute. Its data is not touched.",
                        "An old process still holds the port. Restarting ends it and starts FreshRSS again."):
            self.nap(c, .8)
            self.say(c, "All right, I changed nothing. You can restart it yourself on the dashboard.")
            return
        self.tool(c, "pocket_restart_service", "Restarted FreshRSS", {"service": "freshrss"}, "[ok]  restart issued for 'freshrss'", 2.8)
        self.repair()
        self.tool(c, "pocket_health", "Asked FreshRSS if it answers", {"service": "freshrss"}, "freshrss: 200 in 133 ms", 1.4)
        self.nap(c, .8)
        self.say(c, "FreshRSS is running again and answers in 133 ms.")

    # ---- HTTP ----
    def state(self):
        busy = next((c["id"] for c in self.chats.values() if c["running"]), None)
        return {"paused": self.paused, "model": self.model, "mcp": self.mcp, "busy": busy, "problems": {"checked": int(time.time()), "items": self.problems},
                "levels": {k: [{**t, "offered": True} for t in v] for k, v in LEVELS.items()}, "never": NEVER, "skills": SKILLS, "jobs": list(self.jobs.values()),
                "limits": {"question": 4000, "calls": 12, "minutes": 10, "ask_minutes": 10}}

    def start(self, ident, text):
        if self.state()["busy"]:
            return 409, {"error": "The assistant is still answering.", "todo": "Wait for it, or stop it.", "code": "busy"}
        c = self.chats.get(ident) or {"id": f"c-{time.time_ns()}", "title": text[:60], "at": int(time.time()), "events": [], "running": False}
        self.chats[c["id"]] = c
        self.stopped.discard(c["id"])
        c.update(running=True, doing="Thinking")
        self.add(c, "user", text=text)
        threading.Thread(target=self.play, args=(c, text), daemon=True).start()
        return 202, {"chat": c["id"]}

    def answer(self, method, path, q, d):
        no = (404, {"error": "That isn't there any more.", "todo": None, "code": "not_found"})
        if path == "/state":
            return 200, self.state()
        if path == "/chat" and method == "POST":
            return self.start(d.get("chat"), d["text"])
        if path == "/chat/answer":
            if self.answers.get(d["id"], True) is not None:
                return 409, {"error": "This question is over.", "todo": "Ask again.", "code": "too_late"}
            self.answers[d["id"]] = bool(d["allow"])
            return 200, {"ok": True}
        if path == "/chat/stop":
            self.stopped.add(d["chat"])
            return 200, {"ok": True}
        if path == "/chats":
            return 200, [{k: c[k] for k in ("id", "title", "at", "running")} for c in sorted(self.chats.values(), key=lambda c: -c["at"])]
        m = re.fullmatch(r"/(chats|runs)/([\w-]+)", path)
        if m:
            store = self.chats if m[1] == "chats" else self.runs
            if m[2] not in store:
                return no
            if method == "DELETE":
                return 200, {"ok": bool(store.pop(m[2]))}
            with self.lock:
                c, after = store[m[2]], int(q.get("after", 0))
                return 200, {**{k: v for k, v in c.items() if k != "events"}, "next": c["events"][-1]["n"] if c["events"] else 0, "events": [ev for ev in c["events"] if ev["n"] > after]}
        return self.more(method, path, d) or no

    # ---- jobs, model, other clients ----
    def was(self, job, state, text, ago, ms, events=(), checks=(), by="time", told=None):
        """A run that is over."""
        at, ident = int(time.time()) - ago, f"r-{len(self.runs) + 1}"
        self.runs[ident] = {"id": ident, "title": job["name"], "at": at, "running": False, "doing": None, "job": job["id"], "state": state, "text": text, "ms": ms, "by": by,
                            "told": told, "checks": list(checks), "events": [{"n": i + 1, "t": at + i, **ev} for i, ev in enumerate(events)]}
        job["last"] = self.line(self.runs[ident])
        return ident

    @staticmethod
    def line(r):
        return {"run": r["id"], "at": r["at"], "state": r["state"], "text": r["text"], "ms": r["ms"]}

    def run(self, job):
        ident = self.was(job, "running", None, 0, None, by="owner")
        r, job["running"] = self.runs[ident], ident
        job["last"] = next((self.line(x) for x in reversed(list(self.runs.values())) if x["job"] == job["id"] and x is not r), None)
        r.update(running=True, doing="Thinking")

        def work():
            t0 = time.time()
            try:
                self.nap(r, .8)
                bad = self.broken()
                r["checks"] = [{"id": "apps", "ok": not bad, "text": "FreshRSS does not answer." if bad else "Every app answers."},
                               {"id": "backup", "ok": True, "text": "The last backup is from today."}]
                self.tool(r, "pocket_problems", "Looked for problems", {}, "freshrss: keeps crashing" if bad else "no problems")
                self.nap(r, 1)
                self.say(r, "FreshRSS keeps crashing. I may only look, so I changed nothing." if bad else "Everything is fine.")
                r.update(state="found" if bad else "ok", text="FreshRSS does not answer." if bad else "Nothing is wrong.")
                self.add(r, "done", reason="end", text=None)
            except InterruptedError:
                r.update(state="failed", text="You stopped it.")
                self.add(r, "done", reason="stopped", text=None)
            r.update(running=False, doing=None, ms=int((time.time() - t0) * 1000))
            job.update(running=None, last=self.line(r))
        threading.Thread(target=work, daemon=True).start()
        return ident

    def change(self, job, d):
        job.update({k: v for k, v in d.items() if k in ("name", "task", "may", "window", "tell", "on")})
        if "when" in d:
            job["when"] = {"at": None, "day": None, "hours": None, **d["when"]}
        w = job["when"]
        job["next"] = None if not job["on"] or w["kind"] == "broken" else int(time.time()) + 3600 * (w["hours"] or 0)
        if job["next"] and not w["hours"]:
            now = int(time.time()) + self.zone
            hour, minute = map(int, w["at"].split(":"))
            at = now - now % 86400 + hour * 3600 + minute * 60
            while at <= now or (w["day"] and time.gmtime(at).tm_wday + 1 != w["day"]):
                at += 86400
            job["next"] = at - self.zone
        return job

    def more(self, method, path, d):
        if path == "/jobs" and method == "GET":
            return 200, list(self.jobs.values())
        if path == "/jobs":
            if "fail" in d["task"]:
                return 400, {"error": "The task is not clear.", "todo": "Write it in other words.", "code": "bad_request"}
            job = {"id": f"j-{len(self.jobs) + 1}", "ready": False, "running": None, "blocked": None, "last": None, "on": True}
            self.jobs[job["id"]] = job
            return 201, self.change(job, d)
        m = re.fullmatch(r"/jobs/([\w-]+)(?:/(run|stop|runs))?", path)
        if m and m[1] in self.jobs:
            job = self.jobs[m[1]]
            if m[2] == "runs":
                return 200, [self.line(r) for r in sorted(self.runs.values(), key=lambda r: -r["at"]) if r["job"] == job["id"]]
            if m[2] == "run":
                if self.paused or any(j["running"] for j in self.jobs.values()):
                    return 409, {"error": "All jobs are paused." if self.paused else "A job is running already.", "todo": None, "code": "busy"}
                return 202, {"run": self.run(job)}
            if m[2] == "stop":
                self.stopped.add(job["running"])
                return 200, {"ok": True}
            if method == "PATCH":
                return 200, self.change(job, d)
            if method == "DELETE":
                return (403, {"error": "A ready-made job can't be deleted.", "todo": "Switch it off.", "code": "not_allowed"}) if job["ready"] else (200, {"ok": bool(self.jobs.pop(m[1]))})
        if path == "/pause":
            self.paused = "owner" if d["on"] else None
            for j in self.jobs.values():
                j["blocked"] = "All jobs are paused." if d["on"] else None
            return 200, {"paused": self.paused}
        if path == "/model":
            known, company = next((p for p in listed()["PROVIDERS"] if p["id"] == d.get("provider")), {}), None
            if re.search(r"[@?#]", d.get("address") or ""):          # as Choice.from_request in scripts/assistant/model.py
                return 400, {"error": "This is not an address of a model.", "todo": "It looks like http://192.168.1.20:11434/v1", "code": "bad_request"}
            if d["where"] == "provider":
                d["address"] = known.get("address") or d["address"]
                if not (d["address"] or "").startswith("https://"):
                    return 400, {"error": "The address of a provider must begin with https.", "todo": None, "code": "bad_request"}
                company = known.get("company") or re.sub(r"^https://|/.*$", "", d["address"])
                if not d.get("agree") and not (self.model.get("agreed") and self.model.get("company") == company):
                    return 400, {"error": f"Nothing is sent to {company} before you have agreed to it.", "todo": "Read what is sent, and tick the box.", "code": "not_agreed"}
            none = d["where"] == "none"
            self.model.update(where=d["where"], name=None if none else d["name"] or "Qwen3.5-4B-Q4_0.gguf", address=None if none else d["address"] or "http://127.0.0.1:8081/v1", reachable=True, error=None, seconds=6.4,
                              key_set=bool(d["key"]) or (d["key"] is None and not none and bool(self.model.get("key_set"))), provider=d.get("provider"), limit=d.get("limit"), agreed=bool(company), company=company,
                              used=12400, leaves=f"Your questions and what the assistant reads to answer them (names of apps, versions, log lines) are sent to {company}." if company else None)
            return 200, self.model
        if path == "/model/key":
            self.model["key_set"] = False
            return 200, self.model
        if path == "/model/names":
            time.sleep(self.pace)
            return self.names
        if path == "/choices":
            have = listed()
            return 200, {"providers": [{k: p[k] for k in ("id", "name", "company", "address", "key", "prices", "data", "says")} for p in have["PROVIDERS"]], "checked": have["CHECKED"],
                         "programs": have["PROGRAMS"], "phone": self.phone, "phone_model": have["PHONE_MODEL"]}
        if path == "/model/test":
            time.sleep(self.test_late)
            self.test_ends.clear()
            self.testing = True
            stopped = self.test_ends.wait(self.test_takes or 3 * self.pace)
            self.testing = False
            if stopped:
                return 409, {"code": "stopped", "error": "You stopped the test.", "todo": "So nobody knows yet whether the model answers."}
            return 200, self.test
        if path == "/model/test/stop":
            self.test_ends.set()
            return 200, {"stopped": self.testing}
        if path == "/connect":
            return 200, {"clients": CLIENTS, "may": "Other AI programs can only look."}
        if path == "/connect/test":
            time.sleep(2.4 * self.pace)
            tools = [{**t, "level": k} for k, v in LEVELS.items() for t in v if k == "look"]
            return 200, {"ok": True, "ms": 2400, "tools": tools, "error": None, "todo": None}
        return None

    def _handler(fake):
        class H(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, *a):
                pass

            def do(self):
                n = int(self.headers.get("Content-Length") or 0)
                d = json.loads(self.rfile.read(n) or b"{}")
                path, _, query = self.path.partition("?")
                fake.seen.append((self.command, path, d))
                if self.headers.get("X-Pocket-Key") != fake.key:
                    status, out = 401, {"error": "The key is wrong.", "todo": None, "code": "bad_key"}
                else:
                    status, out = fake.answer(self.command, path, dict(p.split("=", 1) for p in query.split("&") if "=" in p), d)
                body = json.dumps(out).encode()
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
            do_GET = do_POST = do_PATCH = do_DELETE = do
        return H
