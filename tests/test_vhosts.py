"""tests/test_vhosts.py — an app's address file survives its installer.

A Matrix sign-in in front of an app was switched on by editing its Caddy file, and every
run of the installer wrote that file anew: the app was open again. The files that v1.1.0
wrote are in OLD, with the lines its texts told owners to uncomment.
"""
import contextlib
import hashlib
import http.client
import http.server
import json
import re
import shutil
import socket
import subprocess
import threading
import time

import pytest

from fake_userland import REPO_ROOT, Userland

BLOCK = """	# handle /authgw/* {
	# 	reverse_proxy 127.0.0.1:9095 {
	# 		header_up X-Real-IP {client_ip}
	# 	}
	# }
	# request_header -Remote-User
	# forward_auth 127.0.0.1:9095 {
	# 	uri /authgw/verify
	# 	copy_headers Remote-User
	# }
"""
ON = BLOCK.replace("\t# ", "\t")
OLD = """# search.example.org — written by scripts/apps/searxng.sh
http://search.example.org:8443 {
	bind 127.0.0.1

	header {
		-Server
	}

""" + BLOCK + """
	reverse_proxy 127.0.0.1:9113 {
		header_up X-Forwarded-Proto https
	}
}
"""
NEW = OLD.replace(BLOCK, "	# @gate /health\n").replace("written by", "written again by")


@pytest.fixture()
def box(tmp_path):
    u = Userland(tmp_path, "", "ENABLE_AUTH_GATEWAY=true\n")
    u.apps = u.root / "etc/caddy/apps"
    u.apps.mkdir(parents=True)
    u.file = u.apps / "searxng.caddy"

    def write(new=NEW, name="searxng", **env):
        (u.tmp / "new").write_text(new)
        return u.lib(f'. "$POCKET_ROOT/scripts/lib/edge.sh"; install_vhost {name} < "{u.tmp}/new"', **env)
    u.write = write
    yield u
    u.stop_all()


def gated(text):
    return bool(re.search(r"^\s*forward_auth @gated 127\.0\.0\.1:9095 \{$", text, re.M))


def test_without_a_setting_there_is_no_gate(box):
    r = box.write()
    assert r.returncode == 0, r.stderr
    assert not re.search(r"^\s*(forward_auth|handle /authgw)", box.file.read_text(), re.M)


def test_the_setting_switches_it_on_and_off(box):
    assert box.write(GATED_APPS="gatus, SearXNG").returncode == 0 and gated(box.file.read_text())
    first = box.file.read_text()
    assert box.write(GATED_APPS="gatus searxng").returncode == 0 and box.file.read_text() == first
    r = box.write(GATED_APPS="gatus")
    assert r.returncode == 0 and not gated(box.file.read_text()) and "no longer asks" in r.stderr


@pytest.mark.parametrize("ending", ["", ".off", ".held"])
def test_a_gate_switched_on_by_hand_stays(box, ending):
    """Also after the module was off (.off) or its address was taken back (.held)."""
    (box.apps / f"searxng.caddy{ending}").write_text(OLD.replace(BLOCK, ON))
    for _ in range(3):
        r = box.write()
        assert r.returncode == 0 and gated(box.file.read_text()), r.stderr
    assert "written again by" in box.file.read_text() and "GATED_APPS" in r.stderr
    assert box.write(GATED_APPS="searxng").returncode == 0 and gated(box.file.read_text())
    assert box.write().returncode == 0 and not gated(box.file.read_text())      # the setting has it now


def test_a_file_from_before_without_a_gate_is_replaced(box):
    box.file.write_text(OLD)
    assert box.write().returncode == 0
    assert "written again by" in box.file.read_text() and not gated(box.file.read_text())


@pytest.mark.parametrize("change", [
    ("	reverse_proxy 127.0.0.1:9113", "	basic_auth {\n		alice $2a$14$x\n	}\n	reverse_proxy 127.0.0.1:9113"),
    ("127.0.0.1:9113", "127.0.0.1:4180"),                                       # another program that asks for a login
    ("	reverse_proxy 127.0.0.1:9113", "	@home remote_ip 192.0.2.0/24\n	handle {\n		abort\n	}\n	reverse_proxy @home 127.0.0.1:9113"),
    (BLOCK, "	forward_auth 127.0.0.1:9091 {\n		uri /api/authz/forward-auth\n	}\n"),
    (BLOCK, ON.replace("	uri /authgw/verify\n", "	uri /authgw/verify\n		header_up X-Team home\n")),
    ("	bind 127.0.0.1\n", ""),
])
@pytest.mark.parametrize("from_before", [True, False])
def test_other_changes_of_the_owner_are_kept(box, change, from_before):
    if from_before:
        mine = OLD.replace(*change)
    else:
        assert box.write().returncode == 0
        ours = box.file.read_text()
        gate = re.search(r"	# @gate.*?# @end\n", ours, re.S)[0]
        mine = ours.replace(gate if change[0] == BLOCK else change[0], change[1])
    assert mine != OLD
    box.file.write_text(mine)
    r = box.write()
    assert r.returncode == 0 and box.file.read_text() == mine
    assert "searxng.caddy.new" in r.stderr and "written again by" in (box.apps / "searxng.caddy.new").read_text()


def test_a_comparison_that_fails_changes_nothing(box):
    box.file.write_text(OLD)
    box.stub("awk", f'#!/bin/sh\ncase "$*" in *known*) exit 2 ;; esac\nexec {shutil.which("awk")} "$@"\n')
    assert box.write().returncode == 0 and box.file.read_text() == OLD


def test_a_changed_file_that_lacks_the_wanted_gate_is_an_error(box):
    box.file.write_text(OLD.replace("127.0.0.1:9113", "127.0.0.1:4180"))
    r = box.write(GATED_APPS="searxng")
    assert r.returncode != 0 and "searxng" in r.stderr


def test_a_misspelt_name_is_an_error(box):
    r = box.write(GATED_APPS="gatus serxng")
    assert r.returncode != 0 and "serxng" in r.stderr and not box.file.exists()


def test_an_app_that_cannot_be_gated_says_so(box):
    r = box.write(NEW.replace("	# @gate /health\n", ""), GATED_APPS="searxng")
    assert r.returncode != 0 and not box.file.exists()


def test_a_config_that_caddy_rejects_is_taken_back(box):
    assert box.write().returncode == 0
    before = box.file.read_text()
    box.stub("caddy", "#!/bin/sh\necho 'line 7: nonsense' >&2; exit 1\n")
    r = box.write(NEW + "# more\n")
    assert r.returncode != 0 and "nonsense" in r.stderr and box.file.read_text() == before
    box.file.unlink()
    assert box.write().returncode != 0 and not box.file.exists()


def ask_caddy(box, last, crashes=0):
    """A Caddy that dies from a signal `crashes` times, without a word, and then does `last`."""
    box.asked = box.tmp / "asked"
    box.asked.write_text("")
    box.stub("caddy", f'#!/bin/bash\necho "$*" >> "{box.asked}"\n'
                      f'[ "$(wc -l < "{box.asked}")" -gt {crashes} ] || kill -SEGV $$\n{last}\n')


