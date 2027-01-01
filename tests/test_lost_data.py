"""tests/test_lost_data.py: an app that has lost its database must not push its last good backup out of the rotation.

The real backup, rotation, proof, restore and alert scripts. Up to v1.1.1 such an app was backed up without a word, and
after BACKUP_KEEP_APPS more backups no archive with the data was left.
"""
import json
import os
import re
import shutil
import sqlite3
import subprocess
import time

import pytest

from fake_userland import REPO_ROOT
from test_panel_status import A, page, panel, signed_in  # noqa: F401
from test_verify_backup import APPS, Phone, needs_age, needs_zstd, small_database

pytestmark = needs_zstd
HAS_DATA = A._app_has_data
DATABASES = {"vaultwarden": "db.sqlite3", "forgejo": "data/forgejo.db"}


class Server(Phone):
    """night(app, 5): the backup of 5 January."""
    def seed(self, app="vaultwarden"):
        d = self.home / ".pocket" / app
        small_database(d / DATABASES[app])
        (d / "app.ini").write_text("x")
        return d / DATABASES[app]

    def night(self, day, app="vaultwarden", rc=0):
        r = self.run("backup-apps.sh", app)
        assert r.returncode == rc, r.stderr
        for f in self.folder.glob(f"{app}-20*"):
            if "-2026-01-" not in f.name:
                f.rename(f.with_name(re.sub(r"\d{4}-\d\d-\d\dT\d\d-\d\dZ", f"2026-01-{day:02}T04-00Z", f.name)))
        return r.stderr

    @property
    def folder(self):
        return self.data / "backups/apps"

    def days(self, app="vaultwarden", end=".tar.zst"):
        return [int(f.name[len(app) + 9:len(app) + 11]) for f in sorted(self.folder.glob(f"{app}-2026-01-*{end}"))]

    def note(self, day, kind="holds", app="vaultwarden"):
        f = self.folder / f"{app}-2026-01-{day:02}T04-00Z.tar.zst.{kind}"
        return f.read_text().strip() if f.exists() else None

    def rotate(self):
        assert self.run("rotate-backups.sh").returncode == 0


@pytest.fixture()
def server(tmp_path):
    s = Server(tmp_path)
    s.conf(BACKUP_KEEP_APPS=2)
    return s


def gone(f):
    f.unlink()


def empty(f):
    f.write_bytes(b"")


def zeros(f):
    f.write_bytes(bytes(f.stat().st_size))


@pytest.mark.parametrize("damage", [gone, empty, zeros], ids=lambda f: f.__name__)
def test_the_last_backup_with_the_database_stays(server, damage):
    db = server.seed()
    for day in range(1, 4):
        server.night(day)
    assert server.days() == [2, 3], "a healthy app: the newest two, as always"
    damage(db)
    for day in range(4, 8):
        said = server.night(day, rc=1)
    server.rotate()
    assert "SAVED, BUT WITHOUT ITS DATA: db.sqlite3" in said and "vaultwarden" in said
    assert server.days() == [3, 6, 7]
    assert server.note(3).startswith("yes") and time.strftime("%Y-", time.gmtime()) in server.note(3, "keep") and server.note(7).startswith("no\tdb.sqlite3")


def test_it_stays_when_the_app_begins_anew(server):
    """The app makes an empty database at its next start, and from then on every backup looks healthy."""
    db = server.seed()
    server.night(1)
    db.unlink()
    server.night(2, rc=1)
    server.seed()
    for day in range(3, 6):
        assert "WITHOUT" not in server.night(day)
    server.rotate()
    assert server.days() == [1, 4, 5]
    server.folder.joinpath("vaultwarden-2026-01-01T04-00Z.tar.zst").unlink()            # the owner has seen it and doesn't want it
    server.rotate()
    assert not list(server.folder.glob("*01-01T*holds")) and not list(server.folder.glob("*.keep"))


def test_two_losses_keep_one_backup_each(server):
    for day in (1, 5):
        db = server.seed()
        server.night(day)
        db.unlink()
        server.night(day + 1, rc=1)
        server.night(day + 2, rc=1)
    assert server.days() == [1, 5, 6, 7]


@pytest.mark.parametrize("lost_on", [3, 5])
def test_archives_from_before_nobody_noted_anything(server, lost_on):
    """The update to this version: the archives are there, without a note. Some of them may lack the database already."""
    db = server.seed()
    server.conf(BACKUP_KEEP_APPS=9)
    for day in range(1, 5):
        if day == lost_on:
            db.unlink()
        server.night(day, rc=int(day >= lost_on))
    for f in [*server.folder.glob("*.holds"), *server.folder.glob("*.keep")]:
        f.unlink()
    db.unlink(missing_ok=True)
    server.conf(BACKUP_KEEP_APPS=2)
    server.night(5, rc=1)
    server.rotate()
    assert (2 if lost_on == 3 else 4) in server.days() and server.days()[-2:] == [4, 5]


@needs_age
def test_encrypted_ones_that_nobody_can_look_into_are_kept(server, tmp_path):
    subprocess.run(["age-keygen", "-o", str(tmp_path / "key")], check=True, capture_output=True)
    pub = re.search(r"public key: (\S+)", (tmp_path / "key").read_text())[1]
    server.conf(BACKUP_KEEP_APPS=2, BACKUP_AGE_RECIPIENT=pub)
    db = server.seed()
    for day in (1, 2):
        server.night(day)
    assert server.days(end=".age") == [1, 2] and server.note(2).startswith("yes"), "looked into before it was encrypted"
    for f in server.folder.glob("*.holds"):
        f.unlink()
    db.unlink()
    for day in range(3, 6):
        server.night(day, rc=1)
    assert server.days(end=".age") == [1, 2, 4, 5]
    server.seed()
    for day in range(6, 9):
        server.night(day)
    assert server.days(end=".age") == [1, 2, 7, 8]


