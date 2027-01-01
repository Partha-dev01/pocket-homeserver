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
import sys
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
# File Browser and AdGuard keep Bolt databases. This one was made by File Browser 2.63.23: `config init` and three accounts.
BOLT = zlib.decompress(base64.b85decode(
    "c-rmVO-~y~7zc2JfrK=bP*wF-sa<husbf0^jHOfxw!sJp2J=#=Dze@k+lzO1+}T;b1R?d>Ll0Fiz4ctR-=X)aAE4?d$R(%t19WF+c5R%bp=uHl_5YKi-Dh"
    "^$S<eh+XC6Zm3291gpZszA$)wnslkrUAvYTpqOKoqfZSl`v-~Q|4si_1200000003M&6EB$m-xxc8c5MFtmfFsLvun8D-TDbF3IG5A0001R{Y=K&>A0+#k"
    "a_;!)Z)OqlfzgP{hpM|0}s{uL4GQccrVzVsQCLSdHiH#nc-ZsOs$Yv(0q?DS9ge32zN8ug4WSJuSZ#MT$|78^O^KKz2g`sDd+xT+Nl|5PNr(_Y^;)Qldm^"
    "Yc6xBKy;8ed+1NVv53^RTchuZ+c8&+Zl{|xX#Fg&^`!+RnTLi?FQM($~)6i{?ENESe^tP!fPO>eJiwjt8(<VjRGTQN3jF=W92EX6ngcWILuuZ!pKH4G7(F"
    "*69ZaS75my$j)d>)*|nID7(Bl<96L^gno9BNvPK@^$9Cc`tmmd@h9q&?TBx+&v};HuPdbl3E>!slNE=TgRlyBGIT4=$&Lbu4JQXQ;ahzJmESQKz>olawfL"
    "SYe5}Z8NybHOd^F$3?n9%BICB+i#Ju*R+dh$jCm;KGmn$XZGptgIe);WlujVrP4)n({0<VzOj?qKioWPpFJYRcGd2lW!szP=Dtnx4~}-K`tlC?^fmSA>8T"
    "gQ&Z*^^q<^|mdj9*xWW4`@dY`!YoH#LDUYr<zySZH7ff_(pt#x{&miI^E@Es+pG8~HI^*My=L5t{Dt!Z|orVmw3Vy$$eWKiD?22b>LMlj}#GmpCXnF0U+0"
    "07rlGJftIe$xNp*!+Kf@^bt*d3inH=V>|L|4KdRFU-jGfS!tfoWXhk)&sB}@CNp2QugWHr~35nGy61OT`8BjSzK!Gr)!nnPO91cvXQEu_-WqjwGJONmoh7"
    "B%bA*cm~O50%cg78$^?CS?bdjb@qT)2P3J}NKdt$U{m4oF+cluecQv{O^vPKK(UsPO!f`x)Gp}laD2W9k0002E9;U_~YbMlVjhL^msAI<o`FjB3-_;+JCg"
    "T0Mk;kI=DX2@BXHi$nrqZdjhK>LL000000C<I_<N5k@JpZqb&Hukn$iD;lj*7okab8XFf0>XekjE-P^TV`UE0}nh>jk>cTZEl!j2L={8!cTcxV~*)c!YJs"
    "a!R>Y&{EohR@Xgpu(u_0ULw6_v<a8{-1aufAl@$$rVeyyxR+1o(<1d|nv8f}P>{(ki{*(_Cd@=OgA$LM)E5~?;_7vq?6-WU?&_B94U>eP^@vm%5lPCZP@Y"
    "`w6C=*g@j-`_2qy-&sJl9-5Zxp!I^S~iCfOq%wS958sN05b>tZ)LLo`Q)(zbdrv`yS{zhklRq<t&Q_+?wcp$4^W+AH_D$gbJ7fn!^4JIWjet;a?3(L2}LV"
    "Z)SqpY3gzj%xLT^?J46skC=ia;(1R?5^!@2DSAEnM%3RC?Dn4*S-Ftoj+dNVmYVn?`6xYgX7)apqDo`yxjwr_wt!qj@<7&TFN%>-3wE+P1o<luV3Ubw`kL"
    "HSAEXuFas-7t|A#&vRGUyQgs#Tkkz1Tt2%GVmu-@U?%UiGxzi|xoO&vS{4%n|S4q-dn~d^*ND<3{wM}@7inPA?#*;%o81&U(Ov-kzv!F879O^RxqBks0j&"
    "eEFhBeFbpi9jvVFqz|cp-IE-DNn6quUTK$fiu)5%<FmHd?;ht_9y)S|O9p<rkNi(xL%58x%#NRVyrBYKWj8L{FXu!(t$tMaEIH4ojj=7?yZ?_fqV4WNV9("
    "I%!ZwMlP!gMz5=iMlY<2hF4Yv!%JU?PA0Z3507O0gVAI;z7u^4VvD#<@ePp4%EpsJJC|7!EzMMv&p&e*T&PvoEPn6-0002|PtC;h?_@mxPpi52oQiV^`S<"
    ">!_*3<DA{G<1<k&T%IloyS|L*_{>Nc$AG@2a%000000N}N{@e=0$lbHVl00000003NT(Vs4wQ}h4Hv2}r2G!Xy*00000z#DINZ2lj8mOuKvfSYI{000000"
    "00000000000000000000000000000000000000000000000000000000000004l*-+mluj{"))
