"""tests/test_backup_settings.py — what no backup contained up to v1.1.0.

.env, the secrets and the sign-in keys: only encrypted, and back onto an empty phone whose
card has another name. The webmail's data and the messages from site forms: as app data.
"""
import os
import re
import shutil
import sqlite3
import subprocess
import time
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
MARK = "s3cret-Value-42"
GO = "--confirm=RESTORE-SETTINGS"

pytestmark = pytest.mark.skipif(not shutil.which("zstd"), reason="zstd not installed")
needs_age = pytest.mark.skipif(not shutil.which("age-keygen"), reason="age not installed")


class Phone:
    """A phone with its own home, card and copy of the scripts. No .env yet."""
    def __init__(self, tmp, name, card):
        self.top = tmp / name
        self.home, self.repo, self.bin = self.top / "home", self.top / "repo", self.top / "bin"
        self.data, self.tmpdir = self.top / card / "pocket", self.top / "tmp"
        for d in (self.home, self.repo, self.bin, self.data.parent, self.tmpdir):
            d.mkdir(parents=True)
        shutil.copytree(REPO_ROOT / "scripts", self.repo / "scripts", ignore=shutil.ignore_patterns("__pycache__"))
        self.envf, self.state = self.repo / ".env", self.data / "state"
        self.apps = self.data / "backups/apps"

    def env(self):
        keep = {k: v for k, v in os.environ.items() if not k.startswith(("BACKUP_", "POCKET_", "DATA_DIR"))}
        return {**keep, "HOME": str(self.home), "PREFIX": str(self.top / "prefix"), "TMPDIR": str(self.tmpdir), "PATH": f"{self.bin}:{os.environ['PATH']}"}

    def ops(self, script, *args):
        r = subprocess.run(["bash", str(self.repo / "scripts/ops" / script), *map(str, args)], stdin=subprocess.DEVNULL,
                           env=self.env(), capture_output=True, text=True, timeout=60)
        assert MARK not in r.stdout + r.stderr                    # no value is ever printed
        assert not list(self.tmpdir.iterdir()) and not list(self.home.glob(".pocket-settings*"))
        return r

    def write(self, path, text):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)

    def stub(self, name, text):
        (self.bin / name).write_text(text)
        (self.bin / name).chmod(0o755)

    def tree(self, top):
        return {str(p.relative_to(top)): p.read_bytes() for p in top.rglob("*") if p.is_file()}


def make_key(folder):
    subprocess.run(["age-keygen", "-o", str(folder / "key.txt")], check=True, capture_output=True)
    return folder / "key.txt", re.search(r"public key: (\S+)", (folder / "key.txt").read_text()).group(1)


@pytest.fixture()
def old(tmp_path):
    p = Phone(tmp_path, "old", "card A'1")
    p.fill = lambda **kw: p.envf.write_text("".join(
        "%s='%s'\n" % (k, str(v).replace("'", "'\\''")) for k, v in
        {"DOMAIN": "example.org", "DATA_DIR": p.data, "ADMIN_PASSWORD": MARK, "NAVIDROME_MUSIC_DIR": p.data / "music", **kw}.items())
        + "BACKUP_DIR=${DATA_DIR}/backups\n")
    p.fill()
    p.write(p.data / "secrets/adminbot.env", f"TOKEN={MARK}\n")
    p.write(p.data / "secrets/email/r2.env", f"KEY={MARK}\n")
    (p.data / "auth-gw").mkdir()
    (p.data / "auth-gw/authgw-secret.key").write_bytes(bytes(range(256)) + MARK.encode())
    p.write(p.state / "sites-webhook/blog.secret", MARK)
    p.write(p.state / "matrix.pid", "1\n")
    return p


@pytest.fixture()
def key(tmp_path):
    (tmp_path / "safe").mkdir()
    return make_key(tmp_path / "safe")