@pytest.mark.parametrize("app", ["vaultwarden", "radicale"])
def test_an_app_whose_installation_broke_off_has_lost_nothing(server, app):
    """v1.1.1 saved its empty folders every night, without a note, and the first answer was that its data is gone."""
    d = server.home / ".pocket" / app
    (d / "attachments").mkdir(parents=True)
    server.folder.mkdir(parents=True)
    for day in (1, 2):
        subprocess.run(["tar", "--zstd", "-cf", str(server.folder / f"{app}-2026-01-{day:02}T04-00Z.tar.zst"), "-C", str(d.parent), app], check=True)
    r = server.run("backup-apps.sh")
    assert "GONE" not in r.stderr and r.returncode == 0, r.stderr
    assert "HAS NO DATA any more" not in server.verify(ok=None) and server.note(2, app=app).startswith("no\t")


def test_a_loss_is_seen_without_notes_too(server):
    """The backups of v1.1.1 have none. The newest one is without the data, the one before has it."""
    db = server.seed()
    server.night(1)
    shutil.rmtree(db.parent)
    (db.parent / "attachments").mkdir(parents=True)
    subprocess.run(["tar", "--zstd", "-cf", str(server.folder / "vaultwarden-2026-01-02T04-00Z.tar.zst"), "-C", str(db.parent), "."], check=True)
    for f in server.folder.glob("*.holds"):
        f.unlink()
    r = server.run("backup-apps.sh")
    assert "vaultwarden: ITS DATA IS GONE" in r.stderr and r.returncode == 1
    assert server.note(1).startswith("yes") and server.note(2).startswith("no") and server.note(1, "keep")


@pytest.mark.parametrize("left", ["no folder", "empty folders"])
def test_the_whole_folder_is_gone(server, left):
    """Such an app left every list: no backup, no test, no message, and the next database pushed the old ones out."""
    db = server.seed()
    for day in (1, 2):
        server.night(day)
    shutil.rmtree(db.parent)
    if left == "empty folders":
        (db.parent / "attachments").mkdir(parents=True)
    assert "vaultwarden: ITS DATA IS GONE" in server.run("backup-apps.sh").stderr and server.run("backup-apps.sh").returncode == 1
    assert server.run("backup-apps.sh", "vaultwarden").returncode == 1 and server.days() == [1, 2]
    said = server.verify(ok=False)
    assert "vaultwarden: proven" in said and "vaultwarden: the app on this phone HAS NO DATA any more" in said and "ENABLE_VAULTWARDEN=false" in said
    server.seed()
    for day in range(3, 6):
        server.night(day)
    assert server.days() == [2, 4, 5]


def test_an_app_that_its_owner_removed(server):
    db = server.seed()
    server.night(1)
    shutil.rmtree(db.parent)
    server.conf(ENABLE_VAULTWARDEN="false")
    assert server.run("backup-apps.sh").returncode == 0 and "vaultwarden" not in server.verify(ok=None)
    server.conf(ENABLE_VAULTWARDEN="true")
    server.folder.joinpath("vaultwarden-2026-01-01T04-00Z.tar.zst").unlink()
    r = server.run("backup-apps.sh")                        # just switched on, there never was a backup
    assert r.returncode == 0 and "vaultwarden" not in r.stderr


@pytest.mark.parametrize("app", ["vikunja", "linkding", "kavita", "forgejo", "wallabag"])
def test_an_app_that_never_ran_is_not_an_alarm(server, app):
    """What an installer leaves that ended before the first start. Nothing is lost, there was nothing."""
    d = server.home / ".pocket" / app
    d.mkdir(parents=True)
    (d / "app.ini" if app == "forgejo" else d / "settings.json").write_text("{}")
    for day in range(1, 4):
        said = server.night(day, app)
    assert "If the app has never run, there is nothing to lose" in said and "WITHOUT" not in said and server.days(app) == [2, 3] and server.note(3, app=app).startswith("none")
    assert not list(server.folder.glob("*.keep"))
    assert "nothing to prove" in server.verify(app) and server.items()[app]["result"] == "no data"


def test_empty_folders_that_an_older_version_saved(server):
    """1.1.1 saved the folders of an installation that broke off. That is no data that could be lost."""
    d = server.home / ".pocket/vikunja"
    (d / "files").mkdir(parents=True)
    server.pack("apps", "vikunja", ["-C", str(d), "."])
    server.verify(ok=None)
    server.verify("vikunja", ok=None)
    assert server.note(20, app="vikunja") is None and next(server.folder.glob("*.holds")).read_text().startswith("no")
    r = server.run("backup-apps.sh")
    assert r.returncode == 0 and "vikunja" not in r.stderr


def test_a_kept_backup_that_cannot_be_read_is_not_praised(server, see):
    db = server.seed()
    server.night(1)
    (arc,) = server.folder.glob("vaultwarden-*.zst")
    arc.write_bytes(arc.read_bytes()[:-200])
    server.verify("vaultwarden", ok=False)
    assert server.note(1).startswith("broken")
    shutil.rmtree(db.parent)
    answer, _, text = see()
    assert answer == "Not everything." and "its data is gone" in text and "has it, and is kept" not in text


