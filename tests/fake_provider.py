"""Stand-ins for the providers of language models, over https: they speak the three formats as the providers' own documentation
describes them (read on 2026-12-28, sources in scripts/assistant/formats.py), and refuse what those would refuse. What they
answer is decided by the question, as in fake_model.py.

    openai, grok         Responses API: flat tools, `store: false`, the reasoning item comes back encrypted and must be returned
    anthropic            Messages API: x-api-key, a version, no temperature, signed thinking must come back unchanged
    google               chat completions; the signature of a call must be returned with it
    deepseek             chat completions; without `thinking: disabled` its reasoning would have to be returned
    mistral              chat completions; a field that it doesn't know is an error
    groq, openrouter     chat completions
"""
import json
import re
import ssl
import subprocess
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import fake_model

KEY = "sk-test-0123456789abcdefPROVIDER"
SIGNED = "EqQBCgIYAhIM1gbcDa9GJwZA2b3hGgxBdjrkzLoky3dl1pkiMOYds"
CHAT_FIELDS = {"model", "messages", "stream", "max_tokens", "tools", "tool_choice"}


class Refused(Exception):
    def __init__(self, status, kind, text):
        super().__init__(text)
        self.status, self.kind = status, kind


def need(ok, text, status=400, kind="invalid_request_error"):
    if not ok:
        raise Refused(status, kind, text)


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    seen, pause = [], 0.0

    def log_message(self, *args):
        pass

    @property
    def who(self):
        return self.path.split("/")[1]

    # ── what goes out ──
    def answer(self, status, value):
        data = json.dumps(value).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def event(self, value, name=None):
        self.wfile.write((f"event: {name}\n" if name else "").encode() + b"data: " + json.dumps(value).encode() + b"\n\n")
        self.wfile.flush()

    def begin(self):
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream; charset=utf-8")
        self.send_header("Connection", "close")
        self.end_headers()
        self.close_connection = True

    def fail(self, e):
        shown = f"{e} (key {KEY}, that is {KEY[:7]}...{KEY[-4:]})"           # real ones repeat a part of the key
        if self.who == "anthropic":
            return self.answer(e.status, {"type": "error", "error": {"type": e.kind, "message": shown}, "request_id": "req_1"})
        return self.answer(e.status, {"error": {"message": shown, "type": e.kind, "code": e.kind}})

    # ── requests ──
    def check_key(self):
        if self.who == "anthropic":
            given = self.headers.get("x-api-key")
            need(self.headers.get("anthropic-version") == "2026-10-21", "anthropic-version: header is required")
        else:
            given = (self.headers.get("Authorization") or "").removeprefix("Bearer ")
        need(given == KEY, "invalid key", 401, "authentication_error" if self.who == "anthropic" else "invalid_api_key")

    def do_GET(self):
        self.seen.append({"who": self.who, "path": self.path, "body": None, "headers": dict(self.headers)})
        try:
            self.check_key()
        except Refused as e:
            return self.fail(e)
        lists = {
            "anthropic": [{"type": "model", "id": "claude-test-1", "display_name": "Claude Test 1"}],
            "google": [{"id": "models/gemini-test-1", "object": "model"}],
            "mistral": [{"id": "mistral-test-1", "capabilities": {"function_calling": True}}, {"id": "mistral-embed", "capabilities": {"function_calling": False}}],
            "openrouter": [{"id": "maker/test-1", "supported_parameters": ["max_tokens", "tools"]}, {"id": "maker/no-tools", "supported_parameters": ["max_tokens"]}],
        }
        need_path = self.path.split("?")[0].endswith("/models")
        return self.answer(200 if need_path else 404, {"object": "list", "data": lists.get(self.who, [{"id": f"{self.who}-test-1", "object": "model"}])})

    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        self.seen.append({"who": self.who, "path": self.path, "body": body, "headers": dict(self.headers)})
        try:
            self.check_key()
            speak = {"/responses": self.speak_responses, "/messages": self.speak_messages, "/chat/completions": self.speak_chat}
            path = next((p for p in speak if self.path.endswith(p)), None)
            need(path, "no such path", 404, "not_found_error")
            speak[path](body)
        except Refused as e:
            self.fail(e)

    def plan(self, messages, tools):
        what, *rest = fake_model.plan(messages, tools)
        if what == "status":
            code, _, text = rest[0].partition(" ")
            raise Refused(int(code), "api_error", text or "no")
        if what == "slow":
            time.sleep(float(rest[0] or 5))
            what, rest = "say", ["That took a while."]
        if what == "forever":
            what, rest = ("call", ["pocket_problems", "{}"] if len(self.seen) % 2 else ["pocket_backups_list", "{}"]) if tools else ("say", ["This is what I know so far."])
        return what, rest

    # ── OpenAI, Grok ──
    def speak_responses(self, body):        # not "responses": the class of the library has something of that name
        need(self.who in ("openai", "grok"), "no such path", 404)
        need(set(body) <= {"model", "instructions", "input", "stream", "store", "include", "max_output_tokens", "tools", "tool_choice"}, f"unknown parameter in {sorted(body)}")
        need(body.get("store") is False, "this test wants nothing stored")
        messages, calls, reasoned = [{"role": "system", "content": body["instructions"]}], set(), False
        for item in body["input"]:
            kind = item.get("type", "message")
            if kind == "message" and item["role"] == "user":
                messages.append({"role": "user", "content": item["content"]})
            elif kind == "message":
                text = item["content"] if isinstance(item["content"], str) else "".join(p["text"] for p in item["content"])
                messages.append({"role": "assistant", "content": text})
            elif kind == "reasoning":
                need(item.get("encrypted_content") == SIGNED, "Item 'rs_1' not found. Items are not persisted when `store` is set to false.", 404)
                reasoned = True
            elif kind == "function_call":
                need(reasoned, "Item of type 'function_call' was provided without its required 'reasoning' item.")
                calls.add(item["call_id"])
                messages.append({"role": "assistant", "content": ""})
            elif kind == "function_call_output":
                need(item["call_id"] in calls, "No tool call found for function call output")
                messages.append({"role": "tool", "content": item["output"]})
        tools = body.get("tools")
        for t in tools or []:
            need(t["type"] == "function" and t.get("name") and "function" not in t, "Missing required parameter: 'tools[0].name'.")
        allowed = None if body.get("tool_choice") == "none" else [{"function": {"name": t["name"]}} for t in tools or []]
        what, rest = self.plan(messages, allowed)
        self.begin()
        base = {"id": "resp_1", "object": "response", "status": "in_progress", "output": [], "usage": None}
        self.event({"type": "response.created", "response": base, "sequence_number": 0}, "response.created")
        if what in ("broken", "cut"):
            return
        if what == "failed":
            return self.event({"type": "response.failed", "response": {**base, "status": "failed", "error": {"code": rest[0], "message": f"fault with {KEY}"}}}, "response.failed")
        done = [{"id": "rs_1", "type": "reasoning", "summary": [], "encrypted_content": SIGNED}]
        self.event({"type": "response.output_item.done", "output_index": 0, "item": done[0]}, "response.output_item.done")
        if what == "call":
            item = {"id": "fc_1", "type": "function_call", "status": "completed", "call_id": f"call_{len(self.seen)}", "name": rest[0], "arguments": rest[1]}
            self.event({"type": "response.output_item.added", "output_index": 1, "item": {**item, "arguments": ""}}, "response.output_item.added")
            for i in range(0, len(rest[1]), 9):
                self.event({"type": "response.function_call_arguments.delta", "output_index": 1, "item_id": "fc_1", "delta": rest[1][i:i + 9]}, "response.function_call_arguments.delta")
        else:
            words = re.findall(r"\S+\s*", rest[0]) if what == "say" else []
            for word in words:
                self.event({"type": "response.output_text.delta", "output_index": 1, "content_index": 0, "delta": word}, "response.output_text.delta")
                time.sleep(self.pause)
            item = {"id": "msg_1", "type": "message", "status": "completed", "role": "assistant", "content": [{"type": "output_text", "text": "".join(words), "annotations": []}]}
        self.event({"type": "response.output_item.done", "output_index": 1, "item": item}, "response.output_item.done")
        end = "incomplete" if what == "long" else "completed"
        self.event({"type": f"response.{end}", "response": {**base, "status": end, "incomplete_details": {"reason": "max_output_tokens"} if what == "long" else None, "output": [*done, item],
                                                           "usage": {"input_tokens": 1000, "output_tokens": 50, "total_tokens": 1050}}}, f"response.{end}")

    # ── Anthropic ──
    def speak_messages(self, body):
        need(self.who == "anthropic", "no such path", 404)
        for name in ("temperature", "top_p", "top_k"):
            need(name not in body, f"{name}: Extra inputs are not permitted")
        need(isinstance(body.get("max_tokens"), int), "max_tokens: Field required")
        messages, wanted = [{"role": "system", "content": body.get("system", "")}], None
        need(body["messages"][0]["role"] == "user", "messages: first message must use the \"user\" role")
        for m in body["messages"]:
            blocks = m["content"] if isinstance(m["content"], list) else [{"type": "text", "text": m["content"]}]
            need(all(b["text"] for b in blocks if b["type"] == "text"), "messages: text content blocks must be non-empty")
            if wanted:
                got = [b["tool_use_id"] for b in blocks if b["type"] == "tool_result"]
                need(m["role"] == "user" and got == wanted and [b["type"] for b in blocks[:len(got)]] == ["tool_result"] * len(got),
                     "`tool_use` ids were found without `tool_result` blocks immediately after")
            wanted = [b["id"] for b in blocks if b["type"] == "tool_use"]
            if m["role"] == "assistant":
                need(not wanted or blocks[0] == {"type": "thinking", "thinking": "", "signature": SIGNED}, "Expected `thinking` or `redacted_thinking`, but found `tool_use`")
                messages.append({"role": "assistant", "content": "".join(b.get("text", "") for b in blocks)})
            else:
                for b in blocks:
                    messages.append({"role": "tool" if b["type"] == "tool_result" else "user", "content": b["content"] if b["type"] == "tool_result" else b["text"]})
            need(not wanted or body.get("tools"), "Requests which have `tool_use` or `tool_result` blocks must define tools")
        for t in body.get("tools", []):
            need(set(t) == {"name", "description", "input_schema"}, "tools.0.custom: Extra inputs are not permitted")
        allowed = None if body.get("tool_choice") == {"type": "none"} else [{"function": {"name": t["name"]}} for t in body.get("tools", [])]
        what, rest = self.plan(messages, allowed)
        self.begin()
        self.event({"type": "message_start", "message": {"id": "msg_1", "type": "message", "role": "assistant", "content": [], "model": body["model"], "stop_reason": None,
                                                         "usage": {"input_tokens": 400, "cache_read_input_tokens": 600, "output_tokens": 1}}}, "message_start")
        self.event({"type": "ping"}, "ping")
        if what in ("broken", "cut"):
            return
        if what == "failed":
            return self.event({"type": "error", "error": {"type": rest[0], "message": f"fault with {KEY}"}}, "error")
        self.event({"type": "content_block_start", "index": 0, "content_block": {"type": "thinking", "thinking": "", "signature": ""}}, "content_block_start")
        self.event({"type": "content_block_delta", "index": 0, "delta": {"type": "signature_delta", "signature": SIGNED}}, "content_block_delta")
        self.event({"type": "content_block_stop", "index": 0}, "content_block_stop")
        stop = {"call": "tool_use", "long": "max_tokens", "refuse": "refusal"}.get(what, "end_turn")
        if what == "call":
            self.event({"type": "content_block_start", "index": 1, "content_block": {"type": "tool_use", "id": f"toolu_{len(self.seen)}", "name": rest[0], "input": {}}}, "content_block_start")
            for i in range(0, len(rest[1]), 9):
                self.event({"type": "content_block_delta", "index": 1, "delta": {"type": "input_json_delta", "partial_json": rest[1][i:i + 9]}}, "content_block_delta")
        else:
            self.event({"type": "content_block_start", "index": 1, "content_block": {"type": "text", "text": ""}}, "content_block_start")
            for word in re.findall(r"\S+\s*", rest[0]) if what == "say" else []:
                self.event({"type": "content_block_delta", "index": 1, "delta": {"type": "text_delta", "text": word}}, "content_block_delta")
                time.sleep(self.pause)
        self.event({"type": "content_block_stop", "index": 1}, "content_block_stop")
        self.event({"type": "message_delta", "delta": {"stop_reason": stop, "stop_sequence": None}, "usage": {"output_tokens": 50}}, "message_delta")
        self.event({"type": "message_stop"}, "message_stop")

    # ── the others ──
    def speak_chat(self, body):
        need(self.who not in ("anthropic", "openai", "grok") or not body.get("tools"), "Function tools are not supported with this model in /v1/chat/completions. Use /v1/responses instead.")
        more = {"google": {"stream_options"}, "deepseek": {"stream_options", "thinking"}}.get(self.who, set())
        need(set(body) <= CHAT_FIELDS | more, f"extra_forbidden: {sorted(set(body) - CHAT_FIELDS - more)}", 422)
        messages = body["messages"]
        for m in messages:
            need("keep" not in m, "extra_forbidden: keep", 422)
            for c in m.get("tool_calls", []):
                if self.who == "google":
                    need(c.get("extra_content", {}).get("google", {}).get("thought_signature") == SIGNED, "Function call is missing a thought_signature in functionCall parts.")
                else:
                    need("extra_content" not in c, "extra_forbidden: extra_content", 422)
            need(self.who != "deepseek" or body.get("thinking") == {"type": "disabled"} or "reasoning_content" in m or m["role"] != "assistant",
                 "The `reasoning_content` in the thinking mode must be passed back to the API.")
        what, rest = self.plan(messages, body.get("tools"))
        self.begin()

        def piece(delta, finish=None, **also):
            self.event({"id": "c", "object": "chat.completion.chunk", "choices": [{"index": 0, "delta": delta, "finish_reason": finish}], **also})
        if what == "broken":
            return self.wfile.write(b"data: {this is not json\n\n")
        if what == "failed":
            return self.event({"error": {"code": rest[0], "message": f"fault with {KEY}"}})
        if self.who == "openrouter":
            self.wfile.write(b": OPENROUTER PROCESSING\n\n")
        if what == "call":
            call = {"index": 0, "id": f"call_{len(self.seen)}", "type": "function", "function": {"name": rest[0], "arguments": rest[1]}}
            if self.who == "google":
                call["extra_content"] = {"google": {"thought_signature": SIGNED}}
            piece({"role": "assistant", "tool_calls": [call]})
            piece({}, "tool_calls")
        elif what == "say":
            for word in re.findall(r"\S+\s*", rest[0]):
                piece({"content": word})
                time.sleep(self.pause)
            piece({}, "stop")
        if what != "cut" and (self.who in ("mistral", "openrouter") or body.get("stream_options", {}).get("include_usage")):
            self.event({"id": "c", "object": "chat.completion.chunk", "choices": [], "usage": {"prompt_tokens": 1000, "completion_tokens": 50, "total_tokens": 1050}})
        if what != "cut":
            self.wfile.write(b"data: [DONE]\n\n")


