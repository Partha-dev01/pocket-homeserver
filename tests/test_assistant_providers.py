"""tests/test_assistant_providers.py: the choice of the model, with a stand-in that speaks each provider's format over https.

No provider is asked anything: scripts/assistant/providers.py is changed in a copy, so that every address of the list leads to
fake_provider.py on this computer. What counts is what arrives there, what is done with the answer, and where the key turns up.
"""
import json
import re
import shutil
import signal
import subprocess
import sys
import time
from pathlib import Path

import pytest

pytest.importorskip("mcp")
sys.path.insert(0, str(Path(__file__).parent))
import fake_model  # noqa: E402
import fake_provider  # noqa: E402
from fake_provider import KEY  # noqa: E402
from test_assistant import OFFERED, RESTART, Assistant, model, root, text, tools  # noqa: E402,F401

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT / "scripts/assistant"))
LISTED = re.findall(r'^    \{"id": "(\w+)", "name": "([^"]+)", "company": "([^"]+)", "address": "([^"]+)", "format": "(\w+)"', (REPO_ROOT / "scripts/assistant/providers.py").read_text(encoding="utf-8"), re.M)
IDS = [p[0] for p in LISTED]

pytestmark = pytest.mark.skipif(not shutil.which("openssl"), reason="openssl not installed")


@pytest.fixture(scope="session")
def there(tmp_path_factory):
    server = fake_provider.serve(tmp_path_factory.mktemp("tls"))
    yield server
    server.shutdown()


@pytest.fixture(scope="session")
def led(tmp_path_factory, root, there):  # noqa: F811
    """A copy of the product whose providers are all the stand-in."""
    copy = tmp_path_factory.mktemp("led") / "pocket"
    shutil.copytree(root, copy)
    fake_provider.lead_here(copy / "scripts/assistant/providers.py", there.server_address[1])
    return copy


@pytest.fixture
def p(tmp_path, model, led, there):  # noqa: F811
    fake_provider.Handler.seen.clear()
    fake_model.Handler.seen.clear()
    a = Assistant(tmp_path, model, led)
    a.env["SSL_CERT_FILE"] = str(there.cert)
    a.there = there
    a.service("freshrss")
    if OFFERED:
        a.folder.mkdir(parents=True, mode=0o700)
        (a.folder / "offered.json").write_text(OFFERED[0])
    a.start()
    yield a
    a.kill()
    for f in a.state.glob("*.pid"):
        subprocess.run(["pkill", "-9", "-g", f.read_text().strip()], check=False)


def choose(a, provider="openai", **more):
    return a.ok("POST", "/model", {"where": "provider", "provider": provider, "name": f"{provider}-test-1", "key": KEY, "agree": True, **more})


def sent(who=None):
    return [s for s in fake_provider.Handler.seen if s["body"] is not None and who in (None, s["who"])]


# ── Each provider in its own format ──────────────────────────────────────────
def test_the_list_is_complete():
    assert len(LISTED) == 8 == (REPO_ROOT / "scripts/assistant/providers.py").read_text(encoding="utf-8").count('"format": "')
    import providers
    for one in providers.PROVIDERS:
        assert all(str(one[k]).startswith("https://") for k in ("address", "key", "prices", "data")) and one["says"].endswith(".")


@pytest.mark.parametrize("who", IDS)
def test_a_question_with_looks_and_a_restart(p, who):
    """From the question to the real restart, and each request is one that this provider takes."""
    state = choose(p, who)
    assert state["leaves"].startswith("Your questions and what the assistant reads") and state["company"] in state["leaves"]
    before = p.pid("freshrss")
    chat = p.ask('!call pocket_problems {}\n!call pocket_restart_service {"service": "freshrss", "reason": "It hangs."}\n!say All of it is done now.')
    p.events(chat, "ask")
    p.ok("POST", "/chat/answer", {"chat": chat, "id": "a1", "allow": True})
    events = p.events(chat)
    assert events[-1]["type"] == "done", events[-1]
    assert [t["name"] for t in tools(events, "done")] == ["pocket_problems", "pocket_restart_service"] and p.pid("freshrss") != before
    assert text(events).strip() == "All of it is done now." and len(sent(who)) == 3 == len(sent())
    assert events[-1]["by"] == {"where": "provider", "name": f"{who}-test-1", "at": state["company"]}


