"""tests/test_update_ops.py — ops/update.sh says "updated" only when it is true.

Runs the real update.sh, restart.sh and supervisor against a stand-in installer
for one app, with the supervisor's timings shortened.
"""
import re

import pytest

from fake_userland import REPO_ROOT, Userland

PINS = 'MEMOS_VER="${MEMOS_VER:-1.0.0}"   # keep me\nMEMOS_SHA256="${MEMOS_SHA256:-%s}"\n' % ("a" * 64)
# Installs whatever version it was told to, like the real ones do.
INSTALLER = """#!/usr/bin/env bash
set -euo pipefail
. "$(cd "$(dirname "$0")/.." && pwd)/lib/common.sh"
load_env
echo "installing $MEMOS_VER ${MEMOS_SHA256:0:4}" >> "$FAKE_ROOT/installs"
[ "$MEMOS_VER" != "${BROKEN_INSTALL:-}" ] || die "download failed"
proot-distro login debian -- bash -lc 'mkdir -p /opt/memos; cat > /opt/memos/memos; chmod +x /opt/memos/memos' <<X
#!/bin/sh
echo "memos ${STUCK_AT:-$MEMOS_VER}"
X
supervise memos -- proot-distro login debian -- /opt/memos/memos
"""
FAST = {"POCKET_HEALTHY_SECS": "1", "POCKET_RESPAWN_MIN": "0", "UPDATE_POLL_SECS": "0.2"}
TO = ("--to", "2.0.0", "--sha256", "b" * 64, "--confirm")


@pytest.fixture()
def box(tmp_path):
    u = Userland(tmp_path, PINS, "ENABLE_MEMOS=true\n")
    u.env.update(FAST)
    (u.repo / "scripts/apps/memos.sh").write_text(INSTALLER)
    assert u.run("apps/memos.sh").returncode == 0
    yield u
    u.stop_all()


def installed(u):
    return (u.root / "opt/memos/memos").read_text().split("memos ")[1].split('"')[0]


def pin(u):
    return (u.repo / "config/versions.env").read_text()


def test_the_new_version_is_installed(box):
    r = box.run("ops/update.sh", "memos", *TO)
    assert r.returncode == 0, r.stderr
    assert installed(box) == "2.0.0"
    assert 'MEMOS_VER="${MEMOS_VER:-2.0.0}"   # keep me' in pin(box)
    assert (box.root / "installs").read_text().splitlines()[-1] == "installing 2.0.0 bbbb"
    assert box.running("memos")


def test_a_crash_loop_is_rolled_back(box):
    """The new version starts and exits at once, the old one ran fine."""
    service = f'grep -q "memos 1" "{box.root}/opt/memos/memos" && exec sleep 300; exit 3'
    r = box.run("ops/update.sh", "memos", *TO, FAKE_SERVICE=service)
    assert r.returncode != 0
    assert "updated 'memos'" not in r.stderr
    assert installed(box) == "1.0.0" and "2.0.0" not in pin(box)
    assert box.running("memos") and not (box.state / "memos.degraded").exists()


def test_a_slow_crash_loop_is_rolled_back(box):
    """Each run lasts a while, but never long enough to count as healthy."""
    service = f'grep -q "memos 1" "{box.root}/opt/memos/memos" && exec sleep 300; sleep 1; exit 3'
    r = box.run("ops/update.sh", "memos", *TO, FAKE_SERVICE=service, POCKET_HEALTHY_SECS="4", POCKET_CRASHLOOP_FAILS="3")
    assert r.returncode != 0
    assert installed(box) == "1.0.0"


def test_one_early_exit_is_not_a_crash_loop(box):
    """The first start can lose a race for the port or the database lock."""
    flag = box.tmp / "started-once"
    service = f'grep -q "memos 1" "{box.root}/opt/memos/memos" || [ -e "{flag}" ] || {{ touch "{flag}"; exit 1; }}; exec sleep 300'
    r = box.run("ops/update.sh", "memos", *TO, FAKE_SERVICE=service)
    assert r.returncode == 0, r.stderr
    assert installed(box) == "2.0.0"


def test_an_installer_that_keeps_the_old_version_is_a_failure(box):
    r = box.run("ops/update.sh", "memos", *TO, STUCK_AT="1.0.0")
    assert r.returncode != 0
    assert "still 1.0.0" in r.stderr
    assert "2.0.0" not in pin(box)