def test_an_app_that_was_installed_and_has_no_database_is_an_alarm(server):
    """It was lost before the first backup. The app is not running now, but its installer had started it."""
    server.seed().unlink()
    (server.tmp / "state").mkdir(exist_ok=True)
    (server.tmp / "state/vaultwarden.cmd").write_text("sleep\n60\n")
    assert "WITHOUT ITS DATA" in server.night(1, rc=1)
    server.verify("vaultwarden", ok=False)


def test_an_app_that_runs_without_its_database_is_an_alarm(server):
    """For example a database that is somewhere else, behind a link: it was never in any backup."""
    db = server.seed()
    db.rename(server.tmp / "elsewhere.db")
    db.symlink_to(server.tmp / "elsewhere.db")
    assert "db.sqlite3 is only a link" in server.night(1, rc=1)
    server.verify("vaultwarden", ok=False)
    assert server.items()["vaultwarden"]["result"] == "failed"


def test_files_of_the_owner_are_not_counted_and_not_deleted(server):
    server.seed()
    server.night(1)
    own = [server.folder / n for n in ("vaultwarden-0-before-the-trip.tar.zst", "vaultwarden-copy-2026-01-01T04-00Z.tar.zst", "vaultwarden-old.tar.zst", "notes.txt")]
    for f in own:
        f.write_text("mine")
    for day in range(2, 5):
        server.night(day)
    assert all(f.read_text() == "mine" for f in own) and server.days() == [3, 4]
    server.folder.joinpath("vaultwarden-2026-01-03T04-00Z.tar.zst.keep").write_text("")   # a wish of the owner
    server.night(5), server.night(6)
    assert server.days() == [3, 5, 6]


def test_without_a_look_nothing_grows_for_ever(server):
    """python3 is broken, for example after half an update: nobody knows what is in the archives. As many again are kept, not all."""
    server.seed()
    (server.bin / "python3").write_text("#!/bin/sh\nexit 127\n")
    (server.bin / "python3").chmod(0o755)
    for day in range(1, 7):
        assert "nobody could look into" in server.night(day)
    assert server.days() == [3, 4, 5, 6]


OLD_WORDS = "broken\tthe archive can't be read to its end\n"         # what versions up to 1.3.0 wrote, also beside a good one


@pytest.mark.parametrize("how", ["kill -9 $$", "kill -15 $$", "exit 137"])
@pytest.mark.parametrize("times", [1, 99])
def test_a_program_that_android_ended_says_nothing_about_a_backup(server, without_notes, times, how):
    """zstd was ended while the only backup with the data was read. It was noted as damaged for ever, and some nights later it was deleted."""
    db = server.seed()
    without_notes(1, db.parent)
    shutil.rmtree(db.parent)
    server.ended(times=times, how=how)
    assert "ITS DATA IS GONE" in server.run("backup-apps.sh", "vaultwarden").stderr
    assert not (server.note(1) or "").startswith("broken") and "the folder of the app was empty or gone" in server.note(1, "keep")
    (server.bin / "zstd").unlink()
    server.seed()                                           # the app was started again, and began anew
    for day in range(2, 6):
        server.night(day)
    assert server.days() == [1, 4, 5]


def test_a_new_backup_is_not_thrown_away_because_android_ended_its_reader(server):
    server.seed()
    server.ended()
    assert "thrown away" not in server.night(1) and server.days() == [1] and server.note(1) is None


def test_a_wrong_note_from_an_older_version_is_looked_at_once_more(server, without_notes):
    """One of the two was really cut off. The good one is found again, and the other is not read each time anew."""
    db = server.seed()
    for day in (1, 2):
        without_notes(day, db.parent)
    good, cut = (server.folder / f"vaultwarden-2026-01-0{day}T04-00Z.tar.zst" for day in (1, 2))
    cut.write_bytes(cut.read_bytes()[:-300])
    for f in (good, cut):
        f.with_name(f.name + ".holds").write_text(OLD_WORDS)
    shutil.rmtree(db.parent)
    opened = server.ended(times=0)
    for _ in range(3):
        server.run("backup-apps.sh", "vaultwarden")
    assert server.note(1) == "yes" and server.note(1, "keep")
    assert server.note(2).startswith("broken\t") and server.note(2) != OLD_WORDS.strip() and not server.note(2, "keep")
    assert opened() == 2, "each one once"


@pytest.mark.parametrize("state", ["good", "cut off", "nobody can say"])
def test_the_rotation_looks_once_more_before_it_deletes_such_a_one(server, without_notes, state):
    """The app was started again long ago, and its new backups look healthy. So nobody asks for the old one any more."""
    db = server.seed()
    without_notes(1, db.parent)
    old = server.folder / "vaultwarden-2026-01-01T04-00Z.tar.zst"
    if state == "cut off":
        old.write_bytes(old.read_bytes()[:-300])
    old.with_name(old.name + ".holds").write_text(OLD_WORDS)
    server.conf(BACKUP_KEEP_APPS=9)
    for day in (2, 3):
        server.night(day)
    server.conf(BACKUP_KEEP_APPS=2)
    if state == "nobody can say":
        server.ended()
    server.rotate()
    assert server.days() == ([2, 3] if state == "cut off" else [1, 2, 3])
    assert bool(server.note(1, "keep")) == (state == "good")
    (server.bin / "zstd").unlink(missing_ok=True)
    server.rotate()
    assert server.days() == ([2, 3] if state == "cut off" else [1, 2, 3]) and bool(server.note(1, "keep")) == (state != "cut off")


