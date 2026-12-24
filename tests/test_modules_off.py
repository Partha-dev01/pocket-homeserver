"""tests/test_modules_off.py — a module that is switched off in .env stays off.

start-stack.sh used to start everything that had ever been installed, so an app,
a bot or a honeypot came back with every restart and reboot after its owner had
set ENABLE_X=false, and its address stayed published.

The real scripts run as subprocesses. `proot-distro` is a stub: services become
`sleep`, and `caddy validate` does what the file `broken` says, if there is one.
"""
import functools
import os
import re
import signal
import subprocess
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
CORE = {"matrix", "caddy", "cloudflared"}
STUB = """#!/bin/bash
case "$*" in
  *"caddy validate"*) shift 5; exec bash -c "$@" ;;
  *"bash -lc"*) cat >/dev/null 2>&1; exit 0 ;;
esac
exec sleep 300
"""
VHOST = "# Written by scripts/apps/x.sh. See docs/APP_AUTH.md.\nhttp://x.example.org:8443 {\n\treverse_proxy 127.0.0.1:1\n}\n"


class Stack:
    def __init__(self, tmp):
        self.state, self.envfile, self.broken = tmp / "state", tmp / "env", tmp / "broken"
        self.caddy = tmp / "usr/var/lib/proot-distro/installed-rootfs/debian/etc/caddy"
        self.apps = self.caddy / "apps"
        for d in (self.state, self.apps, tmp / "home", tmp / "bin"):
            d.mkdir(parents=True)
        (self.caddy / "Caddyfile").write_text("import /etc/caddy/apps/*.caddy\n")
        (tmp / "bin/proot-distro").write_text(STUB)
        (tmp / "bin/caddy").write_text(f'#!/bin/bash\n[ ! -e "{self.broken}" ] || . "{self.broken}"\n')
        for name in ("proot-distro", "caddy"):
            (tmp / "bin" / name).chmod(0o755)
        self.tmp = tmp
        self.config()
        keep = {k: v for k, v in os.environ.items() if not k.startswith(("POCKET_", "ENABLE_"))}
        self.env = {**keep, "HOME": str(tmp / "home"), "PATH": f"{tmp}/bin:{os.environ['PATH']}",
                    "PREFIX": str(tmp / "usr"), "POCKET_ENV": str(self.envfile),
                    "POCKET_STATE_DIR": str(self.state), "POCKET_LOG_DIR": str(tmp / "logs")}

    def config(self, *lines):
        self.envfile.write_text("\n".join((f"DATA_DIR={self.tmp}/data", "CF_TUNNEL_TOKEN=x") + lines) + "\n")

    def install(self, *names):
        for n in names:
            (self.state / f"{n}.cmd").write_text("sleep\n300\n")

    def run(self, *args, **env):
        r = subprocess.run(["bash", str(REPO_ROOT / "scripts/start-stack.sh"), *args], env={**self.env, **env},
                           stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=60)
        assert r.returncode == 0, r.stderr
        return r.stdout + r.stderr

    def lib(self, code):
        return subprocess.run(["bash", "-c", f'. "{REPO_ROOT}/scripts/lib/common.sh"; load_env; {code}'],
                              env=self.env, stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=30)

    def running(self):
        """Installed services whose supervisor lives, the core left out."""
        out = self.lib('for f in "$POCKET_STATE_DIR"/*.pid; do n="$(basename "$f" .pid)"; '
                       '_supervisor_alive "$f" "$n" && echo "$n"; done; true').stdout
        return set(out.split()) - CORE

    def power_cut(self):
        """Everything is gone at once, and the pidfiles are still there."""
        for f in self.state.glob("*.pid"):
            try:
                os.killpg(int(f.read_text()), signal.SIGKILL)
            except (ProcessLookupError, ValueError):
                pass

    def again(self, how):
        if how == "--auto":
            self.power_cut()
        return self.run(how)


@pytest.fixture()
def stack(tmp_path):
    s = Stack(tmp_path)
    yield s
    s.power_cut()


BOTH_WAYS = pytest.mark.parametrize("how", ["--restart", "--auto"], ids=["restart", "reboot"])


