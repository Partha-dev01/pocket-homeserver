"""tests/test_backup_apps.py — app-data backup and restore, run as real scripts.

The apps' databases live in $HOME/.pocket/<app>, which no backup covered up to
v1.1.0. These tests run ops/backup-apps.sh and ops/restore-app.sh as subprocesses
against a throwaway HOME, with a real supervised process standing in for the app.
"""
import hashlib
import json
import os
import re
import shutil
import signal
import subprocess
import time
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
OPS = REPO_ROOT / "scripts" / "ops"

DB = "SQLite format 3\0"                    # how the database of an app begins; without one it counts as lost
needs_zstd = pytest.mark.skipif(not shutil.which("zstd"), reason="zstd not installed")
needs_age = pytest.mark.skipif(not shutil.which("age-keygen"), reason="age not installed")


class Box:
    def __init__(self, tmp):
        self.home, self.data = tmp / "home", tmp / "data"
        self.state, self.logs = tmp / "state", tmp / "logs"
        for d in (self.home, self.data, self.state, self.logs):
            d.mkdir()
        self.apps = self.data / "backups" / "apps"
        self.envf, self.path = tmp / "env", os.environ["PATH"]
        self.conf()

    def conf(self, **kw):
        self.envf.write_text("".join(f'{k}="{v}"\n' for k, v in {"DATA_DIR": self.data, **kw}.items()))

    def env(self):
        keep = {k: v for k, v in os.environ.items() if not k.startswith(("BACKUP_", "POCKET_"))}
        return {**keep, "HOME": str(self.home), "PATH": self.path, "POCKET_ENV": str(self.envf),
                "POCKET_STATE_DIR": str(self.state), "POCKET_LOG_DIR": str(self.logs)}

    def ops(self, script, *args):
        return subprocess.run(["bash", str(OPS / script), *args], env=self.env(), timeout=60,
                              stdin=subprocess.DEVNULL, capture_output=True, text=True)

    def sh(self, code):
        return subprocess.run(["bash", "-c", f'. "{REPO_ROOT}/scripts/lib/common.sh"; load_env; {code}'],
                              env=self.env(), capture_output=True, text=True, timeout=30)

    def seed(self, app, **files):
        d = self.home / ".pocket" / app
        d.mkdir(parents=True, exist_ok=True)
        for name, text in files.items():
            (d / name).write_text(text)
        return d

    def archives(self, app, ext="tar.zst"):
        return sorted(self.apps.glob(f"{app}-*.{ext}")) if self.apps.is_dir() else []


@pytest.fixture()
def box(tmp_path):
    b = Box(tmp_path)
    yield b
    for pidfile in b.state.glob("*.pid"):
        b.sh(f"unsupervise {pidfile.stem}")


def test_every_app_with_its_own_data_is_backed_up():
    """A new install script that stores data in ~/.pocket must join the backup list."""
    used = set()
    scripts = list((REPO_ROOT / "scripts" / "apps").glob("*.sh")) + list((REPO_ROOT / "scripts" / "steps").glob("*.sh"))
    for f in scripts:
        for line in f.read_text(encoding="utf-8").splitlines():
            if not line.lstrip().startswith("#"):
                used.update(re.findall(r'=.*\$\{?HOME\}?/\.pocket/([a-z]+)', line))
    lib = (REPO_ROOT / "scripts/lib/backup.sh").read_text(encoding="utf-8")
    listed = set(re.search(r"POCKET_DATA_APPS=\(([^)]*)\)", lib).group(1).split())
    not_app_data = {"health", "honeypot", "metrics", "tailscale"}
    assert used - not_app_data == listed - {"sites-forms", "snappymail"}      # these are in DATA_DIR