@pytest.mark.parametrize("lost", [True, False])
def test_the_page_looks_at_such_a_one_again_too(server, see, without_notes, lost):
    db = server.seed()
    if not lost:                                            # an installation that broke off
        db.unlink()
        (db.parent / "app.ini").unlink()
        (db.parent / "attachments").mkdir()
    without_notes(1, db.parent)
    shutil.rmtree(db.parent)
    (server.folder / "vaultwarden-2026-01-01T04-00Z.tar.zst.holds").write_text(OLD_WORDS)
    answer, _, text = see()
    row = re.sub("<[^>]+>", " ", re.search(r'id="bk-vaultwarden".*?</li>|id="bk-vaultwarden".*', text, re.S)[0])
    if lost:
        assert answer == "Not everything." and "its data is gone" in row and "has it, and is kept" in row
    else:
        assert answer == "Yes." and "no data yet" in row and "its data is gone" not in row


def test_without_zstd_nobody_says_that_the_data_is_missing(server):
    server.seed()
    server.night(1)
    (arc,) = server.folder.glob("*.zst")
    (server.tmp / "few").mkdir()
    (server.tmp / "few/python3").symlink_to(shutil.which("python3"))
    r = subprocess.run([shutil.which("python3"), str(REPO_ROOT / "scripts/ops/verify-backup.py"), "holds", "vaultwarden", str(arc)], env={"PATH": str(server.tmp / "few")}, capture_output=True)
    assert r.returncode == 4


def test_a_copy_that_the_card_did_not_keep(server):
    """tar said that all is well, and the file ends in the middle."""
    server.seed()
    server.night(1)
    (server.bin / "tar").write_text('#!/bin/bash\n%s "$@" || exit\nfor a in "$@"; do [[ "$a" != *.tmp ]] || truncate -s -40 "$a"; done\n' % shutil.which("tar"))
    (server.bin / "tar").chmod(0o755)
    r = server.run("backup-apps.sh", "vaultwarden")
    assert r.returncode == 1 and "can't be read back" in r.stderr and server.days() == [1] and len(list(server.folder.glob("*.zst*"))) == 3


def test_a_run_that_was_killed_before_it_wrote_its_note(server):
    db = server.seed()
    server.night(1)
    db.unlink()
    server.night(2, rc=1)
    for f in (*server.folder.glob("*02T04*.holds"), *server.folder.glob("*.keep")):
        f.unlink()                                          # Android killed it after the archive got its name
    for day in range(3, 6):
        server.night(day, rc=1)
    assert 1 in server.days() and server.note(1, "keep")


def test_a_restore_takes_the_newest_one_with_the_data(server):
    db = server.seed()
    server.night(1)
    before = db.read_bytes()
    db.unlink()
    server.night(2, rc=1)
    r = server.run("restore-app.sh", "vaultwarden")
    assert "2026-01-01T04-00Z" in r.stderr and "is without the app's data" in r.stderr and not db.exists()
    assert server.run("restore-app.sh", "vaultwarden", "--confirm=RESTORE-APP").returncode == 0 and db.read_bytes() == before


def test_a_proof_that_fails_keeps_the_one_before(server):
    """Damage in the middle of a database, which the short look at its beginning can't see."""
    db = server.seed()
    server.night(1)
    raw = db.read_bytes()
    db.write_bytes(raw[:8192] + b"\xff" * 8192 + raw[16384:])
    server.night(2)
    assert server.note(2).startswith("yes")
    server.verify("vaultwarden", ok=False)
    assert server.note(2).startswith("broken") and server.note(1, "keep")
    for day in range(3, 6):
        server.night(day)
    assert server.days() == [1, 4, 5]


def test_damage_that_was_there_for_days(server):
    """The older backups have it too. The proof goes back until one is really good, and that one stays."""
    server.conf(BACKUP_KEEP_APPS=4)
    db = server.seed()
    server.night(1)
    raw = db.read_bytes()
    db.write_bytes(raw[:8192] + b"\xff" * 8192 + raw[16384:])
    for day in (2, 3, 4):
        server.night(day)
    said = server.verify("vaultwarden", ok=False)
    assert "this one is proven, and is kept: vaultwarden-2026-01-01" in said and server.items()["vaultwarden"]["archive"].startswith("vaultwarden-2026-01-04")
    assert [server.note(day)[:3] for day in (1, 2, 3, 4)] == ["yes", "bro", "bro", "bro"] and [bool(server.note(day, "keep")) for day in (1, 2, 3, 4)] == [True, False, True, False]
    assert "2026-01-01" in server.run("restore-app.sh", "vaultwarden").stderr
    for day in range(5, 10):
        server.night(day)
    assert server.days() == [1, 3, 6, 7, 8, 9], "3 was kept before anybody had read it to its end"


@pytest.mark.parametrize("wal", [False, True])
def test_a_new_empty_database_before_the_next_backup(server, wal):
    """No backup ever saw the gap. But the database is suddenly much smaller."""
    db = server.seed()
    server.night(1)
    db.unlink()
    c = sqlite3.connect(db)
    if wal:
        c.execute("PRAGMA journal_mode=WAL")
    c.execute("CREATE TABLE note (text TEXT)")
    c.commit()
    c.close()
    assert "less than half as large" in server.night(2) and "much smaller" in server.note(1, "keep")
    for day in (3, 4, 5):
        assert "less than half" not in server.night(day)
    assert server.days() == [1, 4, 5]


def test_a_mark_of_the_owner_stays_after_a_failed_test(server):
    db = server.seed()
    raw = db.read_bytes()
    db.write_bytes(raw[:8192] + b"\xff" * 8192 + raw[16384:])
    for day in (1, 2):
        server.night(day)
    server.folder.joinpath("vaultwarden-2026-01-01T04-00Z.tar.zst.keep").write_text("mine\n")
    server.verify("vaultwarden", ok=False)
    for day in range(3, 6):
        server.night(day)
    assert server.days() == [1, 4, 5] and server.note(1, "keep") == "mine"


