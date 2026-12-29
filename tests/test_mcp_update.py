"""tests/test_mcp_update.py — the MCP server updates an app only to the version this release is
made for, only with a backup, and only if there is a way back. The real update.sh runs."""
import json
import re
import shutil
import subprocess

import pytest

pytest.importorskip("mcp")
from test_mcp import REPO_ROOT, mcpmod as M  # noqa: E402
from test_mcp_work import box, ended, script  # noqa: E402,F401
from test_update_ops import PINS  # noqa: E402


def git(u, *args):
    subprocess.run(["git", "-C", str(u.repo), "-c", "user.name=x", "-c", "user.email=x@example.org", *args],
                   check=True, capture_output=True)


@pytest.fixture()
def release(box):
    """memos 1.0.0 is installed, and `git pull` brought a release that is made for 2.0.0."""
    if not shutil.which("zstd"):
        pytest.skip("needs zstd")
    git(box, "init", "-q")
    git(box, "add", "config")
    git(box, "commit", "-qm", "old")
    assert box.run("apps/memos.sh").returncode == 0
    box.pins(PINS.replace("1.0.0", "2.0.0").replace("a" * 64, "b" * 64))
    git(box, "commit", "-qam", "new")
    return box


def pins(u):
    return (u.repo / "config/versions.env").read_text()


def memos(u):
    return re.search(r"memos ([\d.]+)", (u.root / "opt/memos/memos").read_text())[1]


def test_an_update_is_offered_and_done(release):
    row = json.loads(M.pocket_updates())["updates"]
    assert row == [{"app": "memos", "installed": "1.0.0", "new": "2.0.0", "how": "pocket_update_app('memos')"}]
    (release.home / ".pocket/memos").mkdir(parents=True)
    (release.home / ".pocket/memos/memos_prod.db").write_text("SQLite format 3\0a note")
    M.pocket_update_app("memos")
    work, text = ended()
    assert work["state"] == "done", text
    assert work["what"] == "the update of memos from 1.0.0 to 2.0.0" and memos(release) == "2.0.0"
    assert list(release.backups.glob("apps/memos-*.tar.zst")), "its data is copied first"
    assert (release.root / "installs").read_text().splitlines()[-1] == "installing 2.0.0 bbbb"
    assert "2.0.0" in pins(release) and release.running("memos")
    assert json.loads(M.pocket_updates())["updates"] == []
    assert not list(release.state.glob("versions*")) and not (release.state / ".update.lock").exists()


def test_an_update_that_fails_goes_back_and_is_not_tried_again(release, monkeypatch):
    before = pins(release)
    monkeypatch.setenv("FAKE_SERVICE", f'grep -q "memos 1" "{release.root}/opt/memos/memos" && exec sleep 300; exit 3')
    M.pocket_update_app("memos")
    work, text = ended()
    assert work["state"] == "failed", text
    assert memos(release) == "1.0.0" and release.running("memos")
    assert (release.root / "installs").read_text().splitlines()[-1] == "installing 1.0.0 aaaa", "with the old checksum"
    assert pins(release) == before, "git pull must not find a changed file"
    assert "failed before" in json.loads(M.pocket_updates())["updates"][0]["how"]
    M.pocket_update_app("memos")
    assert "failed before" in ended()[1] and memos(release) == "1.0.0"


def test_without_a_backup_nothing_is_changed(release):
    (release.home / ".pocket/memos").mkdir(parents=True)
    (release.home / ".pocket/memos/memos_prod.db").write_text("SQLite format 3\0a note")
    script(release, "ops/backup-apps.sh", "echo no room; exit 1\n")
    before = pins(release)
    M.pocket_update_app("memos")
    assert ended()[0]["state"] == "failed"
    assert memos(release) == "1.0.0" and pins(release) == before and release.running("memos")
    assert "failed before" not in M.pocket_updates(), "nothing was tried, so it can be tried again"


def test_without_a_way_back_nothing_is_changed(release):
    shutil.rmtree(release.repo / ".git")
    r = release.run("mcp/update-app.sh", "memos")
    assert r.returncode == 1 and "no way back" in r.stderr and memos(release) == "1.0.0"


def test_pins_are_right_again_after_an_update_that_was_killed(release):
    """While update.sh runs, versions.env holds the old pin."""
    good = pins(release)
    held = good.replace("2.0.0", "1.0.0")
    (release.state / "versions.env.before-update").write_text(good)
    (release.state / "versions.env.during-update").write_text(held)
    (release.repo / "config/versions.env").write_text(held)
    assert release.run("mcp/update-app.sh", "memos").returncode == 0
    assert pins(release) == good and memos(release) == "2.0.0"


@pytest.mark.parametrize("name", ["matrix", "cloudflared", "tailscale", "vaultwarden", "nothing", "x; reboot", "--list"])
def test_what_the_script_never_updates(release, name):
    r = release.run("mcp/update-app.sh", name)
    assert r.returncode == 1 and "installing 2.0.0" not in (release.root / "installs").read_text()


def test_the_tool_and_the_script_leave_the_same_ones_to_the_owner():
    text = (REPO_ROOT / "scripts/mcp/update-app.sh").read_text(encoding="utf-8")
    listed = re.search(r"(?m)^  ([a-z|]+)\) die \"'\$name' is updated by the owner only", text)[1].split("|")
    assert {M._UPDATE_NAME.get(a, a) for a in M._OWNER_UPDATES} == set(listed)


def test_an_older_pin_is_no_update():
    assert M._newer("1.10.0", "1.9.3") and not M._newer("1.9.3", "1.10.0") and not M._newer("1.0", "1.0")
    assert M._newer("master", "1.0") is None and M._newer("1.0", None) is None


def test_pingvin_needs_a_new_backup_of_the_system(box):
    git(box, "init", "-q")
    box.pins('PINGVIN_TAG="${PINGVIN_TAG:-v1.0.0}"\n')
    git(box, "add", "config")
    git(box, "commit", "-qm", "old")
    box.pins('PINGVIN_TAG="${PINGVIN_TAG:-v2.0.0}"\n')
    git(box, "commit", "-qam", "new")
    (box.root / "opt/pingvin").mkdir(parents=True)
    (box.root / "opt/pingvin/.pocket-ref").write_text("v1.0.0\n")
    r = box.run("mcp/update-app.sh", "pingvin")
    assert r.returncode == 1 and "none from the last 24 hours" in r.stderr