# What each app leaves in its folder, as far as the proof depends on it: databases (SQLite), Bolt databases and other files.
APPS = {
    "adguard": ([], ["data/stats.db", "data/sessions.db"], ["AdGuardHome.yaml"]),
    "assistant": ([], [], ["jobs.json"]),
    "audiobookshelf": (["config/absdatabase.sqlite"], [], []),
    "filebrowser": ([], ["filebrowser.db"], []),
    "forgejo": (["data/forgejo.db"], [], ["app.ini"]),
    "freshrss": (["users/ada/db.sqlite"], [], ["users/ada/config.php"]),
    "kavita": (["kavita.db"], [], []),
    "linkding": (["db.sqlite3"], [], []),
    "maddy": (["imapsql.db", "credentials.db"], [], []),
    "memos": (["memos_prod.db"], [], []),
    "navidrome": (["navidrome.db"], [], []),
    "radicale": ([], [], ["users.htpasswd", "config"]),
    "sites-forms": (["sites-forms.db"], [], []),
    "snappymail": ([], [], ["_data_/_default_/configs/application.ini"]),
    "syncthing": ([], [], ["config.xml", "cert.pem", "key.pem"]),
    "trilium": (["document.db"], [], []),
    "vaultwarden": (["db.sqlite3"], [], []),
    "vikunja": (["vikunja.db"], [], []),
    "wallabag": (["db/wallabag.sqlite"], [], [])}
NEEDED = [(app, name) for app, (sqlite, bolt, files) in APPS.items() for name in sqlite + files + bolt
          if (app, name) not in {("adguard", "data/stats.db"), ("adguard", "data/sessions.db"), ("freshrss", "users/ada/config.php"), ("radicale", "config")}]


def small_database(path):
    path.parent.mkdir(parents=True, exist_ok=True)
    db = sqlite3.connect(path)
    db.execute("CREATE TABLE note (text TEXT)")
    db.executemany("INSERT INTO note VALUES (?)", [("n" * 90,)] * 900)
    db.commit()
    db.close()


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
        assert ok is None or (r.returncode == 0) == ok, r.stderr
        assert not list((self.home / ".pocket").glob(".verify-*"))              # nothing private stays behind
        return r.stderr

    def ended(self, name="zstd", times=99, how="kill -9 $$"):
        """Android ends this program in the middle of its work, so many times. Returns how often it has read something."""
        real, log, f = shutil.which(name), self.tmp / f"{name}.log", self.bin / name
        part = 0 if name == "sha256sum" else 3000
        f.write_text(f'''#!/bin/bash
case "{name} $*" in zstd*-d*|sha256sum*) ;; *) exec "{real}" "$@" ;; esac
echo x >> "{log}"
[ "$(wc -l < "{log}")" -gt {times} ] || {{ "{real}" "$@" 2>/dev/null | head -c {part}; {how}; }}
exec "{real}" "$@"
''')
        f.chmod(0o755)
        return lambda: len(log.read_text().splitlines()) if log.exists() else 0

    def app(self, name="memos"):
        """An app with a database that was not closed properly: the last row is in the -wal file."""
        d = self.home / ".pocket" / name
        d.mkdir(parents=True, exist_ok=True)
        db = sqlite3.connect(d / {"navidrome": "navidrome.db"}.get(name, "memos_prod.db"))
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

    def archive_of(self, app, change=lambda folder: None):
        """A backup of `app` in the shape it really has, after `change` did something to the folder."""
        d = self.tmp / "shape" / app
        shutil.rmtree(d, ignore_errors=True)
        sqlite, bolt, files = APPS[app]
        for name in sqlite:
            small_database(d / name)
        for name in bolt + files:
            (d / name).parent.mkdir(parents=True, exist_ok=True)
            (d / name).write_bytes(BOLT if name in bolt else b"an example\n")
        (d / "notes.txt").write_text("x")
        change(d)
        return self.pack("apps", app, ["-C", str(d), "."])

    def live(self, *apps):
        """The apps have data on this phone: backups without that mean that it was lost (test_lost_data.py)."""
        for app in apps:
            f = {"snappymail": self.data / "snappymail/x", "sites-forms": self.tmp / "state/sites-forms.db", "assistant": self.home / ".pocket/assistant/jobs.json"}.get(app, self.home / ".pocket" / app / "x")
            f.parent.mkdir(parents=True, exist_ok=True)
            f.write_text("x")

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