def test_the_size_of_a_database(server):
    """An app that was killed leaves a large -wal file, and the next clean night has none. An archive without a note is passed over."""
    db = server.seed()
    db.with_name("db.sqlite3-wal").write_bytes(b"x" * 900_000)
    server.night(1)
    db.with_name("db.sqlite3-wal").unlink()
    assert "less than half" not in server.night(2)
    (server.folder / "vaultwarden-2026-01-02T04-00Z.tar.zst.holds").unlink()
    db.unlink()
    c = sqlite3.connect(db)
    c.execute("CREATE TABLE note (text TEXT)")
    c.commit()
    c.close()
    assert "less than half" in server.night(3) and server.note(1, "keep") is None and server.note(2, "keep")


def test_not_more_than_two_are_kept_because_of_their_size(server):
    db = server.seed()
    large, small = db.read_bytes(), b"SQLite format 3\0" + bytes(4080)
    for day in range(1, 9):
        db.write_bytes(large if day % 2 else small)
        server.night(day)
        if day == 1:
            server.folder.joinpath("vaultwarden-2026-01-01T04-00Z.tar.zst.keep").write_text("mine\n")
    assert server.days() == [1, 5, 7, 8] and server.note(1, "keep") == "mine" and server.note(3, "keep") is None
    db.unlink()
    server.night(9, rc=1)
    assert "without the data" in server.note(8, "keep"), "a real loss has a mark of its own"


def test_of_those_the_largest_stays_too(server):
    """The first loss was real. Then the new database grows and is tidied up, again and again."""
    db = server.seed()
    small = b"SQLite format 3\0" + bytes(4080)
    db.write_bytes(db.read_bytes() + bytes(900_000))
    server.night(1)
    for day in range(2, 9):
        db.write_bytes(small if day % 2 == 0 else small + bytes(100_000))
        server.night(day)
    assert server.days() == [1, 5, 7, 8], "the one with the owner's data, the newest two because of their size, the newest two"


def damaged_in_the_middle(db):
    raw = db.read_bytes()
    db.write_bytes(raw[:8192] + b"\xff" * 8192 + raw[16384:])
    return raw


def test_a_restore_takes_the_proven_one(server):
    """The short look at a new archive can't see such damage: those after the failed test look good, and are as bad."""
    db = server.seed()
    server.conf(BACKUP_KEEP_APPS=9)
    server.night(1)
    raw = damaged_in_the_middle(db)
    for day in (2, 3):
        server.night(day)
    server.verify("vaultwarden", ok=False)
    server.night(4)
    assert server.note(1).splitlines()[1].startswith("proven 20") and server.note(4).startswith("yes")
    r = server.run("restore-app.sh", "vaultwarden")
    assert r.returncode == 0 and "archive : " + str(server.folder / "vaultwarden-2026-01-01T") in r.stderr
    assert "vaultwarden-2026-01-03T04-00Z.tar.zst failed its test" in r.stderr and "--from=" in r.stderr
    db.write_bytes(raw)                                     # repaired, and tested
    server.night(5)
    assert "vaultwarden-2026-01-01T" in server.run("restore-app.sh", "vaultwarden").stderr, "nobody has tested the new one yet"
    server.verify("vaultwarden")
    r = server.run("restore-app.sh", "vaultwarden")
    assert "archive : " + str(server.folder / "vaultwarden-2026-01-05T") in r.stderr and "failed" not in r.stderr


def test_a_restore_without_any_proven_one_says_so(server):
    db = server.seed()
    damaged_in_the_middle(db)
    server.night(1)
    server.verify("vaultwarden", ok=False)
    server.night(2)
    r = server.run("restore-app.sh", "vaultwarden")
    assert "archive : " + str(server.folder / "vaultwarden-2026-01-02T") in r.stderr and "nobody knows whether this one is whole" in r.stderr


def test_a_copy_of_the_owner_is_not_the_newest_backup(server):
    db = server.seed()
    server.night(1)
    shutil.copy(server.folder / "vaultwarden-2026-01-01T04-00Z.tar.zst", server.folder / "vaultwarden-before-update.tar.zst")
    db.unlink()
    server.night(2, rc=1)
    assert "NOT proven" in server.verify("vaultwarden", ok=False) and server.items()["vaultwarden"]["archive"] == "vaultwarden-2026-01-02T04-00Z.tar.zst"
    assert "vaultwarden-2026-01-01T" in server.run("restore-app.sh", "vaultwarden").stderr


def test_the_chat_too(server):
    """Its archives have no note, and nobody can look into one quickly: they count as good until a proof fails."""
    folder = server.data / "backups/db"
    folder.mkdir(parents=True)
    names = [f"db-2026-01-0{day}T04-00Z.tar.zst" for day in range(1, 6)]
    rocks = server.chat()
    subprocess.run(["tar", "--zstd", "-cf", str(folder / names[0]), "-C", str(rocks.parent), "db"], check=True)
    for name in names[1:4]:
        shutil.copy(folder / names[0], folder / name)
    server.rotate()
    assert sorted(f.name for f in folder.iterdir()) == names[1:4]
    (rocks / "000019.sst").unlink()
    subprocess.run(["tar", "--zstd", "-cf", str(folder / names[4]), "-C", str(rocks.parent), "db"], check=True)
    assert f"this one is proven, and is kept: {names[3]}" in server.verify("chat", ok=False)
    for day in range(6, 9):
        (folder / f"db-2026-01-0{day}T04-00Z.tar.zst").write_text("x")
    server.rotate()
    assert [f.name[11:13] for f in sorted(folder.glob("*.zst"))] == ["04", "06", "07", "08"]


