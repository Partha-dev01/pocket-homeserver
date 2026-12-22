#!/usr/bin/env python3
"""matrix_account.py register | login | is-first-token — one request for an account.

Name U, password P and registration token T come from the environment, because a
command line is visible in /proc.

register and login print three lines: access token, user id, and the server's reason
if there is no access token. Exit code 1 without one.

is-first-token makes no account. It sends T without a password, which the server
refuses with 400 if T is good and with 401 if not. Exit code 0 if T is good.
"""
import json
import os
import sys
import urllib.error
import urllib.request

HS = (os.environ.get("MATRIX_HS_API") or "http://127.0.0.1:8448").rstrip("/")
DEVICE = {"initial_device_display_name": "pocket-homeserver"}


def post(path, body):
    req = urllib.request.Request(HS + "/_matrix/client/v3" + path, json.dumps(body).encode(),
                                 {"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=60) as r:      # hashing a password is slow on a phone
            status, raw = r.status, r.read()
    except urllib.error.HTTPError as e:
        status, raw = e.code, e.read()
    except OSError as e:
        return 0, {"error": f"the homeserver does not answer ({e})"}
    try:
        return status, json.loads(raw)
    except ValueError:
        return status, {"error": f"HTTP {status}"}


def register(account):
    status, answer = post("/register", {})
    if "session" not in answer:
        return status, answer
    return post("/register", {**account, "auth": {
        "type": "m.login.registration_token", "token": os.environ["T"], "session": answer["session"]}})


def main():
    what = sys.argv[1] if len(sys.argv) == 2 else ""
    if what == "is-first-token":
        return 0 if register({})[0] == 400 else 1
    if what == "register":
        status, answer = register({"username": os.environ["U"], "password": os.environ["P"], **DEVICE})
    elif what == "login":
        status, answer = post("/login", {"type": "m.login.password", "password": os.environ["P"],
                                         "identifier": {"type": "m.id.user", "user": os.environ["U"]}, **DEVICE})
    else:
        print(__doc__, file=sys.stderr)
        return 2
    token = answer.get("access_token", "")
    print(token, answer.get("user_id", ""), "" if token else answer.get("error") or f"HTTP {status}", sep="\n")
    return 0 if token else 1


if __name__ == "__main__":
    sys.exit(main())
