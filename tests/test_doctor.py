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

    # The doctor also asks for programs by name, and on a test computer other tests start and end theirs meanwhile.
    (tmp_path / "bin").mkdir()
    (tmp_path / "bin/pgrep").write_text("#!/bin/sh\nexit 1\n")
    (tmp_path / "bin/pgrep").chmod(0o755)

    def run(*args):
        keep = {k: v for k, v in os.environ.items() if not k.startswith(("POCKET_", "ENABLE_", "DATA_DIR", "DOMAIN"))}
        return subprocess.run(["bash", str(REPO_ROOT / "scripts/ops/doctor.sh"), *args], capture_output=True, text=True,
                              env={**keep, "PATH": f"{tmp_path}/bin:{keep['PATH']}", "POCKET_ENV": str(env), "POCKET_STATE_DIR": str(state),
                                   "ASSISTANT_HOME": str(tmp_path / "assistant")}, timeout=60)
    run.state, run.data, run.env, run.home = state, data, env, tmp_path / "assistant"
    return run


def test_json_has_the_same_checks_as_the_text(doctor):
    doc = json.loads(doctor("--json").stdout)
    text = re.sub(r"\x1b\[[0-9]*m", "", doctor().stdout)
    lines = re.findall(r"(?m)^  \[ ?(ok|warn|FAIL) ?\] (.*)$", text)
    def fixed(checks):                                  # the free space can change between the two runs
        return [(level.lower(), re.sub(r"(free space: )\S+", r"\1N", said)) for level, said in checks]
    assert fixed((c["level"], c["text"]) for c in doc["checks"]) == fixed(lines)
    assert any("free space: " in c["text"] for c in doc["checks"])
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


def test_the_assistant(doctor):
    def said():
        return [(c["level"], c["text"]) for c in json.loads(doctor("--json").stdout)["checks"] if c["section"] == "Assistant"]
    assert [level for level, _ in said()] == ["ok"] and "is off" in said()[0][1]
    text = doctor.env.read_text()
    doctor.env.write_text(text + "ENABLE_ASSISTANT=true\nASSISTANT_PORT=1\n")
    assert [level for level, _ in said()] == ["warn"] and "91-install-assistant.sh" in said()[0][1]
    doctor.home.mkdir()
    (doctor.home / "panel.key").write_text("the-secret-key\n")
    (doctor.state / "assistant.cmd").write_text("sleep\n300\n")
    levels = dict(said())
    assert "fail" in levels and "does not run" in levels["fail"] and "restart.sh assistant" in levels["fail"] and "nobody has chosen yet" in levels["warn"]
    (doctor.home / "model.json").write_text('{"where": "none"}')
    assert "warn" not in dict(said()) and any("without a language model, as you chose" in t for _, t in said()), "a choice is no fault"
    (doctor.home / "model.json").write_text('{"where": "network", "address": "http://192.0.2.5:11434/v1", "name": "m"}')
    assert "warn" not in dict(said())
    (doctor.state / "panic").write_text("hard\n")
    assert dict(said()).get("fail") is None and "stopped by the panic" in dict(said())["ok"]
    r = doctor()
    assert "the-secret-key" not in r.stdout and "192.0.2.5" not in r.stdout
    doctor.env.write_text(text + "ENABLE_ASSISTANT=true\nENABLE_ADMIN=false\n")
    assert any(level == "warn" and "admin panel" in t for level, t in said())
