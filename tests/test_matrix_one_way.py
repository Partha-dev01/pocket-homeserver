"""tests/test_matrix_one_way.py — a Matrix update that fails, and the way back.

A new server converts the database on its first start and the old one can't open it
afterwards. The real update.sh, step 40, backup-db.sh and restore.sh run here; the
server is a stand-in that marks the database it has opened.
"""
import hashlib
import shutil
import subprocess

import pytest

from fake_userland import Userland

pytestmark = pytest.mark.skipif(not shutil.which("zstd"), reason="zstd not installed")


def server(version):
    return f"#!/bin/sh\necho 'continuwuity {version} (abc)'\n"


def sha(version):
    return hashlib.sha256(server(version).encode()).hexdigest()


@pytest.fixture()
def box(tmp_path):
    u = Userland(tmp_path, f'CW_VER="${{CW_VER:-1.0.0}}"\nCW_SHA256="${{CW_SHA256:-{sha("1.0.0")}}}"\n')
    u.db = u.root / "var/lib/conduwuit/db"
    u.db.mkdir(parents=True)
    (u.db / "CURRENT").write_text("MANIFEST-1\n")
    (u.db / "format").write_text("1.0.0")
    u.broken = tmp_path / "new-server-is-broken"
    # The download, by the version in its address.
    u.stub("curl", '#!/bin/bash\nfor v in 1.0.0 2.0.0; do case "$*" in *"/v$v/"*) want=$v ;; esac; done\n'
           'while [ "$1" != -o ]; do shift; done\nprintf "#!/bin/sh\\necho \'continuwuity %s (abc)\'\\n" "$want" > "$2"\n')
    u.env.update(POCKET_HEALTHY_SECS="1", POCKET_RESPAWN_MIN="0", UPDATE_POLL_SECS="0.2", FAKE_SERVICE=f"""
        case "$FAKE_CMD" in *conduwuit*)
          v="$(bash {u.root}/opt/conduwuit/conduwuit | cut -d' ' -f2)"
          [ "$v" = 1.0.0 ] && ! grep -q 1.0.0 {u.db}/format && {{ echo "database is newer"; exit 1; }}
          echo "$v" > {u.db}/format
          [ "$v" = 2.0.0 ] && [ -e {u.broken} ] && exit 1 ;;
        esac; exec sleep 300""")
    assert u.run("steps/40-install-matrix.sh").returncode == 0
    r = u.run("start-stack.sh")
    assert r.returncode == 0, r.stderr
    yield u
    u.stop_all()


def update(u):
    return u.run("ops/update.sh", "matrix", "--to", "2.0.0", "--sha256", sha("2.0.0"), "--confirm")


def copies(u):
    return sorted((u.data / "backups/db").glob("db-*.tar.zst"))


def test_the_preview_says_that_there_is_no_simple_way_back(box):
    r = box.run("ops/update.sh", "matrix")
    assert r.returncode == 0 and "ONE-WAY" in r.stderr and copies(box) == []


def test_an_update_makes_one_copy_of_the_database(box):
    r = update(box)
    assert r.returncode == 0, r.stderr
    assert "one-way" in r.stderr and box.running("matrix")
    assert (box.db / "format").read_text() == "2.0.0\n"
    assert len(copies(box)) == 1
    assert subprocess.run(["tar", "--zstd", "-xOf", str(copies(box)[0]), "db/format"], capture_output=True, text=True).stdout.strip() == "1.0.0"


def test_a_failed_update_names_the_command_that_brings_matrix_back(box):
    box.broken.touch()
    other = box.root / "opt/other-app"                              # the rest of the userland is not touched
    other.write_text("installed last week")
    r = update(box)
    assert r.returncode != 0 and "1.0.0 is not running" in r.stderr and "is back and running" not in r.stderr
    assert len(copies(box)) == 1
    command = next(line for line in r.stderr.splitlines() if "restore.sh --db-only" in line).split("]", 1)[-1].strip()
    assert str(copies(box)[0]) in command
    back = subprocess.run(["bash", "-c", command], cwd=box.repo, env=box.env, capture_output=True, text=True, timeout=60)
    assert back.returncode == 0, back.stderr
    assert box.lib("sleep 0.5; is_degraded matrix || _supervisor_alive $POCKET_STATE_DIR/matrix.pid matrix").returncode == 0
    assert (box.db / "format").read_text().strip() == "1.0.0"
    aside = list(box.db.parent.glob("db.before-restore-*"))
    assert len(aside) == 1 and (aside[0] / "format").read_text() == "2.0.0\n"
    assert other.read_text() == "installed last week"


def test_a_failed_download_leaves_the_old_server_running(box):
    r = box.run("ops/update.sh", "matrix", "--to", "2.0.0", "--sha256", "0" * 64, "--confirm")
    assert r.returncode != 0 and "1.0.0 is back and running" in r.stderr
    assert (box.db / "format").read_text().strip() == "1.0.0"


def test_restoring_only_the_database(box):
    assert box.run("ops/backup-db.sh").returncode == 0
    box.lib("unsupervise matrix")
    box.env["FAKE_SERVICE"] = "exec sleep 300"
    (box.db / "format").write_text("1.0.0 later")
    r = box.run("ops/restore.sh", "--db-only")
    assert r.returncode == 0 and "DRY RUN" in r.stderr and (box.db / "format").read_text() == "1.0.0 later"
    bad = box.data / "bad.tar.zst"
    subprocess.run(["tar", "--zstd", "-cf", str(bad), "-C", str(box.tmp), "bin"], check=True)
    r = box.run("ops/restore.sh", "--db-only", f"--db={bad}", "--confirm=ERASE-AND-RESTORE")
    assert r.returncode != 0 and (box.db / "format").read_text() == "1.0.0 later"        # put back as it was
    assert (box.db / "CURRENT").exists() and "restart issued" in r.stderr
    r = box.run("ops/restore.sh", "--db-onyl", "--confirm=ERASE-AND-RESTORE")             # would erase everything
    assert r.returncode != 0 and "unknown arg" in r.stderr