def test_a_check_that_crashes_once_is_done_again(box):
    ask_caddy(box, "exit 0", crashes=1)
    r = box.write()
    assert r.returncode == 0 and "written again by" in box.file.read_text(), r.stderr
    assert "exit code 139" in r.stderr and len(box.asked.read_text().splitlines()) == 2


def test_two_crashes_are_not_a_rejection(box):
    box.file.write_text(OLD)
    ask_caddy(box, "exit 0", crashes=9)
    r = box.write()
    assert r.returncode != 0 and box.file.read_text() == OLD
    assert "exit code 139" in r.stderr and "run this again" in r.stderr and "rejects" not in r.stderr
    assert len(box.asked.read_text().splitlines()) == 2


@pytest.mark.parametrize("crashes", [0, 1])
def test_a_rejection_is_final(box, crashes):
    box.file.write_text(OLD)
    ask_caddy(box, "echo 'line 7: nonsense' >&2; exit 1", crashes)
    r = box.write()
    assert r.returncode != 0 and box.file.read_text() == OLD
    assert "nonsense" in r.stderr and "Caddy rejects its configuration" in r.stderr
    assert len(box.asked.read_text().splitlines()) == crashes + 1


def test_the_installers_check_in_the_same_way(box):
    check = '. "$POCKET_ROOT/scripts/lib/edge.sh"; check_caddy /etc/caddy/Caddyfile || die "Caddy says no"; echo went on'
    ask_caddy(box, "exit 0", crashes=1)
    r = box.lib(check)
    assert "went on" in r.stdout and "exit code 139" in r.stderr
    ask_caddy(box, "exit 0", crashes=9)
    r = box.lib(check)
    assert r.returncode != 0 and "run this again" in r.stderr and "Caddy says no" not in r.stderr
    ask_caddy(box, "echo 'line 7: nonsense' >&2; exit 1")
    r = box.lib(check)
    assert r.returncode != 0 and "nonsense" in r.stderr and "Caddy says no" in r.stderr
    alone = [f"{f.name}:{n}" for f in (REPO_ROOT / "scripts").rglob("*.sh") if f.name != "edge.sh"
             for n, line in enumerate(f.read_text().splitlines(), 1) if re.search(r"^[^#]*caddy validate --", line)]
    assert not alone, "these ask Caddy without check_caddy"


def test_a_running_caddy_loads_only_what_changed(box):
    box.lib('supervise caddy -- proot-distro login debian -- caddy run; sleep 1')
    pid = (box.state / "caddy.pid").read_text()
    assert box.write().returncode == 0
    second = (box.state / "caddy.pid").read_text()
    assert second != pid
    assert box.write().returncode == 0 and (box.state / "caddy.pid").read_text() == second


def test_step_60_applies_the_setting_to_what_is_installed(box):
    for name in ("searxng", "gatus"):
        assert box.write(NEW.replace("search.", name + "."), name=name).returncode == 0
    run = '. "$POCKET_ROOT/scripts/lib/edge.sh"; apply_gates'
    assert box.lib(run, GATED_APPS="gatus").returncode == 0
    assert gated((box.apps / "gatus.caddy").read_text()) and not gated(box.file.read_text())
    assert box.lib(run).returncode == 0 and not gated((box.apps / "gatus.caddy").read_text())
    box.file.write_text(OLD)                                                    # from v1.1.0
    r = box.lib(run, GATED_APPS="searxng")
    assert r.returncode != 0 and "scripts/apps/searxng.sh" in r.stderr


@pytest.mark.parametrize("before", ["gated in 1.2.0", "not gated"])
def test_step_60_reaches_an_app_that_is_switched_off(box, before):
    """Its file lies aside as searxng.caddy.off, and start-stack.sh publishes it as it is. Step 60 passed it over: the app came back
    without the rule for dots, or with no sign-in at all."""
    on, off = (f"ENABLE_AUTH_GATEWAY=true\nGATED_APPS={{}}\nENABLE_SEARXNG={x}\n" for x in ("true", "false"))
    was = "searxng" if before != "not gated" else ""
    box.dotenv(on.format(was))
    assert box.write().returncode == 0
    aside = box.apps / "searxng.caddy.off"
    if was:
        box.file.write_text(as_v120(box.file.read_text()))
    box.dotenv(off.format(was))
    assert box.run("start-stack.sh").returncode == 0 and aside.exists() and not box.file.exists()
    box.dotenv(off.format("searxng"))
    pid = (box.state / "caddy.pid").read_text()
    r = box.lib(APPLY)
    assert r.returncode == 0 and "searxng is not published now" in r.stderr + r.stdout, r.stderr
    assert not box.file.exists() and aside.exists() and [f.name for f in box.apps.iterdir()] == [aside.name], "nothing is published by it"
    assert (box.state / "caddy.pid").read_text() == pid, "and Caddy goes on"
    first = aside.read_text()
    assert box.lib(APPLY).returncode == 0 and aside.read_text() == first
    box.dotenv(on.format("searxng"))
    assert box.run("start-stack.sh", "--restart").returncode == 0
    text = box.file.read_text()
    assert gated(text) and "@authgw_dots vars_regexp" in text and not aside.exists()
    assert box.lib(APPLY).returncode == 0 and box.file.read_text() == text


@pytest.mark.parametrize("ending", [".off", ".held"])
def test_step_60_treats_what_lies_aside_like_the_rest(box, ending):
    """Lines of the owner stay, a sign-in switched on by hand too, and an app that can't get what GATED_APPS says is named."""
    assert box.write(GATED_APPS="searxng").returncode == 0
    ours = box.file.read_text()
    box.file.rename(f := box.apps / f"searxng.caddy{ending}")
    mine = "\tbasic_auth {\n\t\talice $2a$14$x\n\t}\n"
    f.write_text(as_v120(ours).replace("\tbind 127.0.0.1\n", "\tbind 127.0.0.1\n" + mine))
    assert box.lib(APPLY, GATED_APPS="searxng").returncode == 0
    text = f.read_text()
    assert mine in text and text.replace(mine, "").rsplit("\n", 2)[0] == ours.rsplit("\n", 2)[0]
    r = box.lib(APPLY)
    assert r.returncode == 0 and "no longer asks" in r.stderr and mine in f.read_text() and "forward_auth" not in f.read_text()
    f.write_text(ours.replace("gate=setting", "gate=hand"))                                 # as somebody had it before there was a setting
    assert box.lib(APPLY).returncode == 0 and f.read_text() == ours.replace("gate=setting", "gate=hand")
    # Without the line where the sign-in goes: with a login of the owner's own it stays, without one it is an error.
    bare = re.sub(r"\t# @gate.*?# @end\n", "", as_v120(ours), flags=re.S)
    f.write_text(bare)
    r = box.lib(APPLY, GATED_APPS="searxng")
    assert r.returncode != 0 and f"searxng.caddy{ending}" in r.stderr and "switch them on" in r.stderr and f.read_text() == bare
    assert box.lib(APPLY).returncode == 0 and f.read_text().rsplit("\n", 2)[0] == bare.rsplit("\n", 2)[0], "nobody asks for a sign-in"
    own = bare.replace("\tbind 127.0.0.1\n", "\tbind 127.0.0.1\n\tforward_auth 127.0.0.1:9091 {\n\t\turi /check\n\t}\n")
    f.write_text(own)
    r = box.lib(APPLY, GATED_APPS="searxng")
    assert r.returncode == 0 and f.read_text() == own and "changed by hand" in r.stderr and "/page/../health" in r.stderr
    f.write_text(OLD)                                                                       # from 1.1.0
    r = box.lib(APPLY, GATED_APPS="searxng")
    assert r.returncode != 0 and "scripts/apps/searxng.sh" in r.stderr and f.read_text() == OLD
    assert not box.file.exists()


