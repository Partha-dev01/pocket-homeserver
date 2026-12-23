"""tests/test_setup_wizard.py — setup.sh writes a .env that means what was typed.

The .env is sourced by every script, so an unquoted answer is run as a command.
The wizard runs for real; an exported `read` function answers its questions by
the text of the prompt ("first|second" when it asks again).
"""
import os
import shutil
import subprocess
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
READ = r"""
read() {
  local _p="" _v="" _line _rest _i
  while [ $# -gt 0 ]; do
    case "$1" in -p) _p="$2"; shift 2 ;; -*) shift ;; *) _v="$1"; shift ;; esac
  done
  declare -gA _asked; _rest=""
  while IFS= builtin read -r _line; do
    case "$_p" in "${_line%%=*}"*) _rest="${_line#*=}"
      _i="${_asked[${_line%%=*}]:-0}"; _asked[${_line%%=*}]=$((_i + 1))
      while [ "$_i" -gt 0 ]; do case "$_rest" in *"|"*) _rest="${_rest#*|}" ;; esac; _i=$((_i - 1)); done
      _rest="${_rest%%|*}"; break ;; esac
  done <<<"$ANSWERS"
  printf -v "$_v" '%s' "$_rest"
}
export -f read; exec bash "$1"
"""
BASE = {"Your apex domain": "example.org", "Absolute path to your large": "/storage/card", "Cloudflare Tunnel token": "eyJx",
        "Admin password": "correct horse battery", "  confirm": "eyJx|correct horse battery"}


def wizard(tmp_path, **answers):
    repo = tmp_path / "repo"
    (repo / "scripts/lib").mkdir(parents=True)
    for f in ("setup.sh", ".env.example", "scripts/lib/common.sh"):
        shutil.copy(REPO_ROOT / f, repo / f)
    text = "\n".join(f"{k}={v}" for k, v in {**BASE, **answers}.items())
    r = subprocess.run(["bash", "-c", READ, "_", str(repo / "setup.sh")], env={**os.environ, "ANSWERS": text},
                       stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=30)
    assert r.returncode == 0, r.stderr
    return repo / ".env", r


def value(envf, name):
    r = subprocess.run(["bash", "-c", 'set -a; . "$1"; printf %s "${!2}"', "_", str(envf), name], cwd=envf.parent,
                       capture_output=True, text=True, timeout=10)
    assert r.stderr == ""
    return r.stdout


def test_a_plain_run(tmp_path):
    envf, _ = wizard(tmp_path)
    assert value(envf, "DOMAIN") == "example.org" and value(envf, "ADMIN_PASSWORD") == "correct horse battery"
    assert value(envf, "ADMIN_MATRIX_USER") == "admin"
    assert value(envf, "STICKER_IDENTITY_MODE") == "enforce"
    assert len(value(envf, "STICKERPICKER_REF")) == 40              # a commit, not a moving branch


def test_the_matrix_admin_name_has_to_be_a_localpart(tmp_path):
    envf, r = wizard(tmp_path, **{"Seed a Matrix admin": "y", "Matrix admin username": "john touch pwned|Jo$(id)|jo.smith"})
    assert value(envf, "ADMIN_MATRIX_USER") == "jo.smith"
    assert r.stderr.count("lowercase letters") == 2


@pytest.mark.parametrize("channel,prompt", [("2", "ntfy topic URL"), ("3", "healthchecks.io ping URL")])
def test_an_alert_address_is_only_an_address(tmp_path, channel, prompt):
    url = "https://alerts.example.org/t?a=1&b=2;touch pwned;$(touch pwned)`touch pwned`'\"x"
    envf, _ = wizard(tmp_path, **{"Alert channel": channel, prompt: url})
    curl = tmp_path / "bin/curl"
    curl.parent.mkdir()
    curl.write_text('#!/bin/sh\nfor a in "$@"; do last="$a"; done\nprintf "%s\\n" "$#" "$last" "$*" > "$OUT"\n')
    curl.chmod(0o755)
    out = tmp_path / "out"
    subprocess.run(["sh", "-c", value(envf, "POCKET_ALERT_CMD")], cwd=tmp_path, check=True, timeout=10,
                   env={"PATH": f"{curl.parent}:{os.environ['PATH']}", "OUT": str(out), "POCKET_ALERT_SERVICE": "matrix",
                        "POCKET_ALERT_RC": "1", "POCKET_ALERT_FAILS": "5"})
    assert not (tmp_path / "pwned").exists()
    count, last, line = out.read_text().splitlines()
    assert last == url + ("/fail" if channel == "3" else "")
    assert channel == "3" or "service matrix crash-looping (rc=1, fails=5)" in line


def test_the_template_and_the_wizard_agree():
    template = (REPO_ROOT / ".env.example").read_text(encoding="utf-8")
    script = (REPO_ROOT / "setup.sh").read_text(encoding="utf-8")
    for name in ("STICKERPICKER_REF", "STICKER_IDENTITY_MODE"):
        line = next(li for li in template.splitlines() if li.startswith(name + "="))
        assert line in script.splitlines()


def test_the_first_account_is_made_by_create_admin(tmp_path):
    """rotate-registration-token.sh stops with an error until there is an account."""
    _, r = wizard(tmp_path)
    template = (REPO_ROOT / ".env.example").read_text(encoding="utf-8")
    for text in (r.stderr, template):
        assert "scripts/bootstrap/create-admin.sh" in text
        assert "rotate-registration-token" not in text
