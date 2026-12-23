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
import re
import sqlite3
import sys
from urllib.parse import urlencode as form

NAME = os.environ.get("ADMIN_USER") or "admin"
PASSWORD = os.environ.get("ADMIN_PASSWORD", "")


class Refused(Exception):
    pass


def call(method, path, body=None, headers=(), timeout=120):
    """The status and the JSON of the answer (None if it isn't JSON), or where a redirect goes."""
    c = http.client.HTTPConnection("127.0.0.1", int(sys.argv[3]), timeout=timeout)
    kind = "application/x-www-form-urlencoded" if isinstance(body, str) else "application/json"
    c.request(method, path, json.dumps(body) if isinstance(body, dict) else body, {"Content-Type": kind, **dict(headers)})
    r = c.getresponse()
    if r.status in (301, 302, 303):
        return r.status, r.getheader("Location")
    try:
        return r.status, json.loads(r.read())
    except ValueError:
        return r.status, None


def expect(status, what):
    if status not in (200, 204, 302):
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


class kavita:
    query = """SELECT u.UserName FROM AspNetUsers u JOIN AspNetUserRoles r ON r.UserId = u.Id
               JOIN AspNetRoles x ON x.Id = r.RoleId WHERE x.Name = 'Admin'"""

    def claim():
        def exists():
            status, answer = call("GET", "/api/Admin/exists")
            expect(status, "to say whether it has an administrator")
            return answer is True
        if exists():
            return False
        if not re.fullmatch(r"[a-zA-Z0-9\-._@+/]+", NAME):
            raise Refused("ADMIN_USER in .env may have only letters, digits and - . _ @ + / for this app")
        if not 6 <= len(PASSWORD) <= 256:
            raise Refused("ADMIN_PASSWORD in .env must have 6 to 256 characters for this app")
        status, _ = call("POST", "/api/Account/register", {"username": NAME, "email": "", "password": PASSWORD})
        expect(status, "the first account")
        if not exists():
            return None
        status, _ = call("POST", "/api/Account/login", {"username": NAME, "password": PASSWORD})
        expect(status, "to sign in with the new account")
        return True


class audiobookshelf:
    query = "SELECT username, pash FROM users WHERE type IN ('root', 'admin')"

    def claim():
        def has_owner():
            status, answer = call("GET", "/status")
            expect(status, "to say whether it is set up")
            return bool(answer and answer.get("isInit"))
        if has_owner():
            return False
        if PASSWORD != PASSWORD.strip():
            raise Refused("ADMIN_PASSWORD in .env starts or ends with a blank, and this app's sign-in page removes those")
        status, _ = call("POST", "/init", {"newRoot": {"username": NAME, "password": PASSWORD}})
        expect(status, "the first account")
        if not has_owner():
            return None
        # It also makes a root user without a password if something goes wrong, so sign in, and out again.
        status, answer = call("POST", "/login", {"username": NAME, "password": PASSWORD}, {"x-return-tokens": "true"})
        expect(status, "to sign in with the new account")
        user = (answer or {}).get("user") or {}
        call("POST", "/logout", {}, {"x-refresh-token": user.get("refreshToken") or ""})
        return True if user.get("type") == "root" else None


class trilium:
    # It has a password and no names.
    query = "SELECT 'whoever knows the password' FROM options WHERE name = 'passwordVerificationHash' AND value <> ''"

    def claim():
        def has_document():
            status, answer = call("GET", "/api/setup/status")
            expect(status, "to say whether it is set up")
            answer = answer or {}
            if answer.get("hasExistingData") and not answer.get("isInitialized"):
                raise Refused("it holds notes and waits for your choice after \"Start over\". A new document would erase them")
            return answer.get("isInitialized")

        def has_password():
            return call("GET", "/set-password")[1] == "login"       # where it sends the visitor
        if has_document() and has_password():
            return False
        if len(PASSWORD) < 4 or PASSWORD != PASSWORD.strip():
            raise Refused("ADMIN_PASSWORD in .env needs 4 characters or more and no blank at its start or end for this app")
        if not has_document():
            status, _ = call("POST", "/api/setup/new-document", {}, timeout=900)       # with its example notes
            expect(status, "a new document")
        status, _ = call("POST", "/set-password", form({"password1": PASSWORD, "password2": PASSWORD}))
        expect(status, "the password")
        if not has_password():
            return None
        status, _ = call("POST", "/login", form({"password": PASSWORD}))
        expect(status, "to sign in with the new password")
        return True


class memos:
    # memos.sh makes its account, because it also closes the sign-up.
    query = "SELECT username FROM user WHERE role IN ('HOST', 'ADMIN')"


def owners(app, database):
    db = sqlite3.connect(pathlib.Path(database).as_uri() + "?mode=ro", uri=True)
    # ascii(): a stranger may have chosen the name, with control characters for this terminal.
    return ", ".join(ascii(name) + ("" if all(password) else " (HAS NO PASSWORD)") for name, *password in db.execute(app.query))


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