@BOTH_WAYS
def test_a_module_that_is_off_stays_off(stack, how):
    stack.install("vaultwarden", "adminbot", "honeypot-watcher", "memos")
    stack.config("ENABLE_VAULTWARDEN=true", "ENABLE_ADMINBOT=true", "ENABLE_HONEYPOT=true", "ENABLE_MEMOS=true")
    stack.run()
    assert stack.running() == {"vaultwarden", "adminbot", "honeypot-watcher", "memos"}
    stack.config("ENABLE_VAULTWARDEN=true", "ENABLE_ADMINBOT=false  # for now", "ENABLE_HONEYPOT=no", "ENABLE_MEMOS=0")
    out = stack.again(how)
    assert stack.running() == {"vaultwarden"}
    assert "ENABLE_ADMINBOT=false" in out                    # says why
    assert not re.search(r"(adminbot|memos).*DOWN", out)     # off is not a failure
    stack.config("ENABLE_ADMINBOT=true", "ENABLE_MEMOS=true", "ENABLE_VAULTWARDEN=true", "ENABLE_HONEYPOT=true")
    stack.run()
    assert stack.running() == {"vaultwarden", "adminbot", "honeypot-watcher", "memos"}


def test_when_in_doubt_it_starts(stack):
    stack.install("my-own-thing", "memos", "gatus", "adminweb")
    stack.config("ENABLE_GATUS=")
    out = stack.run()
    assert stack.running() == {"my-own-thing", "memos", "gatus", "adminweb"}
    assert "ENABLE_MEMOS" in out and "ENABLE_GATUS" in out
    assert "ENABLE_ADMIN " not in out and "my-own-thing is" not in out


def test_a_plain_start_stops_nothing(stack):
    """The watchdog does this every 15 minutes."""
    stack.install("memos")
    stack.config("ENABLE_MEMOS=true")
    stack.run()
    stack.config("ENABLE_MEMOS=false")
    for args in ((), ("--auto",)):
        assert "--restart" in stack.run(*args)
        assert stack.running() == {"memos"}


def test_only_env_counts(stack):
    """Older panels export ENABLE_X=false for every app that .env doesn't mention."""
    stack.install("wallabag")
    stack.run("--auto", ENABLE_WALLABAG="false")
    assert stack.running() == {"wallabag"}


def test_parts_of_a_module_can_be_off(stack):
    stack.install("exobot", "exobot-waker", "mcp", "cloud-bot-news")
    stack.config("ENABLE_EXOBOT=true", "EXOBOT_UI=false", "ENABLE_MCP=true", "MCP_TRANSPORT=stdio", "ENABLE_CLOUD_BOTS=true")
    stack.run()
    assert stack.running() == {"exobot", "cloud-bot-news"}
    stack.config("ENABLE_EXOBOT=true", "EXOBOT_UI=true", "ENABLE_MCP=true", "MCP_TRANSPORT=both", "ENABLE_CLOUD_BOTS=false")
    stack.power_cut()
    stack.run()
    assert stack.running() == {"exobot", "exobot-waker", "mcp"}


@pytest.mark.parametrize("name,switch,line", [
    ("media-filter", "ENABLE_MEDIA_FILTER", "handle /_matrix/media/v3/download/* { reverse_proxy 127.0.0.1:8450 }"),
    ("auth-gw", "ENABLE_AUTH_GATEWAY", "forward_auth 127.0.0.1:9095 {"),
    ("auth-gw", "ENABLE_AUTH_GATEWAY", "forward_auth @gated 127.0.0.1:9095 {"),
])
def test_what_another_page_needs_keeps_running(stack, name, switch, line):
    """Without the filter nobody could load a picture; without the gateway nobody could open the app."""
    stack.install(name)
    stack.config(f"{switch}=false")
    (stack.caddy / "Caddyfile").write_text(f"\t{line}\n")
    out = stack.run("--auto")
    assert stack.running() == {name} and "still" in out
    (stack.caddy / "Caddyfile").write_text(f"\t# {line}\n")
    stack.run("--restart")
    assert stack.running() == set()


# ── addresses ────────────────────────────────────────────────────────────────

