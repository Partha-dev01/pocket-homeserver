"""tests/test_stop_ends_the_program.py — a stopped service is really gone.

unsupervise() sent the signal and returned. The Matrix server sometimes hangs in its
own shutdown and keeps the database lock, so after a restart every new one ended
with "Resource temporarily unavailable" until somebody killed the old one. Backups
waited a fixed 2 s and copied a database that could still be open.

The real scripts run; the services are small bash programs that stop badly.
"""
import os
import subprocess
import time

import pytest

from fake_userland import Userland

# The Matrix server: one at a time, because of its lock. HANG: it ignores the signal.
# Otherwise it needs SLOW seconds, and the last thing it does is to write its database.
MATRIX = r"""
exec 9>"$FAKE_ROOT/lock"
flock -n 9 || { echo "lock file: Resource temporarily unavailable"; exit 1; }
echo open > "$FAKE_ROOT/var/lib/conduwuit/db/CURRENT"
if [ -n "$HANG" ]; then trap "" TERM; else trap 'sleep "$SLOW" 9>&-; echo complete > "$FAKE_ROOT/var/lib/conduwuit/db/CURRENT"; exit 0' TERM; fi
echo "matrix is up"
while :; do sleep 0.1 9>&-; done
"""
# Caddy and cloudflared answer the open requests before they end. One is open as long
# as the file "request" is there.
CARRIER = r"""
trap 'while [ -e "$FAKE_ROOT/request" ]; do sleep 0.1; done; echo "NAME ended by itself"; exit 0' TERM
echo "NAME is up"
while :; do sleep 0.1; done
"""


class Phone(Userland):
    def __init__(self, tmp, **service):
        super().__init__(tmp)
        for name, text in (("matrix", MATRIX), ("caddy", CARRIER), ("cloudflared", CARRIER)):
            (self.tmp / f"{name}.sh").write_text(text.replace("NAME", name))
        (self.root / "var/lib/conduwuit/db").mkdir(parents=True)
        self.env.update({"HANG": "", "SLOW": "0", "POCKET_RESPAWN_MIN": "1", **service})
        self.env["FAKE_SERVICE"] = (f'case "$FAKE_CMD" in *conduwuit*) n=matrix ;; *cloudflared*) n=cloudflared ;; *) n=caddy ;; esac; '
                                    f'exec -a "proot $FAKE_CMD" bash "{self.tmp}/$n.sh"')     # proot shows the whole command

    def log(self, name):
        path = self.logs / f"{name}.log"
        return path.read_text() if path.exists() else ""

    def ups(self, name="matrix"):
        return self.log(name).count(f"{name} is up")

    def app(self, name, code):
        """A service of ours that runs `code`."""
        (self.tmp / f"{name}.sh").write_text(code)
        (self.state / f"{name}.cmd").write_text(f"bash\n{self.tmp}/{name}.sh\n")

    def alive(self, name):
        return subprocess.run(["pgrep", "-f", f"{self.tmp}/{name}.sh"], capture_output=True).returncode == 0


def until(ready, seconds=15):
    end = time.time() + seconds
    while time.time() < end and not ready():
        time.sleep(0.05)
    return ready()


@pytest.fixture()
def phone(tmp_path):
    made = []

    def make(**service):
        p = Phone(tmp_path, **service)
        made.append(p)
        r = p.run("start-stack.sh")
        assert r.returncode == 0, r.stderr
        assert until(lambda: p.ups() == 1 and p.ups("caddy") == 1 and p.ups("cloudflared") == 1)
        return p

    yield make
    for p in made:
        subprocess.run(["pkill", "-KILL", "-f", str(tmp_path)])


@pytest.mark.parametrize("cmd", [("ops/restart.sh", "matrix"), ("start-stack.sh", "--restart")], ids=["one", "all"])
def test_a_server_that_hangs_in_its_shutdown_can_be_restarted(phone, cmd):
    p = phone(HANG="yes", POCKET_STOP_SECS="1")
    r = p.run(*cmd)
    assert r.returncode == 0, r.stderr
    assert until(lambda: p.ups() == 2), p.log("matrix")
    assert "unavailable" not in p.log("matrix")


def test_a_hard_panic_ends_a_server_that_hangs(phone):
    p = phone(HANG="yes", POCKET_STOP_SECS="1")
    assert p.run("ops/panic-hard.sh").returncode == 0
    assert not p.alive("matrix")