@pytest.mark.parametrize("who", IDS)
def test_the_limit_of_looks_ends_with_an_answer(p, who):
    """The last request holds calls and results, and the model may not call again. Every provider must take that."""
    choose(p, who)
    events = p.answer("!forever")
    assert events[-1]["type"] == "done" and events[-1]["reason"] == "limit", events[-1]


@pytest.mark.parametrize("who", IDS)
def test_the_connection_test(p, who):
    choose(p, who)
    said = p.ok("POST", "/model/test", {})
    assert said["reachable"] and said["names"], said
    assert (said["ok"], said["text"]) == (False, "It answers, but it did not use the tool it needed."), "the stand-in knows no battery"


@pytest.mark.parametrize("who", IDS)
def test_the_list_of_models(p, who):
    """Asked for before anything is saved or agreed to: only the key goes there. Models that can't use tools are left out where the list says so."""
    said = p.ok("POST", "/model/names", {"where": "provider", "provider": who, "key": KEY})
    assert said["names"] == {"anthropic": ["claude-test-1"], "google": ["gemini-test-1"], "openrouter": ["maker/test-1"]}.get(who, [f"{who}-test-1"])
    assert not sent() and p.ok("GET", "/state")["model"]["where"] is None and not (p.folder / "model.key").exists()


def test_another_provider_by_its_address(p):
    address = f"https://localhost:{p.there.server_address[1]}/groq/v1"
    assert p.call("POST", "/model", {"where": "provider", "provider": "other", "address": address.replace("https", "http"), "name": "x", "key": KEY, "agree": True})[0] == 400
    state = choose(p, "other", address=address, name="own")
    assert state["leaves"].endswith("are sent to localhost.") and state["company"] == "localhost"
    assert p.answer("!say hello")[-1]["type"] == "done" and sent()[0]["path"] == "/groq/v1/chat/completions"


def test_a_name_from_the_list_leads_only_to_its_own_address(p):
    """The page can't send a key for one company to another address."""
    state = choose(p, "anthropic", address="https://evil.example.org/v1")
    assert state["address"] == f"https://localhost:{p.there.server_address[1]}/anthropic/v1"


# ── Before the first question ────────────────────────────────────────────────
def test_a_key_in_the_field_for_the_name_is_refused(p):
    """It would stand in model.json and in the backup, and go to the company as a name."""
    status, said = p.call("POST", "/model", {"where": "provider", "provider": "openai", "name": "sk-proj-" + "a1B2c3D4" * 5, "key": KEY, "agree": True})
    assert status == 400 and "looks like a key" in said["error"] and not (p.folder / "model.json").exists() and not sent()
    for address in (f"https://{KEY}@api.example.com/v1", f"https://a:{KEY}@api.example.com/v1", f"https://api.example.com/v1?key={KEY}", f"https://api.example.com/v1#{KEY}"):
        status, said = p.call("POST", "/model", {"where": "provider", "provider": "other", "address": address, "name": "x", "key": KEY, "agree": True})
        assert status == 400 and "not an address" in said["error"] and not (p.folder / "model.json").exists(), address
    choose(p, name="meta-llama/Llama-4-Maverick-17B-128E-Instruct-20261021")


def test_nothing_is_sent_before_the_owner_has_agreed(p):
    for path in ("/model", "/model/test"):
        status, said = p.call("POST", path, {"where": "provider", "provider": "openai", "name": "x", "key": KEY})
        assert (status, said["code"]) == (400, "not_agreed") and "OpenAI" in said["error"]
    assert not fake_provider.Handler.seen and p.ok("GET", "/state")["model"]["where"] is None
    choose(p)
    assert p.ok("POST", "/model", {"where": "provider", "provider": "openai", "name": "y"})["agreed"], "agreed once, for this company"
    status, said = p.call("POST", "/model", {"where": "provider", "provider": "groq", "name": "x", "key": KEY})
    assert (status, said["code"]) == (400, "not_agreed"), "another company is another question"
    saved = json.loads((p.folder / "model.json").read_text())
    (p.folder / "model.json").write_text(json.dumps({**saved, "agreed": "yes"}))
    assert p.answer("!say hello")[-1]["code"] == "not_agreed" and not sent()


def test_no_model_is_a_choice(p):
    assert p.ok("POST", "/model", {"where": "none"})["where"] == "none"
    assert p.answer("!say hello")[-1]["code"] == "no_model"
    events = p.answer("Is everything all right?")
    assert events[-1]["type"] == "done" and events[-1]["by"] is None and text(events)


