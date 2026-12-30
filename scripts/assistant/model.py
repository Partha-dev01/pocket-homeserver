"""The language model: on this phone, on a computer at home, or at a provider. formats.py knows how each of them is spoken to."""
import contextlib
import http.client
import ipaddress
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
import formats
import providers
import rules

PORT = int(base.env("LLAMA_SERVER_PORT", "8081"))
CTX = int(base.env("ASSISTANT_CTX", "8192"))
IDLE = 600
MOST = {"provider": 8192}           # tokens of one answer. Models of providers think first, and that counts too
AT_LEAST, AT_MOST = 1000, 100_000_000


class Stopped(Exception):
    pass


# ── Which model ──────────────────────────────────────────────────────────────
class Choice:
    """The owner's choice. The key has a file of its own and leaves this class only as a header."""
    def __init__(self, where=None, address=None, name=None, key="", provider=None, limit=None, agreed=False, none=False):
        self.where, self.address, self.name, self.key = where, address, name, key
        # none: the owner wants no model, and need not be asked again. agreed: has read what is sent to this provider.
        self.provider, self.limit, self.agreed, self.none = provider, limit, agreed, none
        base.hide(key, f"{address} {name}")

    @classmethod
    def saved(cls):
        c = base.load("model.json", {})
        if c.get("where") == "none":
            return cls(none=True)
        return cls(c.get("where"), c.get("address"), c.get("name"), base.read_text("model.key").strip(), c.get("provider"), c.get("limit"), c.get("agreed") is True)

    @property
    def known(self):
        return providers.BY_ID.get(self.provider, {}) if self.where == "provider" else {}

    @property
    def format(self):
        return formats.FORMATS[self.known.get("format", "chat")]

    @classmethod
    def from_request(cls, body, only_names=False):
        """Checked. Raises Problem. `only_names`: to ask for the list of models, before one is chosen."""
        def bad(text, todo=None):
            return base.Problem("bad_request", text, todo)
        where, key, old = body.get("where"), body.get("key"), cls.saved()
        if where is None:
            return cls()
        if where == "none":
            return cls(none=True)
        if where not in ("phone", "network", "provider"):
            raise bad("Choose where the model runs: on this phone, on another computer, or at a provider.")
        if key is not None and (not isinstance(key, str) or len(key) > 500 or not re.fullmatch(r"[\x21-\x7e]*", key.strip())):
            raise bad("The key has characters that a key can't have.", "Copy it again, without spaces or line breaks.")
        if where == "phone":
            return cls("phone", f"http://127.0.0.1:{PORT}/v1", base.one_line(os.path.basename(base.env("MODEL_PATH", "model")), 100))
        address, name, provider, limit = body.get("address"), body.get("name"), None, None
        if where == "provider":
            provider = body.get("provider") or providers.OTHER
            if provider != providers.OTHER and provider not in providers.BY_ID:
                raise bad("This provider is not in the list.", "Choose “Another one” and enter its address.")
            address = providers.BY_ID[provider]["address"] if provider != providers.OTHER else address
            limit = body.get("limit")
            if limit is not None and (type(limit) is not int or not AT_LEAST <= limit <= AT_MOST):
                raise bad(f"The limit must be a number of tokens from {AT_LEAST:,} to {AT_MOST:,}, or empty for none.")
        if not isinstance(address, str) or not only_names and (not isinstance(name, str) or not name.strip()):
            raise bad("The address and the name of the model are needed.")
        if isinstance(name, str) and re.search(r"(?=[A-Za-z0-9]*[0-9])(?=[A-Za-z0-9]*[A-Za-z])[A-Za-z0-9]{24,}", name):
            raise bad("This looks like a key, not like the name of a model.", "Put it into the field for the key. Nothing was saved or sent.")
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
        # A key and a yes belong to the host they were given for.
        same = bool(old.address) and urllib.parse.urlsplit(old.address)[:2] == url[:2]
        key = (old.key if same else "") if key is None else key.strip()
        if where == "provider" and 0 < len(key) < 12:
            raise bad("This is too short for a key.", "Copy all of it.")
        if provider in providers.BY_ID and not key:
            raise bad(f"{providers.BY_ID[provider]['name']} needs your key.", "Paste it into the field.")
        agreed = body.get("agree") is True or same and old.where == "provider" and old.provider == provider and old.agreed
        choice = cls(where, address, base.one_line(name or "", 100), key, provider, limit, agreed)
        if where == "provider" and not agreed and not only_names:
            raise base.Problem("not_agreed", f"Nothing is sent to {choice.company()} before you have agreed to it.", "Read what is sent, and tick the box.")
        return choice

    def save(self):
        base.save("model.json", {"where": "none"} if self.none else {
            "where": self.where, "address": self.address, "name": self.name, "provider": self.provider, "limit": self.limit, "agreed": self.agreed})
        if self.key:
            base.write_private("model.key", self.key)
        else:
            forget_key()

    def host(self):
        return urllib.parse.urlsplit(self.address).hostname if self.address else None

    def company(self):
        return self.known.get("company") or self.host()

    def leaves(self):
        if self.where == "provider":
            host = f" ({self.host()})" if self.company() != self.host() else ""
            return ("Your questions and what the assistant reads to answer them (names of apps, versions, log lines) "
                    f"are sent to {self.company()}{host}.")
        if self.where == "network":
            return f"Your questions and what the assistant reads to answer them go to {self.host()} in your network."
        return None

    def by(self):
        """Who answered, for the line under an answer."""
        return {"where": self.where, "name": self.name, "at": self.company() if self.where != "phone" else None}


