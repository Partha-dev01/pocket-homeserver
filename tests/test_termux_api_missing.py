"""tests/test_termux_api_missing.py — a phone without the Termux:API app.

The installer always installs the `termux-api` package, but the Android app is a
separate download. Without it every termux-api command waits for an answer that
never comes. HANGS stands in for that: the real one also waits through a child.
"""
import subprocess

import pytest

from fake_userland import REPO_ROOT, Userland

HANGS = '#!/bin/bash\necho "$0 $*" >> "$FAKE_ARGV"\nsleep 300 & wait\n'
WORKS = '#!/bin/bash\necho "$*" >> "$FAKE_ARGV"\n[ "$1" != --pending ] || echo "Pending Job 4242: watchdog"\n'


@pytest.fixture()
def box(tmp_path):
    u = Userland(tmp_path, "", "ADMIN_PASSWORD=long-enough-pw\n")
    for step in (u.repo / "scripts/steps").glob("*.sh"):
        if step.name != "75-install-boot.sh":
            step.write_text("exit 0\n")
    (u.repo / "scripts/ops/doctor.sh").write_text("exit 0\n")
    u.stub("pkg", "#!/bin/sh\nexit 0\n")
    u.env["TERMUX_API_WAIT_SECS"] = "1"
    yield u
    u.stop_all()


def test_the_installer_goes_on_and_says_what_is_missing(box):
    box.stub("termux-job-scheduler", HANGS)
    r = box.run("install.sh", timeout=25)
    assert r.returncode == 0, r.stderr
    assert "install plan complete" in r.stderr and box.running("matrix")
    assert "Termux:API app" in r.stderr and "15 minutes" in r.stderr
    assert "scripts/steps/75-install-boot.sh" in r.stderr               # how to finish later
    assert "watchdog registered" not in r.stderr and "+ self-heal watchdog" not in r.stderr
    assert (box.home / ".termux/boot/00-pocket-homeserver.sh").exists()
    assert box.argv.read_text().count("termux-job-scheduler") == 1       # asked once, not again for --pending


def test_no_stray_process_is_left_behind(box):
    box.stub("termux-job-scheduler", HANGS)
    box.run("steps/75-install-boot.sh", timeout=25)
    assert subprocess.run(["pgrep", "-f", str(box.bin / "termux-job-scheduler")], capture_output=True).returncode != 0


@pytest.mark.parametrize("scheduler", [None, HANGS])
def test_the_same_advice_with_and_without_the_package(box, scheduler):
    if scheduler:
        box.stub("termux-job-scheduler", scheduler)
    r = box.run("steps/75-install-boot.sh", timeout=25)
    assert r.returncode == 0 and "Termux:API app" in r.stderr and "scripts/steps/75-install-boot.sh" in r.stderr


def test_with_the_app_the_watchdog_is_registered(box):
    box.stub("termux-job-scheduler", WORKS)
    r = box.run("steps/75-install-boot.sh", timeout=25)
    assert r.returncode == 0 and "watchdog registered" in r.stderr and "Termux:API app" not in r.stderr
    assert "--job-id 4242 --period-ms 900000 --persisted true" in box.argv.read_text()


@pytest.mark.parametrize("scheduler,passes", [(HANGS, False), (WORKS, True)])
def test_doctor_reports_the_watchdog_not_the_package(box, scheduler, passes):
    (box.repo / "scripts/ops/doctor.sh").write_text((REPO_ROOT / "scripts/ops/doctor.sh").read_text(encoding="utf-8"))
    box.stub("termux-job-scheduler", scheduler)
    r = box.run("ops/doctor.sh", timeout=25, FAKE_SERVICE="exit 0", TERMUX_VERSION="test")
    out = r.stdout + r.stderr
    assert ("watchdog is registered" in out) == passes
    assert ("75-install-boot.sh" in out) == (not passes)


def on_device(script, box, *args, stdin=""):
    env = {**box.env, "POCKET_ROOT": str(box.repo), "PATH": f"{box.bin}:/usr/bin:/bin", "TMPDIR": str(box.tmp)}
    return subprocess.run(["bash", str(REPO_ROOT / "scripts/sites" / script), *args], env=env, input=stdin,
                          capture_output=True, text=True, timeout=25)


def test_the_deploy_widget_says_that_the_app_is_missing(box):
    for name in ("termux-storage-get", "termux-toast", "termux-notification"):
        box.stub(name, HANGS)
    r = on_device("pocket-deploy-widget.sh", box, stdin="myblog\n")
    assert r.returncode == 1 and "Termux:API" in r.stderr and "F-Droid" in r.stderr
    assert "termux-storage-get" not in box.argv.read_text()


def test_a_shared_zip_is_deployed_even_if_nobody_can_be_notified(box):
    for name in ("termux-toast", "termux-notification"):
        box.stub(name, HANGS)
    (box.repo / "scripts/sites/site-deploy.sh").write_text(f'echo "$1" > "{box.tmp}/deployed"\n')
    zipped = box.tmp / "site.zip"
    zipped.write_bytes(b"PK")
    r = on_device("pocket-share-hook.sh", box, str(zipped), stdin="myblog\n")
    assert r.returncode == 0 and "myblog deployed" in r.stderr
    assert (box.tmp / "deployed").read_text() == "myblog\n"