@needs_age
def test_an_empty_phone_with_another_card_gets_everything_back(old, key, tmp_path):
    old.fill(BACKUP_AGE_RECIPIENT=key[1])
    r = old.ops("backup-settings.sh")
    assert r.returncode == 0, r.stderr
    (arc,) = old.apps.glob("settings-*.age")
    assert {p.name for p in old.apps.iterdir()} == {arc.name, f"{arc.name}.sha256"}
    assert MARK.encode() not in arc.read_bytes()

    new = Phone(tmp_path, "new", "card-B")
    copy = new.top / arc.name
    shutil.copy(arc, copy)
    shutil.copy(f"{arc}.sha256", f"{copy}.sha256")
    r = new.ops("restore-settings.sh", copy, f"--key={key[0]}", f"--data-dir={new.data}")
    assert r.returncode == 0 and "nothing was changed" in r.stderr and not new.envf.exists() and not new.data.exists()

    r = new.ops("restore-settings.sh", copy, f"--key={key[0]}", f"--data-dir={new.data}", GO)
    assert r.returncode == 0, r.stderr
    for folder in ("secrets", "auth-gw", "state/sites-webhook"):
        assert new.tree(new.data / folder) == old.tree(old.data / folder)
    assert not (new.state / "matrix.pid").exists()
    values = subprocess.run(["bash", "-c", f'. "{new.envf}"; printf "%s\\n" "$DATA_DIR" "$BACKUP_DIR" "$NAVIDROME_MUSIC_DIR" "$ADMIN_PASSWORD"'],
                            capture_output=True, text=True).stdout.splitlines()
    assert values == [str(new.data), f"{new.data}/backups", f"{new.data}/music", MARK]
    assert new.envf.stat().st_mode & 0o77 == 0 and (new.data / "secrets").stat().st_mode & 0o77 == 0


@needs_age
def test_the_whole_way_back_in_the_order_of_the_guide(old, key, tmp_path):
    """All archives are encrypted, and the key is not on the old phone."""
    old.fill(BACKUP_AGE_RECIPIENT=key[1])
    rootfs = "prefix/var/lib/proot-distro/installed-rootfs/debian"
    for name, text in {"opt/conduwuit/conduwuit": "#!/bin/sh\n", "var/lib/conduwuit/db/CURRENT": "MANIFEST-1\n", "etc/marker": "old"}.items():
        old.write(old.top / rootfs / name, text)
    (old.top / rootfs / "opt/conduwuit/conduwuit").chmod(0o755)
    old.write(old.home / ".pocket/memos/memos.db", "notes")
    old.write(old.data / "snappymail/x", "contacts")
    (old.repo / "scripts/start-stack.sh").write_text("exit 0\n")
    (old.top / "card").symlink_to(old.data.parent)                # a name without quotes, for the stub
    old.stub("proot-distro", '#!/bin/bash\ns="${*: -1}"\n'
             f's="${{s//\\/pocket-backup/{old.top}/card/pocket/backups/db}}"\n'
             f's="${{s//\\/var\\/lib/{old.top / rootfs}/var/lib}}"\nexec bash -c "$s"\n')
    for script in ("backup-db.sh", "backup-apps.sh", "backup-all.sh"):
        r = old.ops(script)
        assert r.returncode == 0, r.stderr
    assert not [p for p in (old.data / "backups").rglob("*.tar.zst*") if ".age" not in p.name and p.suffix != ".holds"]

    new = Phone(tmp_path, "new", "card-B")
    (new.repo / "scripts/start-stack.sh").write_text("exit 0\n")
    shutil.copytree(old.data / "backups", new.data / "backups")
    (arc,) = new.apps.glob("settings-*.age")
    (new.top / rootfs).mkdir(parents=True)                        # what install.sh makes
    use = f"--key={key[0]}"
    for args in (("restore-settings.sh", arc, use, f"--data-dir={new.data}", GO), ("restore.sh", use, "--confirm=ERASE-AND-RESTORE"),
                 ("restore-app.sh", "memos", use, "--confirm=RESTORE-APP"), ("restore-app.sh", "snappymail", use, "--confirm=RESTORE-APP")):
        r = new.ops(*args)
        assert r.returncode == 0, r.stderr
    assert (new.top / rootfs / "etc/marker").read_text() == "old" and (new.top / rootfs / "var/lib/conduwuit/db/CURRENT").exists()
    assert (new.home / ".pocket/memos/memos.db").read_text() == "notes" and (new.data / "snappymail/x").read_text() == "contacts"
    assert not list(new.state.glob(".restore-decrypt*"))


