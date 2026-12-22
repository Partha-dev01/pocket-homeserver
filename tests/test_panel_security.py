"""tests/test_panel_security.py — regressions from the v1.1.1 security review.

Each test failed on v1.1.0. The panel is imported against a throwaway tree; no
script is ever launched for real.
"""
import ast
import hashlib
import importlib.util
import os
import sys
import tempfile
import time
import urllib.parse
from pathlib import Path

import pytest

pytest.importorskip("flask")
REPO_ROOT = Path(__file__).resolve().parents[1]
PW = "correct horse"


def _write_password(path, pw):
    salt = os.urandom(16)
    path.write_text(salt.hex() + ":" + hashlib.scrypt(pw.encode(), salt=salt, n=2 ** 14, r=8, p=1, dklen=32).hex())


_BASE = Path(tempfile.mkdtemp(prefix="panel-sec."))
_HASH = _BASE / "data/secrets/adminweb-password.hash"
_HASH.parent.mkdir(parents=True)
_write_password(_HASH, PW)
_SEAMS = {"DATA_DIR": str(_BASE / "data"), "POCKET_ROOT": str(REPO_ROOT), "DOMAIN": "ci.example.org",
          "POCKET_STATE_DIR": str(_BASE / "state"), "POCKET_ENV": str(_BASE / "env")}


def _import_app():
    saved = {k: os.environ.get(k) for k in _SEAMS}
    os.environ.update(_SEAMS)
    try:
        spec = importlib.util.spec_from_file_location("admin_app_security", REPO_ROOT / "admin/app.py")
        mod = importlib.util.module_from_spec(spec)
        sys.modules["admin_app_security"] = mod
        spec.loader.exec_module(mod)
        return mod
    finally:
        for k, v in saved.items():
            os.environ.pop(k, None) if v is None else os.environ.__setitem__(k, v)


A = _import_app()


@pytest.fixture(autouse=True)
def fresh(monkeypatch):
    A._FAILS.clear()
    A._FAILS_LIFETIME.clear()
    _write_password(_HASH, PW)
    launched = []
    monkeypatch.setattr(A, "run_script_detached", lambda key: (launched.append(key) or True, "log"))
    monkeypatch.setattr(A, "run_script", lambda key, timeout=600: (launched.append(key) or 0, "ok"))
    return launched


def login(client, pw=PW, ip="198.51.100.7"):
    client.get("/login")
    with client.session_transaction() as s:
        csrf = s["csrf"]
    return client.post("/login", data={"_csrf": csrf, "password": pw}, headers={"X-Forwarded-For": ip})


def signed_in():
    c = A.app.test_client()
    assert login(c).status_code == 302
    with c.session_transaction() as s:
        return c, s["csrf"]


# ── password rotation and sessions ───────────────────────────────────────────

def rotate(client, csrf, monkeypatch):
    def fake(key, timeout=600):
        _write_password(_HASH, "brand new")
        return 0, "  new admin password:  " + "Zx81-shown-once\n"
    monkeypatch.setattr(A, "run_script", fake)
    return client.post("/confirm/rotate-admin-pass", data={
        "_csrf": csrf, "phrase": A.DANGER_META["rotate-admin-pass"]["phrase"], "yes": "yes", "password": PW})


def test_rotated_password_is_shown(monkeypatch):
    c, csrf = signed_in()
    assert b"Zx81-shown-once" in rotate(c, csrf, monkeypatch).data


def test_other_script_output_is_still_redacted(monkeypatch):
    c, csrf = signed_in()
    monkeypatch.setattr(A, "run_script", lambda key, timeout=600: (0, "ADMIN_PASSWORD=leaked-value"))
    assert b"leaked-value" not in c.post("/action", data={"_csrf": csrf, "cmd": "run-doctor"}).data


# ── danger zone ──────────────────────────────────────────────────────────────

@pytest.mark.parametrize("key", [k for k in A.DANGER_META if k in A.SCRIPTS_OK])
def test_confirmed_danger_action_runs(fresh, key):
    """All of these answered 500 before running anything, panic stops included."""
    c, csrf = signed_in()
    form = {"_csrf": csrf, "phrase": A.DANGER_META[key]["phrase"], "yes": "yes", "password": PW}
    assert c.post(f"/confirm/{key}", data={**form, "password": "wrong"}).status_code == 302
    assert c.post(f"/confirm/{key}", data={**form, "phrase": "nope"}).status_code == 302
    assert fresh == []
    assert c.post(f"/confirm/{key}", data=form).status_code == 200
    assert fresh == [key]
