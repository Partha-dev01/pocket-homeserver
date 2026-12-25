#!/usr/bin/env python3
"""verify-backup.py: the part of ops/verify-backup.sh that looks into unpacked files.

    app DIR NAME   check that what the app NAME needs is there, and every database below DIR
    chat DIR       check that the Matrix server's database (RocksDB) is complete
    needs          print for each app what has to be there
    json           turn "name TAB result TAB detail TAB archive" lines into the state for alerts.py

app and chat print what they found and exit with 1 if something is damaged or missing.
DIR must be a copy: opening a database can change it.
"""
import fnmatch
import json
import os
import re
import sqlite3
import stat
import struct
import sys
import time
import urllib.parse


# Without these files a backup is worth nothing. "*" stands for one folder: at least one, and one for each account.
# A backup that lost its database is a good archive all the same, so somebody has to know what belongs in it.
NEEDS = {
    "adguard": ("AdGuardHome.yaml",),                       # the databases beside it hold statistics and sign-ins
    "audiobookshelf": ("config/absdatabase.sqlite",),
    "filebrowser": ("filebrowser.db",),
    "forgejo": ("data/forgejo.db", "app.ini"),              # app.ini has the key for what is encrypted in the database
    "freshrss": ("users/*/db.sqlite",),
    "kavita": ("kavita.db",),
    "linkding": ("db.sqlite3",),
    "maddy": ("imapsql.db", "credentials.db"),
    "memos": ("memos_prod.db",),
    "navidrome": ("navidrome.db",),
    "radicale": ("users.htpasswd",),
    "settings": ("env",),
    "sites-forms": ("sites-forms.db",),
    "snappymail": ("_data_/_default_/configs/application.ini",),
    "syncthing": ("config.xml", "cert.pem", "key.pem"),     # its index can be made again
    "trilium": ("document.db",),
    "vaultwarden": ("db.sqlite3",),
    "vikunja": ("vikunja.db",),
    "wallabag": ("db/wallabag.sqlite",),
}
ACCOUNTS = {"freshrss": "users/*/config.php"}               # stands beside the database of each account
UPLOADS = {"memos": "assets/"}                              # keeps the names that people gave their files
DATABASE = re.compile(r"\.(db|sqlite3?)$", re.I)


class Damaged(Exception):
    pass


def count(n, what):
    return f"{n} {what}{'' if n == 1 else 's'}"


def regular_files(root):
    # Never follow a link out of the copy: it could lead to the live data.
    for folder, _, names in os.walk(root):
        for name in names:
            path = os.path.join(folder, name)
            if stat.S_ISREG(os.lstat(path).st_mode):
                yield path


# ── SQLite ───────────────────────────────────────────────────────────────────
# Reported by integrity_check, but no damage: data against a rule the app added later, and
# search indexes that need a part of the app to be read.
NO_DAMAGE = ("NULL value in ", "CHECK constraint failed in ", "unable to validate ")


def check_sqlite(path):
    db = sqlite3.connect(f"file:{urllib.parse.quote(path)}?mode=rw", uri=True)
    try:
        pragma = "integrity_check"
        while True:
            try:
                found = [row[0] for row in db.execute(f"PRAGMA {pragma}")]
                break
            except sqlite3.OperationalError as e:
                # The app sorts by a rule of its own, so the order in its indexes can't be
                # checked here. quick_check checks everything else.
                rule = re.fullmatch(r"no such collation sequence: (.+)", str(e))
                if not rule:
                    raise
                db.create_collation(rule[1], lambda a, b: (a > b) - (a < b))
                pragma = "quick_check"
        bad = [line for line in found if line != "ok" and not line.startswith(NO_DAMAGE)]
        if bad:
            raise Damaged(bad[0].splitlines()[-1])
        return db.execute("SELECT count(*) FROM sqlite_master").fetchone()[0]
    except sqlite3.DatabaseError as e:
        raise Damaged(str(e)) from None
    finally:
        db.close()


# ── Bolt ─────────────────────────────────────────────────────────────────────
# File Browser and AdGuard. Pages of one size: two that name the root of the tree, then branches and leaves. A leaf can
# hold a tree of its own. There is no checksum over the data, so the tree is followed to its end. Format: page.go, bucket.go
# and meta.go in go.etcd.io/bbolt.
def bolt_root(data):
    """(root page, size of a page, number of pages) from the newer one of the two first pages, or None if both are bad."""
    found = []
    for at in [0] + [4096 << i for i in range(5)] + [1024, 2048]:
        if len(data) < at + 80:
            continue
        magic, version, size, _, root, _, _, pages, change = struct.unpack_from("<IIIIQQQQQ", data, at + 16)
        said, right = struct.unpack_from("<Q", data, at + 72)[0], 0xCBF29CE484222325
        for byte in data[at + 16:at + 72]:                  # FNV-1a
            right = (right ^ byte) * 0x100000001B3 & 0xFFFFFFFFFFFFFFFF
        if magic == 0xED0CDAED and version == 2 and said == right and at in (0, size):
            found.append((change, root, size, pages))
    return max(found)[1:] if found else None


