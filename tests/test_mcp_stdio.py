"""tests/test_mcp_stdio.py — a client starts the MCP server like Claude Code or the assistant
does, over stdin and stdout, and calls its tools."""
import asyncio
import json
import os
import re
import subprocess
import sys

import pytest

pytest.importorskip("mcp")
from mcp import ClientSession, StdioServerParameters  # noqa: E402
from mcp.client.stdio import stdio_client  # noqa: E402

from fake_userland import Userland  # noqa: E402
from test_mcp import REPO_ROOT  # noqa: E402

LOOKS = """pocket_status pocket_apps pocket_app pocket_health pocket_problems pocket_list_services pocket_logs pocket_doctor
pocket_config pocket_backups_list pocket_restore_describe pocket_work pocket_updates pocket_skill pocket_matrix_users
pocket_audit_recent""".split()
CHANGES = """pocket_restart_service pocket_restart_stack pocket_backup_app pocket_backup_db pocket_backup_all pocket_rotate_backups
pocket_update_app pocket_mint_invite_token pocket_rotate_registration_token""".split()
# These need an argument to say anything.
ARGS = {"pocket_app": {"app": "freshrss"}, "pocket_logs": {"log": "freshrss"}}


@pytest.fixture()
def phone(tmp_path):
    u = Userland(tmp_path, "", "ENABLE_FRESHRSS=true\nENABLE_MCP=true\nADMIN_PASSWORD=" + "correct-horse\n")
    proot = (u.bin / "proot-distro").read_text()
    u.stub("proot-distro", proot.replace("\n", "\n[ \"$1\" != list ] || { echo 'debian installed'; exit; }\n", 1))
    os.symlink(REPO_ROOT / "skills", u.repo / "skills")
    os.symlink(REPO_ROOT / "docs", u.repo / "docs")
    (u.state / "freshrss.cmd").write_text("sleep\n300\n")
    (u.logs / "freshrss.log").write_text("ERROR: could not open the database\n")
    yield u
    u.stop_all()


def talk(u, work, **env):
    """Run `work(session, stderr)` against a fresh server."""
    async def main():
        server = StdioServerParameters(command=sys.executable, args=[str(u.repo / "scripts/mcp/pocket-mcp.py")],
                                       env={**u.env, "POCKET_ROOT": str(u.repo), "DATA_DIR": str(u.data), "DOMAIN": "example.org",
                                            "CADDY_PORT": "1", **env})
        with open(u.tmp / "stderr", "w") as err:
            async with stdio_client(server, errlog=err) as (r, w), ClientSession(r, w) as session:
                await session.initialize()
                return await work(session)
    return asyncio.run(asyncio.wait_for(main(), 90))


def test_every_tool_that_looks_answers(phone):
    async def work(s):
        tools = {t.name: t for t in (await s.list_tools()).tools}
        return tools, {n: await s.call_tool(n, ARGS.get(n, {})) for n in tools}
    tools, answers = talk(phone, work)
    assert set(LOOKS) <= set(tools) <= set(LOOKS) | {"pocket_exposure"}
    for name, a in answers.items():
        text = a.content[0].text
        if name == "pocket_exposure":
            continue                               # needs the internet
        assert not a.isError, f"{name}: {text}"
        assert a.structuredContent is None and len(a.content) == 1, f"{name} sends its text twice"
        assert "correct-horse" not in text
        assert len(text) < 6000, f"{name} says too much for a phone and a small model"
        assert tools[name].annotations.readOnlyHint is True
    assert "could not open the database" in answers["pocket_app"].content[0].text
    assert "example.org" in answers["pocket_config"].content[0].text


