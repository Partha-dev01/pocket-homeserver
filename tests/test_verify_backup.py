"""tests/test_verify_backup.py — "can I get my data back?" must be answered truthfully.

Real archives from ops/backup-apps.sh, or of the same shape, go through ops/verify-backup.sh.
"""
import base64
import hashlib
import json
import os
import shutil
import sqlite3
import subprocess
import zlib

import pytest

from fake_userland import REPO_ROOT

needs_zstd = pytest.mark.skipif(not shutil.which("zstd"), reason="zstd not installed")
needs_age = pytest.mark.skipif(not shutil.which("age-keygen"), reason="age not installed")
pytestmark = needs_zstd

# The list of files of a real RocksDB (rocksdict 0.3.29): three column families, one of
# them dropped, a compaction, a reopen. RocksDB itself named these seven files as live.
MANIFEST = zlib.decompress(base64.b85decode(
    "c-m9fUBji$z}V=ZVq{^IW{{L*q??v%X`*Xrm}aPJVPRyfYiVGVYG`I^ZklSGwAA;4Ckq2(hXbRWse^ro0s|wXR8DGHYEDX$o>OH>YI$aHs&jsB"
    "L1Iy2Nq$kM10&-l)mg?sRZJ3Gax7fw43b+pxU!8H*%`n9iOJ5+%DUvh+M8@_5Q>+PnVo@yJv1*nFTXsGnL`eujDbf$eu-*qXoU7=Ux8Z{3+C#}"
    "@-t22U`%Ha2AOQg$O1DN&SYUhH<<~^WQ2L{sOIs4%rjtQgqa6tGBUEVE{2%57-AkHR`Vi}&5O)A$fu1zv`#QGo@8V#%FoX&1_hkfN2dr^V8DTc"
    "O@1v0XB8tC!~qBv7Z<wMSg<<98}5|JK(Dd!Zw7mf3E?#;lZlBquSLVnn*uUVbTc^USrI`GWwNpo7xa#(=1Fe`ClU@sB7rhFIPfJBgn9nR<^jWX"
    "E4wiVCj%oV1GDmJMkW?6eeSJxY!E&RmrAeSOb!M{CV2?g?vnT?4u~9=JPX&g7pu>4LuFN1xK1!K0sxRdzC{"))
LIVE = {13: 1077, 15: 1075, 19: 1077, 21: 1075, 25: 1077, 27: 1075, 31: 1069}