def forget_key():
    try:
        os.unlink(base.path("model.key"))
    except FileNotFoundError:
        pass


# ── The owner's limit for a provider ─────────────────────────────────────────
class Meter:
    """Tokens that went to a provider and came back today, on the owner's clock. Written down before the request goes out, with a
    guess, and put right by what the provider counted: whoever ends this program in the middle does not get them for free.
    Each day has a line of its own, because the clock of a phone can jump back after a boot and forward again. `held` is the longest
    answer that a request under way may bring; if this program is ended in the middle, that much counts. `lost`: the count of that day
    was damaged. It may have been a full one, so with a limit nothing more goes out on that day."""
    FILE, LOCK, KEPT, LEAST = "usage.json", threading.Lock(), 60, 300

    @classmethod
    def _of(cls, day):
        days = base.load(cls.FILE, {}).get("days")
        if not isinstance(days, dict):
            days = {}
            if os.path.lexists(base.path(cls.FILE)):        # damaged. Written down now, or tomorrow would be lost too
                days[day] = {"tokens": 0, "requests": 0, "held": 0, "lost": True}
                try:
                    base.save(cls.FILE, {"days": days})
                except OSError as e:
                    base.log(f"{cls.FILE}: {e.strerror}")
        d = days.get(day, {"tokens": 0, "requests": 0, "held": 0})
        d = d if isinstance(d, dict) else {}
        good = {k: d[k] for k in ("tokens", "requests", "held") if type(d.get(k)) is int and d[k] >= 0}
        return days, {"tokens": 0, "requests": 0, "held": 0, **good, **({"lost": True} if d.get("lost") or len(good) < 3 else {})}

    @classmethod
    def _keep(cls, days, day, d):
        days.pop(day, None)                 # the one that was written last stands at the end
        base.save(cls.FILE, {"days": dict([*days.items(), (day, d)][-cls.KEPT:])})

    @classmethod
    def today(cls):
        day = time.strftime("%Y-%m-%d")
        with cls.LOCK:
            d = cls._of(day)[1]
        return {"day": day, "tokens": d["tokens"], "requests": d["requests"], "lost": "lost" in d}

    @classmethod
    def begin(cls, choice, guess, most=0):
        """What is written down, for end(). `most`: how long the answer may be, in tokens; room() is what is left for that."""
        day = time.strftime("%Y-%m-%d")
        with cls.LOCK:
            days, d = cls._of(day)
            if choice.limit and "lost" in d:
                raise base.Problem("limit_reached", "How much was used today can't be read any more: the file with the count is damaged. So today's limit counts as reached.",
                                   "It begins again at midnight. If you need it today, take the limit away on this page, under Model. What needs no model still works.")
            used = d["tokens"] + d["held"]          # held is left over from a request whose end nobody has seen
            if choice.limit and used + guess + most > choice.limit:
                raise base.Problem("limit_reached", f"Your limit for today is {choice.limit:,} tokens: {used:,} are used, and this needs about {guess + most:,}.",
                                   "It begins again at midnight. You can change it on this page, under Model. What needs no model still works.")
            cls._keep(days, day, {**d, "tokens": used + guess, "requests": d["requests"] + 1, "held": most})
        return day, guess

    @classmethod
    def room(cls, choice, guess, most):
        """How long the answer may be, so that the limit of the day holds."""
        if not choice.limit:
            return most
        with cls.LOCK:
            d = cls._of(time.strftime("%Y-%m-%d"))[1]
        return max(cls.LEAST, min(most, choice.limit - d["tokens"] - d["held"] - guess))

    @classmethod
    def end(cls, begun, real):
        day, guess = begun
        with cls.LOCK:
            days, d = cls._of(day)
            cls._keep(days, day, {**d, "tokens": max(0, d["tokens"] - guess + real), "held": 0})