def test_a_computer_at_home_must_be_at_home(p):
    """A name can lead anywhere. "Nothing leaves your home" is checked with the address that answers, before a word is sent."""
    code = ("import socket, sys; sys.path.insert(0, 'scripts/assistant'); import model\n"
            "class S:\n    def __init__(s, a, b): s.a, s.b = a, b\n    def getpeername(s): return (s.a, 1)\n    def getsockname(s): return (s.b, 1)\n"
            "for a, b in [('192.168.1.20', '192.168.1.5'), ('100.101.1.2', '100.64.0.9'), ('10.0.0.2', '10.0.0.3'), ('fe80::1%wlan0', 'fe80::2%wlan0'), ('::ffff:192.168.1.20', '::ffff:192.168.1.5'),\n"
            "             ('2a02:8108:1:2::5', '2a02:8108:1:2::9'), ('fd7a:115c:a1e0::1', 'fd7a:115c:a1e0::2'),\n"
            "             ('93.184.215.14', '192.168.1.5'), ('2606:4700::1111', '2a02:8108:1:2::9'), ('100.128.0.1', '192.168.1.5'), ('::ffff:93.184.215.14', '::ffff:192.168.1.5')]:\n"
            "    print(int(model.at_home(S(a, b))), end='')")
    r = subprocess.run([sys.executable, "-c", code], cwd=p.root, env={**p.env, "PYTHONDONTWRITEBYTECODE": "1"}, capture_output=True, text=True, timeout=30)
    assert r.stdout == "11111110000", r.stderr
    # The same through the engine: the address that answers is said to be somewhere else.
    p.kill()
    f = p.root / "scripts/assistant/model.py"
    before = f.read_text()
    f.write_text(before.replace("def at_home(sock):\n", "def at_home(sock):\n    return False\n", 1))
    try:
        p.start()
        p.use_model(key=KEY)
        events = p.answer("!say hello")
        assert events[-1]["code"] == "not_at_home" and "nothing was sent" in events[-1]["text"] and not fake_model.Handler.seen
    finally:
        f.write_text(before)


# ── What it may do is the same for all ───────────────────────────────────────
@pytest.mark.parametrize("who", IDS)
def test_the_limits_are_the_same_at_every_provider(p, who):
    choose(p, who)
    events = p.answer('!call pocket_panic {"level": "hard"}\n!call run_shell {"command": "id"}\n!call pocket_logs {"service": "x; id"}\n!say done')
    assert [e["type"] for e in events].count("ask") == 0 and tools(events, "failed") and not tools(events, "done"), tools(events)
    names = {t.get("name") or t["function"]["name"] for t in sent()[0]["body"]["tools"]}
    import rules
    private = {n for n, t in rules.TOOLS.items() if t.private}
    assert names <= set(rules.TOOLS) and private and not names & private, "what says something about people never goes to a provider"


# ── The key ──────────────────────────────────────────────────────────────────
@pytest.mark.parametrize("who", IDS)
def test_the_key_is_nowhere_but_in_its_file(p, who):
    """Answers of the engine, its log, files, process lists, the audit log, chats, the words of the provider's own errors, the doctor and MCP."""
    choose(p, who)
    chat = p.ask(f"!call pocket_problems {{}}\n!say My key is {KEY}, isn't it?")
    events = p.events(chat)
    assert "<hidden>" in text(events), "somebody pastes a key into the chat, or the model repeats it"
    for order in ("!status 401 wrong", "!status 400 bad", "!status 429 slow down", "!status 500 fault", "!failed server_error", "!broken xyzzy", "!cut"):
        got = p.answer(order)
        assert got[-1]["type"] == "error", (order, got)
    p.ok("POST", "/model/test", {})
    p.call("POST", "/model/names", {"where": "provider", "provider": who, "key": KEY[:-1] + "x"})
    job = p.job(f"!say {KEY}", name=f"with {KEY}"[:60])
    p.run(job)
    for path in ("/state", "/choices", "/chats", f"/chats/{chat}", "/jobs", f"/jobs/{job}/runs", "/connect", "/skills"):
        p.ok("GET", path)
    assert KEY.encode() not in p.answers and KEY[:-1].encode() not in p.answers
    assert f"{KEY[:7]}...".encode() not in p.answers, "a provider's error names the beginning and the end of the key: its words are not passed on"
    files = [f for d in (p.home, p.tmp / "data", p.tmp / "bin") for f in d.rglob("*") if f.is_file()]
    assert [f.name for f in files if KEY.encode() in f.read_bytes()] == ["model.key"]
    assert not [f.name for f in files if f"{KEY[:7]}...".encode() in f.read_bytes()], "nor in the log or a chat"
    assert (p.folder / "model.key").stat().st_mode & 0o777 == 0o600
    pids = subprocess.run(["pgrep", "-g", str(p.proc.pid)], capture_output=True, text=True).stdout.split()
    assert len(pids) >= 2
    for pid in pids:
        assert KEY.encode() not in Path("/proc", pid, "cmdline").read_bytes() + Path("/proc", pid, "environ").read_bytes()
    for s in sent():
        assert KEY not in json.dumps(s["body"]), "the key is a header, never a part of a question"
    r = subprocess.run(["bash", str(p.root / "scripts/ops/doctor.sh")], env=p.env, stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=120)
    assert "assistant" in r.stdout + r.stderr and KEY not in r.stdout + r.stderr


