"""tests/test_backup_all.py — the full backup works while the stack runs.

proot keeps an empty file or folder with mode 000 at each of its mount points while a
session runs, and a killed session leaves them behind. tar can't open them, so the full
backup always failed on a running server. Other unreadable files must still fail it.
"""
import os
import shutil
import subprocess
import time
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
ROOTFS = "var/lib/proot-distro/containers/debian/rootfs"
FOLDERS = ("storage", "system", "data/data/com.termux/files/usr", "opt/app/data")

pytestmark = [pytest.mark.skipif(not shutil.which("zstd"), reason="zstd not installed"),
              pytest.mark.skipif(os.geteuid() == 0, reason="root can read everything")]


class Phone:
    def __init__(self, tmp):
        self.tmp, self.root = tmp, tmp / "prefix" / ROOTFS
        self.repo, self.data = tmp / "repo", tmp / "data"
        (self.repo / "config").mkdir(parents=True)
        shutil.copytree(REPO_ROOT / "scripts", self.repo / "scripts")
        (self.repo / "scripts/start-stack.sh").write_text("exit 0\n")
        for name, text in {"opt/conduwuit/conduwuit": "#!/bin/sh\n", "var/lib/conduwuit/db/CURRENT": "MANIFEST-000001\n",
                           "opt/app/program": "app\n", "etc/caddy/Caddyfile": "# caddy\n"}.items():
            self.write(name, text)
        (self.root / "opt/conduwuit/conduwuit").chmod(0o755)
        (tmp / "env").write_text(f"DATA_DIR={self.data}\n")
        keep = {k: v for k, v in os.environ.items() if not k.startswith(("POCKET_", "BACKUP_"))}
        self.env = {**keep, "PREFIX": str(tmp / "prefix"), "POCKET_ENV": str(tmp / "env"),
                    "POCKET_STATE_DIR": str(tmp / "state"), "POCKET_LOG_DIR": str(tmp / "logs")}

    def write(self, name, text):
        path = self.root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)
        return path

    def session(self):
        """What proot leaves at its mount points."""
        self.write("etc/ld.so.preload", "").chmod(0)
        for name in FOLDERS:
            (self.root / name).mkdir(parents=True)
            (self.root / name).chmod(0)

    def ops(self, script, *args):
        return subprocess.run(["bash", str(self.repo / "scripts/ops" / script), *args], env=self.env,
                              stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=60)

    def archives(self):
        return sorted((self.data / "backups/rootfs").glob("*"))

    def members(self):
        (arc,) = (self.data / "backups/rootfs").glob("*.tar.zst")
        out = subprocess.run(["tar", "--zstd", "-tf", str(arc)], capture_output=True, text=True, check=True).stdout
        return {m.rstrip("/").removeprefix("debian").lstrip("/") for m in out.splitlines()} - {""}

    def tree(self):
        out = subprocess.run(["find", ".", "-mindepth", "1", "-printf", "%P\\n"], cwd=self.root, capture_output=True, text=True)
        return set(out.stdout.splitlines())


@pytest.fixture()
def phone(tmp_path):
    yield Phone(tmp_path)
    subprocess.run(["chmod", "-R", "u+rwX", str(tmp_path)])       # so that pytest can delete it


def test_a_backup_of_a_running_system_can_be_restored(phone):
    phone.session()
    r = phone.ops("backup-all.sh")
    assert r.returncode == 0, r.stderr
    assert phone.members() == phone.tree() - {"etc/ld.so.preload", *FOLDERS}       # everything else is in it
    assert [(phone.root / n).stat().st_mode & 0o777 for n in ("etc/ld.so.preload", *FOLDERS)] == [0] * 5   # as proot left them

    (phone.data / "backups/db").mkdir()
    subprocess.run(["tar", "--zstd", "-cf", str(phone.data / "backups/db/db-2026-01-01T00-00Z.tar.zst"),
                    "-C", str(phone.root / "var/lib/conduwuit"), "db"], check=True)
    (phone.root / "opt/app/program").write_text("damaged\n")
    r = phone.ops("restore.sh", "--confirm=ERASE-AND-RESTORE")
    assert r.returncode == 0, r.stderr
    assert (phone.root / "opt/app/program").read_text() == "app\n"
    phone.write("etc/ld.so.preload", "").chmod(0)                 # the next session can make its mount points again
    (phone.root / "opt/app/data").mkdir()


def unreadable_file(p):
    p.write("etc/app/config", "real\n").chmod(0)


def unreadable_folder(p):
    p.write("etc/app/config", "real\n")
    (p.root / "etc/app").chmod(0)


def private_file(p):
    p.write("etc/app/empty", "").chmod(0o200)                     # not the mode of a mount point


def odd_name(p):
    p.write("etc/caf\u00e9 \\303", "real\n").chmod(0)


def line_break(p):
    p.write("etc/a\ntar: rootfs/etc/ld.so.preload", "real\n").chmod(0)


@pytest.mark.parametrize("damage", [unreadable_file, unreadable_folder, private_file, odd_name, line_break])
def test_a_real_file_that_cannot_be_read_fails_the_backup(phone, damage):
    phone.session()
    damage(phone)
    r = phone.ops("backup-all.sh")
    assert r.returncode != 0
    assert "etc/" in r.stderr and "can't be read" in r.stderr
    assert phone.archives() == []


def test_files_that_change_during_the_copy_are_normal(phone):
    phone.session()
    log = phone.root / "var/log/app.log"
    log.parent.mkdir()
    log.write_bytes(os.urandom(30_000_000))
    app = subprocess.Popen(["bash", "-c", 'while :; do echo line >> "$1"; done', "_", str(log)])
    try:
        time.sleep(0.2)
        r = phone.ops("backup-all.sh")
    finally:
        app.kill()
        app.wait()
    assert "changed as we read it" in r.stderr                    # tar's exit code is 1 then
    assert r.returncode == 0, r.stderr
    assert "var/log/app.log" in phone.members()


def test_an_archive_that_cannot_be_written_fails_the_backup(phone):
    fake = phone.tmp / "bin"
    fake.mkdir()
    (fake / "zstd").write_text("#!/bin/sh\nhead -c 100 >/dev/null; echo 'No space left on device' >&2; exit 1\n")
    (fake / "zstd").chmod(0o755)
    phone.env["PATH"] = f"{fake}:{os.environ['PATH']}"
    r = phone.ops("backup-all.sh")
    assert r.returncode != 0 and "No space left" in r.stderr
    assert phone.archives() == []
