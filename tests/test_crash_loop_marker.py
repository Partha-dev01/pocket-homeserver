"""tests/test_crash_loop_marker.py — "crash-looping" must stop being said once it is over.

The supervisor used to remove the marker only when the recovered app exited again,
so an app that recovered and stayed up was shown as crash-looping for ever.
"""
import os
import subprocess
import time
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]


class Service:
    """`demo`, supervised for real. It exits at once until the file `good` exists."""

    def __init__(self, tmp, healthy):
        self.good, self.starts = tmp / "good", tmp / "starts"
        self.alerts, self.state, self.log = tmp / "alerts", tmp / "state", tmp / "logs/demo.log"
        self.marker = self.state / "demo.degraded"
        (tmp / "env").write_text(f"DATA_DIR={tmp}/data\n")
        (tmp / "demo.sh").write_text(f'echo x >> "{self.starts}"\n[ -e "{self.good}" ] || exit 3\nexec sleep 300\n')
        self.script = tmp / "demo.sh"
        self.env = {**os.environ, "POCKET_ENV": str(tmp / "env"), "POCKET_STATE_DIR": str(self.state),
                    "POCKET_LOG_DIR": str(tmp / "logs"), "POCKET_HEALTHY_SECS": str(healthy),
                    "POCKET_RESPAWN_MIN": "1", "POCKET_RESPAWN_MAX": "1", "POCKET_CRASHLOOP_FAILS": "2",
                    "POCKET_ALERT_CMD": f'echo x >> "{self.alerts}"'}

    def lib(self, code):
        return subprocess.run(["bash", "-c", f'. "{REPO_ROOT}/scripts/lib/common.sh"; load_env; {code}'], env=self.env,
                              stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=30)

    def start(self):
        self.lib(f'supervise demo -- bash "{self.script}"')
        wait_for(self.marker.exists)

    def group(self):
        """Command lines in the supervisor's process group."""
        pid = (self.state / "demo.pid").read_text().strip()
        return subprocess.run(["pgrep", "-g", pid, "-a"], capture_output=True, text=True).stdout


def wait_for(ready, seconds=15):
    end = time.monotonic() + seconds
    while time.monotonic() < end:
        if ready():
            return
        time.sleep(0.05)
    pytest.fail("timed out waiting")


@pytest.fixture()
def service(tmp_path):
    made = []

    def make(healthy):
        made.append(Service(tmp_path, healthy))
        made[0].start()
        return made[0]
    yield make
    made[0].lib("unsupervise demo")


def test_marker_clears_while_the_recovered_app_keeps_running(service):
    s = service(healthy=2)
    s.good.touch()
    wait_for(lambda: not s.marker.exists())
    assert "sleep 300" in s.group()                      # it never had to exit first
    assert "RECOVERED" in s.log.read_text()


def test_marker_stays_while_the_app_keeps_failing(service):
    s = service(healthy=2)
    seen = len(s.starts.read_text().split())
    wait_for(lambda: len(s.starts.read_text().split()) >= seen + 3)     # longer than `healthy` in all
    assert s.marker.exists()
    assert "RECOVERED" not in s.log.read_text()
    assert len(s.alerts.read_text().split()) == 1        # and the owner is told once


def test_an_app_that_relapses_is_marked_again(service):
    s = service(healthy=2)
    s.good.touch()
    wait_for(lambda: not s.marker.exists())
    s.good.unlink()
    subprocess.run(["pkill", "-g", (s.state / "demo.pid").read_text().strip(), "-x", "sleep"])
    wait_for(s.marker.exists)
    wait_for(lambda: len(s.alerts.read_text().split()) == 2)


def test_stopping_a_service_ends_its_crash_loop(service):
    s = service(healthy=60)
    s.lib("unsupervise demo")
    assert not s.marker.exists()


def test_the_check_leaves_nothing_behind(service):
    s = service(healthy=60)
    s.good.touch()
    wait_for(lambda: "sleep 300" in s.group() and "sleep 60" in s.group())
    subprocess.run(["pkill", "-g", (s.state / "demo.pid").read_text().strip(), "-xf", "sleep 300"])
    s.good.unlink()
    seen = len(s.starts.read_text().split())
    wait_for(lambda: len(s.starts.read_text().split()) >= seen + 2)
    assert s.group().count("sleep 60") <= 1              # one timer at most, not one per attempt
