"""tests/test_mcp_small.py: the MCP server without the SDK (scripts/mcp/small_server.py), beside the one with it.

On most phones the SDK can't be installed. Both get the same lines on stdin, and what comes back must be the same: the list of
tools, what a wrong argument becomes, the words for a mistake. Raw lines, no client library, so that nothing smooths a difference."""
import importlib.util
import json
import os
import queue
import re
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest

from fake_userland import Userland

ROOT = Path(__file__).resolve().parents[1]
ALL = {"MCP_ALLOW_OPERATE": "true", "MCP_ALLOW_DANGER": "true", "ENABLE_SITES": "true", "ENABLE_USER_ADMIN": "true", "ENABLE_METRICS": "true", "ENABLE_OFFSITE_BACKUP": "true", "ENABLE_HONEYPOT": "true"}
HELLO = {"protocolVersion": "2025-11-25", "capabilities": {}, "clientInfo": {"name": "test", "version": "1"}}
SERVERS = ["small", pytest.param("sdk", marks=pytest.mark.skipif(not importlib.util.find_spec("mcp"), reason="the SDK is not installed"))]
both = pytest.mark.skipif(not importlib.util.find_spec("mcp"), reason="the SDK is not installed")


@pytest.fixture(scope="module")
def phone(tmp_path_factory):
    u = Userland(tmp_path_factory.mktemp("phone"), "", "ENABLE_FRESHRSS=true\nENABLE_MCP=true\n")
    for name in ("skills", "docs"):
        os.symlink(ROOT / name, u.repo / name)
    (u.state / "freshrss.cmd").write_text("sleep\n300\n")
    (u.logs / "freshrss.log").write_text("".join(f"line {i} é end\n" for i in range(3000)))
    yield u
    u.stop_all()