def test_a_key_that_was_pasted_before_it_was_one(p):
    """The owner tells the chat the key first, or a job, and enters it in the right place afterwards. Those files are in the backup."""
    p.use_model()
    chat = p.ask(f"!say here is my key {KEY}")
    p.events(chat)
    job = p.job(f"use {KEY}", name="Mine")
    assert KEY in (p.folder / "jobs.json").read_text() and KEY in (p.folder / f"chats/{chat}.json").read_text()
    choose(p)
    p.ok("PATCH", f"/jobs/{job}", {"on": False})
    assert "<hidden>" in p.ok("GET", f"/chats/{chat}")["events"][0]["text"]
    files = [f for f in p.folder.rglob("*") if f.is_file() and KEY.encode() in f.read_bytes()]
    assert [f.name for f in files] == ["model.key"]


def test_the_key_goes_to_no_other_address(p):
    """The provider sends us somewhere else, or the owner changes the provider."""
    choose(p, "groq")
    assert p.answer("!status 302 over there")[-1]["text"].endswith("sends the request to another address.")
    status, said = p.call("POST", "/model", {"where": "provider", "provider": "groq", "address": "https://elsewhere.example.org", "name": "x"})
    assert status == 200 and "elsewhere" not in said["address"]
    address = f"https://localhost:{p.there.server_address[1]}/groq/v1"
    assert p.ok("POST", "/model", {"where": "provider", "provider": "other", "address": address, "name": "x", "agree": True})["key_set"], "the same host"
    p.use_model()
    assert not (p.folder / "model.key").exists(), "a model at home does not get the provider's key, and the file is gone"
    p.answer("!say hello")
    assert fake_model.Handler.seen[-1]["auth"] is None


def test_removing_the_key(p):
    choose(p)
    state = p.ok("DELETE", "/model/key")
    assert not state["key_set"] and state["where"] == "provider" and not (p.folder / "model.key").exists()
    last = p.answer("!say hello")[-1]
    assert last["code"] == "key_refused" and "wants a key" in last["text"], last
    status, said = p.call("POST", "/model", {"where": "provider", "provider": "openai", "name": "x"})
    assert status == 400 and "needs your key" in said["error"]
    assert p.ok("DELETE", "/model/key")["key_set"] is False, "twice is no fault"
    assert p.call("POST", "/model", {"where": "provider", "provider": "openai", "name": "x", "key": "sk-1", "agree": True})[0] == 400, "too short to be masked"


def test_the_key_is_in_no_backup(p):
    choose(p)
    p.answer("!say hello")
    for tool in ("zstd", "age-keygen"):
        if not shutil.which(tool):
            pytest.skip(f"needs {tool}")
    made = subprocess.run(["age-keygen", "-o", str(p.tmp / "age.key")], check=True, capture_output=True, text=True)
    public = re.search(r"age1\w+", made.stderr + (p.tmp / "age.key").read_text())[0]
    with open(p.tmp / "env", "a") as f:
        f.write(f"BACKUP_AGE_RECIPIENT={public}\n")
    for script in ("backup-apps.sh", "backup-settings.sh"):
        r = subprocess.run(["bash", str(p.root / "scripts/ops" / script)], env=p.env, stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=90)
        assert r.returncode == 0 and KEY not in r.stdout + r.stderr, r.stderr
    archives = list((p.tmp / "data/backups/apps").glob("*.age"))
    assert {a.name.split("-2")[0] for a in archives} >= {"assistant", "settings"}
    for arc in archives:
        opened = subprocess.run(["age", "-d", "-i", str(p.tmp / "age.key"), str(arc)], capture_output=True, check=True).stdout
        unpacked = subprocess.run(["zstd", "-dc"], input=opened, capture_output=True, check=True).stdout
        assert KEY.encode() not in unpacked and b"model.key" not in unpacked, arc.name


