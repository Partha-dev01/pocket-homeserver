"""tests/test_restore_fails.py — a full restore that fails or is killed half-way.

The watchdog used to start whatever half of a system was there 15 minutes later.
"""
import shutil
import subprocess
import time

import pytest

from fake_userland import Userland

pytestmark = pytest.mark.skipif(not shutil.which("zstd"), reason="zstd not installed")
CONFIRM = "--confirm=ERASE-AND-RESTORE"


@pytest.fixture()
def box(tmp_path):
    u = Userland(tmp_path)
    write(u.root, "the system from before")
    u.good = tmp_path / "good/debian"
    write(u.good, "from the backup")
    for kind in ("rootfs", "db"):
        (u.data / "backups" / kind).mkdir(parents=True)
    pack(u, "db/db-2026-01-01T00-00Z", u.good / "var/lib/conduwuit", "db")
    assert u.run("start-stack.sh").returncode == 0
    yield u
    u.stop_all()


def write(root, text):
    for name, content in {"opt/conduwuit/conduwuit": "#!/bin/sh\n", "var/lib/conduwuit/db/CURRENT": "MANIFEST-1\n", "etc/marker": text}.items():
        (root / name).parent.mkdir(parents=True, exist_ok=True)
        (root / name).write_text(content)
    (root / "opt/conduwuit/conduwuit").chmod(0o755)


def pack(u, name, folder, member):
    subprocess.run(["tar", "--zstd", "-cf", str(u.data / "backups" / f"{name}.tar.zst"), "-C", str(folder), member], check=True)


def test_a_failed_restore_brings_the_system_from_before_back(box):
    (box.good / "opt/conduwuit/conduwuit").unlink()
    pack(box, "rootfs/rootfs-2026-01-01T00-00Z", box.good.parent, "debian")
    r = box.run("ops/restore.sh", CONFIRM)
    assert r.returncode != 0 and "is back" in r.stderr
    assert (box.root / "etc/marker").read_text() == "the system from before"
    assert [p.name for p in box.root.parent.iterdir()] == ["debian"]
    assert box.running("matrix") and box.running("cloudflared")


def test_a_killed_restore_is_not_started_by_the_watchdog(box):
    pack(box, "rootfs/rootfs-2026-01-01T00-00Z", box.good.parent, "debian")
    real = shutil.which("tar")
    box.stub("tar", f'#!/bin/bash\ncase "$*" in *strip-components*) touch "{box.tmp}/half"; sleep 60 ;; esac\nexec {real} "$@"\n')
    p = subprocess.Popen(["bash", str(box.repo / "scripts/ops/restore.sh"), CONFIRM], env=box.env, stdin=subprocess.DEVNULL,
                         stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    end = time.time() + 30
    while time.time() < end and not (box.tmp / "half").exists():
        time.sleep(0.05)
    p.kill()
    p.wait()
    box.run("watchdog.sh")
    assert not box.running("matrix")
    r = box.run("start-stack.sh")
    assert r.returncode != 0
    command = next(line for line in r.stderr.splitlines() if "from before: " in line).split("from before: ")[1]
    assert subprocess.run(["bash", "-c", command], env=box.env, stdin=subprocess.DEVNULL, capture_output=True).returncode == 0
    assert (box.root / "etc/marker").read_text() == "the system from before"
    assert box.running("matrix")                                   # the command starts it, too


def test_a_restore_that_works_leaves_nothing_in_the_way(box):
    pack(box, "rootfs/rootfs-2026-01-01T00-00Z", box.good.parent, "debian")
    r = box.run("ops/restore.sh", CONFIRM)
    assert r.returncode == 0, r.stderr
    assert (box.root / "etc/marker").read_text() == "from the backup"
    assert box.running("matrix") and not (box.state / "restore-unfinished").exists()


def kill_half_way(box):
    pack(box, "rootfs/rootfs-2026-01-01T00-00Z", box.good.parent, "debian")
    real = shutil.which("tar")
    box.stub("tar", f'#!/bin/bash\ncase "$*" in *strip-components*) mkdir -p "{box.root}/var/lib"; touch "{box.tmp}/half"; sleep 60 ;; esac\nexec {real} "$@"\n')
    p = subprocess.Popen(["bash", str(box.repo / "scripts/ops/restore.sh"), CONFIRM], env=box.env, stdin=subprocess.DEVNULL,
                         stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    end = time.time() + 30
    while time.time() < end and not (box.tmp / "half").exists():
        time.sleep(0.05)
    p.kill()
    p.wait()
    subprocess.run(["pkill", "-KILL", "-f", f"{box.tmp}.*strip-components"])
    box.stub("tar", f'#!/bin/bash\nexec {real} "$@"\n')


def test_after_an_interrupted_restore_the_panel_runs_and_nothing_else(box):
    (box.state / "adminweb.cmd").write_text("sleep\n300\n")
    (box.state / "memos.cmd").write_text("sleep\n300\n")
    kill_half_way(box)
    box.run("watchdog.sh")
    assert box.running("adminweb") and not any(box.running(n) for n in ("matrix", "caddy", "cloudflared", "memos"))
    for refused in (("ops/restart.sh", "matrix"), ("ops/backup-db.sh",), ("ops/backup-all.sh",), ("start-stack.sh", "--restart"),
                    ("ops/restore.sh", "--db-only", CONFIRM)):
        r = box.run(*refused)
        assert r.returncode != 0 and "a restore was interrupted" in r.stderr, refused
    assert box.run("ops/restart.sh", "adminweb").returncode == 0
    box.stub("proot-distro", "#!/bin/sh\nexit 0\n")
    r = box.run("ops/doctor.sh")
    assert "a restore was interrupted" in r.stdout and f"mv {box.root}.broken-" in r.stdout


@pytest.mark.parametrize("works", [True, False], ids=["works", "fails"])
def test_a_second_restore_after_an_interrupted_one(box, works):
    """If it fails too, it goes back to the whole system, not to the half one."""
    kill_half_way(box)
    # Longer ago: the folder's name has the time in it, down to the minute.
    note = box.state / "restore-unfinished"
    (aside,) = box.root.parent.glob("debian.broken-*")
    earlier = aside.rename(aside.with_name("debian.broken-2026-01-01T00-00Z"))
    note.write_text(note.read_text().replace(str(aside), str(earlier)))
    if not works:
        (box.good / "opt/conduwuit/conduwuit").unlink()
        pack(box, "rootfs/rootfs-2026-01-01T00-00Z", box.good.parent, "debian")
    r = box.run("ops/restore.sh", CONFIRM)
    assert (r.returncode == 0) == works, r.stderr
    assert (box.root / "etc/marker").read_text() == ("from the backup" if works else "the system from before")
    others = [p for p in box.root.parent.iterdir() if p != box.root]
    assert [(p / "etc/marker").read_text() for p in others] == (["the system from before"] if works else [])
    assert box.running("matrix") and not (box.state / "restore-unfinished").exists()
