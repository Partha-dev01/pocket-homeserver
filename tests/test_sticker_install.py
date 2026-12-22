"""tests/test_sticker_install.py — the sticker install step, run for real.

Only the phone is missing: `proot-distro` is a stub that runs userland commands
with their paths moved into a fake rootfs, and `caddy` and `pip` do nothing. The
backend it starts is the real one.
"""
import hashlib
import hmac
import json
import os
import shutil
import socket
import subprocess
import time
import urllib.error
import urllib.request
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
V5 = "var/lib/proot-distro/containers/debian/rootfs"
LEGACY = "var/lib/proot-distro/installed-rootfs/debian"
WWW = "var/www/stickerpicker"
ALICE = "@alice:example.org"
PROOT = """#!/bin/bash
shift 3
cmd="${3//\\/var\\/www\\//$FAKE_ROOT/var/www/}"
exec bash -c "${cmd//\\/etc\\/caddy/$FAKE_ROOT/etc/caddy}"
"""


def git(cwd, *args):
    return subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@example.org", *args], cwd=cwd,
                          capture_output=True, text=True, check=True).stdout.strip()


class Phone:
    def __init__(self, tmp, layout):
        self.tmp, self.layout = tmp, layout
        self.data = tmp / "data"
        self.prefix = tmp / "usr"
        self.root.mkdir(parents=True)
        (tmp / "bin").mkdir()
        for name, text in {"proot-distro": PROOT, "caddy": "#!/bin/sh\n", "pip": "#!/bin/sh\n",
                           "pip3": "#!/bin/sh\n"}.items():
            (tmp / "bin" / name).write_text(text)
            (tmp / "bin" / name).chmod(0o755)
        self.upstream = tmp / "upstream"
        (self.upstream / "web/packs").mkdir(parents=True)
        (self.upstream / "web/packs/.gitkeep").write_text("")
        git(self.upstream, "init", "-q", "-b", "master")
        self.commit("one")
        with socket.socket() as s:
            s.bind(("127.0.0.1", 0))
            self.port = s.getsockname()[1]
        self.cfg = {"DOMAIN": "example.org", "DATA_DIR": self.data, "ENABLE_STICKERS": "true",
                    "STICKER_SERVICE_TOKEN": "svc", "STICKER_BACKEND_PORT": self.port,
                    "STICKERPICKER_REPO": f"file://{self.upstream}", "STICKERPICKER_REF": "master"}

    @property
    def root(self):
        return self.prefix / self.layout

    @property
    def packs(self):
        return self.root / WWW / "packs"

    def commit(self, text):
        (self.upstream / "web/index.html").write_text(text)
        git(self.upstream, "add", "-A")
        git(self.upstream, "commit", "-q", "-m", text)
        return git(self.upstream, "rev-parse", "HEAD")

    def env(self):
        (self.tmp / "env").write_text("".join(f"{k}={v}\n" for k, v in self.cfg.items()))
        keep = {k: v for k, v in os.environ.items() if not k.startswith(("POCKET_", "STICKER"))}
        return {**keep, "HOME": str(self.tmp), "PREFIX": str(self.prefix), "FAKE_ROOT": str(self.root),
                "PATH": f"{self.tmp}/bin:{os.environ['PATH']}", "POCKET_ENV": str(self.tmp / "env")}

    def bash(self, *args):
        return subprocess.run(["bash", *args], env=self.env(), stdin=subprocess.DEVNULL, capture_output=True,
                              text=True, timeout=60)

    def install(self):
        return self.bash(str(REPO_ROOT / "scripts/steps/82-install-stickers.sh"))

    def lib(self, code):
        return self.bash("-c", f'. "{REPO_ROOT}/scripts/lib/common.sh"; load_env; {code}')

    def add_sticker(self, media_id, user=None):
        key = (self.data / "secrets/sticker-url.secret").read_text().strip()
        user = user or f"{ALICE}|{hmac.new(key.encode(), ALICE.encode(), hashlib.sha256).hexdigest()}"
        body = json.dumps({"user_id": user, "mxc": f"mxc://example.org/{media_id}"}).encode()
        end = time.time() + 20
        while True:
            try:
                req = urllib.request.Request(f"http://127.0.0.1:{self.port}/api/import-mxc", data=body)
                return urllib.request.urlopen(req, timeout=20).status
            except urllib.error.HTTPError as e:
                return e.code
            except OSError:
                if time.time() > end:
                    raise
                time.sleep(0.1)

    def stickers(self):
        pack = json.loads((self.packs / f"users/{ALICE}/mobile-imports.json").read_text())
        return [s["id"] for s in pack["stickers"]]