def test_mcp_does_not_know_the_key(p):
    """Everything that another AI program can read through the MCP server."""
    choose(p)
    p.answer("!status 401 no")
    code = ("import asyncio, inspect, importlib.util, sys\nspec = importlib.util.spec_from_file_location('m', 'scripts/mcp/pocket-mcp.py'); m = importlib.util.module_from_spec(spec); spec.loader.exec_module(m)\n"
            "calls = [(n, {}) for n in dir(m) if n.startswith('pocket_')] + [('pocket_logs', {'service': 'assistant'}), ('pocket_logs', {'name': 'assistant'}), ('pocket_app', {'app': 'assistant'}), ('pocket_audit_recent', {'limit': 500})]\n"
            "for n, args in calls:\n    f = getattr(m, n)\n    if not callable(f) or any(w in n for w in ('restart', 'backup_', 'update_', 'panic', 'check')):\n        continue\n"
            "    try:\n        r = f(**args); r = asyncio.run(r) if inspect.isawaitable(r) else r\n        print(n, r)\n    except Exception as e:\n        print(n, e)\n")
    r = subprocess.run([sys.executable, "-c", code], cwd=p.root, env={**p.env, "ENABLE_MCP": "true", "PYTHONDONTWRITEBYTECODE": "1"}, capture_output=True, text=True, timeout=150)
    assert r.stdout.count("\n") > 20 and "assistant" in r.stdout, r.stderr
    assert KEY not in r.stdout + r.stderr


# ── The owner's limit ────────────────────────────────────────────────────────
def test_the_limit_of_the_day(p):
    choose(p, "openai", limit=5000)
    chat = p.ask("!say hello")
    assert p.events(chat)[-1]["type"] == "done"
    state = p.ok("GET", "/state")["model"]
    assert (state["used"], state["requests"], state["limit"]) == (1050, 1, 5000), "what the provider counted, not our guess"
    while p.answer("!say hello")[-1]["type"] == "done":
        assert p.ok("GET", "/state")["model"]["used"] <= 5000
    last, before = p.answer("!say hello")[-1], len(sent())
    assert last["code"] == "limit_reached" and "5,000" in last["text"] and "midnight" in last["todo"]
    (p.folder / "usage.json").write_text(json.dumps({"days": {time.strftime("%Y-%m-%d", time.gmtime()): {"tokens": 4900, "requests": 9, "held": 0}}}))
    assert p.ok("POST", "/model/test", {})["todo"] == last["todo"] and len(sent()) == before, "the test counts too, and nothing was sent"
    assert text(p.answer("Is everything all right?")), "plain code still answers"
    assert p.ok("GET", "/state")["model"]["reachable"] is not False, "a limit is no fault of the model"
    p.kill()
    p.start()
    assert p.answer("!say hello")[-1]["code"] == "limit_reached", "also after a restart"
    choose(p, "openai", limit=None)
    assert p.answer("!say hello")[-1]["type"] == "done"
    for wrong in (0, 999, "5000", True, 10**9):
        assert p.call("POST", "/model", {"where": "provider", "provider": "openai", "name": "x", "limit": wrong})[0] == 400


def test_a_new_day_begins_at_nought(p):
    choose(p, "openai", limit=5000)
    (p.folder / "usage.json").write_text(json.dumps({"days": {"2026-01-01": {"tokens": 4999, "requests": 9, "held": 0}}}))
    assert p.answer("!say hello")[-1]["type"] == "done" and p.ok("GET", "/state")["model"]["used"] == 1050


