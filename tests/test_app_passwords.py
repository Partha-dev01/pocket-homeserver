"""tests/test_app_passwords.py — ADMIN_PASSWORD reaches the apps unchanged and unseen.

Every program on the phone can read /proc/*/cmdline of its own user, so a password
must not be an argument, and `env NAME=value cmd` is one too. The real install
scripts run with a password full of shell and YAML characters.
"""
import hashlib
import io
import json
import re
import subprocess
import tarfile
import time

import pytest

from fake_userland import Userland
from test_source_build_updates import MAIN_TS, NPM, upstream

PASSWORD = "it's a \"test\" $HOME $6$ \\ `x` & ) #"
KEY = "a$b(c&d#e)f*g!h=i"                                          # characters Django's generator uses
BCRYPT = "def gensalt(): return b''\ndef hashpw(pw, salt): return b'HASHED:' + pw\n"


def tarball(name, script):
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as t:
        info = tarfile.TarInfo(name)
        info.size, info.mode = len(script), 0o755
        t.addfile(info, io.BytesIO(script.encode()))
    return buf.getvalue()


@pytest.fixture()
def box(tmp_path):
    u = Userland(tmp_path, "", "ADMIN_USER='jo smith'\nADMIN_PASSWORD='" + PASSWORD.replace("'", "'\\''") + "'\n")
    (u.data / "binaries").mkdir()
    (tmp_path / "py").mkdir()
    (tmp_path / "py/bcrypt.py").write_text(BCRYPT)
    u.env["PYTHONPATH"] = str(tmp_path / "py")
    u.log_argv_of("openssl", "python3", "sed", "env")
    u.stub("curl", "#!/bin/sh\nexit 0\n")
    u.stub("ss", "#!/bin/sh\nfor p in 9117 8080 3333; do echo \"LISTEN 0 1 127.0.0.1:$p 0.0.0.0:*\"; done\n")
    yield u
    u.stop_all()


def cached(u, prefix, filename, data):
    (u.data / "binaries" / filename).write_bytes(data)
    u.env[prefix + "_SHA256"] = hashlib.sha256(data).hexdigest()


def run(u, app):
    r = u.run(f"apps/{app}.sh")
    assert r.returncode == 0, r.stderr[-1500:]
    assert PASSWORD not in u.argv.read_text() and PASSWORD not in r.stdout + r.stderr
    return r


def test_dufs_installs_and_can_be_run_again(box):
    cached(box, "DUFS", "dufs-v1.0.0-aarch64-unknown-linux-musl.tar.gz", tarball("dufs", "#!/bin/sh\necho dufs 1.0.0\n"))
    box.env["DUFS_VER"] = "1.0.0"
    run(box, "dufs")
    secrets = box.data / "secrets/dufs.env"
    config = (box.root / "opt/dufs/dufs.yaml").read_text()

    def saved(name):
        return subprocess.run(["bash", "-euc", f'. "$1"; printf %s "${name}"', "_", str(secrets)],
                              capture_output=True, text=True, check=True).stdout
    hashed = re.search(r"- 'jo smith:(\$6\$[^@]+)@/:ro'", config).group(1)
    assert saved("DUFS_PASS_HASH") == hashed and saved("DUFS_USER") == "jo smith"
    made = subprocess.run(["openssl", "passwd", "-6", "-salt", hashed.split("$")[2], "-stdin"], input=saved("DUFS_PASSWORD"),
                          capture_output=True, text=True, check=True).stdout.strip()
    assert made == hashed and saved("DUFS_PASSWORD") not in box.argv.read_text()
    assert "$6$ hash from" in config                              # not expanded in the comments either

    # v1.1.0 left this file behind without quotes, and died before it could be used.
    secrets.write_text(secrets.read_text().replace("'", ""))
    run(box, "dufs")
    assert saved("DUFS_PASS_HASH") == hashed and saved("DUFS_USER") == "jo smith"
    assert (box.root / "opt/dufs/dufs.yaml").read_text() == config


def test_linkding(box):
    venv = """#!/bin/bash
[ "$1 $2" = "-m venv" ] || exit 0
mkdir -p "$3/bin"
cat > "$3/bin/python" <<'P'
#!/bin/bash
case "$*" in
  *get_random_secret_key*) printf '%s\\n' "$FAKE_KEY" ;;
  *create_initial_superuser*) printf '%s\\n%s\\n' "$LD_SUPERUSER_NAME" "$LD_SUPERUSER_PASSWORD" > "$FAKE_ROOT/superuser" ;;
esac
P
printf '#!/bin/sh\\necho pip\\n' | tee "$3/bin/pip" > "$3/bin/gunicorn"
chmod +x "$3"/bin/*
"""
    box.stub("python3", venv)
    box.stub("npm", "#!/bin/sh\nexit 0\n")
    repo = upstream(box.tmp / "ld.git", {"manage.py": "", ".gitignore": ".venv\ndata\n.frontend-built\n"}, ("v1.45.0",))
    box.env.update(LINKDING_REPO=repo, LINKDING_VERSION="1.45.0", FAKE_KEY=KEY)
    run(box, "linkding")
    assert (box.root / "superuser").read_text() == f"jo smith\n{PASSWORD}\n"
    key_file = box.home / ".pocket/linkding/secretkey.txt"
    assert key_file.read_text() == KEY + "\n"
    run(box, "linkding")
    secrets = box.data / "secrets/linkding.env"
    secrets.write_text(secrets.read_text().replace("'", ""))       # as v1.1.0 wrote it
    run(box, "linkding")
    assert key_file.read_text() == KEY + "\n"                       # nobody is signed out