class Phone:
    def __init__(self, tmp):
        self.tmp, self.home, self.data = tmp, tmp / "home", tmp / "data"
        self.state = self.home / ".pocket/health/health.json"
        self.bin = tmp / "bin"
        for d in (self.home / ".pocket", self.data, self.bin):
            d.mkdir(parents=True)
        self.conf()

    def conf(self, **kw):
        (self.tmp / "env").write_text("".join(f'{k}="{v}"\n' for k, v in {"DATA_DIR": self.data, **kw}.items()))

    def run(self, script, *args):
        keep = {k: v for k, v in os.environ.items() if not k.startswith(("BACKUP_", "POCKET_"))}
        return subprocess.run(["bash", str(REPO_ROOT / "scripts/ops" / script), *args], timeout=60, stdin=subprocess.DEVNULL,
                              capture_output=True, text=True, env={
                                  **keep, "HOME": str(self.home), "PATH": f"{self.bin}:{os.environ['PATH']}",
                                  "POCKET_ENV": str(self.tmp / "env"), "POCKET_STATE_DIR": str(self.tmp / "state"),
                                  "POCKET_LOG_DIR": str(self.tmp / "logs")})

    def verify(self, *args, ok=True):
        r = self.run("verify-backup.sh", *args)
        assert (r.returncode == 0) == ok, r.stderr
        assert not list((self.home / ".pocket").glob(".verify-*"))              # nothing private stays behind
        return r.stderr

    def app(self, name="memos"):
        """An app with a database that was not closed properly: the last row is in the -wal file."""
        d = self.home / ".pocket" / name
        d.mkdir(parents=True, exist_ok=True)
        db = sqlite3.connect(d / "app.db")
        db.execute("PRAGMA journal_mode=WAL")
        db.execute("CREATE TABLE IF NOT EXISTS note (id INTEGER PRIMARY KEY, text TEXT)")
        db.execute("CREATE INDEX IF NOT EXISTS by_text ON note (text)")
        db.executemany("INSERT INTO note (text) VALUES (?)", [(f"note {i} " * 9,) for i in range(500)])
        db.commit()
        copy = {f.name: f.read_bytes() for f in d.iterdir()}
        db.close()
        for name, data in copy.items():
            (d / name).write_bytes(data)
        return d

    def pack(self, folder, name, source):
        """What the backup scripts leave: an archive and its checksum."""
        out = self.data / "backups" / folder
        out.mkdir(parents=True, exist_ok=True)
        arc = out / f"{name}-2026-12-20T04-00Z.tar.zst"
        subprocess.run(["tar", "--zstd", "-cf", str(arc), *source], check=True)
        self.sign(arc)
        return arc

    def sign(self, arc):
        arc.with_name(arc.name + ".sha256").write_text(hashlib.sha256(arc.read_bytes()).hexdigest() + "\n")

    def chat(self, **damage):
        db = self.tmp / "rocks/db"
        shutil.rmtree(db.parent, ignore_errors=True)
        (db / "media").mkdir(parents=True)
        (db / "media/photo").write_text("x")
        (db / "CURRENT").write_text("MANIFEST-000035\n")
        (db / "MANIFEST-000035").write_bytes(damage.get("manifest", MANIFEST))
        for number, size in LIVE.items():
            (db / f"{number:06d}.sst").write_bytes(bytes(size - 8) + bytes.fromhex("f7cff485b741e288"))
        return db

    def items(self):
        return json.loads(self.state.read_text())["restore_test"]["items"]


@pytest.fixture()
def phone(tmp_path):
    return Phone(tmp_path)


def everything_in(folder):
    return {p: (p.stat().st_mtime_ns, p.read_bytes()) for p in folder.rglob("*") if p.is_file()}


def test_good_backups_are_proven_and_live_data_stays_as_it_is(phone):
    live = phone.app()
    assert phone.run("backup-apps.sh").returncode == 0
    phone.pack("db", "db", ["-C", str(phone.chat().parent), "db"])
    before = everything_in(live)
    out = phone.verify()
    assert "chat: proven: all 7 data files of the database are complete, 1 uploaded file" in out
    assert "memos: proven: 3 files, 1 database without damage" in out
    assert everything_in(live) == before
    assert phone.items()["memos"]["proven"] and phone.items()["chat"]["proven"]
    assert phone.state.stat().st_mode & 0o077 == 0


def test_a_damaged_database_is_found(phone):
    d = phone.app()
    db = sqlite3.connect(d / "fresh.db")
    db.execute("CREATE TABLE t (x TEXT)")
    db.executemany("INSERT INTO t VALUES (?)", [("y" * 200,)] * 500)
    db.commit()
    db.close()
    raw = bytearray((d / "fresh.db").read_bytes())
    raw[4096 * 5:4096 * 7] = os.urandom(4096 * 2)
    (d / "fresh.db").write_bytes(raw)
    assert phone.run("backup-apps.sh").returncode == 0
    out = phone.verify("memos", ok=False)
    assert "memos: NOT proven (failed): the database fresh.db is damaged" in out
    assert phone.items()["memos"]["result"] == "failed" and "proven" not in phone.items()["memos"]


def test_an_app_with_its_own_sort_rule_is_not_called_damaged(phone):
    d = phone.home / ".pocket/navidrome"
    d.mkdir()
    db = sqlite3.connect(d / "navidrome.db")
    db.create_collation("NATURALSORT", lambda a, b: (a < b) - (a > b))
    db.execute("CREATE TABLE song (title TEXT COLLATE NATURALSORT)")
    db.execute("CREATE INDEX by_title ON song (title)")
    db.executemany("INSERT INTO song VALUES (?)", [(str(i),) for i in range(3000)])
    db.commit()
    db.close()
    assert phone.run("backup-apps.sh").returncode == 0
    assert "navidrome: proven" in phone.verify("navidrome")


