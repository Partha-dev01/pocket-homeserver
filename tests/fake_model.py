"""A stand-in for a language model: speaks the OpenAI format and asks for real tools.

    python3 tests/fake_model.py PORT

It is not clever. It looks for words in the question, calls the tools that fit, and says what
they answered. For the tests, a question can hold its orders, one per line:

    !call NAME {"json": "arguments"}    call a tool (several with ! at the start of each line)
    !say TEXT    !forever    !broken    !cut    !astext    !empty    !slow SECONDS    !status CODE
"""
import json
import re
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

APPS = {"rss": "freshrss", "freshrss": "freshrss", "password": "vaultwarden", "vaultwarden": "vaultwarden", "photo": "photos",
        "music": "navidrome", "chat": "matrix", "bookmark": "linkding", "note": "memos"}


def plan(messages, tools):
    """What to do now: ("call", name, arguments) or ("say", text) or another order."""
    start = max(i for i, m in enumerate(messages) if m["role"] == "user" and not m["content"].startswith(("Stop looking", "Please answer", "That was not")))
    question, after = messages[start]["content"], messages[start + 1:]
    steps = [m for m in after if m["role"] == "assistant"]
    results = [m["content"] for m in after if m["role"] == "tool"]
    orders = re.findall(r"^(?:Your job, from the owner: )?!(\w+) ?(.*)$", question, re.M)
    if orders:
        if len(steps) < len(orders):
            what, rest = orders[len(steps)]
            if what == "call":
                name, _, args = rest.partition(" ")
                return "call", name, args or "{}"
            return what, rest
        if orders[-1][0] == "forever":
            return "forever", ""
        return "say", "Done. " + (results[-1] if results else "")
    if not tools:
        return "say", "This is what I found so far: " + short(results)
    names, text = {t["function"]["name"] for t in tools}, question.lower()
    app = next((a for word, a in APPS.items() if word in text), None)
    wanted = []
    if "backup" in text or "back up" in text:
        wanted = [("pocket_backups_list", {})]
    elif "update" in text:
        wanted = [("pocket_updates", {}), ("pocket_apps", {})]
    elif app and "pocket_app" in names:
        wanted = [("pocket_app", {"app": app})]
    else:
        wanted = [("pocket_problems", {})]
    wanted = [w for w in wanted if w[0] in names][:1]
    if len(steps) < len(wanted):
        return "call", wanted[len(steps)][0], json.dumps(wanted[len(steps)][1])
    bad = re.search(r'"down": \[\s*"([\w-]+)"|pocket_restart_service\(\'([\w-]+)\'\)', " ".join(results))
    down = bad and (bad[1] or bad[2])
    if down and len(steps) == len(wanted) and "pocket_restart_service" in names:
        return "call", "pocket_restart_service", json.dumps({"service": down, "reason": "Its program is not running, and nothing else is wrong."})
    if any("The owner said no" in r for r in results):
        return "say", f"All right, I leave {down} as it is. You can restart it on the page Services."
    if down and len(steps) > len(wanted):
        return "say", f"{down} was not running. I restarted it; look in half a minute whether it opens."
    return "say", "I looked. " + short(results)


def short(results):
    lines = [ln for r in results for ln in r.splitlines()[1:-1] if ln.strip(" {}[]")]
    return " ".join(" ".join(lines[:6]).split())[:400] or "There is nothing to report."


class Handler(BaseHTTPRequestHandler):
    seen = []          # every request, for the tests

    def log_message(self, *args):
        pass

    def answer(self, status, value):
        data = json.dumps(value).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self):
        self.answer(200, {"object": "list", "data": [{"id": "stand-in", "object": "model"}]})

    def piece(self, delta, finish=None):
        self.wfile.write(b"data: " + json.dumps({"object": "chat.completion.chunk", "choices": [
            {"index": 0, "delta": delta, "finish_reason": finish}]}).encode() + b"\n\n")
        self.wfile.flush()

    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        self.seen.append({"path": self.path, "auth": self.headers.get("Authorization"), "body": body})
        what, *rest = plan(body["messages"], body.get("tools"))
        if what == "status":
            code, _, text = rest[0].partition(" ")
            return self.answer(int(code), {"error": {"message": text or "no"}})
        if what == "slow":
            time.sleep(float(rest[0] or 5))
            what, rest = "say", ["That took a while."]
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.end_headers()
        if what == "forever":
            what, rest = "call", ["pocket_problems", "{}"] if len(self.seen) % 2 else ["pocket_backups_list", "{}"]
        if what == "call":
            self.piece({"role": "assistant", "content": None})
            self.piece({"tool_calls": [{"index": 0, "id": f"call_{len(self.seen)}", "type": "function", "function": {"name": rest[0], "arguments": ""}}]})
            for i in range(0, len(rest[1]), 9):          # in pieces, as real servers send them
                self.piece({"tool_calls": [{"index": 0, "function": {"arguments": rest[1][i:i + 9]}}]})
            self.piece({}, "tool_calls")
        elif what == "broken":
            self.wfile.write(b"data: {this is not json\n\n")
            return None
        elif what == "cut":
            self.piece({"content": "The beginning of "})
            return None
        elif what == "astext":
            self.piece({"content": '<tool_call>\n{"name": "pocket_problems", "arguments": {}}\n</tool_call>'}, "stop")
        elif what != "empty":
            for word in re.findall(r"\S+\s*", rest[0]):
                self.piece({"content": word})
                time.sleep(Handler.pause)
            self.piece({}, "stop")
        self.wfile.write(b"data: [DONE]\n\n")
        return None

    pause = 0.0


def serve(port=0, pause=0.0):
    Handler.pause = pause
    server = ThreadingHTTPServer(("127.0.0.1", port), Handler)
    server.daemon_threads = True
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server


if __name__ == "__main__":
    serve(int(sys.argv[1]), pause=0.04)
    print(f"stand-in model on http://127.0.0.1:{sys.argv[1]}/v1", flush=True)
    threading.Event().wait()
