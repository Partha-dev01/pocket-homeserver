"""tests/test_backup_db.py — a copy of the chat database counts only if it is complete.

Up to v1.1.0 a copy that a full card had cut off was reported as good, and the rotation
then deleted an older, good one. The one-way Matrix update relies on this copy.
"""
import hashlib
import os
import shutil
import subprocess
import time

import pytest

from fake_userland import Userland

pytestmark = pytest.mark.skipif(not shutil.which("zstd"), reason="zstd not installed")
OLD = [f"db-2026-01-0{i}T04-00Z.tar.zst" for i in (1, 2, 3)]
CUT_OFF = """#!/bin/bash
{tar} "$@" || exit
for a in "$@"; do case "$a" in *inflight*) [ "$1 $2" = "--zstd -cf" ] || exit 0
  head -c 5000 "$a" > "$a.x"; mv "$a.x" "$a"; {end} ;; esac; done
"""


@pytest.fixture()
def box(tmp_path):
    u = Userland(tmp_path)
    db = u.root / "var/lib/conduwuit/db"
    db.mkdir(parents=True)
    (db / "CURRENT").write_text("MANIFEST-1\n")
    (db / "000001.sst").write_bytes(os.urandom(500_000))
    u.copies = u.data / "backups/db"
    u.copies.mkdir(parents=True)
    for name in OLD:
        (u.copies / name).write_text("good")
    assert u.run("start-stack.sh").returncode == 0
    yield u
    u.stop_all()


def names(u):
    return sorted(p.name for p in u.copies.iterdir())


@pytest.mark.parametrize("end", ['echo "tar: No space left on device" >&2; exit 2', "exit 0"], ids=["full-card", "damaged-card"])
def test_an_incomplete_copy_is_a_failure_and_deletes_nothing(box, end):
    box.stub("tar", CUT_OFF.format(tar=shutil.which("tar"), end=end))
    r = box.run("ops/backup-db.sh")
    assert r.returncode != 0 and "DB backup:" not in r.stderr
    assert names(box) == OLD
    assert box.running("matrix")


def test_a_good_copy_replaces_the_oldest(box):
    r = box.run("ops/backup-db.sh")
    assert r.returncode == 0, r.stderr
    assert OLD[0] not in names(box) and OLD[1:] == [n for n in names(box) if n in OLD]


def test_the_new_copy_is_never_deleted(box):
    """0 may have been meant as "no limit"."""
    box.dotenv("BACKUP_KEEP_DB=0\n")
    assert box.run("ops/backup-db.sh").returncode == 0
    assert [n for n in names(box) if n.endswith(".zst")] and not set(OLD) & set(names(box))


def test_a_failed_encryption_leaves_no_half_file(box):
    """restore.sh and the offsite push prefer the .age file."""
    box.stub("age", '#!/bin/bash\nwhile [ "$1" != -o ]; do shift; done\necho half > "$2"\nexit 1\n')
    box.dotenv("BACKUP_AGE_RECIPIENT=age1example\n")
    r = box.run("ops/backup-db.sh")
    assert r.returncode == 0 and "encryption failed" in r.stderr
    assert not [n for n in names(box) if ".age" in n]


@pytest.mark.parametrize("script, folder, name", [("backup-db.sh", "db", "db"), ("backup-apps.sh", "apps", "memos"), ("backup-all.sh", "rootfs", "rootfs")])
def test_a_backup_that_is_killed_while_it_encrypts_does_not_count(box, script, folder, name):
    """Half an archive under its final name was the newest one: restored first, kept in place
    of a good one, and sent off the phone."""
    copies = box.data / "backups" / folder
    copies.mkdir(exist_ok=True)
    (box.home / ".pocket/memos").mkdir(parents=True)
    (box.home / ".pocket/memos/memos_prod.db").write_text("SQLite format 3\0 notes")
    box.dotenv("BACKUP_AGE_RECIPIENT=age1example\n")
    stub = '#!/bin/bash\nwhile [ "$1" != -o ]; do shift; done\n'
    box.stub("age", stub + 'echo half > "$2"\nkill -KILL 0\n')          # Android ends all of them at once
    r = subprocess.run(["bash", str(box.repo / "scripts/ops" / script)], env=box.env, stdin=subprocess.DEVNULL,
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True, timeout=60)
    assert r.returncode == -9
    assert not [p.name for p in copies.glob("*.age") if p.read_bytes() == b"half\n"]
    box.stub("age", stub + '{ echo age-encryption.org/v1; cat "${3:-/dev/stdin}"; } > "$2"\n')     # the settings come on stdin
    r = box.run(f"ops/{script}")
    assert r.returncode == 0, r.stderr
    newest = box.lib(f'. "$POCKET_ROOT/scripts/lib/backup.sh"; latest_archive "{copies}" {name}-').stdout.strip()
    assert newest.endswith(".age") and box.lib(f'. "$POCKET_ROOT/scripts/lib/backup.sh"; verify_sidecar "{newest}"').returncode == 0
    assert not [p.name for p in copies.iterdir() if p.suffix in (".tmp", ".part")]


