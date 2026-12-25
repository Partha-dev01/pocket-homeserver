"""tests/test_slow_visitors.py: people who send a form very slowly can't stop the panel.

The panel has four threads, and each request takes one until its body has arrived. Four visitors of
a hosted site's form, one byte now and then, and the owner got no answer for as long as they went on.
The real panel runs under gunicorn with the options of steps/70; the last test has the real Caddy
in front of it.
"""
import hashlib
import hmac
import http.client
import json
import os
import re
import shutil
import socket
import subprocess
import sys
import threading
import time
import urllib.parse
from pathlib import Path

import pytest

pytest.importorskip("flask")
pytest.importorskip("gunicorn")
REPO = Path(__file__).resolve().parents[1]
PW, GATE = "correct horse", "g" * 64
FORM = {"Host": "blog.example.org", "X-Pocket-Site": "blog", "X-Pocket-Forms-Gate": GATE}


def free_port():
    with socket.create_server(("127.0.0.1", 0)) as s:
        return s.getsockname()[1]


def listens(port, process):
    for _ in range(200):
        with socket.socket() as s:
            if s.connect_ex(("127.0.0.1", port)) == 0:
                return
        assert process.poll() is None, "the program ended"
        time.sleep(0.05)
    raise AssertionError("does not listen")


@pytest.fixture()
def panel(tmp_path):
    for d in ("data/secrets", "state", "logs", "sites", "home"):
        (tmp_path / d).mkdir(parents=True)
    (tmp_path / "env").write_text("ENABLE_SITES=true\nENABLE_SITES_FORMS=true\nENABLE_SITES_WEBHOOKS=true\n")
    (tmp_path / "sites/.registry.json").write_text(json.dumps({"sites": {"blog": {}}}))
    (tmp_path / "state/sites-forms.gate").write_text(GATE)
    (tmp_path / "data/secrets/adminweb-password.hash").write_text(
        (b"s" * 16).hex() + ":" + hashlib.scrypt(PW.encode(), salt=b"s" * 16, n=2 ** 14, r=8, p=1, dklen=32).hex())
    port = free_port()
    env = {k: v for k, v in os.environ.items() if not k.startswith(("POCKET_", "ENABLE_"))}
    env.update(HOME=str(tmp_path / "home"), DATA_DIR=str(tmp_path / "data"), POCKET_ROOT=str(REPO), POCKET_STATE_DIR=str(tmp_path / "state"),
               POCKET_LOG_DIR=str(tmp_path / "logs"), POCKET_ENV=str(tmp_path / "env"), POCKET_SITES_ROOT=str(tmp_path / "sites"), DOMAIN="example.org")
    options = re.search(r"--workers.*?--graceful-timeout \d+", (REPO / "scripts/steps/70-install-admin.sh").read_text(encoding="utf-8"), re.S)[0]
    p = subprocess.Popen([sys.executable, "-m", "gunicorn", "--chdir", str(REPO / "admin"), "--bind", f"127.0.0.1:{port}",
                          *options.replace("\\", " ").split(), "app:app"], env=env, stderr=open(tmp_path / "gunicorn.log", "w"))
    listens(port, p)
    (tmp_path / "pid").write_text(str(p.pid))
    yield port
    p.kill()
    p.wait()


class Dawdlers:
    """Visitors who send a request without its end, and then a byte now and then. Whoever is thrown out comes back."""
    def __init__(self, port, n, method, path, headers, length="Content-Length: 5000"):
        self.port, self.stop, self.thrown_out = port, False, 0
        self.head = f"{method} {path} HTTP/1.1\r\n" + "".join(f"{k}: {v}\r\n" for k, v in headers.items())
        self.head += f"Content-Type: application/x-www-form-urlencoded\r\n{length}\r\n\r\n"
        self.chunked = "chunked" in length
        self.threads = [threading.Thread(target=self.dawdle, daemon=True) for _ in range(n)]
        for t in self.threads:
            t.start()

    def dawdle(self):
        while not self.stop:
            try:
                with socket.create_connection(("127.0.0.1", self.port), timeout=5) as s:
                    s.sendall(self.head.encode())
                    while not self.stop:
                        s.sendall(b"1\r\na\r\n" if self.chunked else b"a")
                        time.sleep(0.3)
                        s.setblocking(False)
                        try:
                            if s.recv(1000) is not None:       # an answer, or the end
                                break
                        except BlockingIOError:
                            pass
                        s.setblocking(True)
            except OSError:
                pass
            self.thrown_out += 1

    def __enter__(self):
        time.sleep(1.5)
        return self

    def __exit__(self, *a):
        self.stop = True
        for t in self.threads:
            t.join()


