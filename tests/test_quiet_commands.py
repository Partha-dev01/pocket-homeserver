"""tests/test_quiet_commands.py — a command that prints nothing has not failed.

The installers hide proot's warnings with `… 2>&1 | grep -v 'proot warning' || die`.
grep exits 1 when no line is left, and with pipefail that ended the whole install
although the command had worked. The tools here are stand-ins that print nothing.
"""
import re

import pytest

from fake_userland import REPO_ROOT, Userland
from test_source_build_updates import upstream

OURS = ("dufs", "filebrowser", "linkding", "memos", "pingvin", "radicale", "searxng")
VENV = """#!/bin/bash
[ "$1 $2" = "-m venv" ] || exit 0
mkdir -p "$3/bin"
cat > "$3/bin/python" <<'P'
#!/bin/bash
case "$*" in *get_random_secret_key*) echo key ;; "- "*) echo x:y > "$2" ;; esac
P
printf '#!/bin/sh\\nexit ${PIP_EXIT:-0}\\n' > "$3/bin/pip"
printf '#!/bin/sh\\necho 3.7.5\\n' | tee "$3/bin/radicale" > "$3/bin/gunicorn"
chmod +x "$3"/bin/*
"""


@pytest.fixture()
def box(tmp_path):
    u = Userland(tmp_path, "", "ADMIN_PASSWORD=long-enough-pw\n")
    for name in ("curl", "npm", "uwsgi"):
        u.stub(name, "#!/bin/sh\nexit 0\n")
    u.stub("python3", VENV)
    u.env.update(LINKDING_REPO=upstream(tmp_path / "ld.git", {"manage.py": ""}, ("v1.45.0",)), LINKDING_VERSION="1.45.0",
                 SEARXNG_REPO=upstream(tmp_path / "sx.git", {"searx/webapp.py": ""}, ("one",)), SEARXNG_REF="master",
                 RADICALE_VERSION="3.7.5")
    yield u
    u.stop_all()


@pytest.mark.parametrize("app", ["linkding", "radicale", "searxng"])
def test_a_silent_success_is_a_success(box, app):
    r = box.run(f"apps/{app}.sh")
    assert r.returncode == 0, r.stderr[-800:]
    assert box.running(app)


@pytest.mark.parametrize("app", ["linkding", "radicale", "searxng"])
def test_a_silent_failure_is_still_a_failure(box, app):
    r = box.run(f"apps/{app}.sh", PIP_EXIT="1")
    assert r.returncode != 0 and re.search(r"build failed|venv install failed", r.stderr)
    assert not box.running(app)


@pytest.mark.parametrize("app", OURS)
def test_no_filter_decides_about_success(app):
    text = (REPO_ROOT / f"scripts/apps/{app}.sh").read_text(encoding="utf-8")
    assert not re.search(r"\| grep -v 'proot warning'", text)
