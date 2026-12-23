"""tests/test_checks_without_a_pipe.py — a check must not depend on who ends first.

`something | grep -q X` ends at the first match. If `something` still writes, it dies of
the broken pipe, and with `pipefail` that reads as "no match".

- The search for a listener that is open to the network missed it in a long list.
- A running service called "app" was "not running" 2 times in 1500, because the
  supervisor's own script text has that word ("happens"). No real service has such a
  name today; our tests do, and left processes behind.
- The installers of Syncthing and Tailscale did not find the program in their download,
  because it is near the start of the archive. That stopped the whole installation.
"""
import hashlib
import io
import os
import subprocess
import tarfile
from pathlib import Path

import pytest

from fake_userland import Userland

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


@pytest.mark.parametrize("step,env,archive,folder,programs", [
    ("89-install-syncthing", {"ENABLE_SYNCTHING": "true", "SYNCTHING_VER": "9.9.9"}, "syncthing-linux-arm64-v9.9.9.tar.gz",
     "syncthing-linux-arm64-v9.9.9", {"syncthing": "usr/local/bin"}),
    ("90-install-tailscale", {"ENABLE_TAILSCALE": "true", "TS_VER": "9.9.9"}, "tailscale_9.9.9_arm64.tgz",
     "tailscale_9.9.9_arm64", {"tailscaled": "opt/tailscale", "tailscale": "opt/tailscale"}),
], ids=["syncthing", "tailscale"])
def test_a_program_at_the_start_of_a_download_is_found(tmp_path, step, env, archive, folder, programs):
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tar:
        for name in [*programs, *(f"docs/page-{i}" for i in range(3000))]:
            text = f"#!/bin/sh\necho this is {name}; exit 3\n".encode()      # so the step stops right after installing it
            info = tarfile.TarInfo(f"{folder}/{name}")
            info.size = len(text)
            tar.addfile(info, io.BytesIO(text))
    phone = Userland(tmp_path, env="".join(f"{k}={v}\n" for k, v in env.items()))
    (phone.data / "binaries").mkdir()
    (phone.data / "binaries" / archive).write_bytes(buf.getvalue())
    sha = hashlib.sha256(buf.getvalue()).hexdigest()
    r = phone.run(f"steps/{step}.sh", SYNCTHING_SHA256=sha, TS_SHA256=sha)
    assert "does not run inside the userland" in r.stderr, r.stderr
    for name, place in programs.items():
        assert f"this is {name};" in (phone.root / place / name).read_text()
