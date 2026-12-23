"""tests/test_skills.py — skills/*/SKILL.md name only tools, scripts, guides and settings that
exist, and follow the format that AI clients read (agentskills.io/specification)."""
import ast
import re
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
FILES = sorted((ROOT / "skills").glob("*/SKILL.md"))
NAMES = {f.parent.name for f in FILES}
MCP = (ROOT / "scripts/mcp/pocket-mcp.py").read_text(encoding="utf-8")
TOOLS = {n.name: n.args for n in ast.walk(ast.parse(MCP)) if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))
         and n.name.startswith("pocket_")}
# These come with the alerts. Without one, its tool isn't there either.
LATER = {"scripts/ops/verify-backup.sh", "scripts/ops/exposure-check.sh", "scripts/ops/alerts.sh"}


def test_there_are_skills():
    assert len(FILES) >= 8 and {p.name for p in (ROOT / "skills").iterdir()} == NAMES


@pytest.fixture(params=FILES, ids=lambda f: f.parent.name)
def skill(request):
    return request.param.parent.name, request.param.read_text(encoding="utf-8")


def test_format(skill):
    folder, text = skill
    head = re.match(r"---\nname: ([a-z0-9]+(?:-[a-z0-9]+)*)\ndescription: (.+)\n---\n# ", text)
    assert head and head[1] == folder and len(folder) <= 64
    # The description is a plain YAML value: ": " or " #" would end it.
    assert 80 < len(head[2]) <= 1024 and "Use " in head[2] and not re.search(r": | #|^['\"]", head[2])
    assert len(text) < 4000, "a small model has to read it whole"
    assert "—" not in text and "\r" not in text


def test_tools_exist_and_take_these_arguments(skill):
    text = skill[1]
    assert set(re.findall(r"\bpocket_\w+", text)) <= set(TOOLS)
    for call in re.findall(r"`(pocket_\w+\([^`]*\))`", text):
        node = ast.parse(call, mode="eval").body
        params = [a.arg for a in TOOLS[node.func.id].args]
        assert len(node.args) <= len(params) and {k.arg for k in node.keywords} <= set(params), call


def test_scripts_exist(skill):
    for path in set(re.findall(r"\bscripts/[\w/.-]+\.sh\b", skill[1])):
        assert (ROOT / path).is_file() or path in LATER, path


def test_guides_exist(skill):
    for name in re.findall(r"pocket://docs/(\w+)", skill[1]):
        assert (ROOT / f"docs/{name}.md").is_file(), name
    for name in re.findall(r"`(\w+\.md)`", skill[1]):
        assert (ROOT / name).is_file(), name


def test_settings_exist(skill):
    example = (ROOT / ".env.example").read_text(encoding="utf-8")
    code = "\n".join(re.findall(r"`([^`]+)`", re.sub(r"```\w*|pocket://docs/\w+", "", skill[1])))
    for name in set(re.findall(r"\b[A-Z][A-Z0-9]*(?:_[A-Z0-9]+)+\b", code)):
        assert re.search(rf"(?m)^#? ?{name}=", example), name


def test_other_skills_exist(skill):
    named = set(re.findall(r"[Ss]kill `([^`]+)`", skill[1]))
    assert named <= NAMES - {skill[0]}


def test_the_headings_named_in_guides():
    assert "On a new phone" in (ROOT / "docs/BACKUPS.md").read_text(encoding="utf-8")
    assert re.search(r"(?m)^## 4\. .*Cloudflare", (ROOT / "docs/SETUP.md").read_text(encoding="utf-8"))


def test_the_server_names_only_skills_that_exist():
    assert set(re.findall(r"pocket_skill\('([\w-]+)'\)", MCP)) <= NAMES
    assert set(re.findall(r"pocket://skills/([\w-]+)", MCP)) <= NAMES


def test_the_guide_has_every_tool_and_no_other():
    guide = (ROOT / "docs/MCP.md").read_text(encoding="utf-8")
    named = set(re.findall(r"`(pocket_\w+)`", guide))
    assert named == set(TOOLS) and "—" not in guide
    design = (ROOT / "docs/MCP_SERVER_SPEC.md").read_text(encoding="utf-8")
    assert set(re.findall(r"`(pocket_\w+)", design)) <= set(TOOLS)
