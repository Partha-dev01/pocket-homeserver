"""The language model: any server that speaks the OpenAI format (llama.cpp, Ollama, LM Studio, providers)."""
import http.client
import json
import os
import re
import signal
import socket
import ssl
import subprocess
import threading
import time
import urllib.parse

import base

PORT = int(base.env("LLAMA_SERVER_PORT", "8081"))
CTX = int(base.env("ASSISTANT_CTX", "8192"))
IDLE = 600


class Stopped(Exception):
    pass


# ── Which model ──────────────────────────────────────────────────────────────
class Choice:
    """The owner's choice. The key has a file of its own and leaves this class only as a header."""
    def __init__(self, where=None, address=None, name=None, key=""):
        self.where, self.address, self.name, self.key = where, address, name, key
        base.hide(key)

    @classmethod
    def saved(cls):
        c = base.load("model.json", {})
        return cls(c.get("where"), c.get("address"), c.get("name"), base.read_text("model.key").strip())

    @classmethod
    def from_request(cls, body):
        """Checked. Raises Problem."""
        def bad(text, todo=None):
            return base.Problem("bad_request", text, todo)
        where, key, old = body.get("where"), body.get("key"), cls.saved()
        if where is None:
            return cls()
        if where not in ("phone", "network", "provider"):
            raise bad("Choose where the model runs: on this phone, on another computer, or at a provider.")
        if key is not None and (not isinstance(key, str) or len(key) > 500 or not re.fullmatch(r"[\x21-\x7e]*", key.strip())):
            raise bad("The key has characters that a key can't have.", "Copy it again, without spaces or line breaks.")
        if where == "phone":
            return cls("phone", f"http://127.0.0.1:{PORT}/v1", base.one_line(os.path.basename(base.env("MODEL_PATH", "model")), 100))
        address, name = body.get("address"), body.get("name")
        if not isinstance(address, str) or not isinstance(name, str) or not name.strip():
            raise bad("The address and the name of the model are needed.")
        address = address.strip().rstrip("/")
        try:
            url = urllib.parse.urlsplit(address)
            ok = url.scheme in ("http", "https") and url.hostname and not (url.username or url.password or url.query or url.fragment)
            url.port      # raises for a wrong one
        except ValueError:
            ok = False
        if not ok or len(address) > 300 or not re.fullmatch(r"[\x21-\x7e]+", address):
            raise bad("This is not an address of a model.", "It looks like http://192.168.1.20:11434/v1")
        if where == "provider" and url.scheme != "https":
            raise bad("The address of a provider must begin with https.")
        if key is None:
            # A key belongs to the host it was given for.
            same = old.address and urllib.parse.urlsplit(old.address)[:2] == url[:2]
            key = old.key if same else ""
        return cls(where, address, base.one_line(name, 100), key.strip())

    def save(self):
        base.save("model.json", {"where": self.where, "address": self.address, "name": self.name})
        base.write_private("model.key", self.key)

    def host(self):
        return urllib.parse.urlsplit(self.address).hostname if self.address else None

    def leaves(self):
        if self.where == "provider":
            return ("Your questions and what the assistant reads to answer them (names of apps, versions, log lines) "
                    f"are sent to {self.host()}.")
        if self.where == "network":
            return f"Your questions and what the assistant reads to answer them go to {self.host()} in your network."
        return None