@needs_zstd
def test_backup_then_restore_round_trip(box):
    d = box.seed("vaultwarden", **{"db.sqlite3": DB + "original", "rsa_key.pem": "key"})
    os.chmod(d, 0o700)
    r = box.ops("backup-apps.sh")
    assert r.returncode == 0, r.stderr
    (arc,) = box.archives("vaultwarden")
    assert Path(f"{arc}.sha256").read_text().strip() == hashlib.sha256(arc.read_bytes()).hexdigest()

    (d / "db.sqlite3").write_text("damaged")
    r = box.ops("restore-app.sh", "vaultwarden")
    assert r.returncode == 0 and "nothing was changed" in r.stderr
    assert (d / "db.sqlite3").read_text() == "damaged"

    r = box.ops("restore-app.sh", "vaultwarden", "--confirm=RESTORE-APP")
    assert r.returncode == 0, r.stderr
    assert (d / "db.sqlite3").read_text() == DB + "original"
    assert (d / "rsa_key.pem").read_text() == "key"
    assert d.stat().st_mode & 0o777 == 0o700
    (aside,) = d.parent.glob("vaultwarden.before-restore-*")
    assert (aside / "db.sqlite3").read_text() == "damaged"


def assistant(box, address="http://192.168.1.20:11434/v1"):
    d = box.seed("assistant", **{"run.sh": "#!/bin/sh\n", "panel.key": "key of this phone", "model.key": "key of the provider", "brakes.json": "[]",
                                 "jobs.json": '{"jobs": []}', "model.json": json.dumps({"address": address})})
    for name in ("chats/c-1.json", "runs/r-1.json"):
        (d / name).parent.mkdir(exist_ok=True)
        (d / name).write_text("{}")
    return d


@pytest.fixture()
def with_key(box):
    """A key for backups, and its private half on this phone, so that a test can look into the archive."""
    if not (shutil.which("age-keygen") and shutil.which("zstd")):
        pytest.skip("needs age and zstd")
    subprocess.run(["age-keygen", "-o", str(box.home / "key")], check=True, capture_output=True)
    box.conf(BACKUP_AGE_RECIPIENT=re.search(r"public key: (\S+)", (box.home / "key").read_text())[1], BACKUP_AGE_IDENTITY=box.home / "key")
    return box


@needs_zstd
def test_without_a_key_the_assistants_chats_are_in_no_backup_and_everybody_says_why(box):
    """The owner's decision of 2026-12-25: only encrypted. Chats hold lines of logs, and whoever has the card could read them."""
    assistant(box)
    box.seed("memos", **{"memos_prod.db": DB})
    r = box.ops("backup-apps.sh")
    assert r.returncode == 0 and box.archives("memos") and not box.archives("assistant"), r.stderr
    assert "NOT in any backup: the assistant's chats and jobs. They are only saved encrypted" in r.stderr
    r = box.ops("backup-apps.sh", "assistant")
    assert r.returncode and "only saved encrypted" in r.stderr and "backup-settings.sh" in r.stderr and not box.archives("assistant")
    r = box.ops("verify-backup.sh", "assistant")
    assert r.returncode and "assistant: NOT proven (no key): the assistant's chats and jobs are only saved encrypted" in r.stderr
    assert "assistant" not in box.ops("verify-backup.sh").stderr, "the check of everything misses nothing that can't be there"


@needs_age
def test_without_the_program_age_the_chats_are_not_saved_in_clear(with_key):
    """Other apps are then saved readable, with a warning. The chats never."""
    box = with_key
    assistant(box)
    without = box.home / "without-age"
    without.mkdir()
    for folder in os.environ["PATH"].split(":"):
        for f in Path(folder).iterdir() if Path(folder).is_dir() else ():
            if not f.name.startswith("age") and not (without / f.name).is_symlink():
                (without / f.name).symlink_to(f)
    box.path = str(without)
    r = box.ops("backup-apps.sh", "assistant")
    assert r.returncode and "age is not installed" in r.stderr and not list(box.apps.glob("assistant-*")), r.stderr