@needs_age
def test_a_card_with_another_name_is_explained(old, key, tmp_path):
    old.fill(BACKUP_AGE_RECIPIENT=key[1], DATA_DIR="/storage/1A2B-3C4D/pocket")
    old.envf.write_text(old.envf.read_text().replace("BACKUP_DIR=${DATA_DIR}", f"BACKUP_DIR='{tmp_path}'"))
    # The data folder of the old phone can't be made here, and nothing needs it for this.
    (arc_dir := tmp_path / "apps").mkdir()
    stage = tmp_path / "stage"
    stage.mkdir()
    shutil.copy(old.envf, stage / "env")
    arc = arc_dir / "settings-2026-01-01T00-00Z.tar.zst.age"
    subprocess.run(f'tar --zstd -cf - -C "{stage}" . | age -r {key[1]} -o "{arc}"', shell=True, check=True)
    r = Phone(tmp_path, "new", "card-B").ops("restore-settings.sh", arc, f"--key={key[0]}", GO)
    assert r.returncode != 0 and "--data-dir=/storage/" in r.stderr


@needs_age
def test_what_is_there_already_is_kept_aside(old, key):
    old.fill(BACKUP_AGE_RECIPIENT=key[1])
    assert old.ops("backup-settings.sh").returncode == 0
    (old.data / "secrets/adminbot.env").write_text("TOKEN=newer\n")
    r = old.ops("restore-settings.sh", f"--key={key[0]}", GO)
    assert r.returncode == 0, r.stderr
    assert MARK in (old.data / "secrets/adminbot.env").read_text()
    (aside,) = old.data.glob("secrets.before-restore-*")
    assert (aside / "adminbot.env").read_text() == "TOKEN=newer\n"
    assert not list(old.data.rglob("*.restoring"))


@needs_age
def test_only_the_right_key_and_the_right_file(old, key, tmp_path):
    old.fill(BACKUP_AGE_RECIPIENT=key[1])
    assert old.ops("backup-settings.sh").returncode == 0
    (tmp_path / "other").mkdir()
    r = old.ops("restore-settings.sh", f"--key={make_key(tmp_path / 'other')[0]}", GO)
    assert r.returncode != 0 and "does not open" in r.stderr
    # Anybody can encrypt to a public key: a link in the archive must not be followed.
    stage = tmp_path / "evil"
    stage.mkdir()
    shutil.copy(old.envf, stage / "env")
    (stage / "secrets").symlink_to(tmp_path / "elsewhere")
    evil = tmp_path / "settings-evil.tar.zst.age"
    subprocess.run(f'tar --zstd -cf - -C "{stage}" . | age -r {key[1]} -o "{evil}"', shell=True, check=True)
    r = old.ops("restore-settings.sh", evil, f"--key={key[0]}", GO)
    assert r.returncode != 0 and "not a settings backup" in r.stderr
    assert not list(old.top.rglob("*.before-restore-*"))


def test_without_a_key_nothing_is_saved_and_the_way_is_explained(old):
    r = old.ops("backup-settings.sh")
    assert r.returncode != 0 and "age-keygen" in r.stderr and "BACKUP_AGE_RECIPIENT=age1" in r.stderr
    assert not old.apps.exists() or not list(old.apps.iterdir())
    r = old.ops("backup-apps.sh")                                 # goes on, but says so
    assert r.returncode == 0 and "NOT in any backup" in r.stderr


def test_the_private_key_in_the_wrong_place_is_not_used(old):
    old.fill(BACKUP_AGE_RECIPIENT=f"AGE-SECRET-KEY-{MARK}")
    r = old.ops("backup-settings.sh")
    assert r.returncode != 0 and "private key" in r.stderr


def failing_age(p):
    p.stub("age", '#!/bin/bash\nwhile [ "$1" != -o ]; do shift; done\nhead -c 5 > "$2"\nexit 1\n')


def lossy_card(p):
    p.stub("age", '#!/bin/bash\nwhile [ "$1" != -o ]; do shift; done\ncat >/dev/null; : > "$2"\n')