def test_an_old_file_beside_the_one_in_use_does_not_come_back(box):
    """The module was off, its installer wrote a new file, and then the address was taken away for a moment: the next start published the old one."""
    assert box.write(GATED_APPS="searxng").returncode == 0
    now = box.file.read_text()
    (box.apps / "searxng.caddy.off").write_text(NEW)
    assert box.lib(APPLY, GATED_APPS="searxng").returncode == 0
    assert box.file.read_text() == now and not (box.apps / "searxng.caddy.off").exists() and (box.apps / "searxng.caddy.old").read_text() == NEW


@pytest.mark.parametrize("ending", ["", ".off"])
def test_the_doctor_names_a_file_without_the_rule_for_dots(box, ending):
    """From an older backup, or changed by hand. Step 60 mends it."""
    assert box.write(GATED_APPS="searxng").returncode == 0

    def says():
        return re.findall("strangers can get past the Matrix sign-in.*", box.run("ops/doctor.sh", GATED_APPS="searxng", FAKE_SERVICE="exit 0").stdout)
    assert says() == []
    box.file.rename(f := box.apps / f"searxng.caddy{ending}")
    f.write_text(as_v120(f.read_text()))
    assert len(says()) == 1 and f": searxng.caddy{ending}. " in says()[0] and "60-install-auth-gw.sh" in says()[0]
    assert box.lib(APPLY, GATED_APPS="searxng").returncode == 0 and says() == []


def test_a_file_with_the_line_ends_of_windows(box):
    """Edited on a PC. The marks in it were not found, so the sign-in was written a second time; Caddy refused that, and step 60 stopped
    before all the apps that come after it."""
    env = {"GATED_APPS": "gatus searxng vikunja"}
    names = env["GATED_APPS"].split()
    assert all(box.write(NEW.replace("search.", n + "."), name=n, **env).returncode == 0 for n in names)
    now = {n: (box.apps / f"{n}.caddy").read_text() for n in names}
    mine = "\tbasic_auth {\n\t\talice $2a$14$x\n\t}\n"
    for n in names:
        (box.apps / f"{n}.caddy").write_bytes(as_v120(now[n]).replace("\tbind 127.0.0.1\n", "\tbind 127.0.0.1\n" + mine if n == "gatus" else "\tbind 127.0.0.1\n").replace("\n", "\r\n").encode())
    (box.apps / "vikunja.caddy").rename(box.apps / "vikunja.caddy.off")
    box.stub("caddy", f"#!/bin/bash\n! grep -c 'forward_auth @gated' {box.apps}/*.caddy | grep -v ':[01]$'\n")
    r = box.lib(APPLY, **env)
    assert r.returncode == 0, r.stderr
    got = {n: (box.apps / f"{n}.caddy{'.off' if n == 'vikunja' else ''}").read_bytes().decode() for n in names}
    assert got["searxng"] == now["searxng"] and got["vikunja"] == now["vikunja"] and mine in got["gatus"]
    assert got["gatus"].replace(mine, "").rsplit("\n", 2)[0] == now["gatus"].rsplit("\n", 2)[0] and "gate=setting" in got["gatus"]
    # Only the line ends: that is no change by the owner, and without the setting the sign-in goes.
    box.file.write_bytes(now["searxng"].replace("\n", "\r\n").encode())
    assert box.write(NEW.replace("search.", "searxng."), **env).returncode == 0 and box.file.read_bytes().decode() == now["searxng"]
    box.file.write_bytes(now["searxng"].replace("\n", "\r\n").encode())
    assert box.lib(APPLY).returncode == 0 and "forward_auth" not in box.file.read_text()


def test_routes_of_the_owner_can_be_gated_too(box):
    box.dotenv("ENABLE_AUTH_GATEWAY=true\nPROXY_ROUTES='grafana=127.0.0.1:3000 kavita=127.0.0.1:3001'\nGATED_APPS='grafana byo-kavita'\n")
    (box.root / "etc/caddy/Caddyfile").touch()
    files = [box.apps / f"byo-{n}.caddy" for n in ("grafana", "kavita")]
    r = box.run("apps/proxy-routes.sh")
    assert r.returncode == 0 and all(gated(f.read_text()) for f in files), r.stderr[-900:]
    box.dotenv("ENABLE_AUTH_GATEWAY=true\nPROXY_ROUTES='grafana=127.0.0.1:3000 kavita=127.0.0.1:3001'\n")
    assert box.lib('. "$POCKET_ROOT/scripts/lib/edge.sh"; apply_gates').returncode == 0
    assert not any(gated(f.read_text()) for f in files)


# ── every installer ──────────────────────────────────────────────────────────

BLOCKS = {}                                                                     # app: its site block, a bash heredoc
for script in sorted([*(REPO_ROOT / "scripts/apps").glob("*.sh"), REPO_ROOT / "scripts/steps/81-install-exobot.sh"]):
    m = re.search(r'^ *install_vhost "?([\w-]+?)-?(?:\$\{sub\})?"? <<(\w+)[^\n]*\n(.*?)\n\2\n', script.read_text(encoding="utf-8"), re.M | re.S)
    if m:
        BLOCKS[m[1]] = m[3]
V110 = dict(re.findall(r"^=== (\S+)\n(.*?)(?=^===|\Z)", (REPO_ROOT / "tests/vhosts-v1.1.0.txt").read_text(encoding="utf-8"), re.M | re.S))
CANNOT_SIGN_IN = {"radicale", "vaultwarden"}


def render(box, app, block, port="9000", **fixed):
    """The block as the installer writes it, with every ${..PORT} the same."""
    env = {}
    for name in re.findall(r"\$\{(\w+)", block):
        env[name] = (port if name.lower().endswith("port") else f"/run/pocket/{app}.sock" if name.endswith("SOCK")
                     else "x.example.org" if name.endswith(("HOST", "fqdn")) else str(box.tmp / "site"))
    env.update(DOMAIN="example.org", CADDY_BIND="127.0.0.1", CADDY_PORT="8443", host="127.0.0.1", AUTHGW_PORT="9095")
    env.update(fixed)
    r = subprocess.run(["bash", "-c", f"cat <<EOF\n{block}\nEOF"], env={**box.env, **env}, capture_output=True, text=True, check=True)
    return r.stdout