class Wire:
    """The server as a child, and its lines."""
    def __init__(self, u, kind, hello=True, **env):
        env = {**u.env, "POCKET_ROOT": str(u.repo), "DATA_DIR": str(u.data), "DOMAIN": "example.org", "CADDY_PORT": "1", "MCP_TRANSPORT": "stdio", **env}
        self.env = {**env, "MCP_SDK": "false" if kind == "small" else ""}
        self.p = subprocess.Popen([sys.executable, str(u.repo / "scripts/mcp/pocket-mcp.py")], env=self.env,
                                  stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        self.lines, self.other, self.errors = queue.Queue(), [], b""
        threading.Thread(target=self._read, daemon=True).start()
        threading.Thread(target=self._errors, daemon=True).start()
        if hello:
            self.hello = self.ask("initialize", HELLO)
            self.send({"jsonrpc": "2.0", "method": "notifications/initialized"})

    def _read(self):
        for line in self.p.stdout:
            self.lines.put(json.loads(line))
        self.lines.put(None)

    def _errors(self):
        self.errors = self.p.stderr.read()

    def raw(self, data):
        self.p.stdin.write(data)
        self.p.stdin.flush()

    def send(self, message):
        self.raw(json.dumps(message).encode() + b"\n")

    def answer(self, number, limit=60):
        """The answer with this number. Messages of the server itself go to `other`, answers with other numbers are kept."""
        end = time.time() + limit
        for m in [m for m in self.other if m and m.get("id") == number]:
            self.other.remove(m)
            return m
        while time.time() < end:
            m = self.lines.get(timeout=max(0.1, end - time.time()))
            if m is None or m.get("id") == number:
                return m
            self.other.append(m)
        raise TimeoutError(number)

    def ask(self, method, params=None, number="q", limit=60):
        self.send({"jsonrpc": "2.0", "id": number, "method": method, **({} if params is None else {"params": params})})
        m = self.answer(number, limit)
        assert m and m["jsonrpc"] == "2.0"
        return m.get("result") or {"error": m["error"]} if "error" in m or m.get("result") else m["result"]

    def call(self, name, args=None, **more):
        r = self.ask("tools/call", {"name": name, **({} if args is None else {"arguments": args})}, **more)
        return ("ERROR " if r["isError"] else "") + "\n".join(c["text"] for c in r["content"]) if "content" in r else r

    def close(self):
        self.p.stdin.close()
        self.p.wait(15)


@pytest.fixture
def wire(phone):
    """wire(kind, ...) -> a running server; all are ended afterwards."""
    here = []

    def start(kind, **more):
        here.append(Wire(phone, kind, **more))
        return here[-1]
    yield start
    for w in here:
        w.p.kill()
        w.p.wait()


def plain(text):
    """Without what differs from call to call, and without pydantic's link and its way to shorten a value."""
    text = re.sub(r"\n +For further information visit \S+", "", text) if isinstance(text, str) else text
    return re.sub(r"input_value=.*?, input_type", "input_type", text, flags=re.S) if isinstance(text, str) else text


# ── What there is ────────────────────────────────────────────────────────────
@both
def test_the_same_lists(wire):
    """Names, descriptions, arguments with type, default and whether they are needed, what a client may assume about a tool."""
    a, b = (wire(k, **ALL) for k in ("small", "sdk"))
    for method, key, least in (("tools/list", "tools", 35), ("resources/list", "resources", 5), ("resources/templates/list", "resourceTemplates", 2), ("prompts/list", "prompts", 3)):
        x, y = a.ask(method), b.ask(method)
        assert len(x[key]) >= least and x == y, method
    x, y = a.hello, b.hello
    assert x["capabilities"] == y["capabilities"] and x["protocolVersion"] == y["protocolVersion"] and x["instructions"] == y["instructions"] and x["serverInfo"]["name"] == y["serverInfo"]["name"]


@both
def test_the_owners_switches_hold_in_both(wire):
    """What is off is not there and can't be called, whoever speaks the protocol."""
    for env in ({}, {"MCP_ALLOW_OPERATE": "true"}, {"MCP_ALLOW_DANGER": "true"}):
        a, b = (wire(k, **env) for k in ("small", "sdk"))
        names = [{t["name"] for t in w.ask("tools/list")["tools"]} for w in (a, b)]
        assert names[0] == names[1] and ("pocket_restart_service" in names[0]) == ("MCP_ALLOW_OPERATE" in env) and ("pocket_panic_hard" in names[0]) == ("MCP_ALLOW_DANGER" in env)
        for name in {"pocket_restart_service", "pocket_restart_stack", "pocket_panic_hard", "_run_ops", "pocket_status "} - names[0]:
            assert a.call(name, {"service": "freshrss"}) == b.call(name, {"service": "freshrss"}) == f"ERROR Unknown tool: {name}"


# ── Arguments ────────────────────────────────────────────────────────────────
VALUES = [5, 0, 1, -3, 5.0, 5.5, 1.0, 0.0, 10**20, True, False, None, "5", " 7 ", "+4", "-4", "4.0", "4.", "4.5", "1_000", "1__0", "_1", "0x10", "", " ", "x", "true", "True", "yes", "ON", "f", "0", "1", "2", " true",
          "null", "[1]", "{}", '"5"', "1e3", "٣", [], [1], {}, {"a": 1}, "[" * 50]


@both
def test_an_argument_becomes_the_same_or_is_refused_the_same():
    """Each value as text, number and yes or no: small_server.py beside the SDK's own code, without a server in between."""
    import asyncio
    from mcp.server.fastmcp.utilities.func_metadata import func_metadata
    sys.path.insert(0, str(ROOT / "scripts/mcp"))
    import small_server

    def f(text: str, number: int = 3, yes: bool = False) -> str:
        return ""

    def g(number: int, yes: bool) -> str:
        return ""
    for fn, sets in ((f, [{"text": v} for v in VALUES] + [{"text": "x", k: v} for k in ("number", "yes") for v in VALUES] + [{}, {"text": "x", "unknown": 1}, {"number": "x", "yes": []}]),
                     (g, [{}, {"number": 1}, {"yes": "no", "number": "4"}, {"number": None, "yes": None}])):
        sdk, own = func_metadata(fn, structured_output=False), small_server.Function(fn)
        assert own.schema() == sdk.arg_model.model_json_schema(by_alias=True)
        for given in sets:
            try:
                want = asyncio.run(sdk.call_fn_with_arg_validation(lambda **k: k, False, given, None))
            except ValueError as e:
                want = plain(str(e))
            try:
                got = own.checked(dict(given))
            except ValueError as e:
                got = plain(str(e))
            assert got == want and [type(v) for v in got.values()] == [type(v) for v in want.values()] if isinstance(want, dict) and isinstance(got, dict) else got == want, (given, want, got)


@both
def test_the_same_answers_and_the_same_words_for_a_mistake(wire):
    a, b = (wire(k, **ALL) for k in ("small", "sdk"))
    for name, args in (("pocket_logs", {"log": "freshrss", "lines": "3"}), ("pocket_logs", {"log": "freshrss", "lines": "three"}), ("pocket_logs", {"lines": 3}), ("pocket_logs", {"log": 5}), ("pocket_logs", None),
                       ("pocket_logs", {"log": "../../etc/passwd"}), ("pocket_logs", {"log": "freshrss", "lines": 2.5}), ("pocket_doctor", {"full": "maybe"}), ("pocket_config", {"extra": 1}), ("pocket_skill", {"name": "no-such"}),
                       ("pocket_skill", {"name": "app-down"}), ("pocket_app", {"app": "nothing; reboot"}), ("pocket_work", {"wait": "0"}), ("pocket_panic_hard", {"confirm": "yes"}), ("pocket_panic_hard", {}), ("pocket_nothing", {}),
                       ("pocket_restart_service", {"service": "sshd"}), ("pocket_mint_invite_token", {"count": 99}), ("pocket_site_deploy", {"site": "x", "staged_path": "/etc", "build": None})):
        x, y = (re.sub(r"<(/?)log id=\w+>", r"<\1log>", plain(w.call(name, args))) for w in (a, b))
        assert x == y and x, (name, args)
    for method, params in (("resources/read", {"uri": "pocket://config"}), ("resources/read", {"uri": "pocket://docs/UPDATING"}), ("resources/read", {"uri": "pocket://skills/app-down"}), ("prompts/get", {"name": "triage", "arguments": {"service": "memos"}}),
                           ("prompts/get", {"name": "health_report"}), ("initialize", HELLO), ("initialize", {**HELLO, "protocolVersion": "1999-01-01"}), ("tools/call", {"name": "pocket_config", "arguments": [1]}), ("tools/call", {}), ("tools/call", None),
                           ("resources/read", {}), ("ping", None)):
        x, y = a.ask(method, params), b.ask(method, params)
        for r in (x, y):
            r.pop("serverInfo", None), (r.get("error") or {}).pop("data", None)
        assert x == y, (method, params)
    for method, params in (("resources/read", {"uri": "pocket://nothing"}), ("resources/read", {"uri": "pocket://docs/..%2F..%2Fetc"}), ("prompts/get", {"name": "nothing"}), ("prompts/get", {"name": "triage"})):
        assert "error" in a.ask(method, params) and "error" in b.ask(method, params), method


# ── The wire ─────────────────────────────────────────────────────────────────
@pytest.mark.parametrize("kind", SERVERS)
def test_two_at_once_and_one_that_is_cut_off(wire, kind):
    """A long look must not hold up the others for ever, and a client that no longer wants it can say so."""
    w = wire(kind, **ALL)
    w.send({"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": "pocket_work", "arguments": {"wait": 0}}})
    w.send({"jsonrpc": "2.0", "id": "2", "method": "tools/call", "params": {"name": "pocket_config", "arguments": {}}})
    w.send({"jsonrpc": "2.0", "id": 3, "method": "ping"})
    got = {n: w.answer(n) for n in (3, "2", 1)}
    assert got[3]["result"] == {} and "example.org" in got["2"]["result"]["content"][0]["text"] and "Nothing was started" in got[1]["result"]["content"][0]["text"]