def test_every_app_is_looked_into(server):
    """The short look and the long proof agree on what a healthy app is, for all of them."""
    for app in APPS:
        arc = server.archive_of(app)
        r = subprocess.run(["python3", str(REPO_ROOT / "scripts/ops/verify-backup.py"), "holds", app, str(arc)], capture_output=True, text=True)
        assert r.returncode == 0 and "in it" in r.stdout, (app, r.stdout, r.stderr)
    arc.write_bytes(arc.read_bytes()[:-9])
    assert subprocess.run(["python3", str(REPO_ROOT / "scripts/ops/verify-backup.py"), "holds", app, str(arc)], capture_output=True).returncode == 2


# ── What the owner is told ───────────────────────────────────────────────────
@pytest.fixture()
def see(server, monkeypatch):
    for k, v in {"BACKUP_DIR": server.data / "backups", "HEALTH_FILE": server.state, "ENV_FILE": server.tmp / "env", "DATA_DIR": server.data}.items():
        monkeypatch.setattr(A, k, str(v))
    monkeypatch.setattr(A, "refresh_switches", lambda: None)
    monkeypatch.setattr(A, "_app_has_data", lambda a: (server.home / ".pocket" / a).exists())
    server.conf(BACKUP_KEEP_APPS=2, BACKUP_APPS_SKIP="settings", ALERT_BACKUP_DAYS=99999)
    server.pack("db", "db", ["-C", str(server.chat().parent), "db"])

    def look():
        text = page("/backups")
        return re.search(r"<p class=ans>(.*?)</p>", text)[1], re.sub("<[^>]+>", "", re.search(r"<ul class=pts>(.*?)</ul>|$", text, re.S)[0]), text
    return look


def test_the_page_says_it_and_foretells_the_rotation(server, see):
    db = server.seed()
    for day in (1, 2):
        server.night(day)
    server.verify()
    assert see()[0] == "Yes."
    db.unlink()
    for day in (3, 4):
        server.night(day, rc=1)
    answer, points, text = see()
    assert answer == "Not everything." and "Vaultwarden: the app on this phone has lost its data" in points
    assert re.search(r"without its data</b><small>db.sqlite3 is not in it. The one of .*? has it, and is kept", text)
    files = A._backup_files()
    kept = next(f for f in files if f["keep"])
    assert "-01-02T" in kept["file"] and "Until you delete it" in signed_in().get(f"/backups?part=more&at={kept['id']}").text
    server.seed()                                           # the app began anew
    for day in (5, 6, 7):
        server.night(day)
        now, _ = A._backup_rotation(A._backup_files(), A._backup_settings()["keep"])
        left = {f["id"] for f in A._backup_files()}
        server.rotate()
        assert left - {f["id"] for f in A._backup_files()} == now
    server.verify()
    answer, points, _ = see()
    assert answer == "Yes." and "Vaultwarden: an older backup is kept for you" in points and server.days() == [2, 6, 7]


def test_a_loss_that_only_the_size_shows(server, see):
    """No "Yes." and one message, until the owner has looked and deletes the backup that was kept for it."""
    db = server.seed()
    server.night(1)
    sent = server.tmp / "sent"
    server.conf(BACKUP_KEEP_APPS=2, BACKUP_APPS_SKIP="settings", ALERT_BACKUP_DAYS=99999, ENABLE_ALERTS="true", POCKET_ALERT_CMD=f"echo \\$POCKET_ALERT_TEXT >> {sent}")
    db.unlink()
    c = sqlite3.connect(db)
    c.execute("CREATE TABLE note (text TEXT)")
    c.commit()
    c.close()
    assert "less than half" in server.night(2)
    server.verify()
    answer, points, text = see()
    assert answer == "Perhaps not everything." and "Vaultwarden: the database is less than half as large as before" in points
    assert re.search(r"much smaller than before</b><small>The one of .*? is kept", text)
    for _ in range(2):
        server.run("alerts.sh", "check")
    said = sent.read_text()
    assert said.count("less than half as large as before: vaultwarden (kept: the backup of 2026-01-01)") == 1
    assert "less than half" in page("/problems")
    for f in server.folder.glob("vaultwarden-2026-01-01T*"):
        f.unlink()
    server.run("alerts.sh", "check")
    assert "was deleted: vaultwarden" in sent.read_text().replace(said, "") and see()[0] == "Yes."


def test_a_database_that_is_as_large_again_is_not_called_smaller(server, see):
    """The owner has restored what was kept, as the guide says, and has not deleted it yet."""
    server.conf(BACKUP_KEEP_APPS=2, BACKUP_APPS_SKIP="settings", ALERT_BACKUP_DAYS=99999, ENABLE_ALERTS="true", POCKET_ALERT_CMD="true")
    db = server.seed()
    raw = db.read_bytes()
    server.night(1)
    db.write_bytes(b"SQLite format 3\0" + bytes(4080))
    server.night(2)
    server.run("alerts.sh", "check")
    problems = lambda: {p["id"] for p in json.loads(server.state.read_text())["problems"]}  # noqa: E731
    assert "smaller:vaultwarden" in problems() and "much smaller than before" in see()[2]
    db.write_bytes(raw)
    server.night(3)
    server.verify()
    server.run("alerts.sh", "check")
    assert "smaller:vaultwarden" not in problems()
    answer, points, text = see()
    assert answer == "Yes." and "much smaller than before" not in text and "an older backup is kept for you" in points


