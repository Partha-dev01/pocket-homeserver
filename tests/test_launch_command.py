"""tests/test_launch_command.py — restarts use the launch command of the last install.

supervise() returned early for a running service and never recorded a changed
command, so after an upgrade every restart brought the old one back.
"""
import os
import subprocess
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]


class Host:
    def __init__(self, tmp):
        self.state = tmp / "state"
        (tmp / "env").write_text(f"DATA_DIR={tmp}/data\nENABLE_DEMO=true\n")
        self.env = {**os.environ, "POCKET_ENV": str(tmp / "env"), "POCKET_STATE_DIR": str(self.state),
                    "POCKET_LOG_DIR": str(tmp / "logs")}

    def lib(self, code):
        return subprocess.run(["bash", "-c", f'. "{REPO_ROOT}/scripts/lib/common.sh"; load_env; {code}'], env=self.env,
                              stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=30)

    def restart(self):
        return subprocess.run(["bash", str(REPO_ROOT / "scripts/ops/restart.sh"), "demo"], env=self.env,
                              stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=30)

    def recorded(self):
        return (self.state / "demo.cmd").read_text()

    def pid(self):
        return (self.state / "demo.pid").read_text()

    def argv(self):
        """The command the supervisor was started with, without its own arguments."""
        return Path(f"/proc/{self.pid().strip()}/cmdline").read_bytes().split(b"\0")[8:-1]


@pytest.fixture()
def host(tmp_path):
    h = Host(tmp_path)
    h.lib("supervise demo -- sleep 301; until [ -s \"$POCKET_STATE_DIR/demo.pid\" ]; do sleep 0.05; done")
    yield h
    h.lib("unsupervise demo")


def test_a_restart_uses_the_new_command(host):
    before = host.pid()
    r = host.lib("supervise demo -- sleep 302")
    assert "already running" in r.stderr and "restart" in r.stderr
    assert host.pid() == before                          # recording it doesn't bounce the service
    assert host.recorded() == "sleep\n302\n"
    assert host.restart().returncode == 0
    host.lib("until [ -s \"$POCKET_STATE_DIR/demo.pid\" ]; do sleep 0.05; done")
    assert host.argv() == [b"sleep", b"302"]


def test_an_unchanged_command_is_not_written_again(host):
    """The watchdog comes by every 15 minutes; a power cut during a write would lose the app."""
    before = (host.state / "demo.cmd").stat()
    r = host.lib("supervise demo -- sleep 301")
    after = (host.state / "demo.cmd").stat()
    assert (before.st_ino, before.st_mtime_ns) == (after.st_ino, after.st_mtime_ns)
    assert "restart" not in r.stderr


def test_a_new_command_does_not_start_what_a_panic_stopped(host):
    """The record is only a note. start-stack.sh --auto and restart.sh still decide."""
    host.lib("panic_set hard; unsupervise demo")
    (host.state / "demo.cmd").write_text("sleep\n302\n")
    assert host.restart().returncode != 0
    assert not (host.state / "demo.pid").exists()