@BOTH_WAYS
def test_the_address_goes_and_comes_back(stack, how):
    mine = VHOST + "# my own change\n"
    for n in ("ittools", "memos", "byo-nas", "byo-old", "stickers"):
        (stack.apps / f"{n}.caddy").write_text(mine)
    stack.config("ENABLE_ITTOOLS=true", "ENABLE_MEMOS=true", "ENABLE_PROXY_ROUTES=true")
    stack.run()
    stack.config("ENABLE_ITTOOLS=false", "ENABLE_MEMOS=true", "ENABLE_PROXY_ROUTES=false")
    stack.again(how)
    assert {f.name for f in stack.apps.glob("*.caddy")} == {"memos.caddy", "stickers.caddy"}
    stack.config("ENABLE_ITTOOLS=true", "ENABLE_MEMOS=true", "ENABLE_PROXY_ROUTES=true",
                 'PROXY_ROUTES="cam=127.0.0.1:81 nas=127.0.0.1:5000"')
    stack.again(how)
    # A route that is no longer listed must not be published again.
    assert {f.name for f in stack.apps.glob("*.caddy")} == {"memos.caddy", "stickers.caddy", "ittools.caddy", "byo-nas.caddy"}
    assert (stack.apps / "ittools.caddy").read_text() == mine
    stack.config("ENABLE_PROXY_ROUTES=false")
    stack.again(how)
    stack.config("ENABLE_PROXY_ROUTES=true")
    stack.again(how)
    assert not list(stack.apps.glob("byo-*.caddy"))


def test_an_address_of_the_owner_is_not_touched(stack):
    (stack.apps / "gatus.caddy").write_text("http://status.example.org:8443 {\n\treverse_proxy 127.0.0.1:3001\n}\n")
    stack.config("ENABLE_GATUS=false")
    stack.run()
    assert (stack.apps / "gatus.caddy").exists()


def test_an_older_address_does_not_replace_a_newer_one(stack):
    (stack.apps / "memos.caddy").write_text(VHOST + "# old\n")
    stack.config("ENABLE_MEMOS=false")
    stack.run()
    (stack.apps / "memos.caddy").write_text(VHOST + "# written by the installer since\n")
    stack.config("ENABLE_MEMOS=true")
    stack.run("--restart")
    (stack.apps / "memos.caddy").unlink()
    stack.run("--restart")
    assert not (stack.apps / "memos.caddy").exists()


def test_a_stale_address_cannot_break_caddy(stack):
    (stack.apps / "dufs.caddy").write_text(VHOST)
    stack.config("ENABLE_DUFS=false")
    stack.run()
    stack.config("ENABLE_DUFS=true")
    stack.broken.write_text("exit 1\n")
    out = stack.run("--restart")
    assert not (stack.apps / "dufs.caddy").exists() and re.search("Caddy rejects.*dufs", out)
    stack.broken.unlink()
    stack.run("--restart")
    assert (stack.apps / "dufs.caddy").exists()


@pytest.mark.parametrize("crashes", [1, 2])
def test_a_crash_of_caddy_is_no_verdict_about_an_address(stack, crashes):
    (stack.apps / "dufs.caddy.off").write_text(VHOST)
    stack.config("ENABLE_DUFS=true")
    stack.broken.write_text(f'echo x >> "{stack.tmp}/asked"; [ "$(wc -l < "{stack.tmp}/asked")" -gt {crashes} ] || kill -SEGV $$\n')
    out = stack.run()
    assert (stack.apps / "dufs.caddy").exists() == (crashes == 1) and "rejects" not in out
    if crashes == 2:
        assert re.search("exit code 139.*dufs", out)
        stack.run("--restart")                   # it asks again, without the installer
        assert (stack.apps / "dufs.caddy").exists()


# ── the mapping ──────────────────────────────────────────────────────────────

UNKNOWN = ["matrix", "caddy", "cloudflared", "my-own-thing"]

@functools.lru_cache(None)
def _all_switches():
    names = [p.values[0] for p in _installed_by()] + UNKNOWN
    out = subprocess.run(["bash", "-c", f'. "{REPO_ROOT}/scripts/lib/common.sh"; '
                          'for n; do echo "$n" $(module_switches "$n"); done', "_", *names],
                         capture_output=True, text=True, timeout=20)
    return {ln.split()[0]: ln.split()[1:] for ln in out.stdout.splitlines()}