# ── One request ──────────────────────────────────────────────────────────────
class Client:
    def __init__(self, choice):
        self.choice, self.conn = choice, None

    def request(self, method, path, body=None, limit=30, stop=None):
        c, url = self.choice, urllib.parse.urlsplit(self.choice.address)
        kind = http.client.HTTPSConnection if url.scheme == "https" else http.client.HTTPConnection
        more = {"context": ssl.create_default_context()} if url.scheme == "https" else {}
        headers = {"Content-Type": "application/json", "User-Agent": "pocket-homeserver"}
        if c.key:
            headers["Authorization"] = "Bearer " + c.key
        self.conn = kind(url.hostname, url.port, timeout=10, **more)
        try:
            self.conn.connect()
        except (OSError, http.client.HTTPException) as e:
            raise base.Problem("model_unreachable", f"The model at {url.hostname} can't be reached ({reason(e)}).", todo(c)) from None
        if stop and stop():
            self.cut()
            raise Stopped
        self.conn.sock.settimeout(limit)
        self.conn.request(method, url.path.rstrip("/") + path, json.dumps(body).encode() if body is not None else None, headers)
        return self.conn.getresponse()

    def cut(self):
        """From another thread: end a request that waits. llama.cpp stops computing then."""
        conn = self.conn
        try:
            if conn and conn.sock:
                conn.sock.shutdown(socket.SHUT_RDWR)
        except OSError:
            pass

    def names(self):
        try:
            r = self.request("GET", "/models", limit=10)
            data = json.loads(r.read(1_000_000)) if r.status == 200 else {}
            return [base.one_line(m["id"], 100) for m in data.get("data", []) if isinstance(m, dict) and isinstance(m.get("id"), str)][:100]
        except (base.Problem, OSError, http.client.HTTPException, ValueError, AttributeError, TypeError):
            return []
        finally:
            self.close()

    def close(self):
        if self.conn:
            self.conn.close()

    def chat(self, messages, tools, on_text, limit, stop, most=1024):
        """One answer: (text, calls). `calls` is a list of {id, name, arguments (text)}."""
        c = self.choice
        body = {"model": c.name, "messages": messages, "stream": True, "temperature": 0.2, "max_tokens": most}
        if tools:
            body["tools"] = tools
        if c.where != "provider":
            # Thinking aloud costs a small machine minutes. Servers that don't know this ignore it.
            body["chat_template_kwargs"] = {"enable_thinking": False}
        try:
            r = self.request("POST", "/chat/completions", body, limit, stop)
            said = b"" if r.status == 200 else r.read(20_000)
            if r.status == 400 and c.where == "provider" and b"max_tokens" in said:
                # Newer models of OpenAI want another name, and their own temperature.
                self.close()
                body["max_completion_tokens"] = body.pop("max_tokens")
                del body["temperature"]
                r = self.request("POST", "/chat/completions", body, limit, stop)
                said = b"" if r.status == 200 else r.read(20_000)
            if r.status != 200:
                raise refusal(c, r.status, said)
            if "event-stream" not in (r.getheader("Content-Type") or ""):
                return whole(json.loads(r.read(5_000_000)), on_text)
            return self.stream(r, on_text, stop, time.monotonic() + limit)
        except base.Problem:
            raise
        except (OSError, http.client.HTTPException, ValueError, KeyError, IndexError, TypeError, AttributeError) as e:
            if stop():
                raise Stopped from None
            if isinstance(e, TimeoutError):
                raise base.Problem("model_failed", "The model took too long to answer.", "A smaller model answers faster.") from None
            if isinstance(e, (ValueError, KeyError, IndexError, TypeError, AttributeError)):
                raise base.Problem("model_failed", "The model's answer could not be read.", "Ask again. If it happens again, choose another model.") from None
            raise base.Problem("model_failed", f"The connection to the model broke ({reason(e)}).", todo(c)) from None
        finally:
            self.close()

    @staticmethod
    def stream(r, on_text, stop, end):
        text, calls, ended = Text(on_text), {}, False
        for line in r:
            if stop():
                raise Stopped
            if time.monotonic() > end:
                raise TimeoutError
            if not line.startswith(b"data:"):
                continue
            data = line[5:].strip()
            if data == b"[DONE]":
                ended = True
                break
            msg = json.loads(data)
            if msg.get("error"):
                raise base.Problem("model_failed", "The model stopped with an error.", "Ask again. If it happens again, choose another model.")
            for choice in msg.get("choices") or []:
                delta = choice.get("delta") or {}
                if isinstance(delta.get("content"), str):
                    text.add(delta["content"])
                for part in delta.get("tool_calls") or []:
                    collect(calls, part)
                ended = ended or bool(choice.get("finish_reason"))
        if not ended:
            raise ConnectionError("it ended in the middle")
        return text.end(), [calls[k] for k in sorted(calls)]


def collect(calls, part):
    """Pieces of a call belong together by `index`. Some servers send 0 for every call: a new id then begins a new one."""
    f, i = part.get("function") or {}, part.get("index")
    if not isinstance(i, int):
        i = max(calls, default=-1) + 1 if part.get("id") or f.get("name") else max(calls, default=0)
    elif i in calls and part.get("id") and calls[i]["id"] and part["id"] != calls[i]["id"] and f.get("name"):
        i = max(calls) + 1
    call = calls.setdefault(i, {"id": "", "name": "", "arguments": ""})
    call["id"] = call["id"] or str(part.get("id") or "")
    if f.get("name") and not call["name"]:
        call["name"] = str(f["name"])
    args = f.get("arguments")
    if isinstance(args, dict):
        args = json.dumps(args)
    call["arguments"] += args or ""


def whole(msg, on_text):
    m, calls, text = msg["choices"][0]["message"], {}, Text(on_text)
    text.add(m.get("content") or "")
    for i, part in enumerate(m.get("tool_calls") or []):
        collect(calls, {**part, "index": i})
    return text.end(), [calls[k] for k in sorted(calls)]