@pytest.mark.parametrize("script,service", [("ops/backup-db.sh", {"SLOW": "3"}), ("ops/backup-all.sh", {"SLOW": "3"}),
                                            ("ops/backup-db.sh", {"HANG": "yes", "POCKET_STOP_SECS": "1"})],
                         ids=["db", "all", "db-hangs"])
def test_the_database_is_copied_after_the_server_has_ended(phone, script, service):
    p = phone(**service)
    # What was the state when the copy began?
    p.stub("tar", '#!/bin/bash\nflock -n "$FAKE_ROOT/lock" echo closed >> "$FAKE_ROOT/../at-copy" || echo "still open" >> "$FAKE_ROOT/../at-copy"\n'
                  'exec /usr/bin/tar "$@"\n')
    r = p.run(script)
    assert (p.root.parent / "at-copy").read_text().split("\n")[0] == "closed", r.stderr
    assert r.returncode == 0, r.stderr
    assert until(lambda: p.ups() == 2)


def test_several_services_are_waited_for_together(phone):
    p = phone()
    for n in ("one", "two", "three", "four"):
        p.app(n, "trap 'sleep 2; exit 0' TERM\nwhile :; do sleep 0.1; done\n")
    p.run("start-stack.sh")
    assert until(lambda: all(p.alive(n) for n in ("one", "two", "three", "four")))
    time.sleep(0.3)
    began = time.time()
    assert p.run("ops/panic-hard.sh").returncode == 0
    assert time.time() - began < 6
    assert not any(p.alive(n) for n in ("one", "two", "three", "four"))


def test_a_stop_right_after_a_start_finds_the_service(tmp_path):
    """The supervisor writes its pidfile itself. On a busy phone that takes a moment."""
    p = Phone(tmp_path)
    p.stub("setsid", '#!/bin/sh\nsleep 0.3\nexec /usr/bin/setsid "$@"\n')
    p.app("vaultwarden", "while :; do sleep 0.1; done\n")
    r = p.lib(f'supervise vaultwarden -- bash "{p.tmp}/vaultwarden.sh"; unsupervise vaultwarden')
    try:
        assert "stopped: vaultwarden" in r.stderr
        time.sleep(0.5)
        assert not p.alive("vaultwarden")
    finally:
        subprocess.run(["pkill", "-KILL", "-f", str(tmp_path)])


@pytest.mark.parametrize("name", ["caddy", "cloudflared"])
def test_a_restart_asked_for_through_the_web_can_answer(phone, name):
    """The panel's answer travels through Caddy and the tunnel. Waiting for them would
    wait for the page that waits for the restart."""
    p = phone()
    (p.root / "request").touch()
    began = time.time()
    assert p.run("ops/restart.sh", name).returncode == 0
    assert time.time() - began < 4
    assert until(lambda: p.ups(name) == 2)
    assert "ended by itself" not in p.log(name)
    (p.root / "request").unlink()                      # the page has arrived
    assert until(lambda: f"{name} ended by itself" in p.log(name))


def test_an_old_web_server_does_not_stay_for_ever(phone):
    p = phone(POCKET_DRAIN_SECS="1")
    (p.root / "request").touch()                       # for example a websocket
    old = p.lib('cat "$POCKET_STATE_DIR/caddy.pid"').stdout.strip()
    p.run("ops/restart.sh", "caddy")
    assert until(lambda: subprocess.run(["pgrep", "-g", old], capture_output=True).returncode != 0, 5)


@pytest.mark.parametrize("level", ["soft", "hard"])
def test_a_panic_cuts_open_connections(phone, level):
    """cloudflared goes on with open requests for up to 30 s after the signal."""
    p = phone()
    (p.root / "request").touch()
    began = time.time()
    r = p.run(f"ops/panic-{level}.sh")
    assert r.returncode == 0, r.stderr
    assert until(lambda: not p.alive("cloudflared"), 6)
    assert time.time() - began < 6