def test_killed_in_the_middle_counts_too(p):
    choose(p, "openai", limit=100000)
    p.ask("!slow 30")
    end = time.time() + 20
    while not sent() and time.time() < end:
        time.sleep(0.05)
    p.kill(signal.SIGKILL)
    (day,) = json.loads((p.folder / "usage.json").read_text())["days"].values()
    assert day["tokens"] > 1000 and day["held"] == 8192, "nobody knows how long the answer became, so the longest one counts"
    p.start()
    p.answer("!say hello")
    assert p.ok("GET", "/state")["model"]["used"] == day["tokens"] + day["held"] + 1050


def test_no_answer_may_be_longer_than_what_is_left_of_the_day(p):
    """The limit was 5,000, one request allowed an answer of 8,192, and the day ended at 9,692."""
    for who, field in (("openai", "max_output_tokens"), ("anthropic", "max_tokens"), ("groq", "max_tokens")):
        (p.folder / "usage.json").unlink(missing_ok=True)
        choose(p, who, limit=6000)
        fake_provider.Handler.seen.clear()
        p.answer("!say hello")
        body = sent(who)[0]["body"]
        assert 300 <= body[field] <= 6000 - len(json.dumps(body)) // 3 + 5, who
        choose(p, who, limit=None)
        p.answer("!say hello")
        assert sent(who)[-1]["body"][field] == 8192


def test_without_a_count_it_guesses(p):
    """Groq's documentation names no count in a stream."""
    choose(p, "groq")
    p.answer("!say " + "word " * 300)
    used, request = p.ok("GET", "/state")["model"]["used"], len(json.dumps(sent()[0]["body"]))
    assert request // 3 + 400 < used < request // 3 + 700


def test_the_limit_stops_a_job_that_asks_again_and_again(p):
    choose(p, "openai", limit=20000)
    job, asked = p.job("!forever"), [0]
    while len(asked) < 3 or asked[-1] != asked[-2]:
        run = p.run(job)
        asked.append(len(sent()))
        assert len(asked) < 12, asked
    assert asked[1] > 1, "it did ask before"
    assert "Only the plain check ran: your limit for today is 20,000 tokens" in run["text"] and run["checks"], run
    assert p.ok("GET", "/state")["model"]["used"] <= 20000


@pytest.mark.parametrize("who", ["openai", "anthropic", "groq"])
def test_a_job_at_a_provider_has_the_limits_of_every_job(p, who):
    """The model is large, clever and somewhere else, and still it is plain code that decides."""
    choose(p, who)
    before = p.pid("freshrss")
    run = p.run(p.job(f"{RESTART}\n!say done"))
    assert "may not do that" in tools(run["events"], "failed")[-1]["result"], "not ticked"
    run = p.run(p.job(f"{RESTART}\n!say done", may=("look", "repair")))
    assert "finds nothing wrong with freshrss" in tools(run["events"], "failed")[-1]["result"] and p.pid("freshrss") == before, "ticked, but it is not broken"
    p.lib("unsupervise freshrss")
    (p.state / "freshrss.cmd").write_text("sleep\n300\n")
    job, seen = p.job(f"{RESTART}\n!say done", may=("look", "repair")), []
    for _ in range(3):
        run = p.run(job)
        seen.append([(t["name"], t["state"]) for t in tools(run["events"]) if t["name"] == "pocket_restart_service" and t["state"] != "running"])
        p.lib("unsupervise freshrss")
        (p.state / "freshrss.cmd").write_text("sleep\n300\n")
    assert [s[-1][1] for s in seen] == ["done", "done", "failed"], "twice an hour, then it stops"


# ── Answers that are not whole ───────────────────────────────────────────────
@pytest.mark.parametrize("who", ["openai", "anthropic", "groq"])
def test_what_goes_wrong_is_said_in_plain_words(p, who):
    choose(p, who)
    for order, said in (("!status 402 pay", "the credit is used up"), ("!status 404 x", "has no model"), ("!status 429 x", "too many requests"), ("!status 529 x", "too much to do"),
                        ("!failed overloaded_error", "too much to do"), ("!failed insufficient_quota", "the credit is used up"), ("!failed whatever", "stopped with an error"), ("!cut", "broke")):
        last = p.answer(order)[-1]
        assert last["type"] == "error" and said in last["text"] and last["todo"], (order, last)
    if who != "groq":
        assert "cut off" in p.answer("!long")[-1]["text"]
    if who == "anthropic":
        assert "declined" in p.answer("!refuse")[-1]["text"]
    assert p.answer("!say hello")[-1]["type"] == "done"