def sign_in(port, timeout=5):
    """The status of the owner's sign-in, or what went wrong."""
    try:
        c = http.client.HTTPConnection("127.0.0.1", port, timeout=timeout)
        c.request("GET", "/login")
        r = c.getresponse()
        page, cookie = r.read().decode(), r.getheader("Set-Cookie").split(";")[0]
        csrf = re.search(r'name=_csrf value="([\w-]+)', page)[1]
        c.request("POST", "/login", urllib.parse.urlencode({"_csrf": csrf, "password": PW}),
                  {"Cookie": cookie, "Content-Type": "application/x-www-form-urlencoded"})
        r = c.getresponse()
        r.read()
        return r.status
    except OSError as e:
        return type(e).__name__


def keeps_signing_in(port):
    for i in range(12):
        said = sign_in(port)
        assert said == 302, f"sign-in number {i + 1}: {said}"
    return True


ATTACKS = {
    "the form of a site": ("POST", "/__pocket-forms__/submit/contact", FORM),
    "the sign-in": ("POST", "/login", {"Host": "admin.example.org"}),
    "a webhook": ("POST", "/sites/blog/webhook/forgejo", {"Host": "admin.example.org"}),
    "a page without a form": ("GET", "/login", {"Host": "admin.example.org"}),
    "no such page": ("POST", "/nothing", {"Host": "admin.example.org"}),
}


@pytest.mark.parametrize("attack", ATTACKS)
def test_the_owner_can_sign_in_meanwhile(panel, attack):
    with Dawdlers(panel, 8, *ATTACKS[attack]):
        assert keeps_signing_in(panel)


def test_also_when_the_length_is_not_said(panel):
    with Dawdlers(panel, 8, *ATTACKS["the sign-in"], length="Transfer-Encoding: chunked"):
        assert keeps_signing_in(panel)


def test_also_with_a_body_that_is_too_large(panel):
    with Dawdlers(panel, 8, *ATTACKS["the form of a site"], length="Content-Length: 50000000"):
        assert keeps_signing_in(panel)


def test_a_body_has_twenty_seconds(panel):
    began = time.time()
    with Dawdlers(panel, 1, *ATTACKS["the form of a site"]) as one:
        while not one.thrown_out and time.time() - began < 40:
            time.sleep(0.2)
    assert 18 < time.time() - began < 25


def submit(port, fields, headers):
    c = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
    c.request("POST", "/__pocket-forms__/submit/contact", urllib.parse.urlencode(fields), {"Content-Type": "application/x-www-form-urlencoded", **headers})
    return c.getresponse().status


def peak(tmp_path):
    """The most memory the panel has had so far, in MB."""
    master = (tmp_path / "pid").read_text()
    worker = subprocess.run(["pgrep", "-P", master], capture_output=True, text=True, check=True).stdout.split()[0]
    return int(re.search(r"VmHWM:\s+(\d+)", Path(f"/proc/{worker}/status").read_text())[1]) / 1024


def send(port, method, path, headers, body, chunked=False):
    """The status, or None if the panel hung up before all of it was sent."""
    head = f"{method} {path} HTTP/1.1\r\n" + "".join(f"{k}: {v}\r\n" for k, v in headers.items())
    head += "Transfer-Encoding: chunked\r\n\r\n%x\r\n" % len(body) if chunked else f"Content-Length: {len(body)}\r\n\r\n"
    with socket.create_connection(("127.0.0.1", port), timeout=20) as s:
        try:
            s.sendall(head.encode() + body + (b"\r\n0\r\n\r\n" if chunked else b""))
            return int(s.recv(1000).split()[1])
        except (OSError, IndexError):
            return None