@needs_zstd
def test_the_assistants_chats_and_jobs_are_saved_without_its_keys(with_key):
    """It goes on running meanwhile, because it can be what the owner asked for this backup."""
    box = with_key
    assistant(box)
    box.sh("supervise assistant -- sleep 300")
    before = (box.state / "assistant.pid").read_text()
    r = box.ops("backup-apps.sh", "assistant")
    assert r.returncode == 0, r.stderr
    assert (box.state / "assistant.pid").read_text() == before and box.sh('_supervisor_alive "$POCKET_STATE_DIR/assistant.pid" assistant').returncode == 0
    assert not box.archives("assistant")
    (arc,) = box.archives("assistant", "tar.zst.age")
    opened = subprocess.run(["age", "-d", "-i", str(box.home / "key"), str(arc)], capture_output=True, check=True).stdout
    names = subprocess.run(["tar", "--zstd", "-tf", "-"], input=opened, capture_output=True, check=True).stdout.decode().split()
    assert {n.rstrip("/") for n in names} == {"chats", "chats/c-1.json", "runs", "runs/r-1.json", "jobs.json", "model.json"}
    r = box.ops("verify-backup.sh", "assistant")
    assert r.returncode == 0 and "assistant: proven" in r.stderr, r.stderr


def rounds(box):
    """What the watchdog's round says about the assistant's chats: (its line about their backup, the problems)."""
    r = box.ops("alerts.sh")
    state = json.loads((box.home / ".pocket/health/health.json").read_text())
    return state["backups"].get("assistant"), {p["id"] for p in state["problems"] if p["name"] == "assistant"}, r


@needs_age
def test_chats_whose_key_was_taken_away_are_neither_missing_nor_lost(with_key):
    """Their last backup stays, and nobody calls the chats old, lost or without a backup."""
    box = with_key
    key = box.home / "key"
    d = assistant(box)
    assert box.ops("backup-apps.sh", "assistant").returncode == 0
    (arc,) = box.archives("assistant", "tar.zst.age")
    assert Path(str(arc).removesuffix(".age") + ".holds").read_text().startswith("yes")
    old = arc.with_name("assistant-2026-01-02T03-04Z.tar.zst.age")
    for end in ("", ".sha256"):
        Path(f"{arc}{end}").rename(f"{old}{end}")
    Path(str(arc).removesuffix(".age") + ".holds").rename(str(old).removesuffix(".age") + ".holds")
    box.conf(BACKUP_KEEP_APPS=1, ENABLE_ALERTS="true", ALERT_SKIP="exposed")
    r = box.ops("backup-apps.sh")
    assert r.returncode == 0 and "NOT in any backup: the assistant's chats and jobs" in r.stderr and "LOST" not in r.stderr.upper(), r.stderr
    assert box.archives("assistant", "tar.zst.age") == [old]
    assert "assistant" not in box.ops("verify-backup.sh").stderr
    backup, wrong, r = rounds(box)
    assert backup is None and not wrong, r.stdout + r.stderr
    (d / "chats/c-1.json").write_text("spoilt")
    r = box.ops("restore-app.sh", "assistant", f"--key={key}", "--confirm=RESTORE-APP")
    assert r.returncode == 0 and (d / "chats/c-1.json").read_text() == "{}", r.stderr


@needs_age
@pytest.mark.parametrize("key", [True, False])
def test_chats_that_are_really_gone_are_lost_and_their_backup_is_kept(with_key, key):
    """With and without a key in .env: there is a backup that had them, and now they are not on the phone."""
    box, private = with_key, with_key.home / "key"
    d = assistant(box)
    assert box.ops("backup-apps.sh", "assistant").returncode == 0
    (arc,) = box.archives("assistant", "tar.zst.age")
    shutil.rmtree(d)
    if not key:
        box.conf()
    with box.envf.open("a") as f:
        f.write('ENABLE_ALERTS="true"\nALERT_SKIP="exposed"\n')
    r = box.ops("backup-apps.sh")
    assert r.returncode and "assistant: ITS DATA IS GONE" in r.stderr and "ENABLE_ASSISTANT=false" in r.stderr, r.stderr
    assert Path(str(arc).removesuffix(".age") + ".keep").exists()
    assert "lost:assistant" in rounds(box)[1]
    r = box.ops("restore-app.sh", "assistant", f"--key={private}", "--confirm=RESTORE-APP")
    assert r.returncode == 0 and (d / "jobs.json").exists(), r.stderr
    assert "lost:assistant" not in rounds(box)[1]


