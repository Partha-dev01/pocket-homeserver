"""tests/test_bot_sync.py — what the Matrix bots do before they have a sync token.

A sync without a token returns old messages. After a boot the homeserver is often
not ready for a bot's first sync, and the bots used to go on without a token. The
admin bot could then run old commands again, such as two old !restart-stack.
"""
import importlib.util
import json
import sys
import urllib.error
import urllib.parse
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
ROOM = "!ops:example.org"
ENV = {
    "BOT_TOKEN": "t", "BOT_MXID": "@bot:example.org", "ADMIN_ROOM": ROOM, "ADMIN_MXID": "@op:example.org",
    "LLM_BASE_URL": "http://127.0.0.1:9/v1", "LLM_MODEL": "m", "LLM_API_KEY": "k",
    "EXOBOT_TOKEN": "t", "EXOBOT_MXID": "@bot:example.org",
    "STICKER_BOT_TOKEN": "t", "STICKER_BOT_MXID": "@bot:example.org",
}
# source file, HTTP helper, message handler, entry point
BOTS = {
    "admin": ("adminbot/bot.py", "_req", "handle", "main"),
    "cloud": ("chatbot/cloud_chatbot.py", "_matrix", "handle_message", "sync_loop"),
    "exobot": ("chatbot/exobot.py", "_matrix", "handle_message", "sync_loop"),
    "importer": ("sticker/importer-bot.py", "_matrix", "handle_message", "sync_loop"),
}


class Stop(BaseException):
    """Ends a bot's endless loop; not an Exception, so the bot does not catch it."""


def load(monkeypatch, bot):
    for k, v in ENV.items():
        monkeypatch.setenv(k, v)
    name = f"{bot}_under_test"
    spec = importlib.util.spec_from_file_location(name, REPO_ROOT / "scripts" / BOTS[bot][0])
    mod = importlib.util.module_from_spec(spec)
    monkeypatch.setitem(sys.modules, name, mod)
    spec.loader.exec_module(mod)
    return mod


def batch(token, body):
    event = {"type": "m.room.message", "sender": "@op:example.org",
             "content": {"msgtype": "m.text", "body": body}}
    out = {"rooms": {"join": {ROOM: {"timeline": {"events": [event]}}}}}
    return {**out, "next_batch": token} if token else out


@pytest.mark.parametrize("bot", BOTS)
@pytest.mark.parametrize("first", ["refused", "no-token"])
def test_old_messages_are_not_replayed_after_a_failed_first_sync(monkeypatch, bot, first):
    mod = load(monkeypatch, bot)
    _, http, handler, entry = BOTS[bot]
    seen, tokenless = [], []

    def fake(method, path, *args, **kwargs):
        if "/sync" not in path:
            return {}
        since = urllib.parse.parse_qs(urllib.parse.urlparse(path).query).get("since", [""])[0]
        if since:
            if since == "t1":
                return batch("t2", "!new")
            raise Stop
        tokenless.append(path)
        if len(tokenless) == 1:
            if first == "refused":
                raise urllib.error.URLError("connection refused")
            return batch(None, "!old")
        return batch("t1", "!old")

    def handle(*args):
        seen.append(args[-1]["content"]["body"] if bot != "importer" else args[1]["content"]["body"])

    monkeypatch.setattr(mod, http, fake)
    monkeypatch.setattr(mod, handler, handle)
    monkeypatch.setattr(mod.time, "sleep", lambda s: None)
    with pytest.raises(Stop):
        getattr(mod, entry)()
    assert len(tokenless) == 2
    assert seen == ["!new"]


# ── A provider's answer without a reply in it ───────────────────────────────
ODD = [{"error": {"message": "org_secretproject is over quota"}}, {"choices": []},
       {"choices": None, "detail": "org_secretproject"}, {"choices": [{"message": {"content": None}}]},
       ["org_secretproject"]]


class Answer:
    def __init__(self, obj):
        self.body = json.dumps(obj).encode()

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def read(self, *_):
        return self.body


@pytest.mark.parametrize("answer", ODD, ids=["error", "empty", "null", "null-content", "list"])
def test_cloud_bot_keeps_the_providers_answer_out_of_the_room(monkeypatch, answer):
    monkeypatch.setenv("ALLOWED_ROOMS", ROOM)
    monkeypatch.setenv("BOT_NAME", "bot")
    mod = load(monkeypatch, "cloud")
    posts = []
    monkeypatch.setattr(mod, "post", lambda room, text, html=None: posts.append(f"{text} {html}"))
    monkeypatch.setattr(mod, "_matrix", lambda *a, **k: {})
    monkeypatch.setattr(mod.urllib.request, "urlopen", lambda *a, **k: Answer(answer))
    mod.handle_message(ROOM, {"sender": "@op:example.org", "content": {"body": "@bot hi"}})
    assert len(posts) == 1 and "operator logs" in posts[0]
    assert "org_secretproject" not in posts[0]
    assert not mod.rooms[ROOM].history


@pytest.mark.parametrize("answer", ODD[:3] + ODD[4:], ids=["error", "empty", "null", "list"])
def test_exobot_raises_instead_of_replying_with_the_raw_answer(monkeypatch, answer):
    mod = load(monkeypatch, "exobot")
    monkeypatch.setattr(mod.urllib.request, "urlopen", lambda *a, **k: Answer(answer))
    with pytest.raises(RuntimeError):
        mod.llama.generate([{"role": "user", "content": "hi"}], next(iter(mod.MODE_CONFIG)))