def unreadable(p):
    p.stub("age", '#!/bin/bash\nwhile [ "$1" != -o ]; do shift; done\n{ echo age-encryption.org/v1; cat; } > "$2"\n')
    (p.data / "secrets/adminbot.env").chmod(0)


@pytest.mark.skipif(os.geteuid() == 0, reason="root can read everything")
@pytest.mark.parametrize("fault", [failing_age, lossy_card, unreadable])
def test_a_failed_run_leaves_nothing_and_fails_the_app_backup(old, fault):
    old.fill(BACKUP_AGE_RECIPIENT="age1example")
    fault(old)
    r = old.ops("backup-settings.sh")
    assert r.returncode != 0 and "nothing was saved" in r.stderr
    assert list(old.apps.iterdir()) == []
    assert old.ops("backup-apps.sh").returncode != 0


@needs_age
def test_the_app_backup_includes_the_settings_and_keeps_some(old, key):
    old.fill(BACKUP_AGE_RECIPIENT=key[1], BACKUP_KEEP_APPS=2)
    old.apps.mkdir(parents=True)
    for day in (1, 2, 3):
        (old.apps / f"settings-2026-01-0{day}T04-00Z.tar.zst.age").write_text("old")
    r = old.ops("backup-apps.sh")
    assert r.returncode == 0, r.stderr
    kept = sorted(p.name[9:19] for p in old.apps.glob("settings-*.age"))
    assert len(kept) == 2 and kept[0] == "2026-01-03"


# ── App data that is on the card ─────────────────────────────────────────────
def messages(path):
    with sqlite3.connect(path) as db:
        return [row[0] for row in db.execute("SELECT text FROM m")]


def test_form_messages_come_back_while_the_panel_runs(old):
    db = old.state / "sites-forms.db"
    panel = sqlite3.connect(db)                                    # open all the time, with a write-ahead log
    panel.execute("PRAGMA journal_mode=WAL")
    panel.execute("CREATE TABLE m (text)")
    panel.execute("INSERT INTO m VALUES ('hello')")
    panel.commit()
    r = old.ops("backup-apps.sh")
    assert r.returncode == 0, r.stderr
    panel.execute("DELETE FROM m")
    panel.execute("INSERT INTO m VALUES ('later')")
    panel.commit()
    r = old.ops("restore-app.sh", "sites-forms")
    assert r.returncode == 0 and messages(db) == ["later"]
    r = old.ops("restore-app.sh", "sites-forms", "--confirm=RESTORE-APP")
    assert r.returncode == 0, r.stderr
    assert [row[0] for row in panel.execute("SELECT text FROM m")] == ["hello"]
    panel.close()
    (aside,) = [p for p in old.state.glob("sites-forms.db.before-restore-*") if not p.name.endswith(("-wal", "-shm"))]
    assert messages(aside) == ["later"]


@pytest.mark.parametrize("present", [None, b"this is no database"], ids=["empty-phone", "damaged"])
def test_form_messages_where_there_is_no_good_database(old, present):
    db = old.state / "sites-forms.db"
    with sqlite3.connect(db) as c:
        c.execute("CREATE TABLE m (text)")
        c.execute("INSERT INTO m VALUES ('hello')")
    c.close()
    assert old.ops("backup-apps.sh", "sites-forms").returncode == 0
    db.unlink()
    if present:
        db.write_bytes(present)
    r = old.ops("restore-app.sh", "sites-forms", "--confirm=RESTORE-APP")
    assert r.returncode == 0, r.stderr
    assert messages(db) == ["hello"]
    if present:
        assert [p.read_bytes() for p in old.state.glob("*.before-restore-*")] == [present]