def test_a_hard_panic_from_the_mcp_server_stops_everything(phone):
    """It runs as a child of that server, whose own turn came before most of the apps."""
    p = phone()
    p.app("mcp", f'until [ -e "{p.tmp}/go" ]; do sleep 0.1; done\nbash "{p.repo}/scripts/ops/panic-hard.sh"\nsleep 300\n')
    p.app("vaultwarden", "while :; do sleep 0.1; done\n")
    p.app("adminweb", "while :; do sleep 0.1; done\n")
    p.run("start-stack.sh")
    assert until(lambda: p.alive("mcp") and p.alive("vaultwarden") and p.alive("adminweb"))
    (p.tmp / "go").touch()
    assert until(lambda: not p.alive("mcp"))
    assert not p.alive("vaultwarden") and not p.alive("matrix")
    assert p.alive("adminweb")


def test_the_mcp_server_can_restart_itself(phone):
    p = phone()
    p.app("mcp", f'echo x >> "{p.tmp}/starts"\nif [ ! -e "{p.tmp}/done" ]; then touch "{p.tmp}/done"; bash "{p.repo}/scripts/ops/restart.sh" mcp 2>&1 | cat; fi\nsleep 300\n')
    p.run("start-stack.sh")
    assert until(lambda: (p.tmp / "starts").exists() and (p.tmp / "starts").read_text().count("x") == 2)
    assert until(lambda: p.running("mcp"))


def test_a_restart_works_where_proc_cannot_be_read(phone):
    """Then the script can't know its process group. With no pidfile either, "nothing" is
    not the same service, and it must not start itself again and again."""
    p = phone()
    p.stub("cat", '#!/bin/bash\ncase "$1" in /proc/*/stat) exit 1 ;; esac\nexec /usr/bin/cat "$@"\n')
    p.app("vaultwarden", "while :; do sleep 0.1; done\n")
    assert p.run("ops/restart.sh", "vaultwarden", timeout=15).returncode == 0
    assert until(lambda: p.alive("vaultwarden"))


def kill_only_the_supervisor(p, name):
    """Android kills single processes when memory is short."""
    pid = (p.state / f"{name}.pid").read_text().strip()
    os.kill(int(pid), 9)
    assert until(lambda: not p.running(name))
    assert p.alive(name)


@pytest.mark.parametrize("watchdog_came_by", [False, True])
def test_a_panic_reaches_a_tunnel_that_lost_its_supervisor(phone, watchdog_came_by):
    p = phone()
    kill_only_the_supervisor(p, "cloudflared")
    if watchdog_came_by:
        p.run("watchdog.sh")
        assert until(lambda: p.ups("cloudflared") == 2)
    assert p.run("ops/panic-soft.sh").returncode == 0
    assert until(lambda: not p.alive("cloudflared"), 6)


def test_a_server_that_lost_its_supervisor_is_replaced(phone):
    """The second one could not get the lock and was reported as crash-looping."""
    p = phone()
    kill_only_the_supervisor(p, "matrix")
    p.run("watchdog.sh")
    assert until(lambda: p.ups() == 2)
    assert "unavailable" not in p.log("matrix")
    assert p.running("matrix")


def test_the_database_of_a_server_without_supervisor_is_copied_after_its_end(phone):
    p = phone()
    kill_only_the_supervisor(p, "matrix")
    assert p.run("ops/backup-db.sh").returncode == 0
    assert (p.root / "var/lib/conduwuit/db/CURRENT").read_text() == "open\n" and p.ups() == 2      # the new one
    assert "unavailable" not in p.log("matrix")


def test_a_number_from_before_a_reboot_is_not_a_service(phone):
    """The same process group now belongs to something else."""
    p = phone()
    other = subprocess.Popen(["setsid", "bash", "-c", "sleep 60 & sleep 60"])
    try:
        time.sleep(0.3)
        (p.state / "vaultwarden.cmd").write_text("proot-distro\nlogin\n/opt/vaultwarden/vaultwarden\n")
        (p.state / "vaultwarden.pid").write_text(f"{other.pid}\n")
        assert "not running: vaultwarden" in p.lib("unsupervise vaultwarden").stderr
        os.kill(other.pid, 9)                          # and now that its first process is gone
        other.wait()
        (p.state / "vaultwarden.pid").write_text(f"{other.pid}\n")
        assert "not running: vaultwarden" in p.lib("unsupervise vaultwarden").stderr
        os.killpg(other.pid, 0)                        # still there
    finally:
        os.killpg(other.pid, 9)
