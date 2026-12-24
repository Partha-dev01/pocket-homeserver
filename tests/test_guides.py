"""tests/test_guides.py — the commands in the guides start on a fresh clone.

Git stores most scripts without the executable bit, so `scripts/start-stack.sh --restart`
ended with "Permission denied". Those need `bash` in front.
"""
import re
import subprocess

import pytest

from fake_userland import REPO_ROOT

GUIDES = [REPO_ROOT / "README.md", REPO_ROOT / "AGENTS.md", *sorted((REPO_ROOT / "docs").glob("*.md"))]
# With the executable bit in git, and called directly in the guides.
EXECUTABLE = {"scripts/install.sh", "scripts/ops/update.sh", "scripts/ops/doctor.sh"}
CALL = re.compile(r"(?:\$ )?(?:\./)?((?:scripts|ops|steps|apps|sites|tools)/[\w./-]+\.(?:sh|py))(\s.*)?$")


def direct_calls(text):
    """(line, script) of each command that starts with a script. A name alone in a sentence is no command."""
    block = False
    for number, line in enumerate(text.splitlines(), 1):
        if line.lstrip().startswith("```"):
            block = not block
            continue
        # "run" with nothing but a name behind it is a command too.
        yield from ((number, m) for m in re.findall(r"\b(?:run|use) `((?:scripts|ops|steps|apps|sites|tools)/[\w./-]+\.(?:sh|py))`", line))
        for command in [line.strip()] if block else re.findall(r"`([^`]+)`", line):
            m = CALL.match(command)
            if m and (block or m[2]):
                yield number, m[1]


@pytest.mark.parametrize("guide", GUIDES, ids=lambda p: p.name)
def test_commands_have_bash_in_front(guide):
    assert not [c for c in direct_calls(guide.read_text(encoding="utf-8")) if c[1] not in EXECUTABLE]


def test_the_check_finds_such_a_call():
    text = "Run `scripts/a.sh --now`, see `scripts/b.sh`, then run `scripts/e.sh`.\n```sh\nscripts/c.sh\nbash scripts/d.sh\n```\n"
    assert list(direct_calls(text)) == [(1, "scripts/e.sh"), (1, "scripts/a.sh"), (3, "scripts/c.sh")]


@pytest.mark.skipif(not (REPO_ROOT / ".git").exists(), reason="not a git checkout, so the stored modes can't be read")
def test_the_exceptions_are_executable_in_git():
    listed = subprocess.run(["git", "-C", str(REPO_ROOT), "ls-files", "-s", *EXECUTABLE], capture_output=True, text=True, check=True).stdout
    assert {line.split("\t")[1] for line in listed.splitlines() if line.startswith("100755")} == EXECUTABLE
