"""tests/test_source_build_updates.py — updating the apps that are built on the phone.

Up to v1.1.0 pingvin.sh and searxng.sh kept any existing checkout, so a new pin
changed nothing. The real scripts run here against local git repositories, with
npm, node and the virtualenv replaced by stand-ins that copy a VERSION file.
"""
import os
import subprocess

import pytest

from fake_userland import Userland

PINS = ('PINGVIN_TAG="${PINGVIN_TAG:-v1.0.0}"\nSEARXNG_REF="${SEARXNG_REF:-master}"\n')
MAIN_TS = '  await app.listen(\n    parseInt(process.env.BACKEND_PORT || process.env.PORT || "8080"),\n  );\n'
NPM = """#!/bin/bash
case "$1 $2" in
  install*) mkdir -p node_modules ;;
  "run build")
    echo "$(cat ../VERSION) in $PWD, service $(cat "$POCKET_STATE_DIR/pingvin.pid" 2>/dev/null)" >> "$FAKE_ROOT/builds"
    [ "$(cat ../VERSION)" != "${BROKEN:-}" ] || exit 1
    case "$PWD" in
      */frontend) mkdir -p .next/server; cp ../VERSION .next/BUILD_ID ;;
      */backend)  mkdir -p dist/src; cat ../VERSION src/main.ts > dist/src/main.js ;;
    esac ;;
esac
"""
PYTHON = """#!/bin/bash
[ "$1 $2" = "-m venv" ] || exec /usr/bin/env -i PATH=/usr/bin:/bin python3 "$@"
mkdir -p "$3/bin"
printf '#!/bin/sh\\n[ -f "$(dirname "$0")/installed" ]\\n' > "$3/bin/python"
printf '#!/bin/sh\\necho "pip $*"; case "$*" in *" -e ."*) cp VERSION "$(dirname "$0")/installed" ;; esac\\n' > "$3/bin/pip"
chmod +x "$3/bin/python" "$3/bin/pip"
"""
FAST = {"POCKET_HEALTHY_SECS": "3", "POCKET_RESPAWN_MIN": "0", "UPDATE_POLL_SECS": "0.2"}


def git(repo, *args):
    who = {f"GIT_{r}_{k}": v for r in ("AUTHOR", "COMMITTER") for k, v in (("NAME", "t"), ("EMAIL", "t@example.org"))}
    return subprocess.run(["git", "-C", str(repo), *args], check=True, capture_output=True, text=True,
                          env={**os.environ, **who}).stdout.strip()


def upstream(path, files, versions):
    path.mkdir()
    git(path, "init", "-q", "-b", "master")
    git(path, "config", "uploadpack.allowAnySHA1InWant", "true")
    for v in versions:
        for name, text in {**files, "VERSION": v + "\n"}.items():
            (path / name).parent.mkdir(parents=True, exist_ok=True)
            (path / name).write_text(text)
        git(path, "add", "-A")
        git(path, "commit", "-qm", v)
        git(path, "tag", v)
    return f"file://{path}"


@pytest.fixture()
def box(tmp_path):
    u = Userland(tmp_path, PINS, "ENABLE_PINGVIN=true\nENABLE_SEARXNG=true\nADMIN_PASSWORD=long-enough-pw\n")
    u.env.update(FAST, PINGVIN_REPO=upstream(tmp_path / "pv.git", {"backend/src/main.ts": MAIN_TS, "frontend/x": ""},
                                             ("v1.0.0", "v2.0.0")),
                 SEARXNG_REPO=upstream(tmp_path / "sx.git", {"searx/webapp.py": ""}, ("one",)))
    u.stub("npm", NPM)
    u.stub("npx", "#!/bin/sh\nexit 0\n")
    u.stub("node", "#!/bin/sh\nexit 0\n")
    u.stub("python3", PYTHON)
    u.stub("uwsgi", "#!/bin/sh\n")
    u.stub("ss", "#!/bin/sh\necho 'LISTEN 0 1 127.0.0.1:8080 0.0.0.0:*'\necho 'LISTEN 0 1 127.0.0.1:3333 0.0.0.0:*'\n")
    yield u
    u.stop_all()


def pingvin(u):
    pv = u.root / "opt/pingvin"
    js = (pv / "backend/dist/src/main.js").read_text()
    assert 'BIND_HOST || "127.0.0.1"' in js                      # never build a backend that listens on the LAN
    assert (pv / "frontend/.next/BUILD_ID").read_text() == js.splitlines()[0] + "\n"
    return js.splitlines()[0]


def builds(u):
    return (u.root / "builds").read_text().splitlines()


def leftovers(u):
    return [p.name for p in (u.root / "opt").glob("*.pocket-*")]


