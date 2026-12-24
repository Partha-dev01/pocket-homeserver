"""tests/test_mcp_restart.py: pocket_restart_stack runs to its end, however long that takes.

It was a call with a limit of 120 s. Services that need longer to stop, or many apps, were then
left stopped, chat and tunnel too, until the watchdog came. The real MCP server and the real
start-stack.sh run here; services are stand-ins that need 6 s to stop.
"""
import http.client
import json
import socket
import subprocess
import sys
import time

import pytest

from fake_userland import Userland

pytest.importorskip("mcp")
SLOW = "trap 'sleep 6; exit 0' TERM; while :; do sleep 0.2; done"
NAMES = ("matrix", "caddy", "cloudflared", "memos")


@pytest.fixture()
def box(tmp_path):
    u = Userland(tmp_path)
    u.env.update(POCKET_ROOT=str(u.repo), DATA_DIR=str(u.data), DOMAIN="example.org", ENABLE_MCP="true", MCP_ALLOW_OPERATE="true",
                 CF_ACCESS_TEAM_DOMAIN="")
    (u.state / "memos.cmd").write_text(f"bash\n-c\n{SLOW}\n")
    yield u
    u.stop_all()


def pids(box, names=NAMES):
    return {n: (box.state / f"{n}.pid").read_text() for n in names if (box.state / f"{n}.pid").exists()}


def finished(box, before, seconds=60):
    """Everything runs again, as new processes, and then the log says so."""
    new = lambda: {n: box.running(n) and pids(box).get(n) != before[n] for n in NAMES}
    log, end = box.logs / "mcp-async.log", time.time() + seconds
    while time.time() < end and not all(new().values()):
        time.sleep(0.5)
    assert all(new().values()), f"started again after {seconds} s: {new()}"
    while time.time() < end and "stack start complete" not in log.read_text():
        time.sleep(0.2)
    return "stack start complete" in log.read_text()


CALL = """
import importlib.util, sys
spec = importlib.util.spec_from_file_location("m", sys.argv[1])
m = importlib.util.module_from_spec(spec); sys.modules["m"] = m; spec.loader.exec_module(m)
real = m._run_ops
m._run_ops = lambda *a, timeout=0, **k: real(*a, timeout=min(timeout, 3), **k)      # 120 s would be a long test
try:
    print(m.pocket_restart_stack())
except Exception as e:
    print("ERROR", e)
"""


def over_stdio(box):
    """Like `ssh phone pocket-mcp`: the server ends as soon as the client has its answer."""
    r = subprocess.run([sys.executable, "-c", CALL, str(box.repo / "scripts/mcp/pocket-mcp.py")], env=box.env, stdin=subprocess.DEVNULL,
                       capture_output=True, text=True, timeout=60, start_new_session=True)
    return r.stdout


def test_it_goes_on_when_the_client_has_gone(box):
    assert box.run("start-stack.sh").returncode == 0
    before = pids(box)
    said = over_stdio(box)
    assert finished(box, before), said
    assert "was started" in said and "mcp-async.log" in said and "ERROR" not in said


def test_a_refusal_is_still_an_error(box):
    assert box.run("start-stack.sh").returncode == 0
    before = pids(box)
    (box.state / "panic").write_text("soft\n")
    said = over_stdio(box)
    assert said.startswith("ERROR") and "panic" in said and "was started" not in said
    assert pids(box) == before


def test_a_server_that_is_one_of_the_services_answers_and_stays(box):
    """Over HTTP the restart would stop the server that has to give the answer."""
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    key = box.tmp / "key"
    key.write_text("the-key-of-this-test")
    box.env.update(MCP_TRANSPORT="http", MCP_HTTP_PORT=str(port), MCP_BEARER_TOKEN_FILE=str(key))
    (box.state / "mcp.cmd").write_text(f"env\nMCP_TRANSPORT=http\n{sys.executable}\n{box.repo}/scripts/mcp/pocket-mcp.py\n")
    box.dotenv("ENABLE_MCP=true\n")
    assert box.run("start-stack.sh").returncode == 0
    session = {}

    def ask(method, params, id=1):
        c = http.client.HTTPConnection("127.0.0.1", port, timeout=90)
        body = {"jsonrpc": "2.0", "method": method, "params": params, **({"id": id} if id else {})}
        c.request("POST", "/mcp", json.dumps(body), {"Host": "127.0.0.1:%d" % port, "Content-Type": "application/json",
                  "Authorization": "Bearer the-key-of-this-test", "Accept": "application/json, text/event-stream", **session})
        r = c.getresponse()
        if r.getheader("Mcp-Session-Id"):
            session["Mcp-Session-Id"] = r.getheader("Mcp-Session-Id")
        text = r.read().decode()
        return json.loads(text)["result"] if id else None
    for _ in range(300):
        with socket.socket() as s:
            if s.connect_ex(("127.0.0.1", port)) == 0:
                break
        time.sleep(0.1)
    ask("initialize", {"protocolVersion": "2025-06-18", "capabilities": {}, "clientInfo": {"name": "test", "version": "1"}})
    ask("notifications/initialized", {}, id=None)
    before, server = pids(box), pids(box, ["mcp"])
    began = time.time()
    said = ask("tools/call", {"name": "pocket_restart_stack", "arguments": {}}, 2)
    took = time.time() - began
    assert took < 5, f"{took:.0f} s: the answer waited for the end of the restart"
    assert not said.get("isError") and "was started" in said["content"][0]["text"] and "not restarted" in said["content"][0]["text"], said
    assert finished(box, before)
    assert pids(box, ["mcp"]) == server and server
    log = ask("tools/call", {"name": "pocket_logs", "arguments": {"log": "mcp-async.log"}}, 3)["content"][0]["text"]
    assert "stack start complete" in log
