"""An installer must not take the error of a program that can't start for its version."""
import re
import subprocess

import pytest

from fake_userland import REPO_ROOT, Userland

LOADER = "error while loading shared libraries: liburing.so.2: cannot open shared object file"


@pytest.fixture
def phone(tmp_path):
    return Userland(tmp_path)


def program(phone, body):
    path = phone.root / "opt/thing"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("#!/bin/sh\n" + body)
    path.chmod(0o755)
    return phone.lib("userland_version '/opt/thing --version'")


def test_a_program_that_runs(phone):
    r = program(phone, 'echo "proot warning: something" >&2\necho "thing 1.2"\necho more\n')
    assert r.returncode == 0 and r.stdout == "thing 1.2\n"


@pytest.mark.parametrize("body", [f'echo "/opt/thing: {LOADER}" >&2\nexit 127\n', "echo thing 1.2\nexit 1\n", "exit 0\n"])
def test_a_program_that_does_not(phone, body):
    r = program(phone, body)
    assert r.returncode != 0 and r.stdout == ""
    if LOADER in body:
        assert LOADER in r.stderr


def test_step_40_fails_when_the_server_cannot_start(tmp_path):
    server = tmp_path / "server"
    server.write_text(f'#!/bin/sh\necho "{LOADER}" >&2\nexit 127\n')
    sha = subprocess.run(["sha256sum", server], capture_output=True, text=True).stdout.split()[0]
    phone = Userland(tmp_path, f"CW_VER=1\nCW_URL=file://{server}\nCW_SHA256={sha}\n")
    r = phone.run("steps/40-install-matrix.sh")
    assert r.returncode != 0
    assert LOADER in r.stderr and "does not run" in r.stderr


def test_no_installer_hides_the_exit_code():
    """`x --version | head -1` ends with the code of head."""
    found = [f"{p.name}: {line.strip()}" for d in ("apps", "steps") for p in sorted((REPO_ROOT / "scripts" / d).glob("*.sh"))
             for line in p.read_text().splitlines() if re.search(r"^\s*ver=.*version.*\| *head", line)]
    assert found == []