def _installed_by():
    """(service or vhost name, switch of the script that installs it)."""
    install = (REPO_ROOT / "scripts/install.sh").read_text(encoding="utf-8")
    switch = {path: f"ENABLE_{app}" for app, path in re.findall(r"\[([A-Z_]+)\]=\"(apps/[a-z-]+\.sh)\"", install)}
    for script in sorted((REPO_ROOT / "scripts/apps").glob("*.sh")) + sorted((REPO_ROOT / "scripts/steps").glob("*.sh")):
        rel = script.relative_to(REPO_ROOT / "scripts").as_posix()
        text = script.read_text(encoding="utf-8")
        gates = {switch[rel]} if rel in switch else set(re.findall(r"^ *&& \[ \"\$\{(ENABLE_\w+)|^if \[ \"\$\{(ENABLE_\w+)", text, re.M))
        gates = {g for pair in gates for g in ([pair] if isinstance(pair, str) else pair) if g}
        names = set(re.findall(r"^\s*supervise ([a-z][a-z-]*) --", text, re.M))
        names |= set(re.findall(r"cat > /etc/caddy/apps/([a-z-]+)\.caddy", text))
        for n in sorted(names):
            yield pytest.param(n, gates, id=n)


@pytest.mark.parametrize("name,gates", list(_installed_by()))
def test_every_service_and_address_knows_its_switch(name, gates):
    """A wrong switch here would silently stop somebody's app."""
    found = _all_switches()[name]
    assert found and found[0] in gates


@pytest.mark.parametrize("name", UNKNOWN)
def test_the_core_and_unknown_services_have_no_switch(name):
    assert _all_switches()[name] == []


# ── in use, but off in .env: apps that were installed by running their script ──



def script(stack, name, *args):
    return subprocess.run(["bash", str(REPO_ROOT / "scripts" / name), *args], env={**stack.env, "ADMIN_PASSWORD": "x"},
                          stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=60)


def test_an_update_names_the_apps_it_would_stop(stack):
    base = ("DOMAIN=example.org", "ADMIN_PASSWORD=x")
    stack.install("memos", "gatus", "vikunja")
    stack.config(*base, "ENABLE_VIKUNJA=true")
    stack.run()
    (stack.apps / "ittools.caddy").write_text(VHOST)
    (stack.apps / "searxng.caddy").write_text("# mine\nhttp://x.example.org {\n}\n")            # not from an installer
    stack.config(*base, "ENABLE_MEMOS=false", "ENABLE_ITTOOLS=false", "ENABLE_SEARXNG=false", "ENABLE_VIKUNJA=true")
    # Installed and off for a long time: nothing to say.
    stack.install("kavita")
    stack.envfile.write_text(stack.envfile.read_text() + "ENABLE_KAVITA=false\n")

    before = stack.running()
    r = script(stack, "install.sh", "--force")
    assert r.returncode != 0 and "nothing was done yet" in r.stderr
    said = r.stderr
    assert "memos (ENABLE_MEMOS=false)" in said and "ittools (ENABLE_ITTOOLS=false)" in said
    assert not any(n in said for n in ("gatus", "vikunja", "kavita", "searxng"))
    assert stack.running() == before
    (stack.state / "update-unfinished").touch()                      # the same if it goes on with an interrupted one
    r = script(stack, "install.sh")
    assert r.returncode != 0 and "nothing was done yet" in r.stderr and stack.running() == before

    (stack.tmp / "bin/proot-distro").write_text("#!/bin/sh\nexit 0\n")
    doctor = script(stack, "ops/doctor.sh").stdout
    assert "memos is in use" in doctor and "ENABLE_MEMOS=true" in doctor and "kavita is installed and switched off" in doctor
    check = script(stack, "install.sh", "--check")
    assert check.returncode == 0 and "memos (ENABLE_MEMOS=false)" in check.stderr


def test_an_owner_who_switched_an_app_off_is_not_stopped_for_long(stack):
    stack.install("memos")
    stack.run()
    stack.config("ENABLE_MEMOS=false")
    assert stack.lib("in_use_but_off").stdout == "ENABLE_MEMOS=false memos\n"
    stack.run("--restart")
    assert stack.lib("in_use_but_off").stdout == "" and stack.running() == set()


def test_a_filter_that_the_chat_goes_through_is_not_named(stack):
    """start-stack.sh leaves it on."""
    (stack.caddy / "Caddyfile").write_text("handle /x {\n\treverse_proxy 127.0.0.1:8450\n}\n")
    stack.install("media-filter")
    stack.run()
    stack.config("ENABLE_MEDIA_FILTER=false")
    assert stack.lib("in_use_but_off").stdout == ""
