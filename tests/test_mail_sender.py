"""tests/test_mail_sender.py — who may send as whom through the bundled mail server.

Runs the shipped maddy.conf template with a real Maddy (0.9.5 was used to write it)
and a local stand-in for the outbound relay. Skipped where Maddy is not installed.
"""
import shutil
import smtplib
import socket
import socketserver
import subprocess
import threading
import time
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
TEMPLATE = REPO_ROOT / "scripts/email/maddy.conf.tmpl"
OUT, D = "someone@example.net", "@mail.example.org"


def render(root, imap=1, inject=2, submission=3, relay=4):
    text = TEMPLATE.read_text(encoding="utf-8").replace("/opt/maddy", str(root))
    for k, v in {"__MAIL_HOSTNAME__": "mx.mail.example.org", "__MAIL_DOMAIN__": D[1:], "__IMAP_PORT__": imap,
                 "__INJECT_PORT__": inject, "__INJECT_USER__": "ingest" + D, "__SUBMISSION_PORT__": submission,
                 "targets tcp://smtp.resend.com:587": f"targets tcp://127.0.0.1:{relay}",
                 "starttls yes": "starttls no", "auth plain resend {env:RESEND_API_KEY}": ""}.items():
        text = text.replace(k, str(v))
    return text


def test_no_placeholder_is_left_for_the_installer_to_miss():
    step = (REPO_ROOT / "scripts/steps/85-install-email.sh").read_text(encoding="utf-8")
    assert "__INJECT_USER__" in step
    assert not [w for w in render("/x").split() if w.startswith("__") and not w.startswith("__PLACEHOLDER")]


class Relay(socketserver.StreamRequestHandler):
    def handle(self):
        def say(line):
            self.wfile.write(line + b"\r\n")
        say(b"220 relay")
        for line in self.rfile:
            verb = line[:4].upper()
            if verb == b"DATA":
                say(b"354 go")
                while self.rfile.readline() not in (b".\r\n", b""):
                    pass
            say(b"221 bye" if verb == b"QUIT" else b"250 ok")
            if verb == b"QUIT":
                return


@pytest.fixture(scope="module")
def mail(tmp_path_factory):
    maddy = shutil.which("maddy")
    if not maddy:
        pytest.skip("maddy not installed")
    root = tmp_path_factory.mktemp("maddy")
    (root / "state").mkdir()
    (root / "run").mkdir()
    relay = socketserver.ThreadingTCPServer(("127.0.0.1", 0), Relay)
    relay.daemon_threads = True
    threading.Thread(target=relay.serve_forever, daemon=True).start()
    held = [socket.create_server(("127.0.0.1", 0)) for _ in range(3)]
    ports = [s.getsockname()[1] for s in held]
    for s in held:
        s.close()
    (root / "maddy.conf").write_text(render(root, *ports, relay.server_address[1]))
    env = {"MADDY_CONFIG": str(root / "maddy.conf")}      # no PATH: webmail's php-fpm runs Maddy like this
    for user in ("ingest", "admin", "alice", "bob"):
        subprocess.run([maddy, "creds", "create", user + D], input=b"pw\n", env=env, check=True, capture_output=True)
        subprocess.run([maddy, "imap-acct", "create", user + D], env=env, check=True, capture_output=True)
    p = subprocess.Popen([maddy, "run"], env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    for _ in range(100):
        with socket.socket() as s:
            if s.connect_ex(("127.0.0.1", ports[2])) == 0:
                break
        time.sleep(0.1)
    yield {"inject": ports[1], "submission": ports[2]}
    p.terminate()
    p.wait(10)
    relay.shutdown()


def accepted(mail, port, user, sender, to, *headers):
    with smtplib.SMTP("127.0.0.1", mail[port], timeout=20) as c:
        c.login(user + D, "pw")
        try:
            c.sendmail(sender, [to], "\r\n".join([*headers, "Subject: x", "", "Sender: quoted text", ""]))
            return True
        except smtplib.SMTPException:
            return False


BOB, ADMIN = "bob" + D, "admin" + D


@pytest.mark.parametrize("to", [OUT, "alice" + D], ids=["outside", "member"])
@pytest.mark.parametrize("sender,headers", [
    (ADMIN, ["From: " + ADMIN]),
    (BOB, ["From: Admin <%s>" % ADMIN]),
    (BOB, ["From: " + ADMIN, "Sender: " + BOB]),
    (BOB, ["From: " + ADMIN, "sender : " + BOB]),
    (BOB, ["From: " + BOB, "From: " + ADMIN]),
], ids=["all", "from", "sender", "sender-space", "two-from"])
def test_a_member_cannot_send_as_somebody_else(mail, sender, headers, to):
    assert not accepted(mail, "submission", "bob", sender, to, *headers)


@pytest.mark.parametrize("sender", [ADMIN, BOB])
def test_a_member_cannot_use_the_inbound_door(mail, sender):
    assert not accepted(mail, "inject", "bob", sender, "alice" + D, "From: " + ADMIN)


def test_what_the_product_sends_still_goes_out(mail):
    assert accepted(mail, "submission", "bob", BOB, OUT, "From: Bob <%s>" % BOB)
    assert accepted(mail, "submission", "bob", "Bob" + D, "alice" + D, "From: Bob" + D)
    assert accepted(mail, "submission", "admin", ADMIN, OUT, "From: " + ADMIN)              # form mail
    assert accepted(mail, "inject", "ingest", "ingest" + D, "alice" + D, "From: x@example.net")   # the drain