def test_an_update_of_the_webmail_saves_its_data_first(old):
    """update.sh used to name the full backup, which does not have it."""
    old.write(old.data / "snappymail/x", "contacts")
    old.write(old.repo / "config/versions.env", 'SNAPPYMAIL_VERSION="${SNAPPYMAIL_VERSION:-1}"\nSNAPPYMAIL_SHA256="${SNAPPYMAIL_SHA256:-0}"\n')
    r = old.ops("update.sh", "snappymail")
    assert r.returncode == 0 and "backup-apps.sh snappymail" in r.stderr and "backup-all.sh" not in r.stderr
    old.envf.write_text(old.envf.read_text() + "ENABLE_EMAIL=true\n")
    r = old.ops("update.sh", "snappymail", "--to", "2", "--sha256", "0" * 64, "--confirm")
    assert r.returncode != 0 and "restore-app.sh snappymail" in r.stderr
    assert len(list(old.apps.glob("snappymail-*.tar.zst"))) == 1


def test_webmail_data_goes_back_onto_a_card(old):
    """A card has no permissions, so tar fails when it unpacks there."""
    real = shutil.which("tar")
    old.stub("tar", f'#!/bin/bash\ncase " $* " in *" -xf "*"-C {old.data}"*) echo "Cannot change mode" >&2; exit 2 ;; esac\nexec {real} "$@"\n')
    contacts = old.data / "snappymail/_data_/_default_/storage/contacts.sqlite"
    old.write(contacts, "friends")
    assert old.ops("backup-apps.sh", "snappymail").returncode == 0
    contacts.write_text("damaged")
    r = old.ops("restore-app.sh", "snappymail", "--confirm=RESTORE-APP")
    assert r.returncode == 0, r.stderr
    assert contacts.read_text() == "friends"
    (aside,) = old.data.glob("snappymail.before-restore-*")
    assert (aside / "_data_/_default_/storage/contacts.sqlite").read_text() == "damaged"


def test_the_guide_names_every_package_the_new_phone_needs():
    """It runs before the installer: a new Termux has zstd and tar, but no age and no python3."""
    needs = set(re.findall(r"Run: pkg install (\S+?)\"", (REPO_ROOT / "scripts/ops/restore-settings.sh").read_text()))
    guide = (REPO_ROOT / "docs/BACKUPS.md").read_text().split("### On a new phone")[1].split("```")[0]
    assert needs == {"age", "python"}
    assert needs <= set(re.search(r"`pkg install ([^`]+)`", guide).group(1).split())


@needs_age
def test_a_second_one_at_the_same_time_is_refused(old):
    """Both wrote to one name, and the checksum of one ended up next to the archive of the other."""
    key, public = make_key(old.top)
    old.fill(BACKUP_AGE_RECIPIENT=public)
    begun, go = old.top / "begun", old.top / "go"
    old.stub("tar", f'#!/bin/bash\nif mkdir "{begun}" 2>/dev/null; then while [ ! -e "{go}" ]; do sleep 0.05; done; fi\nexec {shutil.which("tar")} "$@"\n')
    run = lambda: subprocess.Popen(["bash", str(old.repo / "scripts/ops/backup-settings.sh")], env=old.env(), stdin=subprocess.DEVNULL,
                                   stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
    first = run()
    while not begun.exists():
        assert first.poll() is None
        time.sleep(0.05)
    second = run()
    said = second.communicate(timeout=30)[0]
    go.touch()
    assert first.wait(timeout=30) == 0
    assert second.returncode != 0 and "another backup of the settings is running" in said
    archive, = old.apps.glob("settings-*.age")
    r = old.ops("restore-settings.sh", archive, f"--key={key}")
    assert r.returncode == 0 and "complete" in r.stderr, r.stderr
    assert old.ops("backup-settings.sh").returncode == 0, "the lock is gone again"


def test_no_copy_of_env_can_be_committed(tmp_path):
    """restore-settings.sh and rotate-tunnel-token.sh leave one next to .env, in the folder of the repository."""
    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True)
    shutil.copy(REPO_ROOT / ".gitignore", tmp_path)
    copies = [".env", ".env.before-restore-20261224T120000Z", ".env.restoring", ".env.bak-tunnel", ".env.bak-20261224T120000Z", ".env.tmp.42", ".env.x7ab.tmp"]
    ignored = subprocess.run(["git", "-C", str(tmp_path), "check-ignore", "--no-index", ".env.example", "config/versions.env", *copies], capture_output=True, text=True)
    assert ignored.stdout.split() == copies
