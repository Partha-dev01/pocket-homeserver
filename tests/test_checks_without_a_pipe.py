"""tests/test_checks_without_a_pipe.py — a check must not depend on who ends first.

`something | grep -q X` ends at the first match. If `something` still writes, it dies of
the broken pipe, and with `pipefail` that reads as "no match".

- The search for a listener that is open to the network missed it in a long list.
- A running service called "app" was "not running" 2 times in 1500, because the
  supervisor's own script text has that word ("happens"). No real service has such a
  name today; our tests do, and left processes behind.
"""
import os
import subprocess
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture()
def lib(tmp_path):
    (tmp_path / "env").write_text(f"DATA_DIR={tmp_path}/data\n")
    env = {**os.environ, "POCKET_ENV": str(tmp_path / "env"), "POCKET_STATE_DIR": str(tmp_path / "state"),
           "POCKET_LOG_DIR": str(tmp_path / "logs"), "LONG": "x" * 120_000}      # longer than a pipe holds

    def run(code):
        return subprocess.run(["bash", "-c", f'. "{REPO_ROOT}/scripts/lib/common.sh"; load_env; {code}'], env=env,
                              stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=30)
    yield run
    subprocess.run(["pkill", "-KILL", "-f", f"{tmp_path}/state"])


def test_a_running_service_is_recognised(lib, tmp_path):
    lib('supervise app -- bash -c "sleep 300; :" "$LONG"')
    before = (tmp_path / "state/app.pid").read_text()
    assert "already running" in lib('supervise app -- bash -c "sleep 300; :" "$LONG"').stderr
    assert (tmp_path / "state/app.pid").read_text() == before
    assert "stopped: app" in lib("unsupervise app").stderr


@pytest.mark.parametrize("address,check", [("0.0.0.0", "wildcard"), ("127.0.0.1", "loopback")])
def test_a_listener_is_found_in_a_long_list(lib, address, check):
    dump = f'LISTEN 0 128 {address}:9110 0.0.0.0:*"$\'\\n\'"$(seq -f "LISTEN 0 128 127.0.0.1:%g 0.0.0.0:*" 10000 15000)'
    assert lib(f'_pocket_port_{check} "{dump}" 9110').returncode == 0
    assert lib(f'_pocket_port_{check} "{dump}" 9111').returncode == 1
