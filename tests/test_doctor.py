"""tests/test_doctor.py — doctor.sh for people (text) and for programs (--json)."""
import json
import os
import re
import subprocess
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
PHRASE = "correct-horse-battery"


@pytest.fixture()
def doctor(tmp_path):
    data = tmp_path / 'a "quoted" \\ folder'
    state = tmp_path / "state"
    data.mkdir()
    state.mkdir()
    env = tmp_path / "env"
    env.write_text(f"DOMAIN=example.org\nDATA_DIR='{data}'\nADMIN_PASSWORD={PHRASE}\nCADDY_PORT=1\n"
                   "FIRST_PORT=9001\nSECOND_PORT=9001\necho printed by .env\n")

    def run(*args):
        keep = {k: v for k, v in os.environ.items() if not k.startswith(("POCKET_", "ENABLE_", "DATA_DIR", "DOMAIN"))}
        return subprocess.run(["bash", str(REPO_ROOT / "scripts/ops/doctor.sh"), *args], capture_output=True, text=True,
                              env={**keep, "POCKET_ENV": str(env), "POCKET_STATE_DIR": str(state)}, timeout=60)
    run.state, run.data = state, data
    return run


def test_json_has_the_same_checks_as_the_text(doctor):
    doc = json.loads(doctor("--json").stdout)
    text = re.sub(r"\x1b\[[0-9]*m", "", doctor().stdout)
    lines = re.findall(r"(?m)^  \[ ?(ok|warn|FAIL) ?\] (.*)$", text)
    assert [(c["level"], c["text"]) for c in doc["checks"]] == [(a.lower(), b) for a, b in lines]
    assert [doc[k] for k in ("ok", "warn", "fail")] == [sum(a.lower() == k for a, _ in lines) for k in ("ok", "warn", "fail")]
    assert {"Configuration", "Storage", "Health"} <= {c["section"] for c in doc["checks"]}


def test_json_is_valid_with_any_path_and_shows_no_secret(doctor):
    r = doctor("--json")
    texts = [c["text"] for c in json.loads(r.stdout)["checks"]]
    assert f"DATA_DIR exists ({doctor.data})" in texts
    assert "CF_TUNNEL_TOKEN is MISSING — set it in .env" in texts
    assert PHRASE not in r.stdout and "printed by .env" not in r.stdout


def test_strict_and_json_go_together(doctor):
    assert doctor("--json").returncode == 0
    r = doctor("--json", "--strict")
    assert r.returncode == 1 and json.loads(r.stdout)["fail"] >= 1
    assert doctor("--jsno").returncode == 1


def health(doctor):
    return [(c["level"], c["text"]) for c in json.loads(doctor("--json").stdout)["checks"] if c["section"] == "Health"]


def test_a_panic_is_named(doctor):
    (doctor.state / "panic").write_text("hard\n")
    assert any(level == "warn" and "a hard panic is active" in text for level, text in health(doctor))