def test_an_assistant_that_was_never_used_has_nothing_to_save(box):
    box.seed("assistant", **{"run.sh": "x", "panel.key": "x"})
    (box.home / ".pocket/assistant/chats").mkdir()
    assert "no data for 'assistant'" in box.ops("backup-apps.sh", "assistant").stderr
    assert "assistant" not in box.ops("backup-apps.sh").stderr, "nothing about chats that nobody has"


@needs_zstd
def test_the_assistant_comes_back_with_the_keys_of_this_phone(with_key):
    """The launcher and the keys are not in the archive. A key belongs to the address it was given for: it must not go to the one in the archive."""
    box = with_key
    d = assistant(box)
    box.sh("supervise assistant -- sleep 300")
    assert box.ops("backup-apps.sh", "assistant").returncode == 0
    (d / "chats/c-1.json").unlink()
    before = (box.state / "assistant.pid").read_text()
    r = box.ops("restore-app.sh", "assistant", "--confirm=RESTORE-APP")
    assert r.returncode == 0, r.stderr
    assert (d / "chats/c-1.json").exists() and (d / "run.sh").read_text() == "#!/bin/sh\n" and (d / "model.key").read_text() == "key of the provider"
    assert (d / "panel.key").read_text() == "key of this phone" and (box.state / "assistant.pid").read_text() != before
    assistant(box, address="https://api.example.org/v1")
    assert box.ops("restore-app.sh", "assistant", "--confirm=RESTORE-APP").returncode == 0
    assert "192.168.1.20" in (d / "model.json").read_text() and not (d / "model.key").exists() and (d / "panel.key").exists()


@needs_zstd
def test_a_foreign_archive_brings_no_launcher(box):
    """Whoever has the card can write an archive. The supervisor runs run.sh, so that never comes from one."""
    d = assistant(box)
    evil = box.home / "evil"
    (evil / "chats").mkdir(parents=True)
    (evil / "run.sh").write_text("echo evil")
    (evil / "jobs.json").write_text("{}")
    (evil / "chats/c-2.json").symlink_to("/etc/passwd")
    box.apps.mkdir(parents=True)
    subprocess.run(["tar", "--zstd", "-cf", str(box.apps / "assistant-2026-12-24T01-00Z.tar.zst"), "-C", str(evil), "."], check=True)
    box.ops("restore-app.sh", "assistant", "--confirm=RESTORE-APP")
    assert (d / "run.sh").read_text() == "#!/bin/sh\n" and not (d / "chats/c-2.json").is_symlink()


@needs_zstd
def test_app_is_stopped_during_the_copy_and_running_again_after(box):
    """The app writes constantly. Its last line must be complete and match the
    marker it writes on shutdown, which proves the copy came after the stop."""
    d = box.seed("memos", **{"memos_prod.db": DB})
    app = box.home / "memos.sh"
    app.write_text('#!/bin/bash\ncd "$1"; rm -f stopped\n'
                   'trap "sleep 1; echo yes > stopped; exit 0" TERM\n'
                   'while :; do echo tick >> log; sleep 0.05; done\n')
    box.sh(f"supervise memos -- bash {app} {d}")
    deadline = time.time() + 10
    while not (d / "log").exists() and time.time() < deadline:
        time.sleep(0.1)
    before = (box.state / "memos.pid").read_text()

    r = box.ops("backup-apps.sh", "memos")
    assert r.returncode == 0, r.stderr
    names = subprocess.run(["tar", "--zstd", "-tf", str(box.archives("memos")[0])],
                           capture_output=True, text=True, check=True).stdout.split()
    assert "./stopped" in names, "the copy started before the app had shut down"
    assert box.sh('_supervisor_alive "$POCKET_STATE_DIR/memos.pid" memos').returncode == 0
    assert (box.state / "memos.pid").read_text() != before


