"""tests/test_backup_callers.py — a backup started from the bot, MCP or the panel runs to its end.

They used to kill it after 5 to 15 minutes. That left no archive, the chat server
stopped, and a lock file that made every later backup refuse. The real backup-all.sh
runs here with a tar that takes longer than the callers' time limits, set to 1 s.
"""
import shutil
import subprocess
import time

import pytest

import test_bot_sync as bots
from test_backup_all import Phone, pytestmark  # noqa: F401  (skips without zstd, or as root)


@pytest.fixture()
def phone(tmp_path, monkeypatch):
    p = Phone(tmp_path)
    slow = tmp_path / "bin/tar"
    slow.parent.mkdir()
    slow.write_text(f'#!/bin/sh\nsleep 3\nexec {shutil.which("tar")} "$@"\n')
    slow.chmod(0o755)
    p.env["PATH"] = f"{slow.parent}:{p.env['PATH']}"
    for k, v in p.env.items():
        monkeypatch.setenv(k, v)
    yield p
    subprocess.run(["pkill", "-KILL", "-f", str(tmp_path)])


def finished(phone):
    """The archive with its checksum is there, and nothing is in the way of the next backup."""
    for _ in range(200):
        names = [a.name for a in phone.archives()]
        if any(n.endswith(".sha256") for n in names) and not (phone.tmp / "state/.backup.lock").exists():
            return not any(n.endswith(".tmp") for n in names)
        time.sleep(0.1)
    return False


def test_the_bot_starts_it_and_posts_the_result_later(phone, monkeypatch):
    bot = bots.load(monkeypatch, "admin")
    monkeypatch.setattr(bot, "OPS_DIR", str(phone.repo / "scripts/ops"))
    monkeypatch.setattr(bot, "POCKET_ROOT", str(phone.repo))
    monkeypatch.setattr(bot, "LOG_DIR", str(phone.tmp / "logs"))
    monkeypatch.setattr(bot, "RESULT_RETRY_S", 0.1, raising=False)
    monkeypatch.setattr(bot, "COMMANDS", {k: (argv, limit and 1) for k, (argv, limit) in bot.COMMANDS.items()})
    said, refused = [], []

    def send(text, html=None):
        if any("started" in s for s in said) and len(refused) < 3:
            refused.append(text)              # the chat server needs a moment after the backup
            return False
        said.append(text)
        return True
    monkeypatch.setattr(bot, "send", send)
    began = time.time()
    bot.handle({"sender": "@op:example.org", "content": {"body": "!full-backup"}})
    assert time.time() - began < 2, "the bot has to go on answering"
    assert any("started" in s and "adminbot-backup" in s for s in said)
    assert finished(phone)
    for _ in range(50):
        if any("exit=0" in s for s in said):
            break
        time.sleep(0.1)
    assert len(refused) == 3 and "rootfs backup:" in said[-1] and "exit=0" in said[-1]
    assert "rootfs backup:" in (phone.tmp / "logs/adminbot-backup.log").read_text()


def test_mcp_starts_it_and_says_where_the_result_is(phone, monkeypatch):
    pytest.importorskip("mcp")
    from test_mcp import _import_pocket_mcp
    mod = _import_pocket_mcp("pocket_mcp_backup", {**phone.env, "POCKET_ROOT": str(phone.repo), "DATA_DIR": str(phone.data),
                                                   "ENABLE_MCP": "true", "MCP_ALLOW_OPERATE": "true", "MCP_ALLOWED_LOGS": "caddy.log"})
    monkeypatch.setattr(mod, "OPS_TIMEOUT_DEFAULT", 1)
    answer = mod.pocket_backup_all()
    assert "mcp-async.log" in answer and "pocket_backups_list" in answer
    assert finished(phone)
    assert "rootfs backup:" in mod.pocket_logs("mcp-async.log")        # readable although the owner's list is short
    assert "rootfs-" in mod.pocket_backups_list()


@pytest.mark.parametrize("cmd", ["backup-now", "backup-apps", "full-backup"])
def test_the_panel_starts_it_and_links_the_log_that_exists(monkeypatch, cmd):
    from test_panel_security import A, signed_in
    started = []
    monkeypatch.setattr(A, "run_script_detached", lambda key: (started.append(key) or True, "x.log"))
    monkeypatch.setattr(A, "run_script", lambda key, timeout=600: (-1, f"timed out after {timeout}s"))
    client, csrf = signed_in()
    page = client.post("/action", data={"_csrf": csrf, "cmd": cmd}).text
    assert started == [cmd]
    assert 'href="/logs/adminweb-async"' in page and "x.log" not in page