class Text:
    """Passes text on as it comes, without <think> parts. An answer that begins like a call that
    the server did not understand is held back until its end."""
    CALL = re.compile(r"^\s*(?:```(?:json)?\s*)?(?:<\|?tool_call|<function|\[TOOL_|\{\s*\"(?:name|function|tool)\"\s*:)")

    def __init__(self, on_text):
        self.on_text, self.raw, self.sent = on_text, "", 0

    def visible(self, done):
        out = re.sub(r"<think>.*?(</think>\s*|$)", "", self.raw, flags=re.S)
        if not done:
            # The beginning of a mark may be all that has come so far.
            cut = out.rfind("<")
            if cut >= 0 and "<think>".startswith(out[cut:]):
                out = out[:cut]
        return out.lstrip()

    def add(self, piece):
        self.raw += piece
        out = self.visible(False)
        if not self.sent and (not out or out[0] in "<{[`"):
            return
        if len(out) > self.sent:
            self.on_text(out[self.sent:])
            self.sent = len(out)

    def end(self):
        out = self.visible(True)
        if not self.sent and self.CALL.search(out):
            raise base.Problem("no_tools", "This model can't use tools: it writes them down as text instead of calling them.",
                               "Choose a model that supports tools (function calling). docs/ASSISTANT.md names some.")
        if len(out) > self.sent:
            self.on_text(out[self.sent:])
        return out.strip()


def reason(e):
    if isinstance(e, socket.gaierror):
        return "the name is not known"
    if isinstance(e, ConnectionRefusedError):
        return "nothing listens there"
    if isinstance(e, TimeoutError):
        return "no answer"
    if isinstance(e, ssl.SSLError):
        return "its certificate is not valid"
    if isinstance(e, (http.client.IncompleteRead, ConnectionError)):
        return "it ended in the middle"
    return type(e).__name__


def todo(c):
    if c.where == "phone":
        return "Set LLAMA_SERVER_BIN and MODEL_PATH in .env (docs/ASSISTANT.md)."
    if c.where == "network":
        return "Is the computer on, does the program run, and does it listen for other computers? (docs/ASSISTANT.md)"
    return "Check the phone's internet connection and the address."


def refusal(c, status, said):
    """The words of a server can hold parts of the key, so only known cases are translated."""
    text = said.decode("utf-8", "replace").lower()
    if status in (401, 403):
        return base.Problem("key_refused", f"{c.host()} did not accept the key.", "Enter the key again.")
    if "does not support tools" in text or "--jinja" in text or ("tool" in text and "support" in text):
        return base.Problem("no_tools", f"The model {c.name} can't use tools.",
                            "Choose a model that supports tools (function calling). docs/ASSISTANT.md names some.")
    if "context length" in text or "context_length" in text or ("exceed" in text and "context" in text):
        return base.Problem("model_failed", "The question and what was read are too long for this model.",
                            "Give the model more room (context size, at least 8192), or start a new chat.")
    if status == 404:
        return base.Problem("model_failed", f"{c.host()} has no model {c.name}, or the address is not complete.",
                            "The address usually ends with /v1. The test lists the names of the models.")
    if status == 429:
        return base.Problem("model_failed", f"{c.host()} says: too many requests, or the credit is used up.", "Try again later.")
    if 300 <= status < 400:
        return base.Problem("model_failed", f"{c.host()} sends the request to another address.", "Enter the final address, with https.")
    return base.Problem("model_failed", f"The model answered with error {status}.", "Try again. If it happens again, look into the log of the model's program.")


def few_cores(status="/proc/self/status", present="/sys/devices/system/cpu/present"):
    """A sentence without its full stop if the system leaves this program half of the processor cores or fewer, as Android does with programs in the background. Otherwise None."""
    def count(text):
        return sum(int(b or a) - int(a) + 1 for a, b in re.findall(r"(\d+)(?:-(\d+))?", text))
    try:
        with open(status, encoding="utf-8", errors="replace") as f:
            allowed = count(re.search(r"(?m)^Cpus_allowed_list:\s*(\S+)", f.read())[1])
        with open(present, encoding="utf-8") as f:
            there = count(f.read())
    except (OSError, TypeError, ValueError):
        return None
    return f"The system lets this program use only {allowed} of {there} processor cores now" if 0 < allowed <= there // 2 else None