@pytest.mark.parametrize("app", BLOCKS)
def test_the_files_of_v110_are_recognised(box, app):
    """One that isn't would stay as it is, and FreshRSS for example would not answer after the update."""
    old, name = render(box, app, V110[app]), "byo-x" if app == "byo" else app
    uncommented = re.sub(r"(?m)^(\s*)# ", r"\1", old)
    assert (uncommented == old) == (app in CANNOT_SIGN_IN)
    for text, gate in ((old, "off"), (uncommented, "off" if app in CANNOT_SIGN_IN else "hand")):
        (box.apps / f"{name}.caddy").write_text(text)
        r = box.write(render(box, app, BLOCKS[app]), name=name)
        assert r.returncode == 0 and "by hand" not in r.stderr, r.stderr
        assert f"gate={gate} " in (box.apps / f"{name}.caddy").read_text().splitlines()[-1]


# ── with the real Caddy ──────────────────────────────────────────────────────

def serve(answer):
    class Handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            code, headers, body = answer(self)
            self.send_response(code)
            for k, v in headers.items():
                self.send_header(k, v)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body.encode())

        def log_message(self, *a):
            pass
    s = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=s.serve_forever, args=(0.02,), daemon=True).start()
    return s


def gateway(req):
    if req.path.startswith("/authgw/verify"):
        if "session=good" in req.headers.get("Cookie", ""):
            return 200, {"Remote-User": "alice"}, ""
        return 302, {"Location": "/authgw/login"}, ""
    return 200, {}, "sign in here"


def app_seen(req):
    return 200, {}, "app " + ",".join(f"{k}={v}" for k, v in req.headers.items() if k.lower().startswith("remote"))


FORGED = {"Remote-User": "root", "Remote_User": "root", "Remote-Admin": "1",
          "Remote-Groups": "root", "Remote-Name": "root", "Remote-Email": "root"}
PATHS = ("/", "/health", "/api/health", "/api/healthz", "/ping", "/rest/x", "/share/x", "/dns-query", "/api/x", "/public/x",
         "/feed/x", "/hls/x", "/status", "/healthcheck", "/api/opds/x", "/login.html", "/HEALTH", "//health", "/x/../health")


@contextlib.contextmanager
def in_caddy(box, app, gate):
    """The app's address as its installer writes it, in the real Caddy: (port, name of the host)."""
    backend, gw = serve(app_seen), serve(gateway)
    with socket.create_server(("127.0.0.1", 0)) as s:
        port = s.getsockname()[1]
    (box.tmp / "site").mkdir()
    (box.tmp / "site/index.html").write_text("app static")
    body = render(box, app, BLOCKS[app], port=str(backend.server_port), CADDY_PORT=str(port))
    body = re.sub(r"php_fastcgi [^\n{]*(\{.*?\})?", f"reverse_proxy 127.0.0.1:{backend.server_port}", body, flags=re.S)
    name = "byo-x" if app == "byo" else app
    r = box.write(body, name=name, GATED_APPS=name if gate else "", PROXY_ROUTES="x=127.0.0.1:1", AUTHGW_PORT=str(gw.server_port))
    assert r.returncode == 0, r.stderr
    conf = box.tmp / "Caddyfile"
    conf.write_text("{\n\tadmin off\n\tauto_https off\n}\n" + (box.apps / f"{name}.caddy").read_text())
    caddy = subprocess.Popen([shutil.which("caddy"), "run", "--config", str(conf), "--adapter", "caddyfile"], stderr=subprocess.PIPE, text=True)
    try:
        for _ in range(100):
            with socket.socket() as s:
                if s.connect_ex(("127.0.0.1", port)) == 0:
                    break
            assert caddy.poll() is None, caddy.stderr.read()[-600:]
            time.sleep(0.05)
        yield port, re.search(r"http://([\w.-]+):", body)[1]
    finally:
        caddy.kill()
        backend.shutdown()
        gw.shutdown()


@pytest.mark.skipif(not shutil.which("caddy"), reason="caddy not installed")
@pytest.mark.parametrize("gate", [True, False], ids=["gate", "no-gate"])
@pytest.mark.parametrize("app", BLOCKS)
def test_every_app_in_the_real_caddy(box, app, gate):
    """Uncommented, the old block was an endless redirect: the sign-in page asked for a sign-in.
    An app may trust Remote-User, so it must only ever come from the gateway."""
    if gate and app in CANNOT_SIGN_IN:
        assert "# @gate" not in BLOCKS[app]
        return
    with in_caddy(box, app, gate) as (port, host):
        def get(path="/", **headers):
            c = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
            c.request("GET", path, headers={"Host": host, **headers})
            a = c.getresponse()
            return a.status, a.getheader("Location") or a.read().decode()
        plain = "app static" if app == "ittools" else "app "
        if gate:
            assert get() == (302, "/authgw/login") == get(**FORGED)
            assert get("/authgw/login") == (200, "sign in here")
            assert get("/authgw/oidc/token")[0] == 404                          # for programs on the phone only
            signed_in = (200, "app static" if app == "ittools" else "app Remote-User=alice")
            assert get(Cookie="session=good") == signed_in == get(Cookie="session=good", **FORGED)
        else:
            assert get() == (200, plain)
        for path in PATHS:
            answer = get(path, **FORGED)[1]
            assert "root" not in answer and "Remote" not in answer.title(), path


# Addresses that Caddy reads as one of the pages that stay open, {}, and the app perhaps as another one.
DOTS = ("/secret/..{}", "/secret/page/../..{}", "/secret%2f..{}", "/secret/%2e%2e{}", "/secret/.%2E{}", "/secret/./..{}", "/secret%2F%2E%2e{}", "/secret#/..{}",
        "/x/..{}?a=b", "/.{}", "/%2e{}", "/{}", "//x/..{}", "http://HOST/secret/..{}")
IN = ("{}/../../../secret", "{}/..;/secret", "{}\\..\\..\\secret", "{}/%252e%252e/secret", "{}/..%252fsecret", "{}/..%5csecret", "{}/x/..", "{}/..")
FINE = ("/a..b", "/..c", "/c..", "/...", "/.hidden", "/a.b/..c", "/x//y", "/M%C3%BCll%20100%25%20%5B1%5D.cbz", "/feature%2Fa.b", "/x%2F..name", "/a;b=1.2", "/@me:example.org", "/%252F")
OPEN_TO_PROGRAMS = {"navidrome": {"/ping", "/rest/*", "/share/*"}, "audiobookshelf": {"/api/*", "/public/*", "/feed/*", "/hls/*", "/status", "/healthcheck", "/ping"}, "adguard": {"/dns-query*"},
                    "kavita": {"/api/opds/*", "/api/health"}, "forgejo": {"/api/healthz"}, "linkding": {"/health"}, "pingvin": {"/api/health"}, "trilium": {"/api/health-check"}}