# Like the real one: its answers were compared with File Browser 2.63.15 and 2.63.23. A
# running server holds the database, and any other command then ends with "timeout".
FILEBROWSER = """#!/bin/sh
[ "$1" != version ] || { echo v2; exit; }
[ ! -e "$FAKE_ROOT/server" ] || { echo "Error: timeout"; exit 1; }
case "$*" in
  *"config init") : > "$2" ;;
  *"config set"*) echo "$*" >> "$FAKE_ROOT/settings" ;;
  *"users ls") echo "ID  Username  Scope"; cat "$2" ;;
  *"users import"*) cp "$5" "$FAKE_ROOT/imported"; echo "1   seeded    /" >> "$2" ;;
esac
"""


@pytest.fixture()
def files(box):
    cached(box, "FILEBROWSER", "linux-arm64-filebrowser.tar.gz", tarball("filebrowser", FILEBROWSER))
    box.env["FAKE_SERVICE"] = f'touch "{box.root}/server"; trap \'rm "{box.root}/server"; exit\' TERM; sleep 300 & wait'
    box.db = box.home / ".pocket/filebrowser/filebrowser.db"
    box.imported = box.root / "imported"
    return box


def test_filebrowser(files):
    run(files, "filebrowser")
    user = json.loads(files.imported.read_text())[0]
    assert (user["username"], user["password"]) == ("jo smith", "HASHED:" + PASSWORD)
    assert "--signup=false" in (files.root / "settings").read_text()


def test_filebrowser_gets_its_admin_after_the_install_of_v110(files):
    """That one made the database, failed at the account and left it without any."""
    files.db.parent.mkdir(parents=True)
    files.db.write_text("")
    run(files, "filebrowser")
    assert json.loads(files.imported.read_text())[0]["username"] == "jo smith"
    assert "--signup=false" in (files.root / "settings").read_text()


def test_a_filebrowser_with_accounts_is_left_alone(files):
    files.db.parent.mkdir(parents=True)
    files.db.write_text("1   somebody  /\n")
    run(files, "filebrowser")
    assert files.db.read_text() == "1   somebody  /\n" and not files.imported.exists()
    assert not (files.root / "settings").exists()                   # the owner's sign-in type and sign-up


def test_filebrowser_can_be_installed_again_while_it_runs(files):
    run(files, "filebrowser")
    for _ in range(50):
        if (files.root / "server").exists():
            break
        time.sleep(0.1)
    old = (files.state / "filebrowser.pid").read_text()
    files.imported.unlink()
    run(files, "filebrowser")
    assert not files.imported.exists() and files.running("filebrowser")
    assert (files.state / "filebrowser.pid").read_text() != old


def test_radicale(box):
    bin_dir = box.root / "opt/radicale/venv/bin"
    bin_dir.mkdir(parents=True)
    (bin_dir / "radicale").write_text("#!/bin/sh\necho 3.7.5\n")
    (bin_dir / "python").write_text('#!/bin/sh\nexec python3 "$@"\n')
    for f in bin_dir.iterdir():
        f.chmod(0o755)
    box.env["RADICALE_VERSION"] = "3.7.5"
    run(box, "radicale")
    assert (box.home / ".pocket/radicale/users.htpasswd").read_text() == f"jo smith:HASHED:{PASSWORD}\n"


def test_pingvin(box):
    box.stub("npm", NPM)
    for name in ("npx", "node"):
        box.stub(name, "#!/bin/sh\nexit 0\n")
    box.env.update(PINGVIN_TAG="v1.0.0", PINGVIN_REPO=upstream(
        box.tmp / "pv.git", {"backend/src/main.ts": MAIN_TS, "frontend/x": ""}, ("v1.0.0",)))
    run(box, "pingvin")
    config = (box.root / "opt/pingvin/config.yaml").read_text()
    for key, want in (("password", PASSWORD), ("username", "jo smith")):
        quoted = re.search(rf"^  {key}: '(.*)'$", config, re.M).group(1)
        assert quoted.replace("''", "'") == want and "'" not in quoted.replace("''", "")
