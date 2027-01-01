"""tests/test_mcp_http.py — the MCP server over HTTP, as Caddy passes a request on."""
import http.client
import json
import os
import socket
import subprocess
import sys
import time
from pathlib import Path

import pytest

pytest.importorskip("mcp")
REPO = Path(__file__).resolve().parent.parent


@pytest.fixture()
def web(tmp_path):
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    key = tmp_path / "key"
    key.write_text("the-key-of-this-test")
    env = {"PATH": os.environ["PATH"], "HOME": str(tmp_path), "POCKET_ROOT": str(REPO), "DATA_DIR": str(tmp_path / "data"),
           "ENABLE_MCP": "true", "DOMAIN": "example.org", "MCP_TRANSPORT": "http", "MCP_HTTP_PORT": str(port),
           "MCP_BEARER_TOKEN_FILE": str(key), "CF_ACCESS_TEAM_DOMAIN": ""}
    p = subprocess.Popen([sys.executable, str(REPO / "scripts/mcp/pocket-mcp.py")], env=env,
                         stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)

    def ask(host, key="the-key-of-this-test", **headers):
        body = json.dumps({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {
            "protocolVersion": "2025-06-18", "capabilities": {}, "clientInfo": {"name": "test", "version": "1"}}})
        conn = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
        conn.request("POST", "/mcp", body, {"Host": host, "Content-Type": "application/json", "Authorization": f"Bearer {key}",
                                            "Accept": "application/json, text/event-stream", **headers})
        r = conn.getresponse()
        return r.status, r.read().decode()
    for _ in range(300):
        assert p.poll() is None, "the server ended"
        try:
            socket.create_connection(("127.0.0.1", port), timeout=1).close()
            break
        except OSError:
            time.sleep(0.1)
    yield ask
    p.kill()
    p.wait()


def test_a_client_on_the_internet_gets_an_answer(web):
    """The SDK accepts only local host names by itself, so every request through Caddy got 421."""
    status, text = web("mcp.example.org")
    assert status == 200 and json.loads(text)["result"]["serverInfo"]["name"] == "pocket-homeserver"


def test_nobody_else_gets_one(web):
    assert web("mcp.example.org", key="wrong")[0] == 401
    assert web("mcp.example.org", key="")[0] == 401
    assert web("mcp.example.org", key="schl\u00fcssel")[0] == 401        # letters outside ASCII gave 500
    assert web("evil.example.net")[0] == 421
    assert web("mcp.example.org", Origin="https://evil.example.net")[0] == 403
