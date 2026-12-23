"""tests/fake_assistant.py — a stand-in for the assistant's service, for the tests of the panel and for its demo.

It speaks the contract of scripts/assistant over HTTP on the loopback and has no model: its answers are
written down here. `pace` stretches them to the speed of a phone (1) or lets them come at once (0).
"""
import json
import re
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


class FakeAssistant:
    def __init__(self, port=0, key="test-key", pace=0.0, broken=lambda: True, repair=lambda: None):
        self.key, self.pace, self.broken, self.repair = key, pace, broken, repair
        self.lock, self.stopped, self.answers = threading.RLock(), set(), {}
        self.paused, self.mcp = None, {"ok": True, "error": ""}
        self.model = {"where": "network", "name": "qwen3:4b", "address": "http://192.168.1.20:11434/v1", "key_set": False, "reachable": True,
                      "tools": True, "seconds": 6.4, "error": None, "leaves": None, "checked": int(time.time())}
        self.chats, self.runs, self.jobs, self.seen, self.problems = {}, {}, {}, [], []
        self.server = ThreadingHTTPServer(("127.0.0.1", port), self._handler())
        self.server.daemon_threads = True
        self.port = self.server.server_address[1]
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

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
            c["events"].append({"n": len(c["events"]) + 1, "t": int(time.time()), "type": kind, **x})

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
        self.add(c, "ask", id=ident, title=title, what=what, why=why, expires=int(time.time()) + 600)
        self.answers[ident], c["doing"] = None, "Waits for your answer"
        while self.answers[ident] is None:
            if c["id"] in self.stopped:
                self.add(c, "answered", id=ident, allow=False, by="stop")
                raise InterruptedError
            time.sleep(.02)
        c["doing"] = "Thinking"
        self.add(c, "answered", id=ident, allow=self.answers[ident], by="owner")
        return self.answers[ident]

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
            self.add(c, "done", reason="end", text="")
        except InterruptedError:
            self.add(c, "done", reason="stopped", text="")
        c.update(running=False, doing=None)

    def fault(self, c):
        self.tool(c, "pocket_problems", "Looked for problems", {}, "freshrss: keeps crashing, 5 failed starts, since 20:41")
        self.tool(c, "pocket_logs", "Read the log of FreshRSS", {"log": "freshrss", "lines": 40}, LOG, 1.6)
        self.tool(c, "pocket_status", "Looked at the phone", {}, "uptime 41 d 6 h\nload 1.42\nmemory 2.4 of 3.7 GB\nstorage 52 of 119 GB", .8)
        self.nap(c, 1.2)
        self.say(c, "FreshRSS can't start because an old copy of it still holds its port, `9112`. It tried five times and then gave up. Your feeds are not damaged.\n\nA restart ends the old copy first and should fix it.")
        self.nap(c, .6)
        if not self.ask(c, "Restart FreshRSS?", "FreshRSS is stopped and started again. Its page is away for about ten seconds. No data is changed and no other app is touched.",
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
                return 200, {**{k: v for k, v in c.items() if k != "events"}, "next": len(c["events"]), "events": c["events"][after:]}
        return self.more(method, path, d) or no

    def more(self, method, path, d):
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
