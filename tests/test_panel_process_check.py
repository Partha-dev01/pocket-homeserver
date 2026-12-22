"""tests/test_panel_process_check.py — "alive" means the app, not its supervisor.

The panel looks for a service with `pgrep -f`. The supervisor's own command line
holds the whole launch command, so an app that kept crashing read as alive while
the supervisor waited to try again. Real supervisor, real pgrep.
"""
import os
import subprocess
import time
from pathlib import Path

import pytest

pytest.importorskip("flask")
from test_panel_status import PROC_ALIVE as alive  # noqa: E402

REPO_ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture()
def supervise(tmp_path):
    (tmp_path / "env").write_text(f"DATA_DIR={tmp_path}/data\n")
    env = {**os.environ, "POCKET_ENV": str(tmp_path / "env"), "POCKET_STATE_DIR": str(tmp_path / "state"),
           "POCKET_LOG_DIR": str(tmp_path / "logs"), "POCKET_RESPAWN_MIN": "60"}

    def lib(code):
        subprocess.run(["bash", "-c", f'. "{REPO_ROOT}/scripts/lib/common.sh"; load_env; {code}'], env=env,
                       stdin=subprocess.DEVNULL, capture_output=True, timeout=30, check=True)

    def run(body):
        """Supervise a script; returns a pattern that finds it and its supervisor's PID."""
        script = tmp_path / "app-run.sh"
        script.write_text(body)
        lib(f'supervise app -- bash "{script}"; until [ -s "$POCKET_STATE_DIR/app.pid" ]; do sleep 0.05; done')
        return str(script), int((tmp_path / "state/app.pid").read_text()), tmp_path / "logs/app.log"
    yield run
    lib("unsupervise app")


def wait_for(ready, seconds=10):
    end = time.monotonic() + seconds
    while time.monotonic() < end:
        if ready():
            return
        time.sleep(0.05)
    pytest.fail("timed out waiting")


def test_an_app_that_crashed_is_not_alive(supervise):
    pattern, supervisor, log = supervise("exit 3\n")
    wait_for(lambda: "rapid fail" in log.read_text())
    assert subprocess.run(["pgrep", "-f", pattern], capture_output=True).returncode == 0     # what misled the panel
    assert alive(pattern) == (False, 0)


def test_a_running_app_is_alive_under_its_own_pid(supervise):
    pattern, supervisor, _ = supervise("while :; do sleep 300; done\n")
    wait_for(lambda: alive(pattern)[0])
    assert alive(pattern)[1] != supervisor


def test_an_app_that_changed_its_command_line_is_still_alive(supervise):
    """proot-distro and launcher scripts replace themselves with another program."""
    pattern, supervisor, _ = supervise("exec tail -f /dev/null\n")
    children = lambda: subprocess.run(["pgrep", "-P", str(supervisor), "-a"], capture_output=True, text=True).stdout  # noqa: E731
    wait_for(lambda: "tail -f" in children())
    assert alive(pattern)[0]
