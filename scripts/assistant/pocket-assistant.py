#!/usr/bin/env python3
"""The assistant of pocket-homeserver: a chat with tools and jobs, for the admin panel.

Runs in Termux next to the panel, only with ENABLE_ASSISTANT=true, on the loopback address
only, and answers only who has the key of the panel. Standard library only. docs/ASSISTANT.md
says what it does; rules.py is what it may do.
"""
import hmac
import json
import os
import re
import secrets
import signal
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
sys.dont_write_bytecode = True

import base                     # noqa: E402
import jobs as jobs_            # noqa: E402
import mcp_client               # noqa: E402
import model                    # noqa: E402
import providers                # noqa: E402
import rules                    # noqa: E402
import skills as skills_        # noqa: E402
import talk                     # noqa: E402
from base import Problem        # noqa: E402


class App:
    def __init__(self):
        self.key = base.read_text("panel.key").strip()
        if len(self.key) < 32:
            self.key = secrets.token_urlsafe(32)
            base.write_private("panel.key", self.key + "\n")
        base.hide(self.key)
        model.Choice.saved()                    # its key is hidden from now on
        self.mcp, self.skills = mcp_client.Mcp(), skills_.Skills()
        self.engine = talk.Engine(self.mcp, self.skills)
        self.chats, self.jobs = talk.Chats(self.engine), jobs_.Jobs(self.engine)
        talk.AFTER_START = self.engine.ended_since

    def recover(self):
        """After a start: a model that was left behind is ended, and what was cut off gets an end. A backup that still runs can take minutes, so
        the clock for the jobs begins after that, and the service answers meanwhile."""
        try:
            model.PHONE.end_left_behind()
            self.chats.recover()
            self.jobs.recover()
        except Exception as e:      # noqa: BLE001
            base.log(f"start: {type(e).__name__}: {e}")
        self.jobs.clock()

    # ── answers ──
    def model_state(self):
        c, last = model.Choice.saved(), self.engine.last
        used = model.Meter.today()
        return {"where": "none" if c.none else c.where, "name": c.name, "address": c.address, "key_set": bool(c.key), "reachable": last.get("reachable"),
                "tools": last.get("tools"), "seconds": last.get("seconds"), "error": last.get("error"), "leaves": c.leaves(), "checked": last.get("checked"),
                "provider": c.provider, "company": c.company() if c.where == "provider" else None, "limit": c.limit, "agreed": c.agreed, "used": used["tokens"], "requests": used["requests"], "count_lost": used["lost"]}

    def choices(self):
        """All that the page needs to explain the choice before it is made."""
        shown = ("id", "name", "company", "address", "key", "prices", "data", "says")
        return {"providers": [{k: p[k] for k in shown} for p in providers.PROVIDERS], "checked": providers.CHECKED, "programs": providers.PROGRAMS,
                "phone": model.phone(), "phone_model": providers.PHONE_MODEL}

    def state(self):
        levels = {level: [{"name": n, "title": t.title, "offered": bool(self.skills.all()) if n == "pocket_skill" else self.mcp.has(n)}
                          for n, t in rules.TOOLS.items() if t.level == level] for level in ("look", "repair", "update")}
        now, watch = self.chats.now, self.jobs.watch
        if watch.health():
            watch.look()
        return {
            "paused": self.jobs.pause_state(), "model": self.model_state(),
            "mcp": {"ok": False if self.mcp.error or not self.mcp.installed() else True if self.mcp.offered else None,
                    "error": self.mcp.error or (None if self.mcp.installed() else "The MCP server is not installed.")},
            "busy": now.id if now and now.running else None,
            "problems": {"checked": watch.at, "items": [{k: p[k] for k in ("id", "what", "todo")} for p in watch.items]},
            "levels": levels, "never": rules.NEVER, "skills": [{k: s[k] for k in ("id", "title", "when")} for s in self.skills.all()],
            "jobs": self.jobs.list(),
            "limits": {"question": talk.QUESTION, "calls": talk.CALLS, "minutes": talk.MINUTES, "ask_minutes": talk.ASK_MINUTES},
        }

    def set_model(self, body):
        if self.chats.now and self.chats.now.running or self.jobs.now and self.jobs.now.running:
            raise Problem("busy", "The model is in use.", "Wait for the end of the answer, or stop it.", 409)
        choice = model.Choice.from_request(body)
        model.end_test()
        self.jobs.keep()
        choice.save()
        if choice.key:
            base.scrub(choice.key)
            with self.jobs.lock:
                for job in self.jobs.jobs.values():
                    job.update(base.clean_all(job))
        self.engine.last = {}
        base.save("last.json", {})
        return self.model_state()

    def forget_key(self):
        """The file goes, and nothing else changes. Not while an answer uses it."""
        if self.chats.now and self.chats.now.running or self.jobs.now and self.jobs.now.running:
            raise Problem("busy", "The key is in use.", "Wait for the end of the answer, or stop it.", 409)
        model.forget_key()
        return self.model_state()

    def model_names(self, body):
        """The models at this address, to choose from. Only the key goes there, no question."""
        choice = model.Choice.from_request(body, only_names=True)
        if choice.where not in ("network", "provider"):
            raise Problem("bad_request", "Only a computer or a provider has a list of models.")
        return {"names": model.Client(choice).names()}

    def test_model(self, body):
        choice = model.Choice.from_request(body) if body else model.Choice.saved()
        if not choice.where:
            raise Problem("no_model", "No model is chosen yet.", "Choose one first.")
        model.end_test()                        # a new one takes the place of the old one
        if not model.USING.acquire(timeout=3):
            raise Problem("busy", "The model is in use.", "Try again when the answer is finished.", 409)
        over = threading.Event()

        def ended():
            if over.by_owner:
                return Problem("stopped", "You stopped the test.", "So nobody knows yet whether the model answers.", 409)
            return Problem("stopped", "The test was ended, because something else needed the model.", "Test again when that is done.", 409)
        began, client, never = time.monotonic(), model.Client(choice), over.is_set
        model.TESTS.append((client, over))
        out = {"ok": False, "reachable": False, "tools": None, "name": choice.name, "names": [], "ms": None, "text": "", "todo": None}
        try:
            if choice.where == "phone":
                model.PHONE.ready(never, lambda text: None)
            try:
                out["names"] = client.names() if choice.where != "phone" else []
            except Problem as e:
                if e.code != "model_failed":        # some servers have no list, and answer all the same
                    raise
            tool = {"type": "function", "function": {"name": "read_battery", "description": "The charge of the phone's battery in percent.",
                                                     "parameters": {"type": "object", "properties": {}, "required": []}}}
            text, calls = client.chat([{"role": "system", "content": "Answer from what the tools say. Never guess."},
                                       {"role": "user", "content": "How full is the battery of the phone?"}], [tool], lambda piece: None, 280, never, most=None if choice.where == "provider" else 300)
            out.update(reachable=True, tools=any(c["name"] == "read_battery" for c in calls))
            out["ok"] = out["tools"]
            out["text"] = "It answers and can use tools." if out["tools"] else "It answers, but it did not use the tool it needed."
            out["todo"] = None if out["tools"] else "Choose a model that supports tools (function calling). docs/ASSISTANT.md names some."
        except Problem as e:
            if over.is_set():
                raise ended() from None
            out.update(reachable=e.code not in ("model_unreachable",), tools=False if e.code == "no_tools" else None, text=e.text, todo=e.todo)
        except model.Stopped:
            raise ended() from None
        finally:
            model.TESTS.clear()
            model.USING.release()
        out["ms"] = int((time.monotonic() - began) * 1000)
        if not body:
            self.engine.remember(reachable=out["reachable"], tools=out["tools"], seconds=round(out["ms"] / 1000, 1), error=None if out["ok"] else out["text"])
        return out

    # ── requests ──
    def handle(self, method, path, query, body):
        """Returns (status, value). Raises Problem."""
        m = re.fullmatch(r"/(\w+)(?:/([\w-]+))?(?:/(\w+))?", path)
        one, two, three = m.groups() if m else (None, None, None)
        route = (method, one, two, three)
        chats, jobs = self.chats, self.jobs

        def after():
            try:
                return max(0, int(query.get("after", "0")))
            except ValueError:
                raise Problem("bad_request", "after must be a number.") from None
        match route:
            case ("GET", "state", None, None):
                return 200, self.state()
            case ("POST", "chat", None, None):
                jobs.keep()
                return 202, {"chat": chats.ask(body.get("chat"), body.get("text"))}
            case ("POST", "chat", "answer", None):
                chats.reply(str(body.get("chat")), body.get("id"), body.get("allow"))
                return 200, {"ok": True}
            case ("POST", "chat", "stop", None):
                chats.stop(str(body.get("chat")))
                return 200, {"ok": True}
            case ("GET", "chats", None, None):
                return 200, chats.list()
            case ("GET", "chats", ident, None):
                return 200, chats.get(ident).show(after())
            case ("DELETE", "chats", ident, None) if ident:
                chats.delete(ident)
                return 200, {"ok": True}
            case ("GET", "jobs", None, None):
                return 200, jobs.list()
            case ("POST", "jobs", None, None):
                return 201, jobs.create(body)
            case ("PATCH", "jobs", ident, None) if ident:
                return 200, jobs.change(ident, body)
            case ("DELETE", "jobs", ident, None) if ident:
                jobs.delete(ident)
                return 200, {"ok": True}
            case ("POST", "jobs", ident, "run"):
                if jobs.pause_state():
                    raise Problem("busy", jobs.blocked(), "Let the jobs go on first.", 409)
                return 202, {"run": jobs.start(ident, "owner")}
            case ("POST", "jobs", ident, "stop"):
                jobs.get(ident)
                jobs.stop(ident)
                return 200, {"ok": True}
            case ("GET", "jobs", ident, "runs"):
                return 200, jobs.runs_of(ident)
            case ("GET", "runs", ident, None) if ident:
                t = jobs.run_of(ident)
                return 200, {**t.show(after()), **{k: t.more.get(k) for k in ("job", "state", "text", "ms", "by", "checks", "told")}}
            case ("POST", "pause", None, None):
                return 200, {"paused": jobs.pause(body.get("on"))}
            case ("POST", "model", None, None):
                return 200, self.set_model(body)
            case ("POST", "model", "names", None):
                return 200, self.model_names(body)
            case ("DELETE", "model", "key", None):
                return 200, self.forget_key()
            case ("GET", "choices", None, None):
                return 200, self.choices()
            case ("POST", "model", "test", None):
                return 200, self.test_model(body)
            case ("POST", "model", "test", "stop"):
                return 200, {"stopped": model.end_test(by_owner=True)}
            case ("GET", "skills", None, None):
                return 200, self.skills.all()
            case ("GET", "connect", None, None):
                return 200, skills_.connect()
            case ("POST", "connect", "test", None):
                return 200, skills_.connect_test()
        raise Problem("not_found", "This does not exist.", None, 404)


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    timeout = 60
    server_version, sys_version = "pocket-assistant", ""

    def log_message(self, *args):
        pass            # the page asks twice a second; errors are logged where they happen

    def reply(self, status, value, kind="application/json; charset=utf-8"):
        data = value if isinstance(value, bytes) else json.dumps(base.clean_all(value), ensure_ascii=False).encode()
        self.send_response(status)
        self.send_header("Content-Type", kind)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(data)

    def serve(self):
        app = self.server.app
        try:
            size = self.headers.get("Content-Length", "0")
            if not size.isdigit() or int(size) > 65536 or self.headers.get("Transfer-Encoding"):
                self.close_connection = True
                raise Problem("too_long", "The request is too long.", None, 413)
            raw = self.rfile.read(int(size))
            if not hmac.compare_digest(self.headers.get("X-Pocket-Key", "").encode("latin-1", "replace"), app.key.encode()):
                raise Problem("bad_key", "The key is wrong.", "Read the file panel.key again.", 401)
            path, _, query = self.path.partition("?")
            if (self.command, path) == ("GET", "/skills.zip"):
                return self.reply(200, app.skills.zip(), "application/zip")
            try:
                body = json.loads(raw) if raw.strip() else {}
            except ValueError:
                body = None
            if not isinstance(body, dict):
                raise Problem("bad_request", "The body must be a JSON object.")
            values = dict(part.partition("=")[::2] for part in query.split("&") if part)
            self.reply(*app.handle(self.command, path, values, body))
        except Problem as e:
            self.reply(e.status, {"error": e.text, "todo": e.todo, "code": e.code})
        except (BrokenPipeError, ConnectionResetError, TimeoutError):
            self.close_connection = True
        except Exception as e:      # noqa: BLE001
            base.log(f"{self.command} {self.path.partition('?')[0]}: {type(e).__name__}: {e}")
            self.reply(500, {"error": "Something went wrong inside the assistant.", "todo": "Its log says more: assistant.log.", "code": "internal"})

    do_GET = do_POST = do_PATCH = do_DELETE = serve


class Server(ThreadingHTTPServer):
    daemon_threads = True

    def handle_error(self, request, client_address):
        """Somebody who only looks whether the port is open, or hangs up, is no fault: no twenty lines of Python for that."""
        if not isinstance(sys.exc_info()[1], ConnectionError):
            super().handle_error(request, client_address)


def main():
    if base.env("ENABLE_ASSISTANT") != "true":
        sys.exit("The assistant is off: ENABLE_ASSISTANT is not true.")
    if not base.DATA:
        sys.exit("DATA_DIR is not set. Start this with the file that scripts/steps/91-install-assistant.sh writes.")
    os.umask(0o077)
    server = Server(("127.0.0.1", base.PORT), Handler)
    server.app = app = App()

    def leave(*_):
        app.mcp.close()
        model.PHONE.end()
        os._exit(0)
    signal.signal(signal.SIGTERM, leave)
    signal.signal(signal.SIGINT, leave)
    threading.Thread(target=app.recover, daemon=True).start()
    base.log(f"listening on 127.0.0.1:{base.PORT}")
    server.serve_forever()


if __name__ == "__main__":
    main()
