"""tests/test_panic_and_watchdog.py — what an unattended start may bring back.

The watchdog runs every ~15 minutes and the boot launcher after every reboot.
Both used to start everything, so a panic stop undid itself, and an app that a
backup had stopped could come back while its files were being copied.

The real scripts run as subprocesses. `proot-distro` is a stub: services become
`sleep`, one-off `bash -lc` commands succeed at once.
"""
import os
import shutil
import subprocess
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
CORE = ("matrix", "caddy", "cloudflared")
STUB = """#!/bin/bash
case "$*" in *"bash -lc"*) cat >/dev/null 2>&1; exit 0 ;; esac
exec sleep 300
"""


class Stack:
    def __init__(self, tmp):
        self.state = tmp / "state"
        self.state.mkdir()
        (tmp / "home").mkdir()
        bin_dir = tmp / "bin"
        bin_dir.mkdir()
        (bin_dir / "proot-distro").write_text(STUB)
        (bin_dir / "proot-distro").chmod(0o755)
        (tmp / "env").write_text(f"DATA_DIR={tmp}/data\nCF_TUNNEL_TOKEN=x\n")
        for app in ("adminweb", "vaultwarden"):
            (self.state / f"{app}.cmd").write_text("sleep\n300\n")
        keep = {k: v for k, v in os.environ.items() if not k.startswith(("POCKET_", "BACKUP_"))}
        self.env = {**keep, "HOME": str(tmp / "home"), "PATH": f"{bin_dir}:{os.environ['PATH']}",
                    "POCKET_ENV": str(tmp / "env"), "POCKET_STATE_DIR": str(self.state),
                    "POCKET_LOG_DIR": str(tmp / "logs")}

    def run(self, script, *args):
        return subprocess.run(["bash", str(REPO_ROOT / "scripts" / script), *args], env=self.env,
                              stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=60)

    def lib(self, code):
        return subprocess.run(["bash", "-c", f'. "{REPO_ROOT}/scripts/lib/common.sh"; load_env; {code}'],
                              env=self.env, stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=30)

    def running(self):
        names = (*CORE, "adminweb", "vaultwarden")
        return {n for n in names if self.lib(f'_supervisor_alive "$POCKET_STATE_DIR/{n}.pid" {n}').returncode == 0}


ALL = {*CORE, "adminweb", "vaultwarden"}


@pytest.fixture()
def stack(tmp_path):
    s = Stack(tmp_path)
    r = s.run("start-stack.sh")
    assert r.returncode == 0, r.stderr
    assert s.running() == ALL
    yield s
    s.lib('for f in "$POCKET_STATE_DIR"/*.pid; do unsupervise "$(basename "$f" .pid)"; done')


def test_soft_panic_survives_the_watchdog(stack):
    assert stack.run("ops/panic-soft.sh").returncode == 0
    stack.run("watchdog.sh")
    assert stack.running() == ALL - {"cloudflared"}


def test_hard_panic_survives_the_watchdog(stack):
    assert stack.run("ops/panic-hard.sh").returncode == 0
    stack.run("watchdog.sh")
    assert stack.running() == {"adminweb"}


@pytest.mark.parametrize("args", [(), ("--restart",)])
def test_a_deliberate_start_ends_the_panic(stack, args):
    stack.run("ops/panic-hard.sh")
    assert stack.run("start-stack.sh", *args).returncode == 0
    assert stack.running() == ALL
    stack.lib("unsupervise cloudflared")
    stack.run("watchdog.sh")
    assert "cloudflared" in stack.running()


def test_restarting_the_tunnel_ends_a_soft_panic(stack):
    stack.run("ops/panic-soft.sh")
    assert stack.run("ops/restart.sh", "cloudflared").returncode == 0
    stack.lib("unsupervise cloudflared")
    stack.run("watchdog.sh")
    assert "cloudflared" in stack.running()


def test_a_soft_panic_does_not_weaken_a_hard_one(stack):
    stack.run("ops/panic-hard.sh")
    stack.run("ops/panic-soft.sh")
    stack.run("watchdog.sh")
    assert stack.running() == {"adminweb"}


def test_a_backup_during_a_panic_does_not_reopen_the_tunnel(stack):
    stack.run("ops/panic-soft.sh")
    stack.run("ops/backup-db.sh")       # the stub writes no archive, so it fails after restarting Matrix
    assert stack.running() == ALL - {"cloudflared"}


def test_the_watchdog_leaves_an_app_alone_while_it_is_copied(stack):
    """A process named like a backup script holds the app; the hold ends with it."""
    holder = stack.state / "scripts" / "ops" / "backup-test.sh"
    holder.parent.mkdir(parents=True)
    holder.write_text(f'. "{REPO_ROOT}/scripts/lib/common.sh"; load_env\n'
                      'hold_service vaultwarden; unsupervise vaultwarden; echo held\nread -r _\n')
    p = subprocess.Popen(["bash", str(holder)], env=stack.env, text=True,
                         stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
    assert p.stdout.readline() == "held\n"
    stack.run("watchdog.sh")
    stack.run("start-stack.sh")
    refused = stack.run("ops/restart.sh", "vaultwarden")
    assert "vaultwarden" not in stack.running()
    assert refused.returncode != 0 and "backup" in refused.stderr
    p.kill()                            # no chance to clean up, like Android killing it
    p.wait()
    stack.run("watchdog.sh")
    assert "vaultwarden" in stack.running()


def test_backups_hold_what_they_stop():
    ops = REPO_ROOT / "scripts" / "ops"
    for script in ("backup-db.sh", "backup-all.sh"):
        text = (ops / script).read_text(encoding="utf-8")
        assert text.index("hold_service matrix") < text.index("unsupervise matrix")
    lib = (REPO_ROOT / "scripts/lib/backup.sh").read_text(encoding="utf-8")
    assert lib.index('hold_service "$svc"') < lib.index('unsupervise "$svc"')


def test_boot_is_an_unattended_start():
    text = (REPO_ROOT / "scripts/steps/75-install-boot.sh").read_text(encoding="utf-8")
    assert 'scripts/start-stack.sh" --auto' in text


@pytest.mark.skipif(not shutil.which("setsid"), reason="needs setsid")
def test_nothing_starts_in_the_middle_of_a_full_restore(stack):
    holder = stack.state / "scripts" / "ops" / "restore-test.sh"
    holder.parent.mkdir(parents=True)
    holder.write_text(f'. "{REPO_ROOT}/scripts/lib/common.sh"; load_env\nhold_service _everything\n'
                      'for n in matrix caddy cloudflared vaultwarden; do unsupervise $n; done; echo held\nread -r _\n')
    p = subprocess.Popen(["bash", str(holder)], env=stack.env, text=True,
                         stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
    assert p.stdout.readline() == "held\n"
    stack.run("watchdog.sh")
    assert stack.running() == {"adminweb"}
    p.kill()
    p.wait()
