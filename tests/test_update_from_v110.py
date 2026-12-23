"""tests/test_update_from_v110.py — what an update must replace on a phone with v1.1.0."""
import os
import subprocess

import pytest

from fake_userland import Userland

LAUNCHER = """#!/data/data/com.termux/files/usr/bin/bash
termux-wake-lock 2>/dev/null || true
rm -f "{state}"/*.pid 2>/dev/null || true
exec bash "{repo}/scripts/start-stack.sh" >> "{logs}/boot.log" 2>&1
"""


@pytest.fixture()
def box(tmp_path):
    u = Userland(tmp_path)
    (u.state / "caddy-apt-2.11.9.done").touch()
    u.stub("caddy", f'#!/bin/bash\n[ "$1" = validate ] && grep -q broken "$3" && exit 1\nexit 0\n')
    u.caddyfile = u.root / "etc/caddy/Caddyfile"
    u.caddyfile.write_text("# in use\n")
    u.rendered = u.repo / "config/rendered/Caddyfile"
    u.rendered.parent.mkdir()
    u.rendered.write_text("# from v1.1.0\n")
    os.utime(u.rendered, (1_700_000_000,) * 2)
    yield u
    u.stop_all()


def test_step_30_alone_deploys_the_new_template(box):
    r = box.run("steps/30-install-caddy.sh")
    assert r.returncode == 0, r.stderr
    assert "@stranger" in box.caddyfile.read_text()


def test_the_config_is_rendered_before_it_is_deployed(box):
    """Also for a change in .env, which leaves the template as it is."""
    plan = box.run("install.sh", "--check", ADMIN_PASSWORD="x").stderr
    assert plan.index("render-config") < plan.index("30-install-caddy") < plan.index("40-install-matrix")


def test_a_config_that_caddy_rejects_is_not_put_in_place(box):
    (box.repo / "config/Caddyfile.tmpl").write_text("# broken\n")
    r = box.run("steps/30-install-caddy.sh")
    assert r.returncode != 0 and "stays in use" in r.stderr
    assert box.caddyfile.read_text() == "# in use\n"


def test_force_runs_what_it_has_installed(box):
    """All steps are stand-ins here; the start is the real one."""
    for step in (box.repo / "scripts/steps").glob("*.sh"):
        step.write_text("exit 0\n")
    (box.repo / "scripts/ops/doctor.sh").write_text("exit 0\n")
    box.dotenv("ADMIN_PASSWORD=x\n")
    assert box.run("install.sh").returncode == 0
    pids = {n: (box.state / f"{n}.pid").read_text() for n in ("matrix", "caddy", "cloudflared")}
    assert box.run("install.sh").returncode == 0
    assert {n: (box.state / f"{n}.pid").read_text() for n in pids} == pids         # a plain run disturbs nothing
    box.run("ops/panic-soft.sh")
    assert box.run("install.sh", "--force").returncode == 0
    assert all(box.running(n) and (box.state / f"{n}.pid").read_text() != pids[n] for n in pids)


@pytest.mark.parametrize("level,left", [("soft", {"matrix", "caddy"}), ("hard", set())])
def test_the_old_boot_launcher_does_not_end_a_panic(box, level, left):
    boot = box.home / ".termux/boot/00-pocket-homeserver.sh"
    boot.parent.mkdir(parents=True)
    boot.write_text(LAUNCHER.format(state=box.state, repo=box.repo, logs=box.logs))
    boot.chmod(0o700)
    assert box.run("start-stack.sh").returncode == 0
    assert box.run(f"ops/panic-{level}.sh").returncode == 0
    box.lib("unsupervise matrix caddy")                          # the reboot
    subprocess.run(["bash", str(boot)], env=box.env, timeout=60)
    assert {n for n in ("matrix", "caddy", "cloudflared") if box.running(n)} == left
    assert os.access(boot, os.X_OK) and boot.read_text().count("--auto") == 1