@pytest.mark.skipif(not shutil.which("caddy"), reason="caddy not installed")
@pytest.mark.parametrize("app", [a for a in BLOCKS if a not in CANNOT_SIGN_IN])
def test_no_spelling_of_an_open_page_gets_past_the_sign_in(box, app):
    """Caddy follows the dots before it compares and passes on what was sent: /secret/../health was the open page /health for
    it, and the app got /secret/../health. What programs really send stays open."""
    pages = " ".join(re.findall(r"^\s*(?:# @gate|handle|@absapi path) (/[^\n{]*)", BLOCKS[app], re.M)).split()
    with in_caddy(box, app, True) as (port, host):
        def ask(address, cookie=""):
            """The status. As bytes: a library would tidy up the address."""
            with socket.create_connection(("127.0.0.1", port), 5) as s:
                s.sendall(f"GET {address.replace('HOST', host)} HTTP/1.1\r\nHost: {host}\r\n{cookie}Connection: close\r\n\r\n".encode())
                return int(s.makefile("rb").read()[9:12])
        signed_in = "Cookie: session=good\r\n"
        pages = [x for x in pages if ask(x.replace("*", "x")) == 200]
        assert set(pages) >= OPEN_TO_PROGRAMS.get(app, set())
        past, shut = [], []
        for page in pages:
            one, below = page.replace("*", "x"), page.endswith("/*")
            for w in [x.format(one) for x in DOTS] + [x.format(page[:-2]) for x in IN if below]:
                past += [w] if ask(w) != 302 else []
                assert ask(w, signed_in) == 200, w
            shut += [w for w in [one, one + "?to=/a/../b&u=http://c.example.org//d", *(page[:-2] + x for x in FINE if below)] if ask(w) != 200]
        assert (past, shut) == ([], [])
        for w in ("/secret", *FINE, "/.well-known/x", "/authgwx", "/secret/../authgw/login"):         # a page like any other
            assert ask(w) == 302 and ask(w, signed_in) in ((200, 404) if app == "ittools" else (200,)), w
        assert ask("/authgw/login?next=/a/../b") == 200


def as_v120(text):
    """The file as 1.2.0 wrote it: without the rule for dots."""
    text = re.sub(r"\t# @authgw_dots .*?\n\t\}\n", "", text, count=1, flags=re.S).rsplit("\n# pocket-homeserver", 1)[0]
    return text + "\n# pocket-homeserver: gate=setting sum=" + hashlib.sha256((text + "\n").encode()).hexdigest()[:16] + "\n"


@pytest.mark.parametrize("app", ["navidrome", "forgejo", "byo-x"])
def test_an_update_brings_the_rule_for_dots_into_what_is_there(box, app):
    """Step 60 alone is enough, also for a file that the owner changed. What they changed stays."""
    env = {"GATED_APPS": app, "PROXY_ROUTES": "x=127.0.0.1:3000"}
    new = render(box, app, BLOCKS[app.split("-")[0]])
    f = box.apps / f"{app}.caddy"
    assert box.write(new, name=app, **env).returncode == 0
    now = f.read_text()
    old = as_v120(now)
    assert "@authgw_dots" in now and "@authgw_dots" not in old and gated(old)
    f.write_text(old)
    assert box.lib(APPLY, **env).returncode == 0 and f.read_text() == now
    f.write_text(old)
    r = box.write(new, name=app, **env)                     # its own installer does it too
    assert r.returncode == 0 and f.read_text() == now and "by hand" not in r.stderr
    mine = "\t@home remote_ip 192.0.2.0/24\n\tbasic_auth @home {\n\t\talice $2a$14$x\n\t}\n"
    f.write_text(old.replace("\tbind 127.0.0.1\n", "\tbind 127.0.0.1\n" + mine))
    r = box.write(new, name=app, **env)                     # a login may be in it: the installer leaves it alone and says what is missing
    assert r.returncode == 0 and "@authgw_dots" not in f.read_text() and "/page/../health" in r.stderr and "@authgw_dots" in (box.apps / f"{app}.caddy.new").read_text()
    for _ in range(2):
        assert box.lib(APPLY, **env).returncode == 0
        text = f.read_text()
        assert text.replace(mine, "").rsplit("\n", 2)[0] == now.rsplit("\n", 2)[0] and mine in text
    assert box.lib(APPLY, **{**env, "GATED_APPS": ""}).returncode == 0 and "@authgw_dots" not in f.read_text() and mine in f.read_text()


@pytest.mark.skipif(not shutil.which("caddy"), reason="caddy not installed")
@pytest.mark.parametrize("app", ["navidrome", "memos"])
def test_a_rule_of_the_owner_with_a_name_like_ours_stays(box, app):
    """In a file from 1.2.0. A matcher that went without its `respond` would be a rule less, or a Caddy that doesn't start."""
    new = render(box, app, BLOCKS[app])
    f = box.apps / f"{app}.caddy"
    assert box.write(new, name=app, GATED_APPS=app).returncode == 0
    mine = ("\t# @dots my own\n\t@dots path /.*\n\trespond @dots 404\n\t@authgw_dots2 path /b\n\tforward_auth @dots2 127.0.0.1:9091 {\n\t\turi /check\n\t}\n\t@dots2 path /c\n"
            "\trespond @authgw_dots2 404\n")
    f.write_text(as_v120(f.read_text()).replace("\tbind 127.0.0.1\n", "\tbind 127.0.0.1\n" + mine))
    for gates in (app, app, "", app):
        assert box.lib(APPLY, GATED_APPS=gates).returncode == 0
        text = f.read_text()
        assert mine in text and text.count("@authgw_dots vars_regexp") == text.count("forward_auth @authgw_dots ") == bool(gates)
        r = subprocess.run([shutil.which("caddy"), "adapt", "--config", str(f), "--adapter", "caddyfile"], capture_output=True, text=True)
        assert r.returncode == 0, r.stderr[-600:]


# ── the panel and the start page: steps write these ──────────────────────────

def step(box, name, **env):
    """Step 84, and of step 70 the part that writes the address: the rest installs the panel."""
    if name == "landing":
        return box.run("steps/84-install-landing.sh", ENABLE_LANDING="true", **env)
    code = (box.repo / "scripts/steps/70-install-admin.sh").read_text(encoding="utf-8")
    code = code[code.index("access_mode="):code.index("# ── 6.")]
    return box.lib('. "$POCKET_ROOT/scripts/lib/edge.sh"; ADMIN_VHOST_HOST=admin.example.org ADMIN_PORT=9000\n'
                   'in_debian() { proot-distro login debian -- bash -lc "$1"; }\n' + code, **env)


def before(box, name, gate=False):
    text = V110[name].replace("__LANDING_ROOT__", "/opt/landing").replace("__AUTHGW_PORT__", "9095")
    text = render(box, name, text, ADMIN_VHOST_HOST="admin.example.org", ADMIN_PORT="9000")
    return re.sub(r"(?m)^(\s*)# ", r"\1", text) if gate else text


@pytest.mark.parametrize("name", ["admin", "landing"])
def test_the_panel_and_the_start_page_get_the_new_file(box, name):
    f = box.apps / f"{name}.caddy"
    for text in (None, before(box, name)):
        if text:
            f.write_text(text)
        r = step(box, name)
        assert r.returncode == 0 and "gate=off " in f.read_text().splitlines()[-1], r.stderr
        assert not gated(f.read_text()) and not (box.apps / f"{name}.caddy.new").exists()