def check_bolt(data):
    """Returns how many entries it has."""
    root, size, pages = bolt_root(data)
    todo, seen, entries = [root], set(), 0

    def follow(at, end):
        """The pages that the one from `at` to `end` names."""
        nonlocal entries
        _, kind, items, _ = struct.unpack_from("<QHHI", data, at)
        if kind not in (1, 2):
            raise Damaged("a page of it is not whole")
        for item in range(at + 16, at + 16 + 16 * items, 16):
            if kind == 1:
                pos, key, child = struct.unpack_from("<IIQ", data, item)
                value = 0
            else:
                tree, pos, key, value = struct.unpack_from("<IIII", data, item)
            begin = item + pos + key
            if begin + value > end:
                raise Damaged("a page of it is not whole")
            if kind == 1:
                yield child
            elif not tree & 1:
                entries += 1
            else:
                child = struct.unpack_from("<Q", data, begin)[0]
                if child:
                    yield child
                else:                                       # a small tree stands in the leaf itself
                    yield from follow(begin + 16, begin + value)
    try:
        while todo:
            page = todo.pop()
            number, _, _, more = struct.unpack_from("<QHHI", data, page * size)
            if number != page or page in seen or not 1 < page < pages or (page + more + 1) * size > len(data):
                raise Damaged("a page of it is missing")
            seen.add(page)
            todo += follow(page * size, (page + more + 1) * size)
    except (struct.error, RecursionError):
        raise Damaged("it ends too early") from None
    return entries


# ── What an app keeps ────────────────────────────────────────────────────────
def only_zeros(path):
    with open(path, "rb") as f:
        return not any(any(piece) for piece in iter(lambda: f.read(1 << 20), b""))


def check_database(path):
    """Returns whether there is anything in it."""
    with open(path, "rb") as f:
        head = f.read(80)
        if head.startswith(b"SQLite format 3\0"):
            return check_sqlite(path)
        if len(head) == 80:
            f.seek(0)
            data = f.read()
            if bolt_root(data):
                return check_bolt(data)
    raise Damaged("it is empty" if not head else "it holds only zeros" if only_zeros(path) else None)


def check_app(root, app):
    found = {os.path.relpath(path, root).replace(os.sep, "/"): path for path in regular_files(root)}
    if not found:
        raise Damaged("the archive holds no files")
    needed = set()
    for name in NEEDS[app]:
        some = {path for path in found if fnmatch.fnmatchcase(path, name) and path.count("/") == name.count("/")}
        some |= {os.path.dirname(path) + "/" + os.path.basename(name) for path in found if app in ACCOUNTS and fnmatch.fnmatchcase(path, ACCOUNTS[app])}
        needed |= some or {name}
    for name in sorted(needed):
        if name not in found:
            raise Damaged(f"{name} is not in it")
    databases = 0
    for name, path in sorted(found.items(), key=lambda x: (x[0] not in needed, x[0])):
        if not os.path.exists(path):                    # a -wal file, gone with its database closed
            continue
        is_one = DATABASE.search(name) and not name.startswith(UPLOADS.get(app, "\0"))
        if not is_one:
            with open(path, "rb") as f:
                is_one = f.read(16) == b"SQLite format 3\0"
        if not is_one:
            if name in needed and only_zeros(path):
                raise Damaged(f"{name} is empty")
            continue
        try:
            filled = check_database(path)
        except Damaged as e:
            raise Damaged(f"the database {name} is damaged: {e}" if e.args[0] else f"{name} has the name of a database, but its beginning is wrong") from None
        if name in needed and not filled:
            raise Damaged(f"the database {name} holds nothing")
        databases += 1
    if databases:
        return f"{count(len(found), 'file')}, {count(databases, 'database')} without damage"
    return f"{count(len(found), 'file')}, {' and '.join(sorted(needed))} among them. {'It' if app == 'settings' else 'This app'} keeps no database, and nobody looked into the files"


