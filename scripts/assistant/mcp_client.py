"""A small MCP client: starts the server as a child and talks to it over stdio, one JSON
message per line (specification 2025-11-25, "Transports: stdio"). Written out here because
the SDK would cost this service about as much memory again as everything else together.

Two kinds of children. The one that stays for some minutes is started without the tools that
change something. For each change that is allowed, one with those tools is started, used once
and ended. So a mistake in this program can't make the first kind restart anything.
"""
import json
import os
import queue
import signal
import subprocess
import threading
import time

import base
import rules

PROTOCOL = "2025-11-25"
KNOWN = ("2025-11-25", "2025-06-18", "2025-03-26", "2024-11-05")
IDLE = 300


class Server:
    def __init__(self, argv, env):
        self.errors = base.path("mcp.err")
        os.makedirs(base.FOLDER, mode=0o700, exist_ok=True)
        with open(self.errors, "wb") as err:
            # In our own process group, not a new one: scripts/lib/common.sh sees by that who
            # asked for a restart of everything, and leaves this service running.
            self.child = subprocess.Popen(argv, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=err, env=env)
        self.waiting, self.lock, self.number, self.gone = {}, threading.Lock(), 0, False
        threading.Thread(target=self._read, daemon=True).start()
        try:
            hello = self.ask("initialize", {"protocolVersion": PROTOCOL, "capabilities": {},
                                            "clientInfo": {"name": "pocket-assistant", "version": "1"}}, 90)
            if hello.get("protocolVersion") not in KNOWN:
                raise base.Problem("no_mcp", "The MCP server speaks a version of the protocol that the assistant doesn't know.")
            self.name = (hello.get("serverInfo") or {}).get("name", "")
            self._write({"jsonrpc": "2.0", "method": "notifications/initialized"})
            self.tools, cursor = [], None
            while True:
                page = self.ask("tools/list", {"cursor": cursor} if cursor else {}, 60)
                self.tools += page.get("tools", [])
                cursor = page.get("nextCursor")
                if not cursor:
                    break
        except BaseException:
            self.close()
            raise

    def _read(self):
        for line in self.child.stdout:
            try:
                msg = json.loads(line)
            except ValueError:
                continue
            if not isinstance(msg, dict):
                continue
            if "method" in msg:
                if "id" in msg:      # the server asks us something; we offer nothing but an answer to ping
                    self._write({"jsonrpc": "2.0", "id": msg["id"], "result": {}} if msg["method"] == "ping" else
                                {"jsonrpc": "2.0", "id": msg["id"], "error": {"code": -32601, "message": "not supported"}})
                continue
            with self.lock:
                box = self.waiting.pop(msg.get("id"), None)
            if box:
                box.put(msg)
        with self.lock:
            self.gone = True
            boxes, self.waiting = list(self.waiting.values()), {}
        for box in boxes:
            box.put(None)

    def _write(self, msg):
        try:
            with self.lock:
                self.child.stdin.write(json.dumps(msg).encode() + b"\n")
                self.child.stdin.flush()
        except (OSError, ValueError):
            pass

    def ask(self, method, params, limit, stop=None):
        box = queue.Queue()
        with self.lock:
            if self.gone:
                raise self.failed()
            self.number += 1
            number = self.number
            self.waiting[number] = box
        self._write({"jsonrpc": "2.0", "id": number, "method": method, "params": params})
        end = time.monotonic() + limit
        while True:
            try:
                msg = box.get(timeout=0.2 if stop else max(0.1, end - time.monotonic()))
                break
            except queue.Empty:
                if (stop and stop()) or time.monotonic() >= end:
                    self.close()       # it would answer the next question late
                    raise TimeoutError from None
        if msg is None:
            raise self.failed()
        if "error" in msg:
            raise RuntimeError(base.one_line((msg["error"] or {}).get("message", "error"), 500))
        return msg.get("result") or {}

    def failed(self):
        try:
            with open(self.errors, encoding="utf-8", errors="replace") as f:
                last = [ln for ln in f.read()[-4000:].splitlines() if ln.strip()][-1:]
        except OSError:
            last = []
        return base.Problem("no_mcp", "The MCP server ended. " + base.one_line(last[0] if last else "", 300),
                            "Run scripts/steps/91-install-assistant.sh again.")

    def alive(self):
        return self.child.poll() is None and not self.gone

    def close(self):
        """As the specification says: close its input, wait, then TERM, then KILL."""
        try:
            self.child.stdin.close()
        except OSError:
            pass
        for sig, limit in ((None, 2), (signal.SIGTERM, 3), (signal.SIGKILL, 5)):
            try:
                if sig:
                    self.child.send_signal(sig)
                self.child.wait(limit)
                return
            except subprocess.TimeoutExpired:
                continue