@pytest.mark.parametrize("name", ["admin", "landing"])
def test_what_the_owner_added_to_them_stays(box, name):
    """Their steps wrote them anew each time, without a word: a login in it was gone."""
    f = box.apps / f"{name}.caddy"
    mine = before(box, name).replace("\theader {\n", "\tbasic_auth {\n\t\talice $2a$14$x\n\t}\n\theader {\n", 1)
    f.write_text(mine)
    for _ in range(2):
        r = step(box, name)
        assert r.returncode == 0 and f.read_text() == mine and f"{name}.caddy.new" in r.stderr


def test_the_panel_and_the_start_page_of_v1_0_0_are_known(box):
    """Nobody has changed these files, so the protection that came later has to reach them."""
    f = box.apps / "admin.caddy"
    f.write_text(re.sub(r"(?m)^\s*header_up -X-Pocket-.*\n", "", before(box, "admin")))
    assert step(box, "admin", CF_ACCESS_MODE="enforce").returncode == 0
    text = f.read_text()
    assert all(line in text for line in ("header_up -X-Pocket-Forms-Gate", "header_up X-Forwarded-For {client_ip}", "respond @no_cf_jwt"))
    f = box.apps / "landing.caddy"
    f.write_text(before(box, "landing").replace("@dot path /.* */.*", "@dot path /.*"))
    assert step(box, "landing").returncode == 0 and "@dot path /.* */.*" in f.read_text()
    assert not list(box.apps.glob("*.new"))


ACCESS = """	@no_cf_jwt not header Cf-Access-Jwt-Assertion *
	respond @no_cf_jwt "Forbidden: Cloudflare Access required" 403
"""


@pytest.mark.parametrize("name", ["admin", "landing", "searxng"])
@pytest.mark.parametrize("mine", [ACCESS, ACCESS.splitlines(True)[1].replace("@no_cf_jwt ", "")], ids=["access", "closed"])
def test_an_access_check_that_the_owner_added_stays(box, name, mine):
    """docs/MCP_SERVER_SPEC.md shows these lines, and the panel's own file has them in enforce mode."""
    f = box.apps / f"{name}.caddy"
    text = (OLD if name == "searxng" else before(box, name)).replace("\theader {\n", mine + "\theader {\n", 1)
    assert mine in text
    f.write_text(text)
    for _ in range(2):
        r = box.write() if name == "searxng" else step(box, name)
        assert r.returncode == 0 and f.read_text() == text and f"{name}.caddy.new" in r.stderr


LOGIN = "\tbasic_auth {\n\t\talice $2a$14$x\n\t}\n\n"
APPLY = '. "$POCKET_ROOT/scripts/lib/edge.sh"; apply_gates'


@pytest.mark.parametrize("gates", ["", "searxng"], ids=["no-gate", "gate"])
def test_a_login_that_the_owner_added_later_stays_after_the_gates_are_applied(box, gates):
    """Step 60 applies GATED_APPS to the files as they are. That must not make a file ours that the owner has
    changed, or the next installer writes it anew."""
    assert box.write(GATED_APPS=gates).returncode == 0
    mine = box.file.read_text().replace("\theader {\n", LOGIN + "\theader {\n", 1)
    assert LOGIN in mine
    box.file.write_text(mine)
    for _ in range(2):
        assert box.lib(APPLY, GATED_APPS=gates).returncode == 0
        assert LOGIN in box.file.read_text() and gated(box.file.read_text()) == bool(gates)
        r = box.write(GATED_APPS=gates)
        assert r.returncode == 0 and LOGIN in box.file.read_text() and "searxng.caddy.new" in r.stderr
    # The setting still switches the gate on and off, around what the owner wrote.
    for now in ("searxng", "", "searxng", ""):
        assert box.lib(APPLY, GATED_APPS=now).returncode == 0
        assert LOGIN in box.file.read_text() and gated(box.file.read_text()) == bool(now)


def test_the_address_of_the_visitor_that_the_owner_passes_on_stays(box):
    text = OLD.replace("\t\theader_up X-Forwarded-Proto https\n", "\t\theader_up X-Forwarded-Proto https\n\t\theader_up X-Forwarded-For {client_ip}\n")
    assert text != OLD
    box.file.write_text(text)
    r = box.write()
    assert r.returncode == 0 and box.file.read_text() == text and "searxng.caddy.new" in r.stderr


def test_the_start_page_can_ask_for_a_sign_in(box):
    """The file told owners to uncomment a block for that. The sign-in page was behind it too."""
    f = box.apps / "landing.caddy"
    f.write_text(before(box, "landing", gate=True))
    assert "\n\tforward_auth 127.0.0.1:9095 {" in f.read_text()
    for _ in range(2):
        assert step(box, "landing").returncode == 0 and gated(f.read_text())
    assert step(box, "landing", GATED_APPS="landing").returncode == 0 and gated(f.read_text())
    r = step(box, "landing")
    assert r.returncode == 0 and not gated(f.read_text()) and "no longer asks" in r.stderr


@pytest.mark.skipif(not shutil.which("caddy"), reason="caddy not installed")
@pytest.mark.parametrize("gate", [True, False], ids=["gate", "no-gate"])
def test_the_start_page_in_the_real_caddy(box, gate):
    gw = serve(gateway)
    with socket.create_server(("127.0.0.1", 0)) as s:
        port = s.getsockname()[1]
    r = step(box, "landing", CADDY_PORT=str(port), AUTHGW_PORT=str(gw.server_port), GATED_APPS="landing" if gate else "")
    assert r.returncode == 0, r.stderr
    text = (box.apps / "landing.caddy").read_text().replace("/opt/landing", str(box.root / "opt/landing")).replace("/var/log/pocket", str(box.tmp))
    conf = box.tmp / "Caddyfile"
    conf.write_text("{\n\tadmin off\n\tauto_https off\n}\n" + text)
    caddy = subprocess.Popen([shutil.which("caddy"), "run", "--config", str(conf), "--adapter", "caddyfile"], stderr=subprocess.PIPE, text=True)

    def get(path="/", **headers):
        c = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
        c.request("GET", path, headers={"Host": "example.org", **headers})
        a = c.getresponse()
        return a.status, a.getheader("Location") or a.read().decode()
    try:
        for _ in range(100):
            with socket.socket() as s:
                if s.connect_ex(("127.0.0.1", port)) == 0:
                    break
            assert caddy.poll() is None, caddy.stderr.read()[-600:]
            time.sleep(0.05)
        for path in ("/", "/index.html", "/favicon.svg", "/authgw/../index.html"):
            assert (get(path) == (302, "/authgw/login")) == gate, path
        assert get("/authgw/login") == (200, "sign in here") and get("/authgw/oidc/token")[0] == 404
        assert "<html" in get(Cookie="session=good")[1] and get("/.env", Cookie="session=good")[0] == 403
    finally:
        caddy.kill()
        gw.shutdown()