@pytest.mark.parametrize("script, folder", [("backup-db.sh", "db"), ("backup-apps.sh", "apps"), ("backup-all.sh", "rootfs"), ("backup-settings.sh", "apps")])
def test_a_backup_that_is_killed_while_it_counts_the_checksum_is_not_called_damaged(box, script, folder):
    """An empty .sha256 beside a complete archive: the restore refused it."""
    copies = box.data / "backups" / folder
    copies.mkdir(exist_ok=True)
    (box.home / ".pocket/memos").mkdir(parents=True)
    (box.home / ".pocket/memos/memos_prod.db").write_text("SQLite format 3\0 notes")
    if script == "backup-settings.sh":
        box.dotenv("BACKUP_AGE_RECIPIENT=age1example\n")
        box.stub("age", '#!/bin/bash\nwhile [ "$1" != -o ]; do shift; done\n{ echo age-encryption.org/v1; cat; } > "$2"\n')
    before = set(copies.iterdir())
    box.stub("sha256sum", "#!/bin/bash\nkill -KILL 0\n")
    r = subprocess.run(["bash", str(box.repo / "scripts/ops" / script)], env=box.env, stdin=subprocess.DEVNULL,
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True, timeout=60)
    assert r.returncode == -9
    os.remove(shutil.which("sha256sum", path=box.env["PATH"]))
    new = [p for p in set(copies.iterdir()) - before if p.name.endswith((".tar.zst", ".tar.zst.age"))]
    assert len(new) == 1 and not (new[0].parent / f"{new[0].name}.sha256").exists()
    (new[0].parent / f"{new[0].name}.sha256").touch()                          # as an older version left it
    r = box.lib(f'. "$POCKET_ROOT/scripts/lib/backup.sh"; verify_sidecar "{new[0]}"')
    assert r.returncode == 0 and "integrity check skipped" in r.stderr


def server(version):
    return f"#!/bin/sh\necho 'continuwuity {version} (abc)'\n"


def install(u, version, **env):
    sha = hashlib.sha256(server(version).encode()).hexdigest()
    u.pins(f'CW_VER="${{CW_VER:-{version}}}"\nCW_SHA256="${{CW_SHA256:-{sha}}}"\n')
    u.stub("curl", '#!/bin/bash\nwhile [ "$1" != -o ]; do shift; done\n' f'cat > "$2" <<"X"\n{server(version)}X\n')
    return u.run("steps/40-install-matrix.sh", **env)


@pytest.mark.parametrize("have", ["1.0.0", None], ids=["old-server", "server-that-does-not-start"])
def test_the_server_is_not_changed_without_a_complete_copy(box, have):
    exe = box.root / "opt/conduwuit/conduwuit"
    exe.parent.mkdir(parents=True, exist_ok=True)
    before = server(have) if have else "#!/bin/sh\nexit 127\n"
    exe.write_text(before)
    exe.chmod(0o755)
    # A copy from the last hour, cut off, as v1.1.0 left them.
    (box.copies / "db-2026-12-01T04-00Z.tar.zst").write_text("half")
    box.stub("tar", CUT_OFF.format(tar=shutil.which("tar"), end="exit 2"))
    r = install(box, "2.0.0")
    assert r.returncode != 0 and "without a way back" in r.stderr
    assert exe.read_text() == before

    box.stub("tar", f'#!/bin/bash\nexec {shutil.which("tar")} "$@"\n')
    old = (box.state / "matrix.pid").read_text()
    r = install(box, "2.0.0")
    assert r.returncode == 0, r.stderr
    assert exe.read_text() == server("2.0.0")
    assert box.running("matrix") and (box.state / "matrix.pid").read_text() != old      # it runs the new one


def test_a_second_run_does_not_restart_the_chat(box):
    assert install(box, "2.0.0").returncode == 0
    pid = (box.state / "matrix.pid").read_text()
    assert install(box, "2.0.0").returncode == 0
    assert (box.state / "matrix.pid").read_text() == pid


@pytest.mark.parametrize("folder,script", [(".", "scripts/ops/backup-db.sh"), ("scripts/ops", "backup-db.sh")])
def test_nothing_starts_the_chat_server_during_the_copy(box, folder, script):
    """The watchdog did when the backup had been started from inside scripts/ops."""
    begun, go = box.tmp / "begun", box.tmp / "go"
    box.stub("tar", f'#!/bin/bash\ncase "$*" in *inflight*) touch "{begun}"; while [ ! -e "{go}" ]; do sleep 0.05; done ;; esac\nexec {shutil.which("tar")} "$@"\n')
    p = subprocess.Popen(["bash", script], cwd=box.repo / folder, env=box.env, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    while not begun.exists():
        assert p.poll() is None
        time.sleep(0.05)
    box.run("watchdog.sh")
    during = box.running("matrix")
    go.touch()
    assert p.wait(timeout=60) == 0
    assert not during and box.running("matrix")


def test_a_number_that_belongs_to_somebody_else_now_holds_nothing(box):
    """Android gives a PID away again. This one began at another time."""
    held = lambda: box.lib("is_held memos").returncode == 0
    assert box.lib("hold_service memos; is_held memos").returncode == 0
    assert not held(), "the script has ended"
    (box.state / "memos.held").write_text(f"{os.getpid()} 1\n")
    assert not held()