BIG = {**ATTACKS, "tokens": ("POST", "/tokens", {"Host": "admin.example.org"}), "an upload": ("POST", "/sites/upload?name=blog", {"Host": "admin.example.org"})}


@pytest.mark.parametrize("chunked", [False, True], ids=["length", "chunked"])
@pytest.mark.parametrize("modules", ["on", "off"])
def test_a_stranger_cannot_fill_the_memory(panel, tmp_path, modules, chunked):
    """Two webhook messages of 90 MB took 550 MB, without a password, also with webhooks switched off."""
    if modules == "off":
        (tmp_path / "env").write_text("ENABLE_SITES=true\nENABLE_SITES_FORMS=false\nENABLE_SITES_WEBHOOKS=false\n")
    assert sign_in(panel) == 302
    grown = {}
    for name, (method, path, headers) in BIG.items():
        before = peak(tmp_path)
        senders = [threading.Thread(target=send, args=(panel, method, path, headers, b"a" * 30_000_000, chunked)) for _ in range(2)]
        [t.start() for t in senders]
        [t.join() for t in senders]
        grown[name] = round(peak(tmp_path) - before)
    print(grown)
    assert max(grown.values()) <= 8, grown
    assert sign_in(panel) == 302


def test_a_webhook_is_read_up_to_two_megabytes(panel, tmp_path):
    folder = tmp_path / "state/sites-webhook"
    folder.mkdir()
    (folder / "blog.secret").write_text("k" * 40)

    def push(size, key=b"k" * 40):
        body = json.dumps({"ref": "refs/heads/another-branch", "commits": [{"added": ["x" * size]}]}).encode()
        return send(panel, "POST", "/sites/blog/webhook/forgejo", {"Host": "admin.example.org", "X-Forgejo-Signature": hmac.new(key, body, "sha256").hexdigest()}, body)
    assert push(100) == push(2_000_000) == 200                 # read, understood, and not the branch to deploy
    assert push(100, b"wrong") == 401
    assert push(2_200_000) == 413
    (tmp_path / "env").write_text("ENABLE_SITES=true\nENABLE_SITES_WEBHOOKS=false\n")
    assert push(100) == 404
    (tmp_path / "env").write_text("ENABLE_SITES=true\nENABLE_SITES_WEBHOOKS=true\n")
    assert push(100) == 200, "switched on again, without a restart"


def test_ordinary_requests_are_as_before(panel):
    assert submit(panel, {"name": "Ada", "text": "x" * 4000}, FORM) == 200
    assert submit(panel, {f"f{i}": "x" * 4000 for i in range(20)}, FORM) == 413
    assert sign_in(panel) == 302


def test_the_owners_own_slow_request_is_not_cut_off(panel):
    """An upload may take minutes."""
    c = http.client.HTTPConnection("127.0.0.1", panel, timeout=20)
    c.request("GET", "/login")
    r = c.getresponse()
    csrf, cookie = re.search(r'name=_csrf value="([\w-]+)', r.read().decode())[1], r.getheader("Set-Cookie").split(";")[0]
    c.request("POST", "/login", urllib.parse.urlencode({"_csrf": csrf, "password": PW}), {"Cookie": cookie, "Content-Type": "application/x-www-form-urlencoded"})
    r = c.getresponse()
    r.read()
    cookie = next(v for k, v in r.getheaders() if k == "Set-Cookie" and v.startswith("session=")).split(";")[0]
    c.request("GET", "/tokens", headers={"Cookie": cookie})
    csrf = re.search(r'name=_csrf value="([\w-]+)', c.getresponse().read().decode())[1]
    with Dawdlers(panel, 4, *ATTACKS["the sign-in"]), socket.create_connection(("127.0.0.1", panel), timeout=20) as s:
        body = f"_csrf={csrf}".encode()
        s.sendall(f"POST /theme HTTP/1.1\r\nHost: x\r\nCookie: {cookie}\r\nContent-Type: application/x-www-form-urlencoded\r\nContent-Length: {len(body)}\r\n\r\n".encode())
        for i in range(len(body)):
            s.sendall(body[i:i + 1])
            time.sleep(0.1)
        assert b" 302 " in s.recv(1000).split(b"\r\n")[0]