def text_of(result):
    parts = [c.get("text", "") for c in result.get("content", []) if isinstance(c, dict) and c.get("type") == "text"]
    return "\n".join(parts)


class Mcp:
    def __init__(self):
        self.lock, self.reader, self.used, self.error, self.who = threading.RLock(), None, 0, None, None
        self.offered = base.load("offered.json", {})       # name -> its arguments
        threading.Thread(target=self._end_idle, daemon=True).start()

    @staticmethod
    def installed():
        return os.access(base.MCP_PYTHON, os.X_OK) and os.path.isfile(base.MCP_SERVER)

    def start(self, change, who="checks"):
        if not self.installed():
            raise base.Problem("no_mcp", "The MCP server is not installed.", "Its file scripts/mcp/pocket-mcp.py is missing.")
        env = {**os.environ, "POCKET_ROOT": base.ROOT, "ENABLE_MCP": "true", "MCP_TRANSPORT": "stdio", "MCP_ALLOW_DANGER": "false",
               "MCP_ALLOW_OPERATE": "true" if change else "false", "MCP_LOG_REDACT": "true",
               "MCP_CALLER": f"assistant, {who}"}       # for the audit log
        return Server([base.MCP_PYTHON, base.MCP_SERVER], env)

    def _started(self, server):
        for tool in server.tools:
            self.offered[tool["name"]] = sorted((tool.get("inputSchema") or {}).get("properties") or {})

    def learn(self):
        """Which of our tools does this server have? Once per version of the server file."""
        try:
            stamp = int(os.stat(base.MCP_SERVER).st_mtime)
        except OSError:
            stamp = 0
        with self.lock:
            if self.offered.get("") == [stamp] and self.error is None:
                return
            try:
                server = self.start(change=True)
                server.close()
            except (base.Problem, RuntimeError, TimeoutError, OSError) as e:
                self.error = e.text if isinstance(e, base.Problem) else "The MCP server did not start."
                raise base.Problem("no_mcp", self.error, getattr(e, "todo", None)) from None
            self.offered = {"": [stamp]}
            self._started(server)
            self.error = None
            base.save("offered.json", self.offered)

    def has(self, name):
        """True, False, or None if the server has not been asked yet."""
        return name in self.offered if self.offered else None

    def look(self, who, name, args, stop=None, limit=110):
        """Ask the server without tools that change something."""
        with self.lock:
            if self.reader and (not self.reader.alive() or self.who != who):
                self.reader.close()
                self.reader = None
            if not self.reader:
                self.reader, self.who = self.start(False, who), who
            self.used = time.monotonic()
            try:
                return self._call(self.reader, name, args, limit, stop)
            finally:
                self.used = time.monotonic()

    def act(self, who, name, args, limit=300):
        """One call of a tool behind the switch. The caller has checked that it is allowed."""
        if not rules.TOOLS[name].switch:
            raise ValueError(name)
        server = self.start(True, who)
        try:
            return self._call(server, name, args, limit, None)
        finally:
            server.close()

    def _call(self, server, name, args, limit, stop):
        known = self.offered.get(name)
        args = {k: v for k, v in args.items() if known is None or k in known}
        result = server.ask("tools/call", {"name": name, "arguments": args}, limit, stop)
        return not result.get("isError"), text_of(result)

    def _end_idle(self):
        while True:
            time.sleep(20)
            with self.lock:
                if self.reader and time.monotonic() - self.used > IDLE:
                    self.reader.close()
                    self.reader = None

    def close(self):
        with self.lock:
            if self.reader:
                self.reader.close()
                self.reader = None