def test_a_look_that_waits_can_be_ended(tmp_path):
    """Only a tool that waits as a coroutine can be. Its number may be used again, and the end of the input ends all of them."""
    (tmp_path / "s.py").write_text(f"import asyncio, sys\nsys.path.insert(0, {str(ROOT / 'scripts/mcp')!r})\nfrom small_server import FastMCP\nm = FastMCP('t')\n"
                                   "@m.tool()\nasync def slow(n: int = 0) -> str:\n    'x'\n    await asyncio.sleep(60 if n == 0 else 0.3)\n    return f'slow {n}'\nm.run('stdio')\n")
    p = subprocess.Popen([sys.executable, str(tmp_path / "s.py")], stdin=subprocess.PIPE, stdout=subprocess.PIPE)

    def send(**m):
        p.stdin.write(json.dumps({"jsonrpc": "2.0", **m}).encode() + b"\n")
        p.stdin.flush()
    try:
        send(id=1, method="initialize", params=HELLO)
        assert json.loads(p.stdout.readline())["id"] == 1
        send(id=2, method="tools/call", params={"name": "slow", "arguments": {}})
        send(id=3, method="tools/call", params={"name": "slow", "arguments": {"n": 3}})
        send(id=4, method="tools/call", params={"name": "slow", "arguments": {"n": 4}})
        send(method="notifications/cancelled", params={"requestId": 2})
        send(method="notifications/cancelled", params={"requestId": 77})
        send(method="notifications/cancelled", params={"requestId": [1]})
        began, seen = time.time(), [json.loads(p.stdout.readline()) for _ in range(3)]
        assert seen[0] == {"jsonrpc": "2.0", "id": 2, "error": {"code": 0, "message": "Request cancelled"}} and {m["id"] for m in seen[1:]} == {3, 4} and time.time() - began < 5
        send(id=2, method="tools/call", params={"name": "slow", "arguments": {}})
        send(id=5, method="ping")
        assert json.loads(p.stdout.readline())["id"] == 5
        p.stdin.close()
        assert p.wait(10) == 0
    finally:
        p.kill()
        p.wait()