def guess_tokens(text):
    """About three characters each, which is rather too many than too few."""
    return len(text) // 3 + 1


# ── One request ──────────────────────────────────────────────────────────────
# 10/8, 172.16/12, 192.168/16 and fc00::/7, and 100.64/10: the addresses that Tailscale gives. Not all that Python calls private: programs for a VPN
# give the names of the internet addresses in 198.18/15.
HOME_NETS = [ipaddress.ip_network(net) for net in ((0x0A000000, 8), (0xAC100000, 12), (0xC0A80000, 16), (0x64400000, 10), (0xFC << 120, 7))]


def at_home(sock):
    """Is the other end of this connection in the owner's own network, or in their Tailscale? A name can lead anywhere, so this is asked
    before anything is sent."""
    try:
        there = ipaddress.ip_address(sock.getpeername()[0].partition("%")[0])
        here = ipaddress.ip_address(sock.getsockname()[0].partition("%")[0])
    except ValueError:
        return False
    there, here = getattr(there, "ipv4_mapped", None) or there, getattr(here, "ipv4_mapped", None) or here
    if there.is_loopback or there.is_link_local or any(there.version == net.version and there in net for net in HOME_NETS):
        return True
    # At home, computers have public IPv6 addresses too. The first half is the same for all of one network.
    return there.version == 6 == here.version and int(there) >> 64 == int(here) >> 64


# The owner can end a test of the connection, and so can another thing: a question, another choice, a new test.
TESTS = []          # (client, event) of the one that runs


def end_test(by_owner=False):
    """True if there was one."""
    tests = list(TESTS)
    for client, over in tests:
        over.by_owner = by_owner
        over.set()
        client.cut()
    return bool(tests)


