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
    assert channel == "3" or "matrix crashes again and again" in line


def test_alerts_and_heartbeat(tmp_path):
    envf, r = wizard(tmp_path)
    assert value(envf, "ENABLE_ALERTS") == "false" and value(envf, "HEARTBEAT_URL") == "" and "alerts.sh test" not in r.stderr
    beat = "https://hc.example.org/b?x=1&y='2'"
    again(envf, **{"Alert channel": "2", "ntfy topic URL": "https://ntfy.example.org/t", "Heartbeat address": beat, "Tell me about these": "y"})
    assert value(envf, "ENABLE_ALERTS") == "true" and value(envf, "HEARTBEAT_URL") == beat
    text = envf.read_text().replace("ALERT_BATTERY_LOW=20", "ALERT_BATTERY_LOW=35")
    envf.write_text(text)
    r = again(envf)                                                     # Enter keeps the channel and the limits
    assert envf.read_text() == text and "alerts.sh test" in r.stderr and "hc.example.org" not in r.stdout
    again(envf, **{"Alert channel": "1"})
    assert value(envf, "ENABLE_ALERTS") == "false" and value(envf, "POCKET_ALERT_CMD") == ""


def test_an_older_file_is_not_switched_on_by_enter(tmp_path):
    envf, _ = wizard(tmp_path, **{"Alert channel": "4"})
    assert value(envf, "ENABLE_ALERTS") == "true"                      # who picks a channel wants to hear something
    envf.write_text("".join(li for li in envf.read_text().splitlines(True) if not li.startswith(("ALERT_", "ENABLE_ALERTS"))))
    again(envf)
    assert value(envf, "ENABLE_ALERTS") == "false" and "alert-matrix.sh" in value(envf, "POCKET_ALERT_CMD")


def test_the_assistant_is_off_until_somebody_says_yes(tmp_path):
    envf, r = wizard(tmp_path)
    assert value(envf, "ENABLE_ASSISTANT") == "false" and "page Assistant" not in r.stderr.split("next:")[1]
    assert all(w in r.stderr for w in ("- no model:", "- on this phone:", "- on a computer at home", "- at a provider, with your own key", "never here"))
    r = again(envf, **{"Enable the assistant": "y"})
    assert value(envf, "ENABLE_ASSISTANT") == "true" and "page Assistant" in r.stderr.split("next:")[1]
    envf.write_text(envf.read_text().replace("ASSISTANT_CTX=8192", "ASSISTANT_CTX=16384"))
    again(envf)
    assert value(envf, "ENABLE_ASSISTANT") == "true" and value(envf, "ASSISTANT_CTX") == "16384"


def test_without_the_panel_there_is_no_question_about_the_assistant(tmp_path):
    envf, r = wizard(tmp_path, **{"Enable the web admin panel": "n", "Enable the assistant": "y"})
    assert value(envf, "ENABLE_ASSISTANT") == "false" and "needs the admin panel" in r.stderr


def test_the_template_and_the_wizard_agree():
    template = (REPO_ROOT / ".env.example").read_text(encoding="utf-8")
    script = (REPO_ROOT / "setup.sh").read_text(encoding="utf-8")
    for name in ("STICKERPICKER_REF", "STICKER_IDENTITY_MODE", "ALERT_BATTERY_LOW", "ALERT_BATTERY_HOT", "ALERT_DISK_FULL",
                 "ALERT_BACKUP_DAYS", "ALERT_SKIP", "ENABLE_ASSISTANT", "ASSISTANT_PORT", "ASSISTANT_CTX"):
        line = next(li for li in template.splitlines() if li.startswith(name + "="))
        assert line.replace("ENABLE_ASSISTANT=false", "ENABLE_ASSISTANT=${ENABLE_ASSISTANT}") in script.splitlines()


def test_the_first_account_is_made_by_create_admin(tmp_path):
    """rotate-registration-token.sh stops with an error until there is an account."""
    _, r = wizard(tmp_path)
    template = (REPO_ROOT / ".env.example").read_text(encoding="utf-8")
    for text in (r.stderr, template):
        assert "scripts/bootstrap/create-admin.sh" in text
        assert "rotate-registration-token" not in text


def again(envf, **answers):
    """Run it a second time. What isn't in `answers` is only confirmed with Enter."""
    text = "\n".join(f"{k}={v}" for k, v in {"overwrite it": "y", **answers}.items())
    r = subprocess.run(["bash", "-c", READ, "_", str(envf.parent / "setup.sh")], env={**os.environ, "ANSWERS": text},
                       stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=30)
    assert r.returncode == 0, r.stderr[-1500:]
    return r