@pytest.mark.parametrize("kind", SERVERS)
def test_lines_that_are_no_request(wire, kind):
    """The server goes on, and nothing of it becomes a call."""
    w = wire(kind)
    for line in (b"hello\n", b"\n", b"{\n", b"[]\n", b'[{"jsonrpc":"2.0","id":9,"method":"ping"}]\n', b"null\n", b"5\n", b'{"jsonrpc":"2.0"}\n', b'{"id":9,"method":"ping"}\n', b'{"jsonrpc":"1.0","id":9,"method":"ping"}\n',
                 b'{"jsonrpc":"2.0","id":{},"method":"ping"}\n', b'{"jsonrpc":"2.0","id":9,"method":5}\n', b"\xff\xfe\n", b'{"jsonrpc":"2.0","id":9,"result":{}}\n', b'{"jsonrpc":"2.0","method":"notifications/what"}\n'):
        w.raw(line)
    w.raw(b'{"jsonrpc":"2.0","id":10,"meth')
    time.sleep(0.2)
    w.raw(b'od":"ping"}\r\n{"jsonrpc":"2.0","id":11,"method":"ping"}\n')
    assert w.answer(10)["result"] == {} and w.answer(11)["result"] == {}
    assert not [m for m in w.other if m.get("id") == 9 and "result" in m]
    assert all(m.get("method") == "notifications/message" or "error" in m for m in w.other), w.other


@pytest.mark.parametrize("kind", SERVERS)
def test_nothing_before_the_greeting(wire, kind):
    w = wire(kind, hello=False)
    assert w.ask("ping") == {}
    for method, params in (("tools/list", None), ("tools/call", {"name": "pocket_config", "arguments": {}})):
        assert w.ask(method, params)["error"]["code"] == -32602
    assert w.ask("initialize", {"protocolVersion": "2025-11-25"})["error"]["code"] == -32602
    assert w.ask("initialize", HELLO)["serverInfo"]["name"] == "pocket-homeserver" and w.ask("tools/list")["tools"]
    assert w.ask("nothing/like/this")["error"]["code"] in (-32601, -32602)


