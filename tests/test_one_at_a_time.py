"""tests/test_one_at_a_time.py — scripts that run at the same moment, or were killed.

The boot launcher, the watchdog, the panel and a backup all start services. Up to v1.1.0
two of them could start the same service twice, a panic pressed during a start was
forgotten, and a backup that Android killed blocked every later one.
"""
import os
import shutil
import subprocess
import time

import pytest

from fake_userland import Userland

needs_zstd = pytest.mark.skipif(not shutil.which("zstd"), reason="zstd not installed")
APPS = ("memos", "vikunja", "dufs")


@pytest.fixture()
def box(tmp_path):
    u = Userland(tmp_path)
    yield u
    u.stop_all()


def begin(u, *args):
    return subprocess.Popen(["bash", str(u.repo / "scripts/start-stack.sh"), *args], env=u.env, stdin=subprocess.DEVNULL,
                            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


def supervisors(u, name):
    out = subprocess.run(["pgrep", "-af", f"_sv {name} "], capture_output=True, text=True).stdout
    return sum(str(u.state) in line for line in out.splitlines())


def test_two_starts_at_once_start_everything_once(box):
    for app in APPS:
        (box.state / f"{app}.cmd").write_text("sleep\n300\n")
    names = ("matrix", "caddy", "cloudflared", *APPS)
    for p in [begin(box, "--auto") for _ in range(3)]:
        p.wait(60)
    assert {n: supervisors(box, n) for n in names} == dict.fromkeys(names, 1)
    assert box.run("ops/panic-hard.sh").returncode == 0
    assert {n: supervisors(box, n) for n in names} == dict.fromkeys(names, 0)


def slow(u, words, seconds):
    """The one-off command with these words takes a while, as on a phone."""
    old = (u.bin / "proot-distro").read_text()
    u.stub("proot-distro", old.replace("#!/bin/bash\n", f'#!/bin/bash\ncase "$*" in {words}) touch "$FAKE_ROOT/slow"; sleep {seconds} ;; esac\n', 1))


def wait_for(path):
    end = time.time() + 20
    while time.time() < end and not path.exists():
        time.sleep(0.05)
    assert path.exists()


@pytest.mark.parametrize("args", [("--auto",), ()], ids=["watchdog", "by-hand"])
def test_a_panic_during_a_start_holds(box, args):
    slow(box, "*LAUNCH*", 2)                                      # staging the tunnel's token
    p = begin(box, *args)
    wait_for(box.root / "slow")
    assert box.run("ops/panic-soft.sh").returncode == 0
    assert p.wait(60) == 0
    assert box.running("caddy") and not box.running("cloudflared")
    assert supervisors(box, "cloudflared") == 0
    assert box.lib("panic_mode").stdout.strip() == "soft"


def test_a_panic_during_a_restart_holds(box):
    """The old program takes its time to stop, and the panic comes in between."""
    (box.state / "memos.cmd").write_text("bash\n-c\ntrap '' TERM; while :; do sleep 0.2; done\n")
    assert box.run("start-stack.sh").returncode == 0
    p = subprocess.Popen(["bash", str(box.repo / "scripts/ops/restart.sh"), "memos"], env={**box.env, "POCKET_STOP_SECS": "3"},
                         stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    end = time.time() + 10
    while time.time() < end and (box.state / "memos.pid").exists():
        time.sleep(0.05)
    assert box.run("ops/panic-hard.sh").returncode == 0
    assert p.wait(30) != 0
    assert supervisors(box, "memos") == 0


# ── Locks ────────────────────────────────────────────────────────────────────
def lock(u, code):
    return u.lib(f"{code}; echo rc=$?").stdout.strip()


def test_a_lock_is_respected_while_its_script_runs(box):
    p = subprocess.Popen(["bash", "-c", f'. "{box.repo}/scripts/lib/common.sh"; load_env; take_lock job && sleep 30', "ops/job.sh"], env=box.env)
    try:
        wait_for(box.state / "job.lock")
        time.sleep(0.2)
        assert lock(box, "take_lock job") == "rc=1"
    finally:
        p.kill()
        p.wait()
    assert (box.state / "job.lock").exists()                      # killed, so it could not clean up
    assert lock(box, "take_lock job") == "rc=0"
    assert [f.name for f in box.state.iterdir() if "job" in f.name] == ["job.lock"]


def test_a_reused_pid_does_not_hold_a_lock(box):
    (box.state / "job.lock").write_text(f"{os.getpid()} backup-db.sh\n")    # alive, but it is pytest
    assert lock(box, "take_lock job") == "rc=0"


def test_a_lock_from_the_old_version(box):
    """It has no PID. A backup of v1.1.0 may still be running while the phone is updated."""
    old = box.state / "job.lock"
    old.touch()
    assert lock(box, "take_lock job") == "rc=1"
    os.utime(old, (time.time() - 7 * 3600,) * 2)
    assert lock(box, "take_lock job") == "rc=0"


@needs_zstd
@pytest.mark.parametrize("script,made", [("backup-db.sh", "db"), ("backup-all.sh", "rootfs"), ("backup-apps.sh", "apps")])
def test_a_killed_backup_does_not_stop_the_next_one(box, script, made):
    (box.root / "var/lib/conduwuit/db").mkdir(parents=True)
    (box.root / "var/lib/conduwuit/db/CURRENT").write_text("MANIFEST-1\n")
    (box.home / ".pocket/memos").mkdir(parents=True)
    (box.home / ".pocket/memos/memos.db").write_text("notes")
    gone = subprocess.Popen(["true"])
    gone.wait()
    (box.state / ".backup.lock").write_text(f"{gone.pid} {script}\n")
    folder = box.data / "backups" / made
    folder.mkdir(parents=True)
    half = folder / {"db": "db-inflight.tar.zst.part", "rootfs": "rootfs-2026-01-01T00-00Z.tar.zst.tmp",
                     "apps": "memos-2026-01-01T00-00Z.tar.zst.tmp"}[made]
    half.write_text("half")
    r = box.run(f"ops/{script}")
    assert r.returncode == 0, r.stderr
    assert len(list(folder.glob("*.tar.zst"))) == 1 and not half.exists()
    assert not (box.state / ".backup.lock").exists()


# ── A full card ──────────────────────────────────────────────────────────────
FULL_CARD = r"""
mount -t tmpfs -o size=256k tmpfs "$CARD" || exit 77
mkdir -p "$CARD/state" "$CARD/logs"
printf 'sleep\n300\n' > "$CARD/state/memos.cmd"
export POCKET_STATE_DIR="$CARD/state" POCKET_LOG_DIR="$CARD/logs"
"""


def on_a_full_card(u, code):
    card = u.tmp / "card"
    card.mkdir()
    r = subprocess.run(["unshare", "-rm", "bash", "-c", FULL_CARD + code, "_", str(u.repo / "scripts")], env={**u.env, "CARD": str(card)},
                       stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=90)
    subprocess.run(["pkill", "-KILL", "-f", str(u.tmp)])
    if r.returncode == 77 or "unshare" in r.stderr:
        pytest.skip("no user namespaces here")
    return r


def test_a_full_card_starts_nothing_that_could_not_be_stopped(box):
    """Without a pidfile, every tick of the watchdog started everything once more."""
    r = on_a_full_card(box, """
        cat /dev/zero > "$CARD/filler" 2>/dev/null
        for _ in 1 2; do bash "$1/start-stack.sh" --auto; done
        echo "supervisors=$(pgrep -fc "_sv [a-z]* $CARD")" """)
    assert "supervisors=0" in r.stdout, r.stdout + r.stderr
    assert "the card is full" in r.stderr


def test_a_panic_on_a_full_card_is_recorded(box):
    r = on_a_full_card(box, """
        bash "$1/start-stack.sh" --auto >/dev/null 2>&1
        cat /dev/zero > "$CARD/filler" 2>/dev/null
        bash "$1/ops/panic-hard.sh" 2>&1
        echo "panic=$(cat "$CARD/state/panic") supervisors=$(pgrep -fc "_sv [a-z]* $CARD")" """)
    assert "panic=hard supervisors=0" in r.stdout, r.stdout + r.stderr
    assert "could not record" not in r.stdout


def test_an_empty_panic_file_keeps_the_tunnel_off(box):
    (box.state / "panic").touch()
    assert box.run("start-stack.sh", "--auto").returncode == 0
    assert box.running("caddy") and not box.running("cloudflared")