# ── what has to be in the backup of each app ─────────────────────────────────
def lib_apps():
    return subprocess.run(["bash", "-c", f'. "{REPO_ROOT}/scripts/lib/common.sh"; . "{REPO_ROOT}/scripts/lib/backup.sh"; echo "${{POCKET_DATA_APPS[@]}}"'], capture_output=True, text=True, check=True,
                          env={**os.environ, "POCKET_ENV": "/dev/null"}).stdout.split()


def test_for_every_app_it_is_known_what_its_backup_must_hold():
    """A new app joins this list, or the proof would be: there are files."""
    known = subprocess.run(["python3", str(REPO_ROOT / "scripts/ops/verify-backup.py"), "needs"], capture_output=True, text=True, check=True).stdout.splitlines()
    known = {line.split(": ")[0]: line.split(": ")[1].split(", ") for line in known}
    assert set(lib_apps()) | {"settings"} == set(known) and set(APPS) == set(lib_apps())
    assert {(app, name.replace("*", "ada")) for app, names in known.items() if app != "settings" for name in names} <= set(NEEDED)
    assert all(known.values())


def test_a_good_backup_of_every_app_is_proven(phone):
    for app in APPS:
        phone.archive_of(app)
    phone.live(*APPS)
    out = phone.verify(*APPS)
    for app, (sqlite, bolt, files) in APPS.items():
        n = len(sqlite) + len(bolt)
        said = next(line for line in out.splitlines() if f" {app}: proven: " in line)
        assert ("1 database without damage" if n == 1 else f"{n} databases without damage" if n else "keeps no database") in said
        assert n or "nobody looked into" in said, "what was looked at, in words"


def zeros(f):
    f.write_bytes(bytes(f.stat().st_size))


def empty(f):
    f.write_bytes(b"")


def no_beginning(f):
    n = 8192 if f.name == "filebrowser.db" else 100         # Bolt has its beginning twice, on the first two pages
    f.write_bytes(bytes(n) + f.read_bytes()[n:])


def gone(f):
    f.unlink()


