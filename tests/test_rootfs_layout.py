"""tests/test_rootfs_layout.py — both proot-distro storage layouts.

proot-distro 5 moved the Debian rootfs from installed-rootfs/debian to
containers/debian/rootfs. The path is resolved by debian_rootfs (bash) and by
_debian_rootfs (panel + MCP server); a full backup taken on one layout has to
restore onto the other.
"""
import ast
import os
import subprocess
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
V5 = "var/lib/proot-distro/containers/debian/rootfs"
LEGACY = "var/lib/proot-distro/installed-rootfs/debian"


def bash_rootfs(prefix):
    out = subprocess.run(
        ["bash", "-c", '. "$1/scripts/lib/common.sh"; debian_rootfs', "_", str(REPO_ROOT)],
        env={**os.environ, "PREFIX": str(prefix)}, capture_output=True, text=True, check=True)
    return out.stdout.strip()


def python_rootfs(source, prefix):
    """Run just the _debian_rootfs function from a module we cannot import bare."""
    tree = ast.parse((REPO_ROOT / source).read_text(encoding="utf-8"))
    fn = next(n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name == "_debian_rootfs")
    ns = {"os": os, "_env": lambda name, default="": str(prefix)}
    exec(compile(ast.Module([fn], []), source, "exec"), ns)
    return ns["_debian_rootfs"]()


@pytest.mark.parametrize("existing,expected", [
    ([LEGACY], LEGACY),
    ([V5], V5),
    ([LEGACY, V5], V5),
    ([], LEGACY),
    (["var/lib/proot-distro/containers"], V5),
])
def test_all_three_resolvers_agree(tmp_path, existing, expected):
    for d in existing:
        (tmp_path / d).mkdir(parents=True)
    want = str(tmp_path / expected)
    assert bash_rootfs(tmp_path) == want
    assert python_rootfs("admin/app.py", tmp_path) == want
    assert python_rootfs("scripts/mcp/pocket-mcp.py", tmp_path) == want


@pytest.mark.parametrize("src,dst", [(V5, V5), (LEGACY, V5), (V5, LEGACY)],
                         ids=["src0-v5-v5", "src1-old-v5", "src2-v5-old"])
def test_full_backup_restores_across_layouts(tmp_path, src, dst):
    """Real backup-all.sh + restore.sh, with start-stack.sh stubbed out."""
    if subprocess.run(["bash", "-c", "command -v zstd"], capture_output=True).returncode:
        pytest.skip("zstd not installed")
    repo = tmp_path / "repo"
    (repo / "config").mkdir(parents=True)
    subprocess.run(["cp", "-r", str(REPO_ROOT / "scripts"), str(repo / "scripts")], check=True)
    (repo / "scripts" / "start-stack.sh").write_text("exit 0\n")
    old, new = tmp_path / "old", tmp_path / "new"
    root = old / src
    (root / "opt/conduwuit").mkdir(parents=True)
    (root / "var/lib/conduwuit/db").mkdir(parents=True)
    exe = root / "opt/conduwuit/conduwuit"
    exe.write_text("#!/bin/sh\n")
    exe.chmod(0o755)
    (root / "var/lib/conduwuit/db/CURRENT").write_text("MANIFEST-000001\n")
    os.link(exe, root / "opt/conduwuit/hardlink")
    (root / "opt/link").symlink_to("rootfs/target")   # must survive the rename untouched
    (new / dst).mkdir(parents=True)
    (new / dst / "stale").write_text("old install\n")
    data = tmp_path / "data"
    envf = tmp_path / "env"
    envf.write_text(f"DATA_DIR={data}\nBACKUP_DIR={data}/backups\n")
    env = {**os.environ, "POCKET_ENV": str(envf), "POCKET_STATE_DIR": str(tmp_path / "state"),
           "POCKET_LOG_DIR": str(tmp_path / "logs")}

    def run(prefix, script, *args):
        return subprocess.run(["bash", str(repo / "scripts/ops" / script), *args],
                              env={**env, "PREFIX": str(prefix)}, stdin=subprocess.DEVNULL,
                              capture_output=True, text=True, timeout=60)

    r = run(old, "backup-all.sh")
    assert r.returncode == 0, r.stderr
    (data / "backups/db").mkdir(parents=True)
    subprocess.run(["tar", "--zstd", "-cf", str(data / "backups/db/db-2026-01-01T00-00Z.tar.zst"),
                    "-C", str(root / "var/lib/conduwuit"), "db"], check=True)
    r = run(new, "restore.sh", "--confirm=ERASE-AND-RESTORE")
    assert r.returncode == 0, r.stderr
    got = new / dst
    assert os.access(got / "opt/conduwuit/conduwuit", os.X_OK)
    assert (got / "opt/conduwuit/hardlink").stat().st_ino == (got / "opt/conduwuit/conduwuit").stat().st_ino
    assert os.readlink(got / "opt/link") == "rootfs/target"
    assert not (got / "stale").exists()
    aside = list(got.parent.glob(got.name + ".broken-*"))
    assert len(aside) == 1 and (aside[0] / "stale").exists()