def test_only_the_owner_switches_on_the_tools_that_change_something(phone):
    async def names(s):
        return {t.name: t.annotations for t in (await s.list_tools()).tools}
    read = talk(phone, names)
    operate = talk(phone, names, MCP_ALLOW_OPERATE="true")
    danger = talk(phone, names, MCP_ALLOW_DANGER="true")
    assert set(operate) - set(read) == set(CHANGES) | ({"pocket_backup_check"} & set(operate))
    assert set(danger) - set(read) == {"pocket_panic_soft", "pocket_panic_hard"}
    for n in CHANGES:
        assert operate[n].readOnlyHint is False, n
    assert all(danger[n].destructiveHint for n in ("pocket_panic_soft", "pocket_panic_hard"))
    assert operate["pocket_restart_service"].destructiveHint is False


def test_a_tool_that_is_off_can_not_be_called(phone):
    async def work(s):
        return await s.call_tool("pocket_restart_service", {"service": "freshrss"})
    assert talk(phone, work).isError


def test_a_restart_over_the_wire_and_who_asked(phone):
    async def work(s):
        return (await s.call_tool("pocket_restart_service", {"service": "freshrss"}),
                await s.call_tool("pocket_restart_service", {"service": "freshrss; reboot"}))
    done, refused = talk(phone, work, MCP_ALLOW_OPERATE="true", MCP_CALLER="assistant, job 'morning'\n{}")
    assert not done.isError and "was restarted" in done.content[0].text and phone.running("freshrss")
    assert refused.isError and "is not a service here" in refused.content[0].text
    lines = [json.loads(x) for x in (phone.logs / "admin-audit.log").read_text().splitlines()]
    assert {x["user"] for x in lines} == {"assistant, job morning"}


def test_resources_and_prompts(phone):
    async def work(s):
        found = {str(r.uri) for r in (await s.list_resources()).resources}
        skills = json.loads((await s.read_resource("pocket://skills")).contents[0].text)["skills"]
        texts = [(await s.read_resource(f"pocket://skills/{x['name']}")).contents[0].text for x in skills]
        doc = (await s.read_resource("pocket://docs/UPDATING")).contents[0].text
        prompts = {p.name: [a.name for a in p.arguments or []] for p in (await s.list_prompts()).prompts}
        said = [(await s.get_prompt(n, {a: "freshrss" for a in args})).messages[0].content.text for n, args in prompts.items()]
        tools = {t.name for t in (await s.list_tools()).tools}
        return found, skills, texts, doc, said, tools
    found, skills, texts, doc, said, tools = talk(phone, work, ENABLE_SITES="true", MCP_ALLOW_OPERATE="true", MCP_ALLOW_DANGER="true")
    assert {"pocket://status", "pocket://config", "pocket://skills"} <= found
    assert len(skills) == len(texts) and all(t.startswith("---\nname: ") for t in texts) and doc.startswith("# Updating")
    for text in said:
        assert set(re.findall(r"pocket_\w+", text)) <= tools, "a prompt names a tool that doesn't exist"


def test_the_descriptions_are_for_the_reader(phone):
    async def work(s):
        return (await s.list_tools()).tools
    tools = talk(phone, work, MCP_ALLOW_OPERATE="true", MCP_ALLOW_DANGER="true", ENABLE_SITES="true", ENABLE_USER_ADMIN="true",
                    ENABLE_METRICS="true", ENABLE_OFFSITE_BACKUP="true", ENABLE_HONEYPOT="true")
    names = {t.name for t in tools}
    assert len(names) == len(tools) > 35
    for t in tools:
        text = t.description
        assert 20 < len(text) < 700, f"{t.name}: {len(text)}"
        assert not re.search(r"—|AD-\d|§|app\.py|spec|\.py:", text), t.name
        assert set(re.findall(r"pocket_\w+", text)) <= names | {"pocket_exposure"}, t.name


def test_it_does_not_start_when_it_is_off(phone):
    phone.dotenv("ENABLE_MCP=false\n")
    p = subprocess.run([sys.executable, str(phone.repo / "scripts/mcp/pocket-mcp.py")], capture_output=True, text=True,
                                     env={**phone.env, "POCKET_ROOT": str(phone.repo)}, stdin=subprocess.DEVNULL, timeout=60)
    assert p.returncode == 1 and p.stdout == "" and "ENABLE_MCP" in p.stderr