def half(f):
    f.write_bytes(f.read_bytes()[:f.stat().st_size // (8 if f.name == "filebrowser.db" else 2)])        # most of it is room for later


@pytest.mark.parametrize("damage", [zeros, empty, no_beginning, gone, half], ids=lambda f: f.__name__)
def test_a_backup_without_what_matters_is_not_proven(phone, damage):
    """What a full card or a power cut leaves. The files of the app were there, so its backup was called proven."""
    wrong = []
    for app, name in NEEDED:
        text = name not in APPS[app][0] + APPS[app][1]
        if text and damage in (no_beginning, half):         # nobody can see that in a text
            continue
        phone.archive_of(app, lambda d: damage(d / name))
        out = phone.verify(app, ok=False)
        item = phone.items()[app]
        if item["result"] != "failed" or name not in item["detail"] or f"{app}: NOT proven" not in out:
            wrong.append((app, name, item))
    assert not wrong


@pytest.mark.parametrize("text", ["not a database", ""])
@pytest.mark.parametrize("name", ["cache.db", "more/old.sqlite", "tasks.sqlite3"])
def test_a_file_that_only_has_the_name_of_a_database_is_named(phone, name, text):
    """The app can do without it, or nobody knows. So it is no alarm, but it is said."""
    def more(d):
        (d / name).parent.mkdir(exist_ok=True)
        (d / name).write_text(text)
    phone.archive_of("linkding", more)
    phone.live("linkding")
    assert f"1 database without damage; {name} is called a database and is none; nobody looked into the other 2 files" in phone.verify("linkding")


def test_a_branch_can_be_called_like_a_database(phone):
    def push(d):
        for name in ("refs/heads/fix-notes.db", "refs/tags/v1.sqlite", "objects/ab/cdef"):
            f = d / "repositories/ada/tools.git" / name
            f.parent.mkdir(parents=True, exist_ok=True)
            f.write_text("0123456789abcdef\n")
    phone.archive_of("forgejo", push)
    phone.live("forgejo")
    assert "nobody looked into the repositories, only whether they are more than zeros" in phone.verify("forgejo")


@pytest.mark.parametrize("app, name", [("forgejo", "repositories/ada/tools.git/objects/ab/cdef"), ("maddy", "messages/0123")])
def test_repositories_and_mails_of_zeros(phone, app, name):
    def lose(d):
        for more in ("", "x"):
            (d / (name + more)).parent.mkdir(parents=True, exist_ok=True)
            (d / (name + more)).write_bytes(bytes(3000) if more else b"fine")
        (d / name).with_name("empty").write_bytes(b"")
    phone.archive_of(app, lose)
    assert f"1 file of the {'repositories' if app == 'forgejo' else 'mails'} holds only zeros, for example {name}x" in phone.verify(app, ok=False)


def test_an_index_with_a_function_of_the_app(phone):
    def index(d):
        db = sqlite3.connect(d / "config/absdatabase.sqlite")
        db.create_function("unaccent", 1, lambda x: x, deterministic=True)
        db.execute("CREATE INDEX i ON note (unaccent(text))")
        db.commit()
        db.close()
    phone.archive_of("audiobookshelf", index)
    phone.live("audiobookshelf")
    assert "audiobookshelf: proven" in phone.verify("audiobookshelf")


def test_what_somebody_uploaded_is_not_the_apps_database(phone):
    """Memos keeps uploads under their own names. Windows writes a Thumbs.db into every folder with pictures."""
    def upload(d):
        (d / "assets").mkdir()
        (d / "assets/1766567553_Thumbs.db").write_bytes(bytes.fromhex("d0cf11e0a1b11ae1") + bytes(500))
    phone.archive_of("memos", upload)
    phone.live("memos")
    assert "memos: proven: 3 files, 1 database without damage" in phone.verify("memos")


def test_a_database_without_any_table_is_not_proven(phone):
    def fresh(d):
        (d / "db.sqlite3").unlink()
        db = sqlite3.connect(d / "db.sqlite3")
        db.execute("PRAGMA user_version = 1")
        db.commit()
        db.close()
    phone.archive_of("vaultwarden", fresh)
    assert "db.sqlite3 holds nothing" in phone.verify("vaultwarden", ok=False)


def test_each_account_of_freshrss_has_a_database(phone):
    def second(d):
        (d / "users/grace").mkdir()
        (d / "users/grace/config.php").write_text("<?php return array();")
        (d / "users/_").mkdir()
        (d / "users/_/log.txt").write_text("")
    phone.archive_of("freshrss", second)
    assert "users/grace/db.sqlite is not in it" in phone.verify("freshrss", ok=False)


def test_a_bolt_database_that_begins_with_its_second_page(phone):
    """After a power cut Bolt takes the other one of its two beginnings. So the file is fine, for the app and for the proof."""
    phone.archive_of("filebrowser", lambda d: (d / "filebrowser.db").write_bytes(bytes(100) + BOLT[100:]))
    phone.live("filebrowser")
    assert "filebrowser: proven: 2 files, 1 database without damage" in phone.verify("filebrowser")


@pytest.mark.parametrize("at", range(2, 10))
def test_a_bolt_database_with_a_lost_page(phone, at):
    """Bolt has no check of its own for the data: its tree is followed from page to page."""
    size = int.from_bytes(BOLT[24:28], "little")

    def lose(d):
        raw = bytearray(BOLT)
        raw[at * size:(at + 1) * size] = bytes(size)
        (d / "filebrowser.db").write_bytes(raw)
    phone.archive_of("filebrowser", lose)
    out = phone.verify("filebrowser", ok=None)
    assert ("filebrowser: NOT proven (failed): the database filebrowser.db is damaged: a page of it" in out) == (at in used_pages()), "a page that is free may hold anything"


def test_the_lost_pages_above_are_of_both_kinds():
    assert 2 <= len(used_pages() & set(range(2, 10))) <= 7


def used_pages():
    """The pages of BOLT that hold data."""
    size, root = int.from_bytes(BOLT[24:28], "little"), max((int.from_bytes(BOLT[at + 64:at + 72], "little"), at) for at in (0, 4096))[1] + 32
    todo, seen = [int.from_bytes(BOLT[root:root + 8], "little")], set()
    while todo:
        n = todo.pop()
        seen.add(n)
        at, flags, count = n * size, int.from_bytes(BOLT[n * size + 8:n * size + 10], "little"), int.from_bytes(BOLT[n * size + 10:n * size + 12], "little")
        for e in range(at + 16, at + 16 + 16 * count, 16) if flags & 3 else ():
            a, b, c, _ = (int.from_bytes(BOLT[e + i:e + i + 4], "little") for i in (0, 4, 8, 12))
            if flags & 1:
                todo.append(int.from_bytes(BOLT[e + 8:e + 16], "little"))
            elif a & 1:
                todo += [r for r in [int.from_bytes(BOLT[e + b + c:e + b + c + 8], "little")] if r]
    return seen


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
    (fake / "memos_prod.db").symlink_to(live / "memos_prod.db")
    (fake / "folder").symlink_to(live)
    phone.pack("apps", "memos", ["-C", str(fake), "."])
    assert "memos_prod.db is not in it" in phone.verify("memos", ok=False)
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


def test_one_archive_that_is_chosen(phone):
    """The proof of an older archive says nothing about the newest one, and the other way round."""
    old = phone.archive_of("memos")
    old = old.rename(old.with_name("memos-2026-12-01T04-00Z.tar.zst"))
    phone.sign(old)
    new = phone.archive_of("memos", lambda d: (d / "memos_prod.db").unlink())
    phone.verify("memos", ok=False)
    assert "memos: proven: 2 files" in phone.verify(f"--archive={old}")
    state = json.loads(phone.state.read_text())
    assert state["restore_test"]["items"]["memos"]["result"] == "failed" and state["restore_test"]["items"]["memos"]["archive"] == new.name
    assert state["archive_test"]["items"][old.name]["result"] == "proven" and state["archive_test"]["items"][old.name]["proven"]
    phone.verify(f"--archive={new}", ok=False)                                  # the newest one: the same as without its name
    assert list(json.loads(phone.state.read_text())["archive_test"]["items"]) == [old.name]
    phone.pack("db", "db", ["-C", str(phone.chat().parent), "db"])
    assert "chat: proven" in phone.verify(f"--archive={phone.data}/backups/db/db-2026-12-20T04-00Z.tar.zst")
    for bad, why in ((phone.data / "nothing-2026-12-20T04-00Z.tar.zst", "no such file"), (phone.tmp / "env", "doesn't say what is in it")):
        assert why in phone.verify(f"--archive={bad}", ok=False)


def test_the_proofs_of_old_archives_dont_pile_up(phone):
    phone.state.parent.mkdir(parents=True, exist_ok=True)
    many = {f"memos-{i}": {"result": "proven", "checked": f"2026-12-01T00:{i // 60:02d}:{i % 60:02d}Z"} for i in range(300)}
    phone.state.write_text(json.dumps({"archive_test": {"items": many}}))
    phone.pack("apps", "memos", ["-C", str(phone.archive_of("memos").parent), "."])
    old = phone.archive_of("vaultwarden")
    old = old.rename(old.with_name("vaultwarden-2026-12-01T04-00Z.tar.zst"))
    phone.archive_of("vaultwarden")
    phone.verify(f"--archive={old}")
    left = json.loads(phone.state.read_text())["archive_test"]["items"]
    assert len(left) == 100 and old.name in left and "memos-299" in left and "memos-0" not in left


def test_empty_folders_of_an_installation_that_broke_off_are_no_data(phone):
    """An installer makes the folders of its app first. If it then fails, there is nothing to save or to prove."""
    phone.app()
    (phone.home / ".pocket" / "linkding" / "favicons").mkdir(parents=True)
    out = phone.run("backup-apps.sh")
    assert out.returncode == 0 and "linkding" not in out.stdout + out.stderr
    assert "linkding" not in phone.verify("memos") and "linkding" not in phone.verify(ok=False)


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
    assert "sites-forms.db is not in it" in phone.verify("sites-forms", ok=False)


def test_the_webmail(phone):
    d = phone.data / "snappymail/_data_/_default_"
    (d / "configs").mkdir(parents=True)
    (d / "configs/application.ini").write_text("[webmail]\n")
    small_database(d / "AddressBook.sqlite")
    assert phone.run("backup-apps.sh").returncode == 0
    assert "snappymail: proven: 2 files, 1 database without damage" in phone.verify("snappymail")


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
    (bad / "memos_prod.db").write_bytes(b"SQLite format 3\0" + os.urandom(5000))
    phone.pack("apps", "memos", ["-C", str(bad), "."])
    phone.verify("memos", ok=False)
    phone.run("alerts.sh", "check")
    assert "test of a backup failed: memos" in (phone.tmp / "sent").read_text()


# ── Damaged, or only not read to its end? ────────────────────────────────────
def spoil(arc, what):
    data = arc.read_bytes()
    if what == "a name in the middle is wrong":                 # the archive is whole for zstd, and much is left to read after it
        raw = bytearray(subprocess.run(["zstd", "-dcq", str(arc)], capture_output=True, check=True).stdout)
        second = raw.index(b"ustar", 600) - 257
        raw[second:second + 400] = os.urandom(400)
        subprocess.run(["zstd", "-qf", "-o", str(arc)], input=bytes(raw) + os.urandom(3 << 20), check=True)
        return
    arc.write_bytes({"the end is missing": data[:-9], "half is missing": data[:len(data) // 2], "it is empty": b"",
                     "a byte is wrong": data[:len(data) // 2] + bytes([data[len(data) // 2] ^ 255]) + data[len(data) // 2 + 1:]}[what])


DAMAGE = ["the end is missing", "half is missing", "a byte is wrong", "it is empty", "a name in the middle is wrong"]


@pytest.mark.parametrize("what", DAMAGE)
def test_what_is_really_damaged_is_called_damaged(phone, what):
    def film(d):
        (d / "attachments").mkdir(exist_ok=True)
        (d / "attachments/film").write_bytes(os.urandom(1 << 20))
    arc = phone.archive_of("vaultwarden", film)
    spoil(arc, what)
    r = subprocess.run([sys.executable, str(REPO_ROOT / "scripts/ops/verify-backup.py"), "holds", "vaultwarden", str(arc)], capture_output=True, text=True)
    assert r.returncode == 2 and "can't be read to its end" in r.stdout, r
    phone.live("vaultwarden")
    phone.sign(arc)
    assert "can't be read to its end" in phone.verify("vaultwarden", ok=False)
    assert arc.with_name(arc.name + ".holds").read_text().startswith("broken\t")


@pytest.mark.parametrize("program", ["zstd", "sha256sum"])
@pytest.mark.parametrize("times", [1, 99])
def test_the_monthly_test_blames_no_backup_for_a_program_that_android_ended(phone, program, times):
    """It reads for minutes, and was told "the archive can't be read to its end": a good backup was noted as damaged for ever."""
    arc = phone.archive_of("vaultwarden")
    phone.live("vaultwarden")
    phone.ended(program, times)
    said = phone.verify("vaultwarden", ok=None)
    note = arc.with_name(arc.name + ".holds")
    assert not note.exists() or note.read_text().startswith("yes"), note.read_text()
    test = json.loads(phone.state.read_text())["restore_test"]["items"]["vaultwarden"]
    assert test["result"] in ("proven", "not checked") and "checksum is wrong" not in said, said
    (phone.bin / program).unlink()
    assert "vaultwarden: proven" in phone.verify("vaultwarden")
    assert note.read_text().startswith("yes")


def test_a_wrong_note_goes_when_the_backup_is_tested_again(phone):
    """What an owner can do about a note from an older version."""
    arc = phone.archive_of("vaultwarden")
    phone.live("vaultwarden")
    note = arc.with_name(arc.name + ".holds")
    for words in ("the archive can't be read to its end, or is not one of ours", "the checksum is wrong: the file changed after the backup"):
        note.write_text(f"broken\t{words}\n")
        phone.verify(f"--archive={arc}")
        assert note.read_text().startswith("yes")
