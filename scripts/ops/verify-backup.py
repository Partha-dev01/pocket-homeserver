#!/usr/bin/env python3
"""verify-backup.py: the part of ops/verify-backup.sh that looks into unpacked files.

    app DIR [FILE]   check every SQLite database below DIR; FILE has to be there
    chat DIR         check that the Matrix server's database (RocksDB) is complete
    json             turn "name TAB result TAB detail TAB archive" lines into the state for alerts.py

app and chat print what they found and exit with 1 if something is damaged or missing.
DIR must be a copy: opening a database can change it.
"""
import json
import os
import re
import sqlite3
import stat
import struct
import sys
import time
import urllib.parse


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
    except sqlite3.DatabaseError as e:
        raise Damaged(str(e)) from None
    finally:
        db.close()


def check_app(root, needed=None):
    databases, files = 0, list(regular_files(root))
    if needed and not (os.path.isfile(os.path.join(root, needed)) and os.path.getsize(os.path.join(root, needed))):
        raise Damaged(f"{needed} is missing in it, or empty")
    for path in files:
        if not os.path.exists(path):                    # a -wal file, gone with its database closed
            continue
        with open(path, "rb") as f:
            if f.read(16) != b"SQLite format 3\0":
                continue
        databases += 1
        try:
            check_sqlite(path)
        except Damaged as e:
            raise Damaged(f"the database {os.path.relpath(path, root)} is damaged: {e}") from None
    if not files:
        raise Damaged("the archive holds no files")
    if not databases:
        return f"{count(len(files), 'file')}, no SQLite database among them"
    return f"{count(len(files), 'file')}, {count(databases, 'database')} without damage"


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
    if len(sys.argv) not in (3, 4) or sys.argv[1] not in ("app", "chat"):
        sys.exit(__doc__)
    try:
        print((check_chat if sys.argv[1] == "chat" else check_app)(*sys.argv[2:]))
    except Damaged as e:
        print(e)
        sys.exit(1)


if __name__ == "__main__":
    main()