def test_a_backup_that_was_proven_once_and_then_fails(phone):
    phone.app()
    assert phone.run("backup-apps.sh").returncode == 0
    phone.verify("memos")
    proven = phone.items()["memos"]["proven"]
    (arc,) = (phone.data / "backups/apps").glob("*.zst")
    arc.write_bytes(arc.read_bytes()[:-20])
    out = phone.verify("memos", ok=False)
    assert "checksum is wrong" in out
    phone.sign(arc)                                                             # the copy itself was cut short
    out = phone.verify("memos", ok=False)
    assert "NOT proven (failed)" in out
    assert phone.items()["memos"]["proven"] == proven                           # when it last worked


@pytest.mark.parametrize("damage", ["missing", "short", "cut list", "no list"])
def test_a_matrix_database_that_is_not_complete(phone, damage):
    db = phone.chat(**({"manifest": MANIFEST[:500]} if damage == "cut list" else {}))
    if damage == "missing":
        (db / "000019.sst").unlink()
    elif damage == "short":
        (db / "000019.sst").write_bytes(bytes(900))
    elif damage == "no list":
        (db / "MANIFEST-000035").unlink()
    phone.pack("db", "db", ["-C", str(db.parent), "db"])
    out = phone.verify("chat", ok=False)
    assert "chat: NOT proven (failed)" in out
    assert {"missing": "000019.sst is missing", "short": "000019.sst is not complete", "cut list": "can't be read",
            "no list": "not complete"}[damage] in out


def test_a_link_to_live_data_in_the_archive_is_not_followed(phone):
    live = phone.app()
    before = everything_in(live)
    fake = phone.tmp / "fake"
    fake.mkdir()
    (fake / "notes.txt").write_text("x")
    (fake / "app.db").symlink_to(live / "app.db")
    (fake / "folder").symlink_to(live)
    phone.pack("apps", "memos", ["-C", str(fake), "."])
    assert "1 file, no SQLite database" in phone.verify("memos")
    assert everything_in(live) == before


def test_without_room_nothing_is_unpacked(phone):
    phone.app()
    assert phone.run("backup-apps.sh").returncode == 0
    df = phone.bin / "df"
    df.write_text("#!/bin/sh\nprintf 'Filesystem 1024-blocks Used Available\\nx 9 9 5000\\n'\n")
    df.chmod(0o755)
    out = phone.verify("memos", ok=False)
    assert "no space" in out and "there are 5 MB" in out
    assert phone.items()["memos"]["result"] == "no space"


def test_a_df_that_says_nothing_is_not_a_full_phone(phone):
    """Android's own df leaves out storage it has no line for, and ends without an error."""
    phone.app()
    assert phone.run("backup-apps.sh").returncode == 0
    df = phone.bin / "df"
    df.write_text("#!/bin/sh\nexit 0\n")
    df.chmod(0o755)
    phone.verify("memos")
    assert phone.items()["memos"]["result"] == "proven"


def test_no_backup_and_an_unknown_name(phone):
    phone.app()
    out = phone.verify(ok=False)
    assert "chat: NOT proven (missing)" in out and "memos: NOT proven (missing)" in out
    assert "unknown name" in phone.verify("nextcloud", ok=False)


@needs_age
def test_an_encrypted_backup(phone):
    key = phone.tmp / "age.key"
    subprocess.run(["age-keygen", "-o", str(key)], check=True, capture_output=True)
    recipient = subprocess.run(["age-keygen", "-y", str(key)], check=True, capture_output=True, text=True).stdout.strip()
    phone.app()
    phone.conf(BACKUP_AGE_RECIPIENT=recipient)
    assert phone.run("backup-apps.sh").returncode == 0
    out = phone.verify("memos")
    assert "checksum is right, but NOT proven" in out and "key is not on this phone" in out
    assert phone.items()["memos"]["result"] == "checksum only" and "proven" not in phone.items()["memos"]
    phone.conf(BACKUP_AGE_RECIPIENT=recipient, BACKUP_AGE_IDENTITY=key)
    assert "memos: proven" in phone.verify("memos")
    (arc,) = (phone.data / "backups/apps").glob("memos-*.age")
    arc.write_bytes(arc.read_bytes() + b"x")
    assert "checksum is wrong" in phone.verify("memos", ok=False)


