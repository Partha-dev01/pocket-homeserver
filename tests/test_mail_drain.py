"""tests/test_mail_drain.py — inbound mail survives a drain that was killed halfway."""
import importlib.util
import os
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]


class Killed(BaseException):
    """Stands in for SIGKILL: nothing in the drain may handle it."""


@pytest.fixture
def drain(tmp_path, monkeypatch):
    for k, v in {"R2_ACCOUNT_ID": "x", "R2_ACCESS_KEY_ID": "x", "R2_SECRET_ACCESS_KEY": "x",
                 "MAIL_DOMAIN": "mail.example.org", "POCKET_STATE_DIR": str(tmp_path),
                 "LOCKFILE": str(tmp_path / "lock")}.items():
        monkeypatch.setenv(k, v)
    spec = importlib.util.spec_from_file_location("mail_drain", REPO_ROOT / "scripts/email/mail-drain.py")
    d = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(d)
    d.pending, d.delivered = {"pending/aa.eml": b"mail"}, []
    monkeypatch.setattr(d, "list_pending", lambda: [(k, 0) for k in d.pending])
    monkeypatch.setattr(d, "maddy_users", set)
    monkeypatch.setattr(d, "get_object", lambda key: (d.pending[key], ""))
    monkeypatch.setattr(d, "copy_object", lambda src, dst: None)
    monkeypatch.setattr(d, "delete_object", lambda key: d.pending.pop(key))
    monkeypatch.setattr(d, "inject", lambda raw, rcpt: d.delivered.append(raw))
    return d


def killed_in(d, monkeypatch, step):
    def die(*a, **k):
        raise Killed
    with monkeypatch.context() as m:
        m.setattr(d, step, die)
        with pytest.raises(Killed):
            d.drain_pass()


@pytest.mark.parametrize("step", ["get_object", "inject", "mark_done"])
def test_a_message_is_not_lost_when_the_drain_dies(drain, monkeypatch, step):
    killed_in(drain, monkeypatch, step)
    assert drain.pending
    drain.drain_pass()
    assert drain.delivered and not drain.pending


def test_a_delivered_message_is_not_delivered_again(drain, monkeypatch):
    killed_in(drain, monkeypatch, "copy_object")
    drain.drain_pass()
    assert drain.delivered == [b"mail"] and not drain.pending