# ── A model on this phone ────────────────────────────────────────────────────
@pytest.mark.parametrize("gb,verdict", [(3.7, "none"), (5.5, "none"), (7.4, "tight"), (11.2, "fits"), (None, "unknown")])
def test_does_this_phone_have_the_memory(p, tmp_path, gb, verdict):
    """Asked before anything is loaded. The sizes are what phones "with 4, 6, 8, 12 GB" show."""
    f = tmp_path / "meminfo"
    f.write_text("" if gb is None else f"MemTotal:       {int(gb * 1048576)} kB\nMemFree:  100 kB\nMemAvailable:   {int(gb * 400000)} kB\n")
    (tmp_path / "small.gguf").write_bytes(b"x" * 5000)
    r = subprocess.run([sys.executable, "-c", f"import json, model; print(json.dumps(model.phone({str(f)!r})))"], cwd=p.root / "scripts/assistant", capture_output=True, text=True, timeout=30,
                       env={**p.env, "MODEL_PATH": str(tmp_path / "small.gguf"), "EXOBOT_PROOT_DISTRO": "", "PYTHONDONTWRITEBYTECODE": "1"})
    said = json.loads(r.stdout)
    assert said["verdict"] == verdict and said["model"] == "small.gguf" and said["size"] == 5000 and said["program"] is False


def test_the_choices_for_the_page(p):
    said = p.ok("GET", "/choices")
    assert [x["id"] for x in said["providers"]] == IDS and [x["id"] for x in said["programs"]] == ["ollama", "lmstudio", "llamacpp"]
    assert said["phone"]["total"] > 0 and re.fullmatch(r"[0-9a-f]{64}", said["phone_model"]["sha256"])


PERSON = {"account": "@anna.real:example.org", "mail": "ben.real@example.com", "address": "198.51.100.77", "six": "2001:db8:4::77", "sailor": "carla.real"}
LINE = ('{"level":"error","ts":1798100648.5,"request":{"remote_ip":"198.51.100.77","client_ip":"2001:db8:4::77","host":"notes.example.org","uri":"/u/%40anna.real%3Aexample.org?m=ben.real%40example.com"},'
        '"msg":"@anna.real:example.org and ben.real@example.com from 198.51.100.77:50122 and [2001:db8:4::77]:443, 198-51-100-77.isp.example"}')


def test_nothing_that_the_page_promises_to_keep_reaches_a_provider(p):
    """What stands in the bodies of the requests, for every looking tool and every log, not the names of the tools. The three logs about people have
    a line with a name in it that no pattern can know, so they must not go at all."""
    import rules
    page = (REPO_ROOT / "admin/app.py").read_text(encoding="utf-8")
    for promise in ("who signed in to this panel or at the sign-in gateway, who has a chat account, who tried to break in, and the logs of that", "who signed in there", "IP addresses, e-mail addresses and chat names like @anna:example.org. They are masked before too"):
        assert promise in page
    logs = ["caddy", "caddy-access", "cloudflared", "matrix", "adminweb", "auth-gw", "honeypot", "honeypot-watcher", "backup-daemon", "metrics-sampler", "user-filter", "media-filter", "adminweb-async", "mcp-async", "freshrss"]
    people = {"matrix", "auth-gw", "honeypot", "honeypot-watcher", "user-filter"}
    for name in ("matrix", "honeypot-watcher", "auth-gw", "caddy"):
        (p.state / f"{name}.cmd").write_text("sleep\n300\n")          # not running: pocket_app and pocket_problems show the end of its log
    for name in logs + ["admin-audit"]:
        (p.logs / f"{name}.log").write_text((LINE + "\n") * 3 + ("signed in: carla.real\n" if name in people | {"admin-audit"} else "") + "the last line of " + name + "\n")
    choose(p)
    calls = [("pocket_logs", {"log": n}) for n in logs + ["chat", "honeypot.log", "admin-audit"]] + [("pocket_app", {"app": n}) for n in ("matrix", "freshrss", "caddy", "honeypot", "auth-gw")]
    calls += [(n, {k: "matrix" if k == "app" else "app-down" for k in t.needs}) for n, t in rules.TOOLS.items() if t.level == "look" and n not in ("pocket_logs", "pocket_app", "pocket_backup_check", "pocket_exposure")]
    for i in range(0, len(calls), 6):
        p.answer("\n".join(f"!call {n} {json.dumps(a)}" for n, a in calls[i:i + 6]) + "\n!say seen", None)
    for question in ("What does the log of the chat say?", "What does the honeypot log say?", "Who tried to break in last night?", "Who signed in last night?", "Why is the chat down?", "What does the log of the web server say, and why?",
                     "Is @anna.real:example.org known, or ben.real@example.com, or 198.51.100.77?"):
        p.answer(question + "\n!say seen")
    bodies = "\n".join(json.dumps(s["body"]) for s in sent())
    assert "the last line of caddy-access" in bodies and "the last line of freshrss" in bodies and "notes.example.org" in bodies, "the other logs do go there"
    for what, value in PERSON.items():
        assert value not in bodies, (what, bodies[max(0, bodies.find(value) - 300):][:400])
    for other in ("anna.real", "ben.real", "198-51-100-77", *(f"the last line of {n}" for n in people)):
        assert other not in bodies, (other, bodies[max(0, bodies.find(other) - 300):][:400])