@pytest.fixture()
def phone(tmp_path):
    made = []

    def go(layout=V5):
        made.append(Phone(tmp_path, layout))
        return made[-1]
    yield go
    for p in made:
        p.lib("unsupervise sticker-backend; unsupervise sticker-importer")


@pytest.mark.parametrize("layout", [V5, LEGACY], ids=["proot-distro-5", "proot-distro-4"])
def test_fresh_install_starts_the_backend_and_caddy_serves_its_packs(phone, layout):
    p = phone(layout)
    r = p.install()
    assert r.returncode == 0, r.stderr
    assert "sticker backend healthy" in r.stderr
    assert p.add_sticker("one") == 200
    # The vhost's root plus /packs is the folder the backend wrote to.
    assert f"root * /{WWW}\n" in (p.root / "etc/caddy/apps/stickers.caddy").read_text()
    assert p.stickers() == ["one"]
    assert json.loads((p.packs / "index.json").read_text())["packs"] == [f"users/{ALICE}/mobile-imports.json"]


def test_running_the_step_again_keeps_packs_and_applies_changes(phone):
    p = phone()
    p.cfg["STICKER_IDENTITY_MODE"] = "log"
    assert "STICKER_IDENTITY_MODE=log" in p.install().stderr
    assert p.add_sticker("one", user=ALICE) == 200
    del p.cfg["STICKER_IDENTITY_MODE"]
    p.commit("two")
    r = p.install()
    assert r.returncode == 0, r.stderr
    assert (p.root / WWW / "index.html").read_text() == "two"
    assert p.add_sticker("two", user=ALICE) == 403      # the running backend enforces now
    assert p.add_sticker("two") == 200
    assert p.stickers() == ["one", "two"]


def test_packs_survive_the_move_to_proot_distro_5(phone):
    p = phone(LEGACY)
    assert p.install().returncode == 0
    p.add_sticker("one")
    p.lib("unsupervise sticker-backend")
    old, p.layout = p.root, V5
    p.root.parent.mkdir(parents=True)
    old.rename(p.root)
    p.lib('mapfile -t c < "$POCKET_STATE_DIR/sticker-backend.cmd"; supervise sticker-backend -- "${c[@]}"')
    assert p.add_sticker("two") == 200
    assert p.stickers() == ["one", "two"]


def test_packs_from_the_old_location_are_copied(phone):
    p = phone()
    old = p.data / "sticker/packs"
    (old / "users/bob").mkdir(parents=True)
    (old / "users/bob/a.json").write_text("{}")
    (old / "index.json").write_text('{"packs": ["users/bob/a.json"]}')
    assert p.install().returncode == 0
    assert (p.packs / "users/bob/a.json").exists() and (old / "users/bob/a.json").exists()
    assert "users/bob/a.json" in (p.packs / "index.json").read_text()


def test_an_interrupted_copy_of_old_packs_is_finished_by_the_next_run(phone):
    p = phone()
    old = p.data / "sticker/packs"
    (old / "users/bob").mkdir(parents=True)
    pack = old / "users/bob/a.json"
    pack.write_text("{}")
    (old / "index.json").write_text('{"packs": ["users/bob/a.json"]}')
    pack.chmod(0)
    assert p.install().returncode != 0
    pack.chmod(0o600)
    assert p.install().returncode == 0
    assert (p.packs / "users/bob/a.json").exists()


def test_the_picker_comes_from_the_pinned_commit_or_not_at_all(phone):
    p = phone()
    first = git(p.upstream, "rev-parse", "HEAD")
    p.commit("two")
    p.cfg["STICKERPICKER_REF"] = first
    r = p.install()
    assert r.returncode == 0, r.stderr
    assert (p.root / WWW / "index.html").read_text() == "one"
    shutil.rmtree(p.data / "stickerpicker-src")
    p.cfg["STICKERPICKER_REF"] = "0" * 40
    assert p.install().returncode != 0