def test_a_very_long_answer_and_a_very_long_line(wire, phone):
    w = wire("small", **ALL)
    said = w.call("pocket_logs", {"log": "freshrss", "lines": 2000})
    assert 15000 < len(said) < 30000 and "line 2999 é end" in said
    skill = w.call("pocket_skill", {"name": "x" * 200_000})
    assert skill.startswith("ERROR ") and len(skill) < 2000
    w.raw(b'{"jsonrpc":"2.0","id":1,"method":"ping","params":{"x":"')
    for _ in range(12):
        w.raw(b"y" * (1 << 20))
    w.raw(b'"}}\n')
    assert w.ask("ping", number=2) == {} and [m["method"] for m in w.other] == ["notifications/message"], "more than 8 MB in one line is not kept"
    status = Path(f"/proc/{w.p.pid}/status").read_text()
    assert int(re.search(r"VmHWM:\s+(\d+)", status)[1]) < 120_000, "and doesn't fill the memory"
    w.close()
    assert w.p.returncode == 0 and b"Traceback" not in w.errors, w.errors


def test_who_asks_stands_in_the_audit_log(wire, phone):
    w = wire("small", MCP_CALLER="assistant, chat")
    w.call("pocket_config")
    assert json.loads((phone.logs / "admin-audit.log").read_text().splitlines()[-1])["user"] == "assistant, chat"


def test_a_client_that_goes_away_takes_the_server_with_it(wire):
    for kind in ("small",):
        w = wire(kind)
        p = subprocess.Popen(w.p.args, env=w.env, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
        p.stdout.close()
        p.stdin.write(json.dumps({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": HELLO}).encode() + b"\n" + b'{"jsonrpc":"2.0","id":2,"method":"tools/list"}\n' * 50)
        p.stdin.close()
        try:
            assert p.wait(30) in (0, 1, 120)
        finally:
            p.kill()


# ── Which one runs ───────────────────────────────────────────────────────────
def test_over_http_it_says_plainly_what_is_missing(phone):
    r = subprocess.run([sys.executable, str(phone.repo / "scripts/mcp/pocket-mcp.py")], capture_output=True, text=True, stdin=subprocess.DEVNULL, timeout=60,
                       env={**phone.env, "POCKET_ROOT": str(phone.repo), "DATA_DIR": str(phone.data), "DOMAIN": "example.org", "MCP_TRANSPORT": "http", "MCP_SDK": "false"})
    assert r.returncode == 1 and r.stdout == "" and "Over HTTP this server needs the MCP SDK" in r.stderr and "MCP_TRANSPORT=stdio" in r.stderr and "Traceback" not in r.stderr


@pytest.mark.parametrize("broken", [None, "import no_such_module\n", "raise SystemError('built for another Python')\n"])
def test_without_the_sdk_or_with_half_of_it_the_small_one_runs(phone, tmp_path, broken):
    """What a phone has: nothing at all, or what pip left when a part could not be built."""
    if broken:
        (tmp_path / "mcp").mkdir()
        (tmp_path / "mcp/__init__.py").write_text(broken)
    lines = b"".join(json.dumps({"jsonrpc": "2.0", "id": i, "method": m, "params": p}).encode() + b"\n" for i, (m, p) in enumerate((("initialize", HELLO), ("tools/list", {}))))
    r = subprocess.run([sys.executable, "-S", str(phone.repo / "scripts/mcp/pocket-mcp.py")], input=lines, capture_output=True, timeout=60,
                       env={**phone.env, "POCKET_ROOT": str(phone.repo), "DATA_DIR": str(phone.data), "DOMAIN": "example.org", "PYTHONPATH": str(tmp_path)})
    assert r.returncode == 0, r.stderr
    hello, tools = (json.loads(ln)["result"] for ln in r.stdout.splitlines())
    assert hello["serverInfo"] == {"name": "pocket-homeserver", "version": "1"} and len(tools["tools"]) > 12