def test_the_page_when_the_whole_folder_is_gone(server, see):
    db = server.seed()
    server.night(1)
    server.verify()
    assert see()[0] == "Yes."
    shutil.rmtree(db.parent)
    answer, points, text = see()
    assert answer == "Not everything." and "Vaultwarden: the app on this phone has lost its data" in points
    assert re.search(r"its data is gone</b><small>If you removed the app yourself: ENABLE_VAULTWARDEN=false in .env. The one of", text)
    A._SWITCHES["ENABLE_VAULTWARDEN"] = "false"
    try:
        assert see()[0] == "Yes." and "vaultwarden-2026-01-01" in see()[2]
    finally:
        del A._SWITCHES["ENABLE_VAULTWARDEN"]


def test_the_newest_is_deleted_and_the_one_before_is_bad(server, see):
    server.seed()
    for day in (1, 2):
        server.night(day)
    old, new = sorted(server.folder.glob("vaultwarden-*.zst"))
    old.write_bytes(old.read_bytes()[:-300])
    server.verify()
    server.verify(f"--archive={old}", ok=False)
    assert see()[0] == "Yes."
    new.unlink()
    assert see()[0] == "Not everything."


def test_the_page_is_calm_about_an_app_that_never_ran(server, see):
    (server.home / ".pocket/vikunja").mkdir(parents=True)
    (server.home / ".pocket/vikunja/settings.json").write_text("{}")
    server.night(1, "vikunja")
    server.verify()
    answer, points, _ = see()
    assert answer == "Yes." and "no backup has any data of it. That is fine if the app has never run" in points


@pytest.fixture()
def without_notes(server, see, monkeypatch):
    """The panel right after the update from v1.1.1: no backup has a note yet. add(day, folder) packs the folder as v1.1.1 did."""
    for k, v in {"HOME": server.home, "POCKET_ENV": server.tmp / "env", "POCKET_STATE_DIR": server.tmp / "state", "POCKET_LOG_DIR": server.tmp / "logs"}.items():
        monkeypatch.setenv(k, str(v))
    monkeypatch.setattr(A, "_app_has_data", HAS_DATA)
    getattr(A, "_LOOKS", {}).clear()                        # the archives of the test before have the same names
    server.verify("chat")
    server.folder.mkdir(parents=True, exist_ok=True)

    def add(day, d):
        subprocess.run(["tar", "--zstd", "-cf", str(server.folder / f"{d.name}-2026-01-{day:02}T04-00Z.tar.zst"), "-C", str(d), "."], check=True)
    return add


def test_the_page_looks_into_backups_without_a_note(server, see, without_notes):
    """The installation broke off, and v1.1.1 saved the empty folders every night. The page said "its data is gone" until the first nightly backup."""
    d = server.home / ".pocket/vaultwarden"
    (d / "attachments").mkdir(parents=True)
    for day in (1, 2):
        without_notes(day, d)
    for _ in range(2):                                      # the second time from the notes
        answer, points, text = see()
        assert answer == "Yes." and "lost its data" not in points and "its data is gone" not in text and "without its data" not in text, points
        assert re.search(r'id="bk-vaultwarden".*?no data yet', text, re.S)
        assert server.note(1).startswith("no\t") and server.note(2).startswith("no\t")


def test_a_loss_without_notes_is_on_the_page_at_once(server, see, without_notes):
    db = server.seed()
    without_notes(1, db.parent)
    shutil.rmtree(db.parent)
    (db.parent / "attachments").mkdir(parents=True)
    without_notes(2, db.parent)
    for _ in range(2):
        answer, points, text = see()
        assert answer == "Not everything." and "Vaultwarden: the app on this phone has lost its data" in points
        assert re.search(r"its data is gone</b><small>If you removed the app yourself: ENABLE_VAULTWARDEN=false in .env. The one of .*? has it, and is kept", text)


@pytest.mark.parametrize("lost", [True, False])
def test_the_page_does_not_wait_for_a_slow_card(server, see, without_notes, monkeypatch, lost):
    """Nothing is promised while it still looks."""
    db = server.seed()
    without_notes(1, db.parent) if lost else None
    shutil.rmtree(db.parent)
    (db.parent / "attachments").mkdir(parents=True)
    without_notes(2, db.parent)
    monkeypatch.setattr(A, "BACKUP_LOOK_S", 0)
    answer, points, text = see()
    assert answer == "Not known yet." and "Vaultwarden: no data here. Whether there is any in the backups" in points and "being looked into" in text
    monkeypatch.setattr(A, "BACKUP_LOOK_S", 30)
    assert see()[0] == ("Not everything." if lost else "Yes.")


def slow_zstd(server, monkeypatch, seconds):
    """A card that needs this long for each archive. Every archive that is opened leaves a line in zstd.log."""
    real, log = shutil.which("zstd"), server.tmp / "zstd.log"
    f = server.tmp / "slow/zstd"
    f.parent.mkdir(exist_ok=True)
    f.write_text(f'#!/bin/bash\necho x >> "{log}"; sleep {seconds}; exec "{real}" "$@"\n')
    f.chmod(0o755)
    monkeypatch.setenv("PATH", f"{f.parent}:{os.environ['PATH']}")
    return lambda: len(log.read_text().splitlines()) if log.exists() else 0


def test_a_page_that_is_loaded_again_and_again_starts_one_look(server, see, without_notes, monkeypatch):
    """Each note that was written made it another question, and so another look: 7 archives were opened 28 times, side by side."""
    d = server.home / ".pocket/vaultwarden"
    (d / "attachments").mkdir(parents=True)
    for day in range(1, 6):
        without_notes(day, d)
    opened = slow_zstd(server, monkeypatch, 0.4)
    monkeypatch.setattr(A, "BACKUP_LOOK_S", 0.1)
    for _ in range(60):
        if see()[0] == "Yes.":
            break
        time.sleep(0.1)
    assert see()[0] == "Yes." and opened() == 5