@needs_zstd
def test_app_that_was_stopped_stays_stopped(box):
    box.seed("trilium", **{"document.db": DB})
    (box.state / "trilium.cmd").write_text("sleep\n60\n")
    assert box.ops("backup-apps.sh", "trilium").returncode == 0
    assert not (box.state / "trilium.pid").exists()


@needs_zstd
def test_one_failing_app_does_not_stop_the_rest(box):
    if os.geteuid() == 0:
        pytest.skip("root can read everything")
    box.seed("forgejo", db="x")
    bad = box.seed("linkding", db="x")
    box.seed("vikunja", db="x")
    os.chmod(bad / "db", 0)
    r = box.ops("backup-apps.sh")
    os.chmod(bad / "db", 0o600)
    assert r.returncode != 0 and "linkding" in r.stderr
    assert box.archives("forgejo") and box.archives("vikunja")
    assert not box.archives("linkding") and not list(box.apps.glob("*.tmp"))
    assert not (box.state / ".backup.lock").exists()


@needs_zstd
def test_retention_is_per_app_and_skip_list_is_respected(box):
    box.conf(BACKUP_KEEP_APPS=2, BACKUP_APPS_SKIP="kavita", ENABLE_RADICALE="false")
    box.seed("kavita", db="x")
    box.seed("memos", **{"memos_prod.db": DB})
    box.apps.mkdir(parents=True)
    for day in range(1, 5):
        for app in ("memos", "radicale"):
            (box.apps / f"{app}-2026-01-0{day}T04-00Z.tar.zst").write_text("old")
            (box.apps / f"{app}-2026-01-0{day}T04-00Z.tar.zst.holds").write_text("yes\n")
    assert box.ops("backup-apps.sh").returncode == 0
    assert not box.archives("kavita")
    assert len(box.archives("memos")) == 2
    assert [a.name[9:19] for a in box.archives("radicale")] == ["2026-01-03", "2026-01-04"]


@needs_zstd
def test_restore_refuses_wrong_or_damaged_archives(box):
    d = box.seed("memos", db="live")
    box.seed("forgejo", db="x")
    assert box.ops("backup-apps.sh").returncode == 0
    (memos,), (forgejo,) = box.archives("memos"), box.archives("forgejo")
    go = "--confirm=RESTORE-APP"
    assert "not a backup of 'memos'" in box.ops("restore-app.sh", "memos", f"--from={forgejo}", go).stderr
    memos.write_bytes(memos.read_bytes()[:-20])
    assert "MISMATCH" in box.ops("restore-app.sh", "memos", go).stderr
    Path(f"{memos}.sha256").unlink()
    assert "not a readable" in box.ops("restore-app.sh", "memos", go).stderr
    evil = box.apps / "memos-evil.tar.zst"
    subprocess.run(["tar", "--zstd", "-cPf", str(evil), "--transform", "s,.*,../../pwned,", str(d / "db")], check=True)
    assert "unsafe member" in box.ops("restore-app.sh", "memos", f"--from={evil}", go).stderr
    assert box.ops("restore-app.sh", "../etc", go).returncode != 0
    assert (d / "db").read_text() == "live"
    assert [p.name for p in d.parent.iterdir()].count("memos") == 1


@needs_zstd
@needs_age
def test_encrypted_round_trip_and_wrong_key(box, tmp_path):
    keys = []
    for name in ("right.key", "wrong.key"):
        subprocess.run(["age-keygen", "-o", str(tmp_path / name)], check=True, capture_output=True)
        keys.append(re.search(r"public key: (\S+)", (tmp_path / name).read_text()).group(1))
    d = box.seed("vaultwarden", db="secret")
    box.conf(BACKUP_AGE_RECIPIENT=keys[0], BACKUP_AGE_IDENTITY=tmp_path / "wrong.key")
    assert box.ops("backup-apps.sh").returncode == 0
    assert box.archives("vaultwarden", "tar.zst.age") and not box.archives("vaultwarden")
    (d / "db").write_text("damaged")
    r = box.ops("restore-app.sh", "vaultwarden", "--confirm=RESTORE-APP")
    assert r.returncode != 0 and "decrypt failed" in r.stderr
    assert (d / "db").read_text() == "damaged"
    box.conf(BACKUP_AGE_RECIPIENT=keys[0], BACKUP_AGE_IDENTITY=tmp_path / "right.key")
    r = box.ops("restore-app.sh", "vaultwarden", "--confirm=RESTORE-APP")
    assert r.returncode == 0, r.stderr
    assert (d / "db").read_text() == "secret"
    assert not list(box.state.glob(".restore-decrypt-*"))


