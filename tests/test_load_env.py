"""tests/test_load_env.py — what load_env hands on to the programs it starts.

A service, the panel and pocket.sh keep the environment they were started with.
When that held the version pins, an installer started from there put the old
version back: `VAR="${VAR:-new}"` keeps a value it inherits.
"""
import os
import shutil
import subprocess
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture()
def repo(tmp_path):
    """A repo of its own, with made-up pins."""
    (tmp_path / "scripts/lib").mkdir(parents=True)
    (tmp_path / "config").mkdir()
    shutil.copy(REPO_ROOT / "scripts/lib/common.sh", tmp_path / "scripts/lib/common.sh")
    (tmp_path / ".env").write_text("WIDGET_HOST=here\nOWN_VER=mine\n")
    pins(tmp_path, "1")
    (tmp_path / "installer.sh").write_text(
        f'. "{tmp_path}/scripts/lib/common.sh"; load_env; echo "$WIDGET_VER $OWN_VER $WIDGET_HOST"\n')
    return tmp_path


def pins(root, version):
    (root / "config/versions.env").write_text(
        f'WIDGET_VER="${{WIDGET_VER:-{version}}}"\nOWN_VER="${{OWN_VER:-{version}}}"\n')


def sh(root, code, **env):
    keep = {k: v for k, v in os.environ.items() if not k.startswith("POCKET_")}
    r = subprocess.run(["bash", "-c", f'. "{root}/scripts/lib/common.sh"; load_env; {code}'],
                       env={**keep, **env}, capture_output=True, text=True, timeout=20)
    assert r.returncode == 0, r.stderr
    return r.stdout.strip()


def test_an_installer_started_from_a_running_service_uses_the_new_pin(repo):
    out = sh(repo, f"""printf '%s\\n' 'WIDGET_VER="${{WIDGET_VER:-2}}"' > "{repo}/config/versions.env"
                       bash "{repo}/installer.sh" """)
    assert out == "2 mine here"


def test_the_script_itself_sees_pins_and_programs_see_only_env(repo):
    assert sh(repo, 'echo "$WIDGET_VER"; printenv WIDGET_VER || echo none; printenv WIDGET_HOST') == "1\nnone\nhere"


def test_a_pin_given_on_purpose_still_wins(repo):
    assert sh(repo, f'bash "{repo}/installer.sh"') == "1 mine here"
    assert sh(repo, f'bash "{repo}/installer.sh"', WIDGET_VER="9") == "9 mine here"