# ── RocksDB ──────────────────────────────────────────────────────────────────
# CURRENT names the MANIFEST, a log of changes that ends in the list of data files. After an
# unclean stop that list can name files that were never written, and the server can't start.
# Format: db/log_format.h and db/version_edit.cc in RocksDB.
class Reader:
    def __init__(self, data):
        self.data, self.at = data, 0

    def number(self):
        value = shift = 0
        while True:
            byte = self.data[self.at]
            self.at += 1
            value |= (byte & 127) << shift
            shift += 7
            if byte < 128:
                return value

    def text(self):
        size = self.number()
        if self.at + size > len(self.data):
            raise IndexError
        self.at += size
        return self.data[self.at - size:self.at]


def log_records(data):
    at, parts = 0, b""
    while at + 7 <= len(data):
        left = 32768 - at % 32768
        if left < 7:
            at += left
            continue
        size, kind = struct.unpack_from("<HB", data, at + 4)
        if kind == 0:                                   # the rest of the block is empty
            at += left
            continue
        head = 11 if 5 <= kind <= 8 else 7
        body = data[at + head:at + head + size]
        if len(body) < size:
            raise IndexError                            # cut off
        at += head + size
        kind = (kind - 1) % 4 + 1                       # full, first, middle, last
        parts = body if kind in (1, 2) else parts + body
        if kind in (1, 4):
            yield parts


def live_files(manifest):
    """{(column family, file number): size} at the end of the log."""
    live = {}
    for record in log_records(manifest):
        r, family, added, gone, dropped = Reader(record), 0, {}, set(), False
        while r.at < len(record):
            tag = r.number()
            if tag in (2, 3, 4, 9, 10, 203, 300, 8197):
                r.number()
            elif tag in (1, 201):
                r.text()
            elif tag == 5:
                r.number(), r.text()
            elif tag == 6:                              # deleted file: level, number
                r.number()
                gone.add(r.number())
            elif tag in (7, 100, 102, 103):             # new file: level, number, [path,] size, two keys, ...
                r.number()
                number = r.number()
                if tag == 102:
                    r.number()
                added[number] = r.number()
                r.text(), r.text()
                if tag != 7:
                    r.number(), r.number()
                while tag == 103 and r.number() != 1:
                    r.text()
            elif tag == 200:
                family = r.number()
            elif tag == 202:
                dropped = True
            elif tag & 8192 and tag != 8196:            # may be skipped, says the format
                r.text()
            else:
                raise ValueError(tag)
        for number in gone:
            live.pop((family, number), None)
        live.update({(family, number): size for number, size in added.items()})
        if dropped:
            live = {key: size for key, size in live.items() if key[0] != family}
    return live


def check_chat(root):
    base = os.path.join(root, "db")
    try:
        with open(os.path.join(base, "CURRENT")) as f:
            name = f.read().strip()
        if not re.fullmatch(r"MANIFEST-\d+", name):
            raise Damaged("CURRENT doesn't name a list of files")
        with open(os.path.join(base, name), "rb") as f:
            live = live_files(f.read())
    except (OSError, UnicodeDecodeError) as e:
        raise Damaged(f"the database is not complete: {getattr(e, 'strerror', None) or 'CURRENT is damaged'}") from None
    except (ValueError, IndexError):
        raise Damaged("its list of files can't be read, so nobody can say whether it is complete") from None
    for (_, number), size in sorted(live.items()):
        path = os.path.join(base, f"{number:06d}.sst")
        try:
            with open(path, "rb") as f:
                there = f.seek(0, 2)
                f.seek(max(0, there - 8))
                end = f.read()
        except OSError:
            raise Damaged(f"{os.path.basename(path)} is missing, one of {len(live)} data files") from None
        if there != size or end != bytes.fromhex("f7cff485b741e288"):
            raise Damaged(f"{os.path.basename(path)} is not complete")
    media = sum(1 for _ in regular_files(os.path.join(base, "media")))
    return f"all {len(live)} data files of the database are complete, {count(media, 'uploaded file')}"


def as_json():
    now, items = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()), {}
    for line in sys.stdin:
        name, result, detail, archive = line.rstrip("\n").split("\t")
        items[name] = {"result": result, "detail": detail, "archive": archive, "checked": now}
        if result == "proven":
            items[name]["proven"] = now
    json.dump({"time": now, "items": items}, sys.stdout)


def main():
    if sys.argv[1:] == ["json"]:
        return as_json()
    if sys.argv[1:] == ["needs"]:
        return print("\n".join(f"{app}: {', '.join(names)}" for app, names in NEEDS.items()))
    if not (len(sys.argv) == 4 and sys.argv[1] == "app" and sys.argv[3] in NEEDS or len(sys.argv) == 3 and sys.argv[1] == "chat"):
        sys.exit(__doc__)
    try:
        print((check_chat if sys.argv[1] == "chat" else check_app)(*sys.argv[2:]))
    except Damaged as e:
        print(e)
        sys.exit(1)


if __name__ == "__main__":
    main()
