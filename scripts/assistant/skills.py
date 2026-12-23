"""Skill files (skills/NAME/SKILL.md) and the lines for connecting other AI programs."""
import io
import os
import re
import time
import zipfile

import base
import mcp_client
import rules


class Skills:
    """Read from the repo each time: a handful of small files, and an update may change them."""
    folder = os.path.join(base.ROOT, "skills")

    def all(self):
        out = []
        try:
            names = sorted(os.listdir(self.folder))
        except OSError:
            return out
        for name in names:
            if not re.fullmatch(r"[a-z0-9][a-z0-9-]{0,63}", name):
                continue
            try:
                with open(os.path.join(self.folder, name, "SKILL.md"), encoding="utf-8") as f:
                    text = f.read(100_000)
            except OSError:
                continue
            head, body = {}, text
            m = re.match(r"---\n(.*?)\n---\n?(.*)", text, re.S)
            if m:
                body = m[2]
                for key, value in re.findall(r"^(\w[\w-]*):[ \t]*(.*(?:\n[ \t]+.*)*)", m[1], re.M):
                    head[key] = base.one_line(value.strip().lstrip(">|-").strip().strip("\"'"), 600)
            title = re.search(r"^# +(.+)$", body, re.M)
            out.append({"id": name, "title": base.one_line(title[1], 80) if title else name.replace("-", " ").capitalize(),
                        "when": head.get("description", ""), "text": body.strip()})
        return out

    def read(self, name):
        known = {s["id"]: s for s in self.all()}
        if name not in known:
            return False, f"There is no skill {name!r}. There are: {', '.join(known) or 'none'}."
        return True, known[name]["text"]

    def zip(self):
        out = io.BytesIO()
        with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as z:
            for s in self.all():
                z.write(os.path.join(self.folder, s["id"], "SKILL.md"), f"skills/{s['id']}/SKILL.md")
        return out.getvalue()


# ── Other AI programs ────────────────────────────────────────────────────────
def launcher():
    """The file that steps/87-install-mcp.sh wrote for other programs, and the settings in it. They
    count, not .env: a change there works only after the step has run again."""
    for folder in (os.path.join(base.env("PREFIX", "/data/data/com.termux/files/usr"), "bin"), base.MCP_HOME):
        for name in ("pocket-mcp", "run-mcp-http.sh"):
            found = os.path.join(folder, name)
            try:
                with open(found, encoding="utf-8") as f:
                    values = dict(re.findall(r"^export ([A-Z_]+)='?([^'\n]*)'?$", f.read(20_000), re.M))
            except OSError:
                continue
            return found, values
    return None, {}


def http_settings():
    try:
        with open(os.path.join(base.MCP_HOME, "run-mcp-http.sh"), encoding="utf-8") as f:
            return dict(re.findall(r"^export ([A-Z_]+)='?([^'\n]*)'?$", f.read(20_000), re.M))
    except OSError:
        return {}


STEP = "On the phone, in the pocket-homeserver folder: "


def connect():
    found, values = launcher()
    stdio, http = bool(found and found.endswith("pocket-mcp")), http_settings()
    missing = [STEP + "set ENABLE_MCP=true in .env.", "Then run: bash scripts/steps/87-install-mcp.sh"]
    ssh = 'Set up SSH to the phone first (docs/ANDROID.md). "phone" is its name in ~/.ssh/config on your computer.'
    config = '{\n  "mcpServers": {\n    "pocket": {\n      "command": "ssh",\n      "args": ["phone", "pocket-mcp"]\n    }\n  }\n}'
    address = f"https://{http.get('MCP_HTTP_HOST') or 'mcp'}.{http['DOMAIN']}/mcp" if http.get("DOMAIN") else None
    clients = [
        {"id": "claude-code", "name": "Claude Code", "steps": [ssh, "Run this on the computer with Claude Code."] if stdio else missing,
         "copy": "claude mcp add pocket -- ssh phone pocket-mcp" if stdio else None},
        {"id": "claude-desktop", "name": "Claude Desktop",
         "steps": [ssh, "Put this into claude_desktop_config.json (Settings, Developer, Edit Config), then start Claude Desktop again."] if stdio else missing,
         "copy": config if stdio else None},
        {"id": "claude-ai", "name": "claude.ai", "copy": address,
         "steps": ["Add a connector with this address.", "It also asks for the sign-in of Cloudflare Access and for the key in secrets/mcp-bearer.cred. docs/MCP.md describes both."]
         if address else [STEP + "set MCP_TRANSPORT=both in .env and run bash scripts/steps/87-install-mcp.sh.",
                          "It needs a public address with Cloudflare Access in front. docs/MCP.md describes it."]},
        {"id": "other", "name": "Another program", "steps": [ssh, "Any program that speaks MCP over stdio can start this command."] if stdio else missing,
         "copy": "ssh phone pocket-mcp" if stdio else None},
    ]
    if not found:
        may = "Other AI programs can't connect: the MCP server is not set up for them."
    elif values.get("MCP_ALLOW_DANGER") == "true":
        may = "Other AI programs can look, change things and even start an emergency stop (MCP_ALLOW_DANGER=true)."
    elif values.get("MCP_ALLOW_OPERATE") == "true":
        may = "Other AI programs can look, restart services, make backups and update apps (MCP_ALLOW_OPERATE=true)."
    else:
        may = "Other AI programs can only look."
    return {"clients": clients, "may": may}


def connect_test():
    began, (found, values) = time.monotonic(), launcher()

    def answer(ok, tools=(), error=None, todo=None):
        return {"ok": ok, "ms": int((time.monotonic() - began) * 1000), "tools": list(tools), "error": error, "todo": todo}
    if not found:
        return answer(False, error="The MCP server is not set up for other programs.", todo="Set ENABLE_MCP=true in .env and run bash scripts/steps/87-install-mcp.sh.")
    if not found.endswith("pocket-mcp"):
        return answer(False, error="Only the address for claude.ai is set up, and that can't be tried from the phone.", todo="Set MCP_TRANSPORT=both in .env to use it over SSH too.")
    try:
        server = mcp_client.Server(["bash", found], {k: v for k, v in os.environ.items() if not k.startswith(("MCP_", "ENABLE_"))})
        server.close()
    except base.Problem as e:
        return answer(False, error=e.text, todo="Run bash scripts/steps/87-install-mcp.sh again.")
    except (RuntimeError, TimeoutError, OSError):
        return answer(False, error="The MCP server did not start in time.", todo="Try again. If it stays like this, run bash scripts/steps/87-install-mcp.sh again.")
    rows = []
    for t in server.tools:
        known = rules.TOOLS.get(t["name"])
        name = (t.get("annotations") or {}).get("title") or t["name"].removeprefix("pocket_").replace("_", " ").capitalize()
        rows.append({"name": t["name"], "title": known.title if known else name, "level": known.level if known else "never"})
    return answer(True, rows)