def test_a_failed_install_is_rolled_back(box):
    r = box.run("ops/update.sh", "memos", *TO, BROKEN_INSTALL="2.0.0")
    assert r.returncode != 0
    assert installed(box) == "1.0.0" and box.running("memos")


def test_it_says_so_when_the_old_version_does_not_come_back(box):
    r = box.run("ops/update.sh", "memos", *TO, FAKE_SERVICE="exit 3")
    assert r.returncode != 0
    assert "not running" in r.stderr


def test_a_pin_in_the_env_file_would_win(box):
    box.dotenv("ENABLE_MEMOS=true\nMEMOS_VER=1.0.0\n")
    r = box.run("ops/update.sh", "memos", *TO)
    assert r.returncode != 0 and ".env" in r.stderr
    assert "2.0.0" not in pin(box)


def test_an_app_that_is_off_is_not_installed(box):
    box.dotenv("ENABLE_MEMOS=false\n")
    r = box.run("ops/update.sh", "memos", *TO)
    assert r.returncode != 0 and "ENABLE_MEMOS" in r.stderr
    assert "2.0.0" not in pin(box)


def test_nothing_is_updated_during_a_panic(box):
    (box.state / "panic").write_text("hard\n")
    r = box.run("ops/update.sh", "memos", *TO)
    assert r.returncode != 0 and "panic" in r.stderr
    assert installed(box) == "1.0.0" and "2.0.0" not in pin(box)


# Like Forgejo's: the server leaves its supervisor's process group and outlives it, holding
# its port. The step stops it for good, but may fail before it has started the new one.
OWN_SESSION = INSTALLER.replace("supervise memos", """unsupervise memos
pkill -f "$FAKE_ROOT/the-server" || true; rm -f "$FAKE_ROOT/port"
[ "$MEMOS_VER" != "${BROKEN_CONFIG:-}" ] || die "bad config"
supervise memos""")


def test_a_rollback_does_not_restart_what_the_step_has_started(box):
    server = box.root / "the-server"
    server.write_text(f'mkdir "{box.root}/port" || exit 1\ntrap "exit 0" TERM\nwhile :; do sleep 0.2; done\n')
    (box.repo / "scripts/apps/memos.sh").write_text(OWN_SESSION.replace("rm -f", "rm -rf"))
    box.env["FAKE_SERVICE"] = f'exec setsid --wait bash "{server}"'
    assert box.run("apps/memos.sh").returncode == 0
    r = box.run("ops/update.sh", "memos", *TO, BROKEN_CONFIG="2.0.0")
    assert r.returncode != 0 and "1.0.0 is back and running" in r.stderr, r.stderr
    log = (box.logs / "memos.log").read_text()
    assert "exited" not in log                                    # no second server tried to take the port


def test_every_component_matches_the_repo():
    """A typo in the table would only show on a phone, in the middle of an update."""
    update = (REPO_ROOT / "scripts/ops/update.sh").read_text(encoding="utf-8")
    rows = [line.split(None, 8) for line in update.splitlines() if re.match(r"reg [a-z]+ ", line)]
    names = re.findall(r'^([A-Z][A-Z0-9_]*)="\$\{', (REPO_ROOT / "config/versions.env").read_text(encoding="utf-8"), re.M)
    env_example = (REPO_ROOT / ".env.example").read_text(encoding="utf-8")
    problems = []
    for _, name, ver, sha, step, services, _tier, flag, _probe in rows:
        problems += [f"{name}: no {v} in versions.env" for v in (ver, sha) if v != "-" and v not in names]
        script = REPO_ROOT / "scripts" / step
        text = script.read_text(encoding="utf-8") if script.is_file() else ""
        problems += [f"{name}: {step} does not use {v}" for v in (ver, sha) if v != "-" and v not in text]
        if name not in ("cloudflared", "matrix"):                 # start-stack.sh starts these
            problems += [f"{name}: {step} does not start {s}" for s in services.split(",") if s != "-" and f"supervise {s} " not in text]
        if flag != "-" and f"{flag}=" not in env_example:
            problems.append(f"{name}: no {flag} in .env.example")
    assert len(rows) == 24 and problems == []