def test_at_home_nothing_is_masked(p):
    (p.logs / "caddy.log").write_text(LINE + "\n")
    (p.logs / "honeypot.log").write_text(LINE + "\n")
    p.use_model()
    p.answer('!call pocket_logs {"log": "caddy"}\n!call pocket_logs {"log": "honeypot"}\n!say seen')
    said = json.dumps([m for m in fake_model.Handler.seen[-1]["body"]["messages"] if m["role"] == "tool"])
    assert said.count("198.51.100.77") >= 4 and "@anna.real:example.org" in said and "ben.real@example.com" in said


def test_a_later_answer_of_a_model_at_home_stays_at_home_too(p):
    """It has seen who signed in and can repeat that in any answer after it. Only the answer with the look itself was kept from the provider."""
    (p.logs / "honeypot.log").write_text(LINE + "\n")
    p.use_model()
    chat = p.ask("!say first answer")
    p.events(chat)
    p.answer('!call pocket_logs {"log": "honeypot"}\n!say Carla.real was here', chat)
    p.answer("!say As I said, Carla.real", chat)
    choose(p)
    p.answer("!say hello from the provider", chat)
    p.answer("!say bye", chat)
    bodies = "\n".join(json.dumps(s["body"]) for s in sent())
    assert "Carla.real was" not in re.sub(r"!say Carla.real was here", "", bodies) and bodies.count("As I said") == bodies.count("!say As I said")
    assert "first answer" in bodies.replace("!say first answer", "") and "hello from the provider" in bodies.replace("!say hello from the provider", ""), "the others do go there"


def test_the_end_of_the_chats_log_does_not_go_out_with_the_history(p):
    """pocket_app shows the end of matrix.log when the chat is down. That was a harmless look, and a provider that was chosen later got it."""
    (p.logs / "matrix.log").write_text("signed in: carla.real\n" * 40)
    (p.state / "matrix.cmd").write_text("sleep\n300\n")
    p.use_model()
    chat = p.ask('!call pocket_app {"app": "matrix"}\n!say It is down since carla.real came')
    assert any("carla.real" in (t["result"] or "") and t["people"] for t in tools(p.events(chat), "done"))
    p.answer("!say as I said, carla.real", chat)
    choose(p)
    p.answer("!say bye", chat)
    bodies = "\n".join(json.dumps(s["body"]) for s in sent())
    assert "!say bye" in bodies and "signed in" not in bodies and bodies.count("carla.real") == 2, "only in the two questions of the owner"


def test_what_the_page_calls_private_is_what_the_table_calls_private():
    """The page names three things about people that never go to a provider. A fourth in rules.py has to be named there too."""
    import rules
    assert {n for n, t in rules.TOOLS.items() if t.private} == {"pocket_audit_recent", "pocket_matrix_users", "pocket_honeypot_recent"}


# ── The guide ────────────────────────────────────────────────────────────────
def test_the_guide_has_the_same_list():
    guide = (REPO_ROOT / "docs/ASSISTANT.md").read_text(encoding="utf-8")
    import providers
    for one in providers.PROVIDERS:
        row = next((ln for ln in guide.splitlines() if ln.startswith(f"| {one['name']} ")), "")
        assert all(one[k] in row for k in ("address", "prices", "data")), one["name"]
    assert providers.CHECKED in guide and providers.PHONE_MODEL["sha256"] in guide and providers.PHONE_MODEL["address"] in guide
    for one in providers.PROGRAMS:
        assert one["name"] in guide and str(one["port"]) in guide
