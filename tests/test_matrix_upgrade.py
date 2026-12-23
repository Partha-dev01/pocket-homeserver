"""A new Matrix server migrates its database one way, so step 40 copies the database before it changes the server."""
import hashlib
import os
import pathlib
import shutil
import subprocess

import pytest

REPO = pathlib.Path(__file__).resolve().parents[1]


def script(path, body):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("#!/bin/bash\n" + body)
    path.chmod(0o755)


@pytest.fixture
def phone(tmp_path):
    root, deb, data = tmp_path / "repo", tmp_path / "debian", tmp_path / "data"
    for d in ("scripts/lib", "scripts/steps"):
        shutil.copytree(REPO / d, root / d)
    (root / "config/rendered").mkdir(parents=True)
    (root / "config/rendered/conduwuit.toml").write_text("[global]\n")
    script(root / "scripts/ops/backup-db.sh", 'echo copied >> "$COPIES"; exit "${COPY_RC:-0}"\n')
    # The userland is a folder: absolute paths in the command are moved into it.
    script(tmp_path / "bin/proot-distro",
           'while [ "$1" != -- ]; do shift; done; shift 3\n'
           f'exec bash -c "$(sed "s#/opt/#{deb}/opt/#g; s#/var/lib/#{deb}/var/lib/#g; s#/etc/#{deb}/etc/#g" <<<"$1")"\n')
    new = tmp_path / "new-server"
    script(new, 'echo "continuwuity 26.11.1 (abc)"\n')
    env = {**os.environ, "PATH": f"{tmp_path}/bin:{os.environ['PATH']}", "HOME": str(tmp_path), "COPIES": str(tmp_path / "copies")}
    (root / ".env").write_text(
        f"DOMAIN=example.org\nDATA_DIR={data}\nBACKUP_DIR={data}/backups\nCW_VER=26.11.1\nCW_URL=file://{new}\n"
        f"CW_SHA256={hashlib.sha256(new.read_bytes()).hexdigest()}\n")

    class Phone:
        installed = deb / "opt/conduwuit/conduwuit"
        backups = data / "backups/db"

        def has_server(self, version):
            script(self.installed, f'echo "continuwuity {version} (abc)"\n')

        def has(self, version):
            self.has_server(version)
            (deb / "var/lib/conduwuit/db").mkdir(parents=True)
            (deb / "var/lib/conduwuit/db/CURRENT").write_text("x")

        def step(self, **extra):
            r = subprocess.run(["bash", str(root / "scripts/steps/40-install-matrix.sh")], env={**env, **extra}, capture_output=True, text=True)
            copies = tmp_path / "copies"
            return r, len(copies.read_text().split()) if copies.exists() else 0

    return Phone()


@pytest.mark.parametrize("before, copies", [(None, 0), ("0.5.9", 1), ("26.11.1", 0)])
def test_database_is_copied_only_when_its_server_changes(phone, before, copies):
    if before:
        phone.has(before)
    r, made = phone.step()
    assert r.returncode == 0, r.stderr
    assert made == copies
    assert "26.11.1" in phone.installed.read_text()


def test_server_stays_when_the_copy_fails(phone):
    phone.has("0.5.9")
    r, _ = phone.step(COPY_RC="1")
    assert r.returncode != 0
    assert "0.5.9" in phone.installed.read_text()


def test_only_the_copy_that_update_sh_has_just_made_is_enough(phone):
    """Any other recent file may be one that v1.1.0 cut off."""
    phone.has("0.5.9")
    phone.backups.mkdir(parents=True)
    copy = phone.backups / "db-2026-01-01T00-00Z.tar.zst"
    copy.write_text("x")
    r, made = phone.step(POCKET_DB_COPY=str(copy))
    assert r.returncode == 0 and made == 0
    phone.has_server("0.5.9")
    r, made = phone.step()
    assert r.returncode == 0 and made == 1
