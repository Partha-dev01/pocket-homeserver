"""tests/test_update_php_apps.py — update.sh with the installers that stop php-fpm themselves.

webmail and Wallabag stop their old pool, start the new one and share one index.php or
code folder between versions. A rollback has to end with the old version being served.
"""
import re
import shutil
import sqlite3
import subprocess
from pathlib import Path

import pytest

from test_app_installers import FPM, Phone, pack, phone  # noqa: F401  (phone is a fixture)

CASES = {   # component, flag, pin prefix, installer, service, where the version shows
    "wallabag": ("WALLABAG_VERSION", "WALLABAG_SHA256", "apps/wallabag.sh", "wallabag", "opt/wallabag/web/app.php"),
    "snappymail": ("SNAPPYMAIL_VERSION", "SNAPPYMAIL_SHA256", "steps/86-install-webmail.sh", "snappymail-fpm", "opt/snappymail/index.php"),
}


@pytest.fixture(params=CASES)
def app(phone, request):   # noqa: F811
    name = request.param
    ver, sha, script, service, shows = CASES[name]
    sums = {}       # sizes differ, because rsync skips a file with the same size and time
    for v in ("1", "2"):
        sums[v] = pack(phone.data / "binaries/wallabag-{}.tar.gz".format(v), {
            f"wallabag-{v}/web/app.php": f"'{v}'" + " " * int(v), f"wallabag-{v}/bin/console": ""}) if name == "wallabag" else \
            pack(phone.data / f"snappymail-{v}.tar.gz", {"index.php": f"define('APP_VERSION', '{v}');",
                                                        f"snappymail/v/{v}/include.php": ""})
    env = Path(phone.env["POCKET_ENV"])
    env.write_text("".join(line for line in env.read_text().splitlines(True) if not line.startswith((ver, sha)))
                   + "ENABLE_WALLABAG=true\nSNAPPYMAIL_URL=file://" + str(phone.data) + "/snappymail-${SNAPPYMAIL_VERSION}.tar.gz\n")
    (phone.repo / "config/versions.env").write_text(f'{ver}="${{{ver}:-1}}"\n{sha}="${{{sha}:-{sums["1"]}}}"\n'
                                                    f"SNAPPYMAIL_URL=file://{phone.data}/snappymail-${{SNAPPYMAIL_VERSION:-}}.tar.gz\n")
    env.write_text(re.sub(r"SNAPPYMAIL_URL=.*\n", "", env.read_text()))
    phone.env.update(POCKET_HEALTHY_SECS="3", POCKET_RESPAWN_MIN="0", UPDATE_POLL_SECS="0.2")
    phone.install(script)
    # The stand-in for php makes none of the data that a real installation has, and without it update.sh refuses.
    kept = Path(phone.env["HOME"]) / ".pocket/wallabag/db/wallabag.sqlite" if name == "wallabag" else \
        phone.data / "snappymail/_data_/_default_/configs/application.ini"
    kept.parent.mkdir(parents=True, exist_ok=True)
    if name == "wallabag":
        db = sqlite3.connect(kept)
        db.execute("CREATE TABLE IF NOT EXISTS wallabag_user (id INTEGER, username TEXT)")
        db.execute("INSERT INTO wallabag_user VALUES (1, 'alice')")
        db.commit()
        db.close()
    else:
        kept.write_text("[webmail]\ntitle = \"Mail\"\n")
    shown = phone.root / shows
    assert "'1'" in shown.read_text()

    def update(**extra):
        return subprocess.run(["bash", str(phone.repo / "scripts/ops/update.sh"), name, "--to", "2", "--sha256", sums["2"], "--confirm"],
                              env={**phone.env, **extra}, stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=90)
    phone.update, phone.shown, phone.service, phone.kept = update, shown, service, kept
    return phone


def pools(p):
    r = subprocess.run([str(p.root.parent / "bin/pgrep"), "-f", "^php-fpm: "], env=p.env)
    return r.returncode == 0


@pytest.mark.skipif(not shutil.which("zstd"), reason="zstd not installed")
def test_a_version_that_does_not_run_is_replaced_by_the_old_one(app):
    old = app.pid(app.service)
    fpm = app.root.parent / "bin/php-fpm8.4"
    nap = app.root.parent / "bin/sleep"                          # the step waits 20 x 1 s for a pool that never comes
    nap.write_text('#!/bin/sh\n[ "$1" = 1 ] && set -- 0.05\nexec /usr/bin/sleep "$@"\n')
    nap.chmod(0o755)
    fpm.write_text(FPM.replace("import os, re, signal, socket, sys\n",
                               f"import os, re, signal, socket, sys\nif \"'2'\" in open({str(app.shown)!r}).read(): sys.exit(1)\n", 1))
    r = app.update()
    assert r.returncode != 0 and "1 is back and running" in r.stderr, r.stderr[-1500:]
    assert "'2'" not in app.shown.read_text() and "'1'" in app.shown.read_text() and pools(app) and app.pid(app.service) != old
    assert " 2 is installed" in r.stderr                          # it had really been replaced
    assert app.bash(f"is_degraded {app.service}").returncode != 0


@pytest.mark.skipif(not shutil.which("zstd"), reason="zstd not installed")
def test_an_app_that_has_lost_its_data_is_not_updated(app):
    """The new version would begin with an empty database, and nobody would notice that the old one was gone."""
    app.kept.unlink()
    r = app.update()
    assert r.returncode != 0 and "WITHOUT ITS DATA" in r.stderr and "refusing to update" in r.stderr, r.stderr[-1500:]
    assert "'1'" in app.shown.read_text() and " 2 is installed" not in r.stderr


@pytest.mark.skipif(not shutil.which("zstd"), reason="zstd not installed")
@pytest.mark.parametrize("left", ["empty folders", "nothing"])
def test_an_app_whose_folder_is_empty_or_gone_is_not_updated(app, left):
    """No file at all counted as "nothing to save", so it was updated without a word."""
    name = "wallabag" if "wallabag" in str(app.kept) else "snappymail"
    ops = lambda script, *args: subprocess.run(["bash", str(app.repo / "scripts/ops" / script), *args], env=app.env, stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=90)  # noqa: E731
    r = ops("backup-apps.sh", name)
    assert r.returncode == 0, r.stderr
    folder = Path(app.env["HOME"]) / ".pocket/wallabag" if name == "wallabag" else app.data / "snappymail"
    aside = folder.with_name("aside")
    folder.rename(aside)
    if left == "empty folders":
        (folder / "db").mkdir(parents=True)
    r = app.update()
    assert r.returncode != 0 and "was not updated: its data is gone" in r.stderr, r.stderr[-1500:]
    assert "'1'" in app.shown.read_text() and " 2 is installed" not in r.stderr
    archive = re.search(rf"restore-app\.sh {name} --from=(\S+{name}-\S+\.tar\.zst) --confirm=RESTORE-APP", r.stderr)[1]
    assert Path(archive).is_file() and Path(archive + ".keep").is_file()
    if left == "nothing":                                   # the command that it names, and then the update
        r = ops("restore-app.sh", name, f"--from={archive}", "--confirm=RESTORE-APP")
        assert r.returncode == 0 and app.kept.is_file(), r.stderr
    else:                                                   # switched off in so many words: then it was meant so
        shutil.rmtree(folder)
        env = Path(app.env["POCKET_ENV"])
        env.write_text(re.sub(r"(?m)^ENABLE_(WALLABAG|EMAIL)=.*\n", "", env.read_text()) + f"ENABLE_{'WALLABAG' if name == 'wallabag' else 'EMAIL'}=false\n")
    assert "its data is gone" not in app.update().stderr