def test_the_owners_plain_form_with_a_file_arrives(panel):
    """The form for a new site without the page's script: one body of some megabytes, read by the page itself."""
    c = http.client.HTTPConnection("127.0.0.1", panel, timeout=20)

    def ask(method, path, body=None, **headers):
        c.request(method, path, body, headers)
        r = c.getresponse()
        cookies = [v.split(";")[0] for k, v in r.getheaders() if k == "Set-Cookie" and v.startswith("session=")]
        return r.status, r.getheader("Location"), r.read().decode(), cookies[-1] if cookies else headers.get("Cookie")
    form = "application/x-www-form-urlencoded"
    _, _, page, cookie = ask("GET", "/login")
    status, _, _, cookie = ask("POST", "/login", urllib.parse.urlencode({"_csrf": re.search(r'name=_csrf value="([\w-]+)', page)[1], "password": PW}), **{"Cookie": cookie, "Content-Type": form})
    assert status == 302
    _, _, page, cookie = ask("GET", "/sites?new=.", Cookie=cookie)
    csrf = re.search(r'name=_csrf value="([\w-]+)', page)[1]
    body = b"".join(b'--X\r\nContent-Disposition: form-data; name="%s"\r\n\r\n%s\r\n' % (k, v.encode()) for k, v in ((b"_csrf", csrf), (b"name", "shop"), (b"password", PW)))
    body += b'--X\r\nContent-Disposition: form-data; name="file"; filename="notes.txt"\r\n\r\n' + b"a" * 3_000_000 + b"\r\n--X--\r\n"
    status, to, _, cookie = ask("POST", "/sites/new", body, **{"Cookie": cookie, "Content-Type": "multipart/form-data; boundary=X"})
    assert (status, to) == (302, "/sites?new=shop#st-new")
    assert "Nothing was published: choose a zip file." in ask("GET", "/sites?new=shop", Cookie=cookie)[2]        # password and session were right


@pytest.mark.skipif(not shutil.which("caddy"), reason="no caddy")
def test_behind_caddy_a_slow_form_still_arrives(panel, tmp_path):
    """Caddy takes the body in first, so an honest visitor on a bad line doesn't lose the form to the others."""
    port = free_port()
    text = (REPO / "scripts/apps/sites.sh").read_text(encoding="utf-8")
    block = subprocess.run(["bash", "-c", f"LABEL_INDEX=2 ADMINWEB_PORT={panel} FORMS_GATE_TOKEN={GATE}; printf '%s' " + re.search(r"  FORMS_BLOCK=(\$'.*)", text)[1]],
                           capture_output=True, text=True, check=True).stdout
    site = (REPO / "scripts/sites/sites.caddy.tmpl").read_text(encoding="utf-8")
    for k, v in {"${DOMAIN}": "example.org", "${CADDY_PORT}": str(port), "${CADDY_BIND}": "127.0.0.1", "__L__": "2", "\t__SPA_TRY_FILES__": "", "\t__ANALYTICS_LOG__": "",
                 "\t__FORMS_BLOCK__": block}.items():
        site = site.replace(k, v)
    (tmp_path / "Caddyfile").write_text("{\n\tadmin off\n\tauto_https off\n}\n" + site)
    p = subprocess.Popen(["caddy", "run", "--config", str(tmp_path / "Caddyfile"), "--adapter", "caddyfile"], stderr=open(tmp_path / "caddy.log", "w"),
                         env={**os.environ, "HOME": str(tmp_path / "home")})
    try:
        listens(port, p)
        with Dawdlers(port, 8, "POST", "/__pocket-forms__/submit/contact", {"Host": "blog.example.org"}):
            with socket.create_connection(("127.0.0.1", port), timeout=20) as s:
                s.sendall(b"POST /__pocket-forms__/submit/contact HTTP/1.1\r\nHost: blog.example.org\r\nContent-Type: application/x-www-form-urlencoded\r\nContent-Length: 20\r\n\r\n")
                for _ in range(10):
                    s.sendall(b"ab")
                    time.sleep(0.3)
                assert b" 200 " in s.recv(1000).split(b"\r\n")[0]
            assert submit(port, {"name": "Ada"}, {"Host": "blog.example.org"}) == 200
            assert sign_in(panel) == 302
    finally:
        p.kill()
        p.wait()
