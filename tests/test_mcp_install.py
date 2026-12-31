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


# What "python3 -m venv [--clear] FOLDER" does, with a Python that has an SDK and a pip that installs nothing. And the step
# is told that the server listens: otherwise it waits 20 seconds for it.
VENV = """#!/bin/bash
[[ "$*" != *connect_ex* ]] || exit 0
if [ "$1 $2" = "-m venv" ]; then
  echo "$*" >> "$HOME/venv"
  d="${@: -1}"
  if [[ " $* " = *" --clear "* ]] && [ -d "$d" ]; then find "$d" -mindepth 1 -delete; fi
  [ ! -e "$d/bin/pip" ] || exit 0
  mkdir -p "$d/bin"
  printf '#!/bin/bash\\n[ "$2" != "import mcp" ] || exit 0\\nexec "PYTHON" -S "$@"\\n' > "$d/bin/python"
  printf '#!/bin/bash\\necho "$*" >> "$HOME/pip"\\n' > "$d/bin/pip"
  chmod +x "$d/bin/python" "$d/bin/pip"; exit 0
fi
exec "PYTHON" "$@"
""".replace("PYTHON", sys.executable)


def left_behind(u, how):
    """An environment that is there and can't be used."""
    d = u.home / "pocket-mcp/.venv"
    (d / "bin").mkdir(parents=True)
    (d / "lib").mkdir()
    (d / "lib/old").write_text("x")
    if how == "broken off":                                 # ended before pip was in it
        (d / "bin/python").symlink_to(sys.executable)
    elif how == "another Python":                           # pip was made for a Python that is gone
        (d / "bin/python").symlink_to(sys.executable)
        (d / "bin/pip").write_text("#!/usr/bin/python-that-is-gone\n")
        (d / "bin/pip").chmod(0o755)
    else:                                                   # the link leads nowhere
        (d / "bin/python").symlink_to("/usr/bin/python-that-is-gone")
    return d


@pytest.mark.parametrize("how", ["broken off", "another Python", "a dead link"])
def test_an_environment_whose_pip_does_not_start_is_made_anew(phone, how):
    """Every further run said "pkg install rust binutils, then run this step again", and that never helped."""
    phone.stub("python3", VENV)
    d = left_behind(phone, how)
    r = install(phone, "http")
    said = r.stdout + r.stderr
    assert "could not be installed" not in said and "MCP venv ready" in said, said
    assert not (d / "lib/old").exists() and "requirements.txt" in (phone.home / "pip").read_text(), "all of the old one is gone"
    assert ("made anew" in said) and len((phone.home / "venv").read_text().splitlines()) == 1


def test_a_folder_behind_a_link_is_not_emptied(phone):
    """Somebody put the environment on another card, with a link. "--clear" deleted all that was in that folder."""
    phone.stub("python3", VENV)
    d = left_behind(phone, "another Python")
    other = phone.home / "on-the-card"
    d.rename(other)
    (other / "photo.jpg").write_text("mine")
    d.symlink_to(other)
    r = install(phone, "both")
    said = r.stdout + r.stderr
    assert r.returncode != 0 and "is a link" in said and "Remove the link" in said and "made anew" not in said, said
    assert (other / "photo.jpg").read_text() == "mine" and (other / "lib/old").exists() and d.is_symlink()
    assert greets(phone) and not (phone.home / "venv").exists(), "the way over SSH works all the same"


def test_an_environment_stays_when_its_pip_was_ended_once(phone):
    phone.stub("python3", VENV)
    install(phone, "http")
    pip = phone.home / "pocket-mcp/.venv/bin/pip"
    pip.write_text(pip.read_text().replace("#!/bin/bash\n", '#!/bin/bash\n[ -e "$HOME/ended" ] || { touch "$HOME/ended"; kill -9 $$; }\n'))
    r = install(phone, "http")
    said = r.stdout + r.stderr
    assert (phone.home / "ended").exists() and "MCP venv ready" in said and "made anew" not in said, said
    assert len((phone.home / "venv").read_text().splitlines()) == 1


def test_a_good_environment_is_kept(phone):
    phone.stub("python3", VENV)
    for _ in range(2):
        r = install(phone, "http")
        assert "MCP venv ready" in r.stdout + r.stderr and "made anew" not in r.stdout + r.stderr
    assert len((phone.home / "venv").read_text().splitlines()) == 1


def test_from_http_to_ssh_the_old_server_is_named(phone):
    """The step said "nothing is published" while the server and its address went on until the next restart of everything."""
    phone.stub("python3", VENV)
    r = install(phone, "http")
    assert r.returncode == 0 and phone.running("mcp") and (phone.root / "etc/caddy/apps/mcp.caddy").exists(), r.stdout + r.stderr
    r = install(phone, "stdio")
    said = r.stdout + r.stderr
    assert r.returncode == 0 and "nothing is published" not in said, said
    assert "still runs" in said and "mcp.example.org" in said and "start-stack.sh --restart" in said
    assert "write MCP_TRANSPORT" not in said
    phone.dotenv("ENABLE_MCP=true\n")                       # stdio too, but the restart takes only a written "stdio" for off
    r = phone.run("steps/87-install-mcp.sh")
    assert "write MCP_TRANSPORT=stdio into .env, then bash" in r.stdout + r.stderr
    phone.lib("unsupervise mcp")
    (phone.root / "etc/caddy/apps/mcp.caddy").unlink()
    (phone.state / "mcp.cmd").unlink()
    r = install(phone, "stdio")
    assert "nothing is published" in r.stdout + r.stderr and "still runs" not in r.stdout + r.stderr