@needs_age
def test_the_settings_and_keys(phone):
    """ops/backup-settings.sh writes them only encrypted. Without the private key nobody can look inside."""
    key = phone.tmp / "age.key"
    subprocess.run(["age-keygen", "-o", str(key)], check=True, capture_output=True)
    recipient = subprocess.run(["age-keygen", "-y", str(key)], check=True, capture_output=True, text=True).stdout.strip()
    phone.app()
    assert phone.run("backup-apps.sh").returncode == 0
    assert "settings:" not in phone.verify(ok=False)                            # no key was made: nothing to prove
    phone.conf(BACKUP_AGE_RECIPIENT=recipient)
    assert "settings: NOT proven (missing)" in phone.verify(ok=False)
    for f in (phone.data / "backups/apps").iterdir():
        f.unlink()
    (phone.data / "secrets").mkdir()
    (phone.data / "secrets/bot.env").write_text("TOKEN=in-the-clear")
    assert phone.run("backup-apps.sh").returncode == 0
    out = phone.verify("settings")
    assert "settings: checksum is right, but NOT proven" in out and "key is not on this phone" in out
    out = phone.verify("settings", f"--key={key}")
    assert "settings: proven: 2 files" in out and "in-the-clear" not in out + phone.state.read_text()
    (arc,) = (phone.data / "backups/apps").glob("settings-*.age")
    arc.write_bytes(arc.read_bytes()[:-9])
    assert "checksum is wrong" in phone.verify("settings", ok=False)


def test_the_messages_from_site_forms(phone):
    """One SQLite file in the state folder. An archive without it proves nothing."""
    (phone.tmp / "state").mkdir()
    db = sqlite3.connect(phone.tmp / "state/sites-forms.db")
    db.execute("CREATE TABLE message (text TEXT)")
    db.commit()
    db.close()
    assert phone.run("backup-apps.sh").returncode == 0
    assert "sites-forms: proven: 1 file, 1 database" in phone.verify("sites-forms")
    (phone.tmp / "other").mkdir()
    (phone.tmp / "other/readme").write_text("x")
    for f in (phone.data / "backups/apps").iterdir():
        f.unlink()
    phone.pack("apps", "sites-forms", ["-C", str(phone.tmp / "other"), "."])
    assert "sites-forms.db is missing" in phone.verify("sites-forms", ok=False)


def test_the_webmail(phone):
    (phone.data / "snappymail/_data_").mkdir(parents=True)
    (phone.data / "snappymail/_data_/book.sqlite").write_text("x")
    assert phone.run("backup-apps.sh").returncode == 0
    assert "snappymail: proven: 1 file" in phone.verify("snappymail")


def test_what_a_killed_run_left_behind_is_deleted(phone):
    phone.app()
    assert phone.run("backup-apps.sh").returncode == 0
    old = phone.home / ".pocket/.verify-999999999/files/closed"
    old.mkdir(parents=True)
    (old / "private").write_text("x")
    old.chmod(0o500)
    phone.verify("memos")


def test_a_failed_proof_is_an_alert(phone):
    phone.app()
    send = phone.bin / "send"
    send.write_text(f'#!/bin/sh\necho "$POCKET_ALERT_TEXT" >> "{phone.tmp}/sent"\n')
    send.chmod(0o755)
    phone.conf(ENABLE_ALERTS="true", POCKET_ALERT_CMD=send, ALERT_SKIP="service tunnel disk")
    bad = phone.tmp / "bad"
    bad.mkdir()
    (bad / "app.db").write_bytes(b"SQLite format 3\0" + os.urandom(5000))
    phone.pack("apps", "memos", ["-C", str(bad), "."])
    phone.verify("memos", ok=False)
    phone.run("alerts.sh", "check")
    assert "test of a backup failed: memos" in (phone.tmp / "sent").read_text()