class Client:
    def __init__(self, choice):
        self.choice, self.conn, self.sock, self.late, self.went, self.keep = choice, None, None, False, False, None       # went: has a request gone out?

    def request(self, method, path, body=None, limit=30, stop=None):
        c, url = self.choice, urllib.parse.urlsplit(self.choice.address)
        kind = http.client.HTTPSConnection if url.scheme == "https" else http.client.HTTPConnection
        more = {"context": ssl.create_default_context()} if url.scheme == "https" else {}
        headers = {"Content-Type": "application/json", "User-Agent": "pocket-homeserver", **c.format.headers(c.key)}
        self.conn = kind(url.hostname, url.port, timeout=10, **more)
        try:
            self.conn.connect()
        except (OSError, http.client.HTTPException) as e:
            raise base.Problem("model_unreachable", f"The model at {url.hostname} can't be reached ({reason(e)}).", todo(c)) from None
        self.sock = self.conn.sock              # http.client forgets it when the server says "Connection: close", and then nothing could end the answer
        if c.where == "network" and not at_home(self.conn.sock):
            self.close()
            raise base.Problem("not_at_home", f"{url.hostname} is not in your home network, so nothing was sent.", "Is it a provider? Then choose “At a provider”.")
        if stop and stop():
            self.cut()
            raise Stopped
        if self.late:
            raise TimeoutError
        self.conn.sock.settimeout(limit)
        self.went = True
        # Redirects are not followed: the key would go to an address that nobody has chosen.
        self.conn.request(method, url.path.rstrip("/") + path, body, headers)
        return self.conn.getresponse()

    def cut(self):
        """From another thread: end a request that waits. llama.cpp stops computing then."""
        try:
            if self.sock:
                socket.socket.shutdown(self.sock, socket.SHUT_RDWR)          # not SSLSocket's: that takes the encryption away from under the reader
        except (OSError, ValueError):
            pass

    @contextlib.contextmanager
    def at_most(self, seconds):
        """A server that sends a byte now and then never runs into the time limit of a socket. So this one ends the connection."""
        def over():
            self.late = True
            self.cut()
        self.late, clock = False, threading.Timer(seconds, over)
        clock.daemon = True
        clock.start()
        try:
            yield
        finally:
            clock.cancel()

    def names(self, limit=20):
        """The models that this address offers. Raises Problem."""
        with self.at_most(limit):
            return self._names(limit)

    def _names(self, limit):
        c = self.choice
        try:
            r = self.request("GET", "/models" + ("?limit=1000" if c.format is formats.Messages else ""), limit=limit)
            said = r.read(16_000_000 if r.status == 200 else 20_000)
            if r.status != 200:
                raise refusal(c, r.status, said, listing=True)
            return formats.names(json.loads(said), c.known)
        except (OSError, http.client.HTTPException) as e:
            raise base.Problem("model_unreachable", f"The list of models did not come ({'no answer' if self.late else reason(e)}).", todo(c)) from None
        except ValueError:
            if self.late:
                raise base.Problem("model_unreachable", "The list of models did not come (no answer).", todo(c)) from None
            raise base.Problem("model_failed", "The list of models could not be read.", "Enter the name of the model yourself.") from None
        finally:
            self.close()

    def close(self):
        if self.conn:
            self.conn.close()

    def chat(self, messages, tools, on_text, limit, stop, most=None, final=False):
        """One answer: (text, calls). `calls` is a list of {id, name, arguments (text)}. `final`: the model may not call anything now.
        What this server wants to get back with the results is in `self.keep` afterwards. `limit`: seconds for all of it."""
        with self.at_most(limit):
            return self._chat(messages, tools, on_text, limit, stop, most or MOST.get(self.choice.where, 1024), final)

    def _chat(self, messages, tools, on_text, limit, stop, most, final):
        c, form, begun, used, self.went = self.choice, self.choice.format, None, None, False
        away = c.where == "provider"
        if away and not c.agreed:
            raise base.Problem("not_agreed", f"Nothing is sent to {c.company()} before you have agreed to it.", "Open Model on this page.")
        # clean_all: somebody may have pasted a key into a question, or a program may have written one into its log.
        if away:
            # Here and nowhere else, so that nothing gets around it. What the provider has written itself (keep) goes back as it is.
            messages = [m if m.get("keep") or not isinstance(m.get("content"), str) else {**m, "content": rules.without_people(m["content"])} for m in messages]
        body = base.clean_all(form.body(c, messages, tools, most, final))
        sent = json.dumps(body)
        if away:
            guess = guess_tokens(sent)
            left = Meter.room(c, guess, most)
            if left < most:                 # the answer must fit into the limit of the day too
                most = left
                body = base.clean_all(form.body(c, messages, tools, most, final))
                sent = json.dumps(body)
            begun = Meter.begin(c, guess, most)
            used = (guess, 0)
        text, asked = formats.Text(on_text), time.monotonic()

        def alive():
            if stop():
                raise Stopped
            if self.late:
                raise TimeoutError

        def written():
            """Nobody has counted: from the length, and never less than what a fast model writes in this time, for not all of them show that they think."""
            return max(guess_tokens(text.raw) + text.hidden // 3, min(most, int((time.monotonic() - asked) * 60)))
        try:
            r = self.request("POST", form.path, sent.encode(), limit, stop)
            said = b"" if r.status == 200 else r.read(20_000)
            if r.status == 400 and away and form is formats.Chat and b"max_tokens" in said:
                self.close()                # the newer name for the same thing
                body["max_completion_tokens"] = body.pop("max_tokens")
                r = self.request("POST", form.path, json.dumps(body).encode(), limit, stop)
                said = b"" if r.status == 200 else r.read(20_000)
            if r.status != 200:
                used = (0, 0)               # a request that is refused costs nothing
                raise refusal(c, r.status, said)
            if "event-stream" in (r.getheader("Content-Type") or ""):
                calls, self.keep, count = form.stream(r, text, alive)
            else:
                calls, self.keep, count = formats.Chat.whole(json.loads(r.read(5_000_000)), text)
            out = text.end()
            used = count or (used and (used[0], guess_tokens(text.raw + json.dumps(calls)) + text.hidden // 3))
            return out, calls
        except base.Problem as e:
            if e.code == "model_unreachable":
                used = (0, 0)
            raise
        except Stopped:
            raise
        except formats.Failed as e:
            raise refusal(c, 0, str(e).encode()) from None
        except (OSError, http.client.HTTPException, ValueError, KeyError, IndexError, TypeError, AttributeError) as e:
            if stop():
                raise Stopped from None
            if self.late or isinstance(e, TimeoutError):
                raise base.Problem("model_failed", "The model took too long to answer.", "A smaller model answers faster.") from None
            if isinstance(e, (ValueError, KeyError, IndexError, TypeError, AttributeError)):
                raise base.Problem("model_failed", "The model's answer could not be read.", "Ask again. If it happens again, choose another model.") from None
            raise base.Problem("model_failed", f"The connection to the model broke ({reason(e)}).", todo(c)) from None
        finally:
            self.close()
            if begun:
                # Cut off in the middle: what had come by then counts too.
                Meter.end(begun, 0 if not self.went else sum(used) if used[1] or not used[0] else used[0] + written())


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


def refusal(c, status, said, listing=False):
    """The words of a server can hold parts of the key, so only known cases are translated. Status 0: a fault in the middle of an answer."""
    text, who = said.decode("utf-8", "replace").lower(), c.company() if c.where == "provider" else c.host()
    if status in (401, 403) or "invalid_api_key" in text or "api key not valid" in text or "authentication_error" in text:
        return base.Problem("key_refused", f"{who} did not accept the key." if c.key else f"{who} wants a key.", "Enter the key again." if c.key else "Enter it on this page, under Model.")
    if status == 402 or "insufficient_quota" in text or "credit balance" in text or "insufficient balance" in text:
        return base.Problem("model_failed", f"{who} says: the credit is used up.", "Look at your account there.")
    if "does not support tools" in text or "--jinja" in text or ("tool" in text and "support" in text):
        return base.Problem("no_tools", f"The model {c.name} can't use tools.",
                            "Choose a model that supports tools (function calling). docs/ASSISTANT.md names some.")
    if "context length" in text or "context_length" in text or "prompt is too long" in text or status == 413 or ("exceed" in text and "context" in text):
        return base.Problem("model_failed", "The question and what was read are too long for this model.",
                            "Give the model more room (context size, at least 8192), or start a new chat.")
    if status == 404 and listing:
        return base.Problem("model_failed", f"{c.host()} has no list of models, or the address is not complete.", "The address usually ends with /v1. You can also enter the name of the model yourself.")
    if status == 404 or "model_not_found" in text:
        return base.Problem("model_failed", f"{c.host()} has no model {c.name}, or the address is not complete.",
                            "The address usually ends with /v1. The list on the page Model has the names of the models.")
    if status == 429 or "rate_limit" in text:
        return base.Problem("model_failed", f"{who} says: too many requests, or the credit is used up.", "Try again later.")
    if status in (503, 529) or "overloaded" in text:
        return base.Problem("model_failed", f"{who} has too much to do at the moment.", "Try again in some minutes.")
    if 300 <= status < 400:
        return base.Problem("model_failed", f"{c.host()} sends the request to another address.", "Enter the final address, with https.")
    if not status:
        return base.Problem("model_failed", "The model stopped with an error.", "Ask again. If it happens again, choose another model.")
    return base.Problem("model_failed", f"The model answered with error {status}.", "Try again. If it happens again, choose another model." if c.where == "provider" else
                        "Try again. If it happens again, look into the log of the model's program.")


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
GB = 1 << 30
# Qwen3.5-4B took 4.1 to 4.6 GB here (docs/ASSISTANT.md), and the server wants the rest.
ENOUGH, TIGHT = 11 * GB, 7 * GB            # of memory in all. A phone "with 12 GB" shows a little less


# llama-server keeps up to 8 GB of old prompts otherwise. As a variable, because an older one stops at an option that it doesn't know.
NO_OLD_PROMPTS = "LLAMA_ARG_CACHE_RAM"


def inside(path, distro):
    """A path inside the Debian system as this program sees it."""
    root = os.path.join(os.environ.get("PREFIX", "/usr"), "var/lib/proot-distro/installed-rootfs", distro) if distro else ""
    return root + path if root and path.startswith("/") and os.path.isdir(root) else path


def phone(meminfo="/proc/meminfo"):
    """Whether a model fits into this phone, before one is loaded: memory in bytes, what is set up, and a verdict (none, tight, fits, unknown)."""
    def size(path):
        try:
            return os.path.getsize(path) if path else None
        except OSError:
            return None
    try:
        with open(meminfo, encoding="utf-8") as f:
            found = {k: int(v) * 1024 for k, v in re.findall(r"(?m)^(\w+):\s+(\d+) kB", f.read())}
    except (OSError, ValueError):
        found = {}
    distro = os.environ.get("EXOBOT_PROOT_DISTRO", "debian").strip()
    binary, model = base.env("LLAMA_SERVER_BIN"), base.env("MODEL_PATH")
    total, free, needs = found.get("MemTotal"), found.get("MemAvailable"), size(inside(model, distro))
    return {"total": total, "free": free, "program": bool(binary) and size(inside(binary, distro)) is not None, "model": os.path.basename(model) or None, "size": needs,
            "bot": base.env("ENABLE_EXOBOT") == "true", "verdict": "unknown" if not total else "fits" if total >= ENOUGH else "tight" if total >= TIGHT else "none"}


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
                    argv = ["proot-distro", "login", distro, "--", "env", f"{NO_OLD_PROMPTS}=0", *argv]
                try:
                    self.child = subprocess.Popen(argv, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                                                  env={**os.environ, NO_OLD_PROMPTS: "0"})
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
