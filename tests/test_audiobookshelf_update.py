"""tests/test_audiobookshelf_update.py — Audiobookshelf installs, and a new version really arrives.

It is built from a git tag. The old script kept whatever clone was there, deleted
the SQLite extension it had just placed, and refused the launcher it had written.
"""
import hashlib
import io
import subprocess
import zipfile

import pytest

import fake_apps
from fake_userland import Userland

NPM = r"""#!/bin/bash
echo "npm $*" >> "$NPM_LOG"
case "$1" in install) mkdir -p node_modules ;; run) mkdir -p dist; cp ../index.js dist/built-from; echo "${ROUTER_BASE_PATH-/audiobookshelf}" > dist/built-for ;; esac
"""

# Like the real one, it can't read a zip from standard input.
UNZIP = r"""#!/bin/bash
while [ $# -gt 0 ]; do case "$1" in -d) dir="$2"; shift ;; -|/dev/stdin) echo "cannot find zipfile" >&2; exit 9 ;; -*) ;; *) zip="$1" ;; esac; shift; done
python3 -m zipfile -e "$zip" "$dir"
"""


def prepare(u):
    """What the installer downloads, and the tools that it builds with."""
    src = u.tmp / "upstream"
    (src / "client").mkdir(parents=True)
    git = lambda *a: subprocess.run(["git", "-C", str(src), "-c", "user.name=t", "-c", "user.email=t@example.org", *a], check=True, capture_output=True)
    git("init", "-q")
    for tag in ("v1.0.0", "v2.0.0"):
        (src / "index.js").write_text(tag)
        (src / "client/package.json").write_text("{}")
        git("add", ".")
        git("commit", "-qm", tag)
        git("tag", tag)
    zipped = io.BytesIO()
    with zipfile.ZipFile(zipped, "w") as z:
        z.writestr("libnusqlite3.so", "extension")
    (u.data / "binaries").mkdir(exist_ok=True)
    (u.data / "binaries/libnusqlite3-linux-arm64-v1.2.zip").write_bytes(zipped.getvalue())
    u.env.update(ABS_REPO=f"file://{src}", ABS_NUSQLITE_VER="v1.2", NPM_LOG=str(u.tmp / "npm.log"),
                 ABS_NUSQLITE_SHA256=hashlib.sha256(zipped.getvalue()).hexdigest())
    u.stub("npm", NPM)
    u.stub("node", "#!/bin/sh\necho 24\n")
    for name in ("ffmpeg", "ffprobe"):
        u.stub(name, "#!/bin/sh\n")
    u.stub("unzip", UNZIP)


@pytest.fixture()
def box(tmp_path):
    u = Userland(tmp_path, "", "ADMIN_USER=alice\nADMIN_PASSWORD=Test-pass-1\n")
    prepare(u)
    u.stub("curl", "#!/bin/sh\nexit 0\n")
    u.stub("ss", "#!/bin/sh\necho 'LISTEN 0 1 127.0.0.1:9127 0.0.0.0:*'\n")
    fake_apps.make_database(u, fake_apps.Audiobookshelf)      # it has an owner; test_app_owner.py has the first account
    u.app = u.root / "opt/audiobookshelf"
    yield u
    u.stop_all()


def install(u, tag):
    r = u.run("apps/audiobookshelf.sh", ABS_TAG=tag)
    assert r.returncode == 0, (r.stdout + r.stderr)[-1500:]


def test_install_leaves_everything_in_place(box):
    install(box, "v1.0.0")
    assert (box.app / "nusqlite3/libnusqlite3.so").read_text() == "extension"
    assert "export HOST=127.0.0.1" in (box.app / "run.sh").read_text()


def test_the_web_page_is_built_for_the_path_the_server_uses(box):
    """It was built for /audiobookshelf and served at the root, and stayed at "Loading..."."""
    install(box, "v1.0.0")
    assert "export ROUTER_BASE_PATH= " in (box.app / "run.sh").read_text()
    assert (box.app / "client/dist/built-for").read_text() == "\n"


def test_a_second_run_builds_nothing_and_still_succeeds(box):
    install(box, "v1.0.0")
    builds = (box.tmp / "npm.log").read_text().count("npm install")
    install(box, "v1.0.0")
    assert (box.tmp / "npm.log").read_text().count("npm install") == builds


def test_a_new_tag_is_built_and_runs(box):
    install(box, "v1.0.0")
    old = box.lib('cat "$POCKET_STATE_DIR/audiobookshelf.pid"').stdout
    install(box, "v2.0.0")
    assert (box.app / "client/dist/built-from").read_text() == "v2.0.0"
    assert (box.app / "nusqlite3/libnusqlite3.so").exists()
    assert box.running("audiobookshelf")
    assert box.lib('cat "$POCKET_STATE_DIR/audiobookshelf.pid"').stdout != old
