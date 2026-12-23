"""first_account.py: apps that make whoever opens them first the administrator.

  first_account.py owners APP DATABASE   print the administrators; nothing if there is none, or if this
                                         can't be read
  first_account.py claim APP PORT        make ADMIN_USER with ADMIN_PASSWORD (both from the environment)
                                         the first account. Prints "created", or "kept" if there was one.

A claim sends what the app's own first page sends, and then asks the app again. None of these apps has a
documented setting for it. An app's answer is never shown: it can repeat the password.
Used through first-account.sh.
"""
import http.client
import json
import os
import pathlib
import sqlite3
import sys

NAME = os.environ.get("ADMIN_USER") or "admin"
PASSWORD = os.environ.get("ADMIN_PASSWORD", "")


class Refused(Exception):
    pass


def call(method, path, body=None):
    """The status and the JSON of the answer, None if it isn't JSON."""
    c = http.client.HTTPConnection("127.0.0.1", int(sys.argv[3]), timeout=120)
    c.request(method, path, None if body is None else json.dumps(body), {"Content-Type": "application/json"})
    r = c.getresponse()
    try:
        return r.status, json.loads(r.read())
    except ValueError:
        return r.status, None


def expect(status, what):
    if status != 200:
        raise Refused("it refused %s (HTTP %d)" % (what, status))


# ── One class per app: `query` for its database, claim() returns False if it has an owner ──

class navidrome:
    # Not ND_DEVAUTOCREATEADMINPASSWORD: always the name "admin", and Navidrome logs the password.
    query = "SELECT user_name FROM user WHERE is_admin"

    def claim():
        me = {"username": NAME, "password": PASSWORD}
        status, _ = call("POST", "/auth/createAdmin", me)
        if status == 403:
            return False
        expect(status, "the first account")
        status, answer = call("POST", "/auth/login", me)
        expect(status, "to sign in with the new account")
        return bool(answer and answer.get("isAdmin")) or None


def owners(app, database):
    db = sqlite3.connect(pathlib.Path(database).as_uri() + "?mode=ro", uri=True)
    # ascii(): a stranger may have chosen the name, with control characters for this terminal.
    return ", ".join(ascii(row[0]) for row in db.execute(app.query))


def main():
    mode, app = sys.argv[1], globals()[sys.argv[2]]
    if mode == "owners":
        print(owners(app, sys.argv[3]))
        return
    try:
        made = app.claim()
        if made is None:
            raise Refused("it accepted the first account, but still says that it has none")
        print("created" if made else "kept")
    except Refused as e:
        sys.exit("%s: %s" % (sys.argv[2], e))
    except (OSError, http.client.HTTPException) as e:
        sys.exit("%s: no usable answer (%s)" % (sys.argv[2], type(e).__name__))


if __name__ == "__main__":
    main()
