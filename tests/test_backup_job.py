"""tests/test_backup_job.py: ops/backup-job.sh, which the panel's page Backups starts.

The script is the real one. The backup scripts that it starts are stand-ins that only write a line.
"""
import json
import os
import re
import shutil
import signal
import subprocess
import time
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture()
def phone(tmp_path):
    """The real backup-job.sh. The backup scripts write their name and arguments; FAIL names one that fails."""
    repo = tmp_path / "repo"
    (repo / "scripts/ops").mkdir(parents=True)
    shutil.copytree(REPO_ROOT / "scripts/lib", repo / "scripts/lib")
    shutil.copy(REPO_ROOT / "scripts/ops/backup-job.sh", repo / "scripts/ops")
    for n in ("backup-db", "backup-apps", "backup-settings", "backup-all", "verify-backup", "offsite-push"):
        (repo / f"scripts/ops/{n}.sh").write_text(f'echo "ran {n} $*"\necho "warned" >&2\nsleep "${{SLOW:-0}}"\n[ "${{PANIC:-}}" != {n} ] || echo hard > "$POCKET_STATE_DIR/panic"\n[ "${{FAIL:-}}" != {n} ]\n')
    (tmp_path / "state").mkdir()
    (repo / ".env").write_text(f"DOMAIN=ci.example.org\nDATA_DIR={tmp_path}\nPOCKET_STATE_DIR={tmp_path}/state\nPOCKET_LOG_DIR={tmp_path}/logs\n")

    class Phone:
        state, log, lock = tmp_path / "state/backup-job.json", tmp_path / "logs/backup-job.log", tmp_path / "state/.backup-job.lock"
        panic = tmp_path / "state/panic"

        def start(self, *steps, **env):
            return subprocess.Popen(["bash", str(repo / "scripts/ops/backup-job.sh"), *steps], stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, start_new_session=True,
                                    env={"PATH": os.environ["PATH"], "HOME": str(tmp_path), **env})

        def run(self, *steps, **env):
            p = self.start(*steps, **env)
            out = p.communicate(timeout=30)[0]
            return p.returncode, out, json.loads(self.state.read_text()) if self.state.exists() else None
    return Phone()


def test_the_job_runs_its_steps_in_order(phone):
    rc, _, state = phone.run("--job=abc-1", "chat", "app:memos", "settings", "system", "prove:chat", "offsite")
    assert rc == 0 and state["job"] == "abc-1" and state["state"] == "done" and [s["rc"] for s in state["steps"]] == [0] * 6 and state["ended"]
    assert re.findall(r"^ran (.*?) *$", phone.log.read_text(), re.M) == ["backup-db", "backup-apps memos", "backup-settings", "backup-all", "verify-backup chat", "offsite-push"]
    assert not phone.lock.exists()


def test_the_proof_of_one_archive(phone, tmp_path):
    d = tmp_path / "backups/apps"
    d.mkdir(parents=True)
    (d / "memos-2026-12-20T04-00Z.tar.zst").write_text("x")
    (d / "odd.txt").write_text("x")
    rc, _, state = phone.run("prove:apps/memos-2026-12-20T04-00Z.tar.zst")
    assert rc == 0 and f"ran verify-backup --archive={d}/memos-2026-12-20T04-00Z.tar.zst" in phone.log.read_text() and state["steps"] == [{"step": "prove:apps/memos-2026-12-20T04-00Z.tar.zst", "rc": 0}]
    phone.state.unlink()
    for bad in ("prove:apps/other.tar.zst", "prove:apps/../apps/memos-2026-12-20T04-00Z.tar.zst", "prove:apps/odd.txt", "prove:rootfs/x.tar.zst", 'prove:apps/a"b.tar.zst'):
        rc, _, state = phone.run(bad)
        assert rc != 0 and state is None, bad


def test_a_step_that_fails_does_not_hide(phone):
    rc, _, state = phone.run("chat", "apps", FAIL="backup-db")
    assert rc == 1 and state["state"] == "failed" and [s["rc"] for s in state["steps"]] == [1, 0]


def test_a_state_that_cannot_be_written(phone):
    """On a full card the job ended without an error, and the page went on showing how yesterday's had ended."""
    assert phone.run("--job=yesterday", "chat")[0] == 0
    phone.state.with_name("backup-job.json.tmp").symlink_to("/dev/full")
    rc, out, state = phone.run("--job=today", "chat")
    assert rc == 1 and "nothing was started" in out and "ran" not in phone.log.read_text() and state["job"] == "yesterday" and not phone.lock.exists()


def test_the_job_refuses_what_it_does_not_know(phone):
    for bad in ((), ("restore",), ("app:nothing",), ("app:$(id)",), ("--job=a b", "chat")):
        rc, _, state = phone.run(*bad)
        assert rc != 0 and state is None


def test_the_job_stops_at_a_panic(phone):
    rc, _, state = phone.run("chat", "apps", PANIC="backup-db")
    assert rc == 1 and "ran backup-apps" not in phone.log.read_text() and state["state"] == "failed"
    phone.state.unlink()
    rc, out, state = phone.run("chat")
    assert rc == 1 and "panic is active" in out and state is None


def test_two_jobs_and_a_job_that_is_ended(phone):
    p = phone.start("--job=one", "chat", SLOW="20")
    for _ in range(100):
        if phone.state.exists():
            break
        time.sleep(.05)
    rc, out, state = phone.run("--job=two", "chat")
    assert rc == 1 and "another job" in out and state["job"] == "one" and state["state"] == "running"
    os.killpg(p.pid, signal.SIGTERM)
    p.wait(timeout=10)
    assert json.loads(phone.state.read_text())["state"] == "stopped" and not phone.lock.exists()