# ── Where the visits are written ────────────────────────────────────────────
def sites_vhost(box, port="8443", **env):
    r = box.run("apps/sites.sh", **{"ENABLE_SITES": "true", "ENABLE_SITES_ANALYTICS": "true", "CADDY_PORT": port, **env})
    assert r.returncode == 0, r.stderr
    return box.apps / "sites.caddy"


def of_v111(text):
    old = text.replace("\tlog sites {", "\tlog {").replace("\t\tno_hostname\n", "").replace("\tlog_name sites\n", "")
    assert old.count("\n") == text.count("\n") - 2 and "\tlog {\n\t\toutput file /var/log/pocket/sites-access.log {" in old
    return old


def options(quiet=True):
    """The global options of our Caddyfile, now or as in v1.1.1."""
    text = re.search(r"^\{.*?^\}\n", (REPO_ROOT / "config/Caddyfile.tmpl").read_text(encoding="utf-8"), re.M | re.S)[0]
    new = re.sub(r"\n\t# Caddy's own log.*?\n\t\}\n", "\n", text, flags=re.S)
    assert new != text and "log default" not in new
    return text if quiet else new


def mend(box, **env):
    return box.lib('. "$POCKET_ROOT/scripts/lib/edge.sh"; mend_visit_logs', **env)


@pytest.mark.skipif(not shutil.which("caddy"), reason="caddy not installed")
@pytest.mark.parametrize("sites", [True, False], ids=["analytics", "no analytics"])
@pytest.mark.parametrize("way", ["new", "mended"])
def test_visits_to_an_app_are_written_nowhere(box, way, sites):
    """Up to v1.1.1 they were all in caddy.log, or in the log of the sites, with what stands behind the question mark."""
    with socket.create_server(("127.0.0.1", 0)) as s:
        port = s.getsockname()[1]
    core = box.root / "etc/caddy/Caddyfile"
    core.write_text(options(way == "new") + "\nimport /etc/caddy/apps/*.caddy\n")
    f = sites_vhost(box, str(port), ENABLE_SITES_ANALYTICS="true" if sites else "false")
    if way == "mended":
        f.write_text(of_v111(f.read_text()) if sites else f.read_text())
        assert mend(box, CADDY_PORT=str(port)).returncode == 0
    home = box.root / "var/www/sites/blog/current"
    home.mkdir(parents=True)
    (home / "index.html").write_text("my blog")
    logs = box.tmp / "caddylogs"
    logs.mkdir()
    chat = f'http://chat.example.org:{port} {{\n\tbind 127.0.0.1\n\tlog {{\n\t\toutput file /var/log/pocket/caddy-access.log\n\t\tformat json\n\t}}\n\trespond "chat"\n}}\n'
    app = f'http://notes.example.org:{port} {{\n\tbind 127.0.0.1\n\trespond "notes"\n}}\nhttp://down.example.org:{port} {{\n\tbind 127.0.0.1\n\treverse_proxy 127.0.0.1:1\n}}\n'
    start = f'http://example.org:{port} {{\n\tbind 127.0.0.1\n\tlog {{\n\t\toutput file /var/log/pocket/landing-access.log\n\t}}\n\trespond "start"\n}}\n'
    text = core.read_text().replace("import /etc/caddy/apps/*.caddy", chat + app + start + f.read_text())
    conf = box.tmp / "Caddyfile"
    conf.write_text(text.replace("/var/log/pocket", str(logs)).replace("/var/www/sites", str(box.root / "var/www/sites")))
    with open(box.tmp / "stderr", "w") as err:
        caddy = subprocess.Popen([shutil.which("caddy"), "run", "--config", str(conf), "--adapter", "caddyfile"], stderr=err)
    try:
        for _ in range(100):
            with socket.socket() as s:
                if s.connect_ex(("127.0.0.1", port)) == 0:
                    break
            assert caddy.poll() is None, (box.tmp / "stderr").read_text()[-600:]
            time.sleep(0.05)
        for host in ("notes", "chat", "blog", "nowhere", "down", ""):
            c = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
            c.request("GET", "/?key=for-" + host, headers={"Host": f"{host}.example.org".strip("."), "X-Api-Key": "for-" + host, "Referer": f"http://example.org/?key=for-{host}"})
            assert c.getresponse().read() == {"notes": b"notes", "chat": b"chat", "blog": b"my blog", "nowhere": b"", "down": b"", "": b"start"}[host]
        time.sleep(0.3)
    finally:
        caddy.terminate()
        caddy.wait()
    hosts = {n.name: [json.loads(x)["request"]["host"] for x in n.read_text().splitlines()] for n in logs.iterdir()}
    assert hosts == {**({"sites-access.log": ["blog.example.org", "nowhere.example.org"]} if sites else {}), "caddy-access.log": ["chat.example.org"], "landing-access.log": ["example.org"]}
    own = (box.tmp / "stderr").read_text()                                      # caddy.log, for the panel's page Logs
    assert "for-" not in own and "headers" not in own and "serving initial configuration" in own
    down, = [json.loads(x) for x in own.splitlines() if "down.example.org" in x]
    assert down["level"] == "error" and down["request"]["uri"] == "/?" and "refused" in down["msg"]


def test_the_log_of_an_installed_phone_is_mended(box):
    """With the step that every update runs. The owner's own lines stay, also in the block itself."""
    f = sites_vhost(box)
    core = box.root / "etc/caddy/Caddyfile"
    core.write_text("# mine\n\n" + options(False).replace("\tadmin off\n", "\tadmin off\n\tlog mine {\n\t\tinclude http.log.access\n\t\toutput file /tmp/mine.log\n\t}\n") + "# my own line\nhttp://chat.example.org:8443 {\n}\n")
    was = core.read_text()
    old = of_v111(f.read_text()).replace("\t\tformat json\n", "\t\tformat json\n\t\tlevel ERROR\n").replace("\t@dot path", "\t@mine path /private/*\n\trespond @mine 403   # my own\n\t@dot path")
    assert old.count("my own") == 1 and old.count("level ERROR") == 1
    f.write_text(old)
    r = step(box, "admin")
    assert r.returncode == 0 and "no longer written into Caddy's own log" in r.stderr and "How to delete them" in r.stderr
    quiet = core.read_text()
    assert quiet.replace("\t# Caddy's own log takes no visits: docs/ADMIN.md, \"Where visits are written\"\n\tlog default {\n\t\texclude http.log.access\n\t\tformat filter {\n\t\t\trequest>uri regexp \\?.* ?\n\t\t\trequest>headers delete\n\t\t}\n\t}\n\n", "") == was != quiet
    assert "Caddy starts again for this, once" in r.stderr
    new = f.read_text()
    assert of_v111(new) == old and "\tlog sites {\n\t\tno_hostname\n" in new and "\t}\n\tlog_name sites\n" in new
    assert (box.apps / "sites.caddy.before").read_text() == old
    r = step(box, "admin")
    assert "Caddy's own log" not in r.stderr and f.read_text() == new and core.read_text() == quiet
    f.rename(f.with_name("sites.caddy.off"))                                    # switched off now, and on again one day
    f.with_name("sites.caddy.off").write_text(old)
    assert mend(box).returncode == 0 and f.with_name("sites.caddy.off").read_text() == new