# ── A model on this phone ────────────────────────────────────────────────────
def descendants(pid):
    parents = {}
    for p in filter(str.isdigit, os.listdir("/proc")):
        try:
            with open(f"/proc/{p}/stat") as f:
                parents.setdefault(int(f.read().rsplit(")", 1)[1].split()[1]), []).append(int(p))
        except (OSError, IndexError, ValueError):
            continue
    found, left = [], [pid]
    while left:
        p = left.pop()
        found.append(p)
        left += parents.get(p, [])
    return found


def end_family(pid, child=None):
    """With proot in between, the model is a child of the program that was started."""
    family = descendants(pid)
    for sig in (signal.SIGTERM, signal.SIGKILL):
        for p in family:
            try:
                os.kill(p, sig)
            except OSError:
                pass
        end = time.monotonic() + 5
        while time.monotonic() < end:
            if child:
                child.poll()
            if not any(os.path.exists(f"/proc/{p}") for p in family):
                return
            time.sleep(0.1)


class PhoneModel:
    """llama-server on the phone. If the chat bot (ENABLE_EXOBOT) has one, that one is used: two
    models don't fit into a phone. Otherwise it is started for a question and ended after ten minutes."""
    def __init__(self):
        self.child, self.used, self.lock = None, 0, threading.Lock()
        threading.Thread(target=self._end_idle, daemon=True).start()

    def end_left_behind(self):
        """At the start: Android can end this program alone. Its model would stay, with some gigabytes, for ever."""
        old = base.load("phone.json", {})
        try:
            with open(f"/proc/{int(old['pid'])}/cmdline", encoding="utf-8", errors="replace") as f:
                words = f.read()
        except (OSError, KeyError, TypeError, ValueError):
            return
        if old.get("model") and old["model"] in words:         # not another program with that number
            end_family(old["pid"])

    @staticmethod
    def health():
        try:
            conn = http.client.HTTPConnection("127.0.0.1", PORT, timeout=3)
            conn.request("GET", "/health")
            status = conn.getresponse().status
            conn.close()
            return status
        except (OSError, http.client.HTTPException):
            return None

    def ready(self, stop, doing):
        """Return when it answers, or raise Problem."""
        with self.lock:
            self.used = time.monotonic()
            if self.health() == 200:
                return
            binary, model = base.env("LLAMA_SERVER_BIN"), base.env("MODEL_PATH")
            if base.env("ENABLE_EXOBOT") == "true":
                raise base.Problem("model_unreachable", "The model of the chat bot is not loaded.",
                                   "Set LLAMA_KEEP_WARM=true in .env, or look into the log of exobot.")
            if not binary or not model:
                raise base.Problem("model_unreachable", "No model is set up on this phone.",
                                   "Set LLAMA_SERVER_BIN and MODEL_PATH in .env (docs/ASSISTANT.md), then run scripts/steps/91-install-assistant.sh.")
            if self.child is None or self.child.poll() is not None:
                argv = [binary, "-m", model, "--host", "127.0.0.1", "--port", str(PORT), "-c", str(CTX), "-np", "1",
                        "-t", base.env("N_THREADS", "2"), "-tb", base.env("N_THREADS_BATCH", str(os.cpu_count() or 4)), "--no-webui"]
                distro = os.environ.get("EXOBOT_PROOT_DISTRO", "debian").strip()
                if distro:
                    argv = ["proot-distro", "login", distro, "--", *argv]
                try:
                    self.child = subprocess.Popen(argv, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
                    base.save("phone.json", {"pid": self.child.pid, "model": model})
                except OSError as e:
                    raise base.Problem("model_unreachable", f"The model could not be started ({e.strerror}).", todo(Choice("phone"))) from None
            doing("The model is being loaded")
            end = time.monotonic() + 240
            while time.monotonic() < end:
                if stop():
                    raise Stopped
                if self.health() == 200:
                    self.used = time.monotonic()
                    return
                if self.child.poll() is not None:
                    raise base.Problem("model_unreachable", "The model's program ended while loading.",
                                       "Often the phone has too little free memory: use a smaller model. Start it once by hand to read why (docs/ASSISTANT.md).")
                time.sleep(0.5)
            self.end()
            raise base.Problem("model_unreachable", "The model did not load within 4 minutes.", "Use a smaller model.")

    def end(self):
        if self.child and self.child.poll() is None:
            end_family(self.child.pid, self.child)
        self.child = None

    def _end_idle(self):
        while True:
            time.sleep(15)
            if USING.locked():
                self.used = time.monotonic()
            elif self.child and time.monotonic() - self.used > IDLE:
                with self.lock:
                    self.end()


# One model call at a time, for chat and jobs together.
USING = threading.Lock()
PHONE = PhoneModel()