def certificate(folder):
    """A certificate for this test alone. The assistant believes it because SSL_CERT_FILE names it."""
    cert, key = folder / "test-ca.pem", folder / "test-ca.key"
    subprocess.run(["openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "2", "-subj", "/CN=localhost", "-addext", "subjectAltName=DNS:localhost,IP:127.0.0.1",
                    "-keyout", str(key), "-out", str(cert)], check=True, capture_output=True)
    return cert, key


def serve(folder, port=0, pause=0.0):
    cert, key = certificate(folder)
    Handler.pause = pause
    server = ThreadingHTTPServer(("127.0.0.1", port), Handler)
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.load_cert_chain(cert, key)
    server.socket = context.wrap_socket(server.socket, server_side=True, do_handshake_on_connect=False)
    server.daemon_threads = True
    server.cert = cert
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server


def lead_here(providers, port):
    """Changes a COPY of scripts/assistant/providers.py: every provider of the list is this stand-in."""
    text = providers.read_text(encoding="utf-8")
    changed = re.sub(r'("id": "(\w+)"[^\n]*?"address": )"https://[^"]+"', rf'\1"https://localhost:{port}/\2/v1"', text)
    assert changed.count(f"https://localhost:{port}/") == text.count('"format": "') and "https://api." not in changed
    providers.write_text(changed, encoding="utf-8")