def test_the_page_waits_once_for_all_apps_together(server, see, without_notes, monkeypatch):
    for app in ("vaultwarden", "memos", "vikunja", "linkding"):
        d = server.home / ".pocket" / app
        (d / "x").mkdir(parents=True)
        without_notes(1, d)
    slow_zstd(server, monkeypatch, 3)
    monkeypatch.setattr(A, "BACKUP_LOOK_S", 1)
    began = time.monotonic()
    answer, _, text = see()
    assert answer == "Not known yet." and text.count("being looked into</b>") == 4 and time.monotonic() - began < 3


def test_the_page_reads_one_archive_after_the_other(server, see, without_notes, monkeypatch):
    """Of several apps too: side by side they would slow down everything on a phone."""
    for app in ("vaultwarden", "memos", "vikunja", "linkding"):
        d = server.home / ".pocket" / app
        (d / "x").mkdir(parents=True)
        for day in (1, 2):
            without_notes(day, d)
    real, busy, log = shutil.which("zstd"), server.tmp / "reading", server.tmp / "side-by-side"
    f = server.bin / "zstd"
    f.write_text(f'#!/bin/bash\nmkdir "{busy}" || echo x >> "{log}"\nsleep 0.3; "{real}" "$@"; rc=$?\nrmdir "{busy}"; exit $rc\n')
    f.chmod(0o755)
    monkeypatch.setenv("PATH", f"{server.bin}:{os.environ['PATH']}")
    monkeypatch.setattr(A, "BACKUP_LOOK_S", 0)              # so the page doesn't wait for one app before it asks for the next
    assert see()[0] == "Not known yet."
    monkeypatch.setattr(A, "BACKUP_LOOK_S", 30)
    assert see()[0] == "Yes." and not log.exists()


@pytest.mark.parametrize("what", ["the look", "the program that reads", "zstd"])
def test_a_look_that_android_ended_says_nothing(server, see, without_notes, monkeypatch, what):
    """The page said "its data is gone" about an app that never ran, until the panel was started again."""
    d = server.home / ".pocket/vaultwarden"
    (d / "attachments").mkdir(parents=True)
    without_notes(1, d)
    opened = slow_zstd(server, monkeypatch, 1)
    monkeypatch.setattr(A, "BACKUP_LOOK_S", 0)
    assert see()[0] == "Not known yet."
    who = {"the look": f"_ {A.SCRIPTS} vaultwarden", "zstd": f"{server.tmp}/slow/zstd -dcq"}.get(what, f"verify-backup.py holds vaultwarden {server.folder}")
    for _ in range(100):
        pids = subprocess.run(["pgrep", "-f", who], capture_output=True, text=True).stdout.split()
        if pids and opened():
            break
        time.sleep(0.05)
    for p in pids:
        os.kill(int(p), 9)
    time.sleep(0.3)
    monkeypatch.setattr(A, "BACKUP_LOOK_S", 30)
    for _ in range(2):
        answer, _, text = see()
        assert answer == "Yes." and "its data is gone" not in text and "no data yet" in text


def test_a_copy_from_elsewhere_proves_nothing_about_the_file_here(server):
    server.seed()
    server.night(1)
    (arc,) = server.folder.glob("vaultwarden-*.zst")
    copy = server.tmp / "downloads" / arc.name
    copy.parent.mkdir()
    shutil.copy(arc, copy)
    arc.write_bytes(b"rubbish")
    server.verify("vaultwarden", ok=False)
    before = server.state.read_text()
    assert "vaultwarden: proven" in server.verify(f"--archive={copy}") and server.state.read_text() == before
    assert not list(copy.parent.glob("*.holds"))
    link = server.tmp / "same.d"
    link.symlink_to(server.folder)                          # another way to the same file is the same file
    assert "only shown here" not in server.verify(f"--archive={link / arc.name}", ok=False)


def test_one_message_when_the_data_is_gone_and_one_when_there_is_some_again(server):
    sent = server.tmp / "sent"
    server.conf(BACKUP_KEEP_APPS=2, ENABLE_ALERTS="true", POCKET_ALERT_CMD=f"cat >/dev/null; printf %s \\\"\\$POCKET_ALERT_TEXT\\\" >> {sent}",
                ALERT_SKIP="service tunnel backup power disk", BACKUP_APPS_SKIP="settings")

    def told():
        server.run("alerts.sh", "check")
        text = sent.read_text() if sent.exists() else ""
        sent.unlink(missing_ok=True)
        return text
    db = server.seed()
    server.night(1)
    told()
    db.unlink()
    server.night(2, rc=1)
    server.verify("vaultwarden", ok=False)
    text = told()
    assert text.startswith("An app has lost its data: vaultwarden (db.sqlite3 is not in it. Kept: the backup of 2026-01-01)") and "last test" not in text
    server.night(3, rc=1)
    assert told() == ""
    db = server.seed()
    server.night(4)
    text = told()
    assert text.startswith("There is data again: vaultwarden. If the app looks empty, it began anew") and "last test" not in text
    shutil.rmtree(db.parent)
    text = told()
    assert text.startswith("An app has lost its data: vaultwarden (its folder is empty or gone. If you removed the app yourself: ENABLE_VAULTWARDEN=false in .env. Kept: the backup of 2026-01-04)")
    assert server.note(4, "keep"), "before the app begins anew"