def install_pingvin(u):
    r = u.run("apps/pingvin.sh")
    assert r.returncode == 0, r.stderr
    assert pingvin(u) == "v1.0.0" and u.running("pingvin")
    (u.root / "opt/pingvin/data").mkdir(exist_ok=True)
    (u.root / "opt/pingvin/data/pingvin-share.db").write_text("my shares")


def test_pingvin_gets_the_new_version_and_keeps_its_database(box):
    install_pingvin(box)
    pid = (box.state / "pingvin.pid").read_text().strip()
    r = box.run("ops/update.sh", "pingvin", "--to", "v2.0.0", "--confirm")
    assert r.returncode == 0, r.stderr
    assert pingvin(box) == "v2.0.0"
    assert (box.root / "opt/pingvin/data/pingvin-share.db").read_text() == "my shares"
    assert builds(box)[-1].endswith(f"service {pid}")            # the old version ran during the build
    assert box.running("pingvin") and leftovers(box) == []


def test_a_pingvin_that_crashes_is_swapped_back_without_a_build(box):
    """The new version migrates the database and then dies."""
    install_pingvin(box)
    pv = box.root / "opt/pingvin"
    service = (f'grep -q v1 "{pv}/backend/dist/src/main.js" && exec sleep 300; '
               f'echo migrated > "{pv}/data/pingvin-share.db"; exit 1')
    r = box.run("ops/update.sh", "pingvin", "--to", "v2.0.0", "--confirm", FAKE_SERVICE=service)
    assert r.returncode != 0 and "v1.0.0 is back and running" in r.stderr
    assert pingvin(box) == "v1.0.0"
    assert (pv / "data/pingvin-share.db").read_text() == "my shares"
    assert len(builds(box)) == 4 and leftovers(box) == []


def test_a_failed_pingvin_build_leaves_the_old_version_alone(box):
    install_pingvin(box)
    r = box.run("ops/update.sh", "pingvin", "--to", "v2.0.0", "--confirm", BROKEN="v2.0.0")
    assert r.returncode != 0
    assert pingvin(box) == "v1.0.0" and box.running("pingvin")
    r = box.run("ops/update.sh", "pingvin", "--to", "v2.0.0", "--confirm")
    assert r.returncode == 0 and pingvin(box) == "v2.0.0"


def test_a_pingvin_built_by_an_older_release_is_not_built_again(box):
    install_pingvin(box)
    pv = box.root / "opt/pingvin"
    (pv / ".pocket-ref").unlink()
    git(pv, "tag", "v1.0.0", "HEAD")                              # `git clone --branch` leaves the tag
    assert box.run("apps/pingvin.sh").returncode == 0
    assert len(builds(box)) == 2
    box.pins(PINS.replace("v1.0.0", "v2.0.0"))                    # a new release moves the pin
    assert box.run("apps/pingvin.sh").returncode == 0
    assert pingvin(box) == "v2.0.0"


def test_a_swap_that_was_killed_half_way_loses_nothing(box):
    install_pingvin(box)
    opt = box.root / "opt"
    (opt / "pingvin").rename(opt / "pingvin.pocket-prev")
    assert box.run("apps/pingvin.sh").returncode == 0
    assert (opt / "pingvin/data/pingvin-share.db").read_text() == "my shares"


def test_searxng_follows_the_branch_only_when_asked(box):
    installed = box.root / "opt/searxng-venv/bin/installed"
    assert box.run("apps/searxng.sh").returncode == 0
    assert installed.read_text() == "one\n"
    sx = box.tmp / "sx.git"
    (sx / "VERSION").write_text("two\n")
    git(sx, "commit", "-qam", "two")
    assert box.run("apps/searxng.sh").returncode == 0
    assert installed.read_text() == "one\n"
    r = box.run("ops/update.sh", "searxng", "--to", "master", "--confirm")
    assert r.returncode == 0, r.stderr
    assert installed.read_text() == "two\n" == (box.root / "opt/searxng/VERSION").read_text()
    r = box.run("ops/update.sh", "searxng", "--to", git(sx, "rev-parse", "HEAD~1"), "--confirm")
    assert r.returncode == 0, r.stderr
    assert installed.read_text() == "one\n" and leftovers(box) == []


def test_a_searxng_that_crashes_goes_back_on_the_same_branch(box):
    assert box.run("apps/searxng.sh").returncode == 0
    sx = box.tmp / "sx.git"
    (sx / "VERSION").write_text("two\n")
    git(sx, "commit", "-qam", "two")
    service = f'grep -q one "{box.root}/opt/searxng/VERSION" && exec sleep 300; exit 1'
    r = box.run("ops/update.sh", "searxng", "--to", "master", "--confirm", FAKE_SERVICE=service)
    assert r.returncode != 0 and "is back and running" in r.stderr
    assert (box.root / "opt/searxng-venv/bin/installed").read_text() == "one\n"
    assert box.running("searxng")