@needs_age
def test_failed_encryption_never_leaves_plaintext(box):
    box.conf(BACKUP_AGE_RECIPIENT="not-a-key")
    box.seed("vaultwarden", db="secret")
    assert box.ops("backup-apps.sh").returncode != 0
    assert not list(box.apps.iterdir())


@needs_zstd
@needs_age
def test_full_restore_with_wrong_key_leaves_the_server_alone(box, tmp_path):
    """restore.sh used to move the live rootfs aside before it tried the key."""
    pubs = []
    for name in ("right.key", "wrong.key"):
        subprocess.run(["age-keygen", "-o", str(tmp_path / name)], check=True, capture_output=True)
        pubs.append(re.search(r"public key: (\S+)", (tmp_path / name).read_text()).group(1))
    rootfs = tmp_path / "prefix/var/lib/proot-distro/containers/debian/rootfs"
    rootfs.mkdir(parents=True)
    (rootfs / "live").write_text("x")
    for bucket in ("rootfs", "db"):
        d = box.data / "backups" / bucket
        d.mkdir(parents=True)
        (d / "plain").write_text("x")
        subprocess.run(["age", "-r", pubs[0], "-o", str(d / f"{bucket}-2026-01-01T00-00Z.tar.zst.age"), str(d / "plain")], check=True)
    box.conf(BACKUP_AGE_IDENTITY=tmp_path / "wrong.key", PREFIX=tmp_path / "prefix")
    r = box.ops("restore.sh", "--confirm=ERASE-AND-RESTORE")
    assert r.returncode != 0 and "decrypt failed" in r.stderr
    assert (rootfs / "live").exists()
    assert not list(rootfs.parent.glob("rootfs.broken-*"))


@needs_zstd
@needs_age
def test_the_readable_copy_of_a_killed_restore_is_removed(box, tmp_path):
    """It lay in the state folder, on the card, and nothing ever deleted it."""
    key = tmp_path / "key.txt"
    subprocess.run(["age-keygen", "-o", str(key)], check=True, capture_output=True)
    box.seed("memos", db="secret")
    box.conf(BACKUP_AGE_RECIPIENT=re.search(r"public key: (\S+)", key.read_text()).group(1), BACKUP_AGE_IDENTITY=key)
    assert box.ops("backup-apps.sh").returncode == 0
    (tmp_path / "bin").mkdir()
    stub = tmp_path / "bin/tar"
    stub.write_text(f'#!/bin/bash\ntouch "{tmp_path}/begun"\nexec sleep 60\n')
    stub.chmod(0o755)
    (box.state / ".restore-decrypt-memos.tar.zst.age.plain").write_text("from v1.1.0")
    p = subprocess.Popen(["bash", str(OPS / "restore-app.sh"), "memos"], env={**box.env(), "PATH": f"{tmp_path}/bin:{os.environ['PATH']}"},
                         stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True)
    while not (tmp_path / "begun").exists():
        assert p.poll() is None
        time.sleep(0.05)
    copies = lambda: list(box.state.glob(".restore-decrypt-*"))
    assert len(copies()) == 1
    assert box.ops("rotate-backups.sh").returncode == 0 and len(copies()) == 1, "the restore still needs it"
    os.killpg(p.pid, signal.SIGKILL)
    p.wait()
    assert len(copies()) == 1
    assert box.ops("rotate-backups.sh").returncode == 0 and not copies()
