"""tests/test_bot_restart.py — !restart-stack from the admin bot runs to its end.

The bot killed it after 3 minutes. Services that need longer to stop, or many apps, were
then left stopped until the next tick of the watchdog. The real bot.py runs supervised
here, with its time limits set to 1 s; only its connection to the chat server is replaced.
"""
import time

import pytest

from fake_userland import Userland
from test_bot_sync import ENV

DRIVER = """
import importlib.util, os, sys, time
spec = importlib.util.spec_from_file_location("bot", sys.argv[1])
bot = importlib.util.module_from_spec(spec)
spec.loader.exec_module(bot)
bot.COMMANDS = {k: (argv, limit and 1) for k, (argv, limit) in bot.COMMANDS.items()}
def send(text, html=None):
    with open(sys.argv[3], "a") as f:
        f.write(text + "\\n")
    return True
bot.send = send
while True:
    if os.path.exists(sys.argv[2]):
        os.unlink(sys.argv[2])
        for _ in range(2):                        # the second one confirms
            bot.handle({"sender": "@op:example.org", "content": {"body": "!restart-stack"}})
    time.sleep(0.1)
"""
SLOW = "trap 'sleep 3; exit 0' TERM; while :; do sleep 0.2; done"


@pytest.fixture()
def box(tmp_path):
    u = Userland(tmp_path)
    (tmp_path / "driver.py").write_text(DRIVER)
    u.said, u.go = tmp_path / "said", tmp_path / "go"
    u.said.touch()
    u.env.update(ENV, POCKET_ROOT=str(u.repo))
    (u.state / "adminbot.cmd").write_text(f"python3\n{tmp_path}/driver.py\n{u.repo}/scripts/adminbot/bot.py\n{u.go}\n{u.said}\n")
    (u.state / "memos.cmd").write_text(f"bash\n-c\n{SLOW}\n")
    assert u.run("start-stack.sh").returncode == 0
    yield u
    u.stop_all()


def test_it_finishes_and_the_bot_says_so(box):
    names = ("matrix", "caddy", "cloudflared", "memos", "adminbot")
    before = {n: (box.state / f"{n}.pid").read_text() for n in names}
    box.go.touch()
    end = time.time() + 40
    while time.time() < end and "exit=" not in box.said.read_text():
        time.sleep(0.2)
    said = box.said.read_text()
    assert "exit=0" in said and "stack start complete" in said, said
    assert all(box.running(n) for n in names)
    after = {n: (box.state / f"{n}.pid").read_text() for n in names}
    assert {n for n in names if before[n] == after[n]} == {"adminbot"}        # it has to stay, to post the result
    assert "stack start complete" in (box.logs / "adminbot-restart.log").read_text()