def values(envf):
    r = subprocess.run(["env", "-i", "HOME=/h", "bash", "-c", 'set -a; . "$1"; env -0', "_", str(envf)], capture_output=True, text=True)
    return {k: v for k, _, v in (kv.partition("=") for kv in r.stdout.split("\0")) if k not in ("_", "SHLVL", "PWD")}


def test_a_second_run_starts_from_the_present_settings(tmp_path):
    """Every question used to start from "no" again, and since v1.1.1 an app that is off is
    stopped and loses its address. What had been added by hand was dropped."""
    envf, _ = wizard(tmp_path, **{"Password manager": "y", "Enable the web admin panel": "n", "Rate/brute-force": "y",
                                  "Alert channel": "3", "healthchecks.io ping": "https://hc.example.org/a", "Path to your music": "/m",
                                  "Music streaming": "y", "Enable off-device": "y", "age recipient": "age1abc"})
    text = envf.read_text()
    for old, new in {"CF_ACCESS_MODE=log": "CF_ACCESS_MODE=enforce", "STICKER_SERVICE_TOKEN=": "STICKER_SERVICE_TOKEN='a b$c'",
                     "BACKUP_KEEP_DB=3": "BACKUP_KEEP_DB=14", "RATE_JAIL_MODE=alert": "RATE_JAIL_MODE=enforce",
                     "PROXY_ROUTES=''": "PROXY_ROUTES='a=127.0.0.1:3000\nb=127.0.0.1:3001'"}.items():
        assert f"\n{old}\n" in text, old
        text = text.replace(f"\n{old}\n", f"\n{new}\n")
    envf.write_text(text + "MY_OWN='x y'\nVIKUNJA_VERSION=9.9\n")
    before = values(envf)
    r = again(envf)
    assert values(envf) == before
    assert before["ENABLE_VAULTWARDEN"] == "true" and before["ENABLE_ADMIN"] == "false"
    assert "ADMIN_HOST=admin.${DOMAIN}" in envf.read_text()             # still follows the domain
    for secret in ("correct horse", "eyJx", "a b$c"):
        assert secret not in r.stdout + r.stderr


def test_enter_only_leaves_the_whole_file_as_it_was(tmp_path):
    envf, _ = wizard(tmp_path, **{"Password manager": "y", "Metasearch": "y", "Timezone": "Asia/Kolkata", "Alert channel": "2",
                                  "ntfy topic URL": "https://ntfy.example.org/t?a=1&b='x'", "Portal brand": "A & B", "Install the landing": "y"})
    first = envf.read_text()
    again(envf)
    assert envf.read_text() == first
    envf.write_text(first + "\nMY_OWN='x y'\nENABLE_SITES=true   # mine\n")
    again(envf)
    with_own = envf.read_text()
    assert with_own.startswith(first) and "\nENABLE_SITES=true   # mine\n" in with_own and "\nMY_OWN='x y'\n" in with_own
    again(envf)
    assert envf.read_text() == with_own


def test_a_second_run_changes_what_is_answered(tmp_path):
    envf, _ = wizard(tmp_path, **{"Password manager": "y", "Notes (notes": "y"})
    again(envf, **{"Your apex domain": "new.example.org", "Notes (notes": "n", "Tasks (tasks": "y",
                   "Admin password": "another long one", "  confirm": "|another long one"})
    now = values(envf)
    assert (now["DOMAIN"], now["ADMIN_HOST"]) == ("new.example.org", "admin.new.example.org")
    assert (now["ENABLE_MEMOS"], now["ENABLE_VIKUNJA"], now["ENABLE_VAULTWARDEN"]) == ("false", "true", "true")
    assert (now["ADMIN_PASSWORD"], now["CF_TUNNEL_TOKEN"]) == ("another long one", "eyJx")


def test_the_old_wizards_unsafe_defaults_are_not_carried_over(tmp_path):
    envf, _ = wizard(tmp_path)
    text = envf.read_text().replace("STICKER_IDENTITY_MODE=enforce", "STICKER_IDENTITY_MODE=log")
    envf.write_text("\n".join("STICKERPICKER_REF=master" if li.startswith("STICKERPICKER_REF=") else li for li in text.splitlines()))
    again(envf)
    assert value(envf, "STICKER_IDENTITY_MODE") == "enforce" and len(value(envf, "STICKERPICKER_REF")) == 40
