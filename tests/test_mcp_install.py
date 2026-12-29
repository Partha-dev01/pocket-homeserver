"""tests/test_mcp_install.py: scripts/steps/87-install-mcp.sh. Over SSH the server needs no packages; over HTTP it does, and on
most phones they can't be installed. pip is a stand-in here, so nothing is downloaded."""
import json
import subprocess
import sys

import pytest

from fake_userland import Userland

HELLO = json.dumps({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2025-11-25", "capabilities": {}, "clientInfo": {"name": "t", "version": "1"}}})


@pytest.fixture()
def phone(tmp_path):
    u = Userland(tmp_path)
    (tmp_path / "prefix/bin").mkdir(parents=True)
    u.env["PREFIX"] = str(tmp_path / "prefix")
    u.prefix = tmp_path / "prefix"
    yield u
    u.stop_all()


def venv(u, pip):
    """A Python environment that is there already, with this pip."""
    folder = u.home / "pocket-mcp/.venv/bin"
    folder.mkdir(parents=True)
    for name, text in (("python", f'exec "{sys.executable}" -S "$@"\n'), ("pip", 'echo "$*" >> "$HOME/pip"\n' + pip)):
        (folder / name).write_text("#!/bin/bash\n" + text)
        (folder / name).chmod(0o755)


def install(u, transport):
    u.dotenv(f"ENABLE_MCP=true\nMCP_TRANSPORT={transport}\nDOMAIN=example.org\nMCP_ALLOW_OPERATE=true\n")
    return u.run("steps/87-install-mcp.sh")


def greets(u):
    r = subprocess.run(["bash", str(u.prefix / "bin/pocket-mcp")], input=HELLO + "\n", capture_output=True, text=True, env=u.env, timeout=60)
    return json.loads(r.stdout)["result"]["serverInfo"]["name"] == "pocket-homeserver"


def test_over_ssh_nothing_is_installed(phone):
    phone.stub("pip", "echo asked >> $HOME/pip; exit 1\n")
    r = install(phone, "stdio")
    assert r.returncode == 0, r.stderr
    assert greets(phone) and not (phone.home / "pip").exists() and not (phone.home / "pocket-mcp/.venv").exists()
    assert (phone.home / "pocket-mcp/small_server.py").exists()


def test_an_environment_that_is_there_is_used(phone):
    venv(phone, "exit 1\n")
    assert install(phone, "stdio").returncode == 0
    assert ".venv/bin/python" in (phone.prefix / "bin/pocket-mcp").read_text() and greets(phone) and not (phone.home / "pip").exists()


def test_both_ways_when_the_sdk_can_not_be_built(phone):
    """SSH works, nothing is published, and the last line says what to do."""
    venv(phone, '[[ "$*" != *requirements* ]]\n')
    r = install(phone, "both")
    said = r.stdout + r.stderr
    assert r.returncode != 0 and "over HTTP nothing was set up" in said and "pkg install rust binutils" in said and "MCP_TRANSPORT=stdio" in said, said
    assert greets(phone) and not (phone.root / "etc/caddy/apps/mcp.caddy").exists() and not (phone.home / "pocket-mcp/run-mcp-http.sh").exists() and not (phone.state / "mcp.cmd").exists()
    venv_python = phone.home / "pocket-mcp/.venv/bin/pip"
    venv_python.write_text("#!/bin/bash\nexit 0\n")
    r = install(phone, "http")
    assert r.returncode != 0 and "does not start" in r.stdout + r.stderr, "installed, but it can't be loaded"