def test_a_phone_that_was_mended_before_gets_the_new_line(box):
    core = box.root / "etc/caddy/Caddyfile"
    new = options()
    core.write_text(new.replace("\t\t\trequest>headers delete\n", ""))
    assert core.read_text() != new
    for _ in range(2):
        assert mend(box).returncode == 0 and core.read_text() == new


OWN_LOGS = {"beside": "\tlog {\n\t\toutput file /var/log/pocket/mine.log\n\t}\n",
            "with a name": "\tlog mine {\n\t\toutput file /var/log/pocket/mine.log {\n\t\t\troll_size 1mb\n\t\t}\n\t}\n"}


@pytest.mark.skipif(not shutil.which("caddy"), reason="caddy not installed")
@pytest.mark.parametrize("own", OWN_LOGS)
@pytest.mark.parametrize("first", [True, False])
def test_a_second_log_of_the_owner_gets_the_visits_to_the_sites_only(box, own, first):
    with socket.create_server(("127.0.0.1", 0)) as s:
        port = s.getsockname()[1]
    core = box.root / "etc/caddy/Caddyfile"
    core.write_text(options(False) + "\nimport /etc/caddy/apps/*.caddy\n")
    f = sites_vhost(box, str(port))
    old = of_v111(f.read_text())
    at = old.index("\tlog {\n") if first else old.index("\n\t}\n", old.index("\tlog {\n")) + 4
    f.write_text(old[:at] + OWN_LOGS[own] + old[at:])
    assert mend(box, CADDY_PORT=str(port)).returncode == 0
    now = f.read_text()
    assert now.count("no_hostname") == 2 and now.count("log_name") == 1
    assert mend(box, CADDY_PORT=str(port)).returncode == 0 and f.read_text() == now
    home = box.root / "var/www/sites/blog/current"
    home.mkdir(parents=True)
    (home / "index.html").write_text("my blog")
    logs = box.tmp / "caddylogs"
    logs.mkdir()
    app = f'http://notes.example.org:{port} {{\n\tbind 127.0.0.1\n\trespond "notes"\n}}\n'
    conf = box.tmp / "Caddyfile"
    conf.write_text(core.read_text().replace("import /etc/caddy/apps/*.caddy", app + now).replace("/var/log/pocket", str(logs)).replace("/var/www/sites", str(box.root / "var/www/sites")))
    with open(box.tmp / "stderr", "w") as err:
        caddy = subprocess.Popen([shutil.which("caddy"), "run", "--config", str(conf), "--adapter", "caddyfile"], stderr=err)
    try:
        for _ in range(100):
            with socket.socket() as s:
                if s.connect_ex(("127.0.0.1", port)) == 0:
                    break
            assert caddy.poll() is None, (box.tmp / "stderr").read_text()[-600:]
            time.sleep(0.05)
        for host in ("notes", "blog"):
            c = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
            c.request("GET", "/", headers={"Host": f"{host}.example.org"})
            assert c.getresponse().status == 200
        time.sleep(0.3)
    finally:
        caddy.terminate()
        caddy.wait()
    assert {n.name: [json.loads(x)["request"]["host"] for x in n.read_text().splitlines()] for n in logs.iterdir()} == {"sites-access.log": ["blog.example.org"], "mine.log": ["blog.example.org"]}


@pytest.mark.parametrize("own", ["\tlog\n", "\tlog mine {\n\t\thostnames blog.example.org\n\t}\n", "\tlog_name mine\n"])
def test_other_logs_that_nobody_understands_are_told(box, own):
    f = sites_vhost(box)
    text = of_v111(f.read_text()).replace("\tlog {\n", own + "\tlog {\n")
    f.write_text(text)
    r = mend(box)
    assert r.returncode == 1 and "changed by hand" in r.stderr and f.read_text() == text


@pytest.mark.parametrize("before", ["", "http://own.example.org:8443 {   # mine {\n\tlog {\n\t\toutput file /var/log/pocket/own.log\n\t}\n}\n\n"])
def test_a_comment_behind_the_brace_of_the_sites_changes_nothing(box, before):
    """The block of the other site was taken for that of the sites, the log was left as it was, and nobody said so."""
    f = sites_vhost(box)
    new, n = re.subn(r"(?m)^(http://\S+ \{)$", r"\1   # my sites", f.read_text())
    assert n == 1
    f.write_text(before + of_v111(new))
    assert mend(box).returncode == 0 and f.read_text() == before + new


def test_the_log_is_not_mended_during_an_emergency_stop(box):
    f = sites_vhost(box)
    old = of_v111(f.read_text())
    f.write_text(old)
    (box.state / "panic").write_text("soft\n")
    r = mend(box)
    assert r.returncode == 1 and "not changed during an emergency stop" in r.stderr and f.read_text() == old and not (box.apps / "sites.caddy.before").exists()


def test_a_log_that_nobody_understands_is_left_alone(box):
    f = sites_vhost(box)
    own = of_v111(f.read_text()).replace("\tlog {\n", "\tlog mine {\n")
    f.write_text(own)
    r = mend(box)
    assert r.returncode == 1 and "changed by hand" in r.stderr and f.read_text() == own
    core = box.root / "etc/caddy/Caddyfile"
    core.write_text("{\n\tadmin off\n\tlog default {\n\t\toutput file /mine\n\t}\n}\n")
    r = mend(box)
    assert "Caddyfile was changed by hand" in r.stderr and "/mine" in core.read_text() and "exclude" not in core.read_text()
    core.unlink()
    f.write_text(f.read_text().replace("sites-access", "another"))
    assert mend(box).returncode == 0 and "another" in f.read_text()


def test_caddy_does_not_accept_the_mended_log(box):
    f = sites_vhost(box)
    old = of_v111(f.read_text())
    f.write_text(old)
    box.stub("caddy", "#!/bin/sh\nexit 1\n")
    r = mend(box)
    assert r.returncode == 1 and "as it was before" in r.stderr and f.read_text() == old
    r = box.run("apps/sites.sh", ENABLE_SITES="true")
    assert r.returncode == 1 and f.read_text() == old, "the installer puts it back too"
    now = f.with_name("sites.caddy.new").read_text()
    f.write_text(now)
    r = box.run("apps/sites.sh", ENABLE_SITES="true")
    assert r.returncode == 1 and "has not changed" in r.stderr and f.read_text() == now, "it is not the sites' fault"
    f.unlink()
    assert box.run("apps/sites.sh", ENABLE_SITES="true").returncode == 1 and not f.exists()


def test_without_analytics_there_is_nothing_to_mend(box):
    r = box.run("apps/sites.sh", ENABLE_SITES="true")
    f = box.apps / "sites.caddy"
    before = f.read_text()
    assert r.returncode == 0 and "log" not in re.sub(r"(?m)^\s*#.*$", "", before)
    r = mend(box)
    assert r.returncode == 0 and r.stderr == "" and f.read_text() == before
    f.unlink()
    assert mend(box).returncode == 0
