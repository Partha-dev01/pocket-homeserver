"""Settings, private files and small helpers of the assistant."""
import json
import os
import re
import sys
import threading
import time


def env(name, default=""):
    value = os.environ.get(name, "").strip()
    return value or default


HOME = os.path.expanduser("~")
ROOT = env("POCKET_ROOT") or os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
DATA = env("DATA_DIR")
STATE = env("POCKET_STATE_DIR") or os.path.join(DATA, "state")
LOGS = env("POCKET_LOG_DIR") or os.path.join(DATA, "logs")
# On internal storage: a memory card has no file permissions.
FOLDER = env("ASSISTANT_HOME") or os.path.join(HOME, ".pocket", "assistant")
PORT = int(env("ASSISTANT_PORT", "9140"))
MCP_HOME = os.path.join(HOME, "pocket-mcp")
# The MCP server's own Python if there is one: it can have the SDK. Without it the server needs only the standard library, so ours will do.
# Looked for at each start of the server, because the owner may delete that folder, or install into it, while we run.
_VENV = os.path.join(MCP_HOME, ".venv", "bin", "python")


def mcp_python():
    return env("ASSISTANT_MCP_PYTHON") or (_VENV if os.access(_VENV, os.X_OK) else sys.executable)


MCP_SERVER = env("ASSISTANT_MCP_SERVER") or os.path.join(ROOT, "scripts", "mcp", "pocket-mcp.py")
HEALTH = env("POCKET_HEALTH_FILE") or os.path.join(HOME, ".pocket", "health", "health.json")
AUDIT = os.path.join(LOGS, "admin-audit.log")


class Problem(Exception):
    """Something the owner should read: what happened, and what to do."""
    def __init__(self, code, text, todo=None, status=400):
        super().__init__(text)
        self.code, self.text, self.todo, self.status = code, text, todo, status


# ── Secrets never leave ──────────────────────────────────────────────────────
_secrets, _short = set(), {}
PLAIN_WORD = re.compile(r"[A-Z]?[a-z]*(?:[-_.][a-z]+)*|[A-Z]+|[0-9]+")
AS_KEY = r"(\bbearer\s{1,4}|\bauthorization\W{1,5}|\bapi[ _-]?key\W{1,5}|\bkey\W{1,5}(?:is\W{1,4})?)"


def hide(value, beside=""):
    """From now on, clean() removes this value from everything that goes out. One shorter than 12 characters, as programs at home
    have it, is looked for as a whole word. If it is an ordinary word or number, such as "ollama", or stands in the model's name or
    address (`beside`), then only where it stands as a key, as in "Bearer ollama"."""
    if not value:
        return
    if len(value) >= 12:
        _secrets.add(value)
        return
    word = re.escape(value) + r"(?![\w-])"
    ordinary = len(value) < 6 or PLAIN_WORD.fullmatch(value) or value.lower() in (beside or "").lower()
    _short[value] = re.compile("(?i:" + AS_KEY + ")" + word if ordinary else r"()(?<![\w-])" + word)


def clean(text):
    for value in _secrets:
        if value in text:
            text = text.replace(value, "<hidden>")
    for value, where in list(_short.items()):
        if value in text:
            text = where.sub(lambda m: m[1] + "<hidden>", text)
    return text


class Pieces:
    """Text that comes in pieces, as a model writes it. What could be the beginning of a secret waits for its end, so that a key which comes
    in five pieces is masked as well."""
    def __init__(self, on_text):
        self.on_text, self.rest = on_text, ""

    def add(self, piece):
        text, wait = self.rest + piece, 0
        for value in _secrets:                  # a whole one first: its last letters can be its first ones too
            text = text.replace(value, "<hidden>")
        for value in (*_secrets, *_short):
            # A short one waits also when it is complete: only what follows says whether it is a word of its own.
            for n in range(min(len(text), len(value) - (value in _secrets)), wait, -1):
                if text.endswith(value[:n]):
                    wait = n
                    break
        self.rest = text[len(text) - wait:]
        if len(text) > wait:
            self.on_text(clean(text[:len(text) - wait]))

    def end(self):
        if self.rest:
            self.on_text(clean(self.rest))
            self.rest = ""


def clean_all(value):
    if isinstance(value, str):
        return clean(value)
    if isinstance(value, dict):
        return {k: clean_all(v) for k, v in value.items()}
    if isinstance(value, list):
        return [clean_all(v) for v in value]
    return value


def log(text):
    print(time.strftime("[%Y-%m-%dT%H:%M:%SZ] ", time.gmtime()) + clean(str(text)), flush=True)


# ── Files ────────────────────────────────────────────────────────────────────
def path(*parts):
    return os.path.join(FOLDER, *parts)


def write_private(name, text):
    """0600 from the first byte on, and never half written."""
    target = path(name)
    os.makedirs(os.path.dirname(target), mode=0o700, exist_ok=True)
    tmp = f"{target}.{os.getpid()}.{threading.get_ident()}.tmp"
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(text)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, target)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def read_text(name, default=""):
    try:
        with open(path(name), encoding="utf-8") as f:
            return f.read()
    except OSError:
        return default


def save(name, value):
    write_private(name, json.dumps(clean_all(value), ensure_ascii=False))


def scrub(value):
    """A new key: somebody may have pasted it into a chat or a job before it was one. Those files are in the backup."""
    old, short = json.dumps(value)[1:-1].encode(), len(value) < 12
    for folder, _, names in os.walk(FOLDER):
        for name in names:
            if name.endswith(".json"):
                try:
                    with open(os.path.join(folder, name), "rb") as f:
                        text = f.read()
                    new = clean(text.decode("utf-8")) if short else text.replace(old, b"<hidden>").decode("utf-8")
                    if old in text and new != text.decode("utf-8"):
                        write_private(os.path.relpath(os.path.join(folder, name), FOLDER), new)
                except (OSError, UnicodeDecodeError):
                    continue


def load(name, default):
    try:
        value = json.loads(read_text(name))
    except ValueError:
        return default
    return value if isinstance(value, type(default)) else default


def read_state(name):
    """A small file of the stack's state folder; None if it isn't there."""
    try:
        with open(os.path.join(STATE, name), encoding="utf-8", errors="replace") as f:
            return f.read().strip()
    except FileNotFoundError:
        return None


def new_id(kind):
    return f"{kind}-{time.strftime('%Y%m%d-%H%M%S')}-{os.urandom(2).hex()}"


ID = re.compile(r"[cr]-[0-9]{8}-[0-9]{6}-[0-9a-f]{4}|[a-z][a-z0-9-]{0,40}")


def one_line(text, most=300):
    text = " ".join(str(text or "").split())
    text = "".join(c for c in text if c.isprintable())
    return text if len(text) <= most else text[:most - 1].rstrip() + "…"


def audit(who, action, **more):
    """The panel's audit log. False if the line could not be written: then nothing is changed."""
    line = clean_all({"ts": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()), "user": f"assistant, {who}",
                      "source": "assistant", "action": action, **more})
    try:
        with open(AUDIT, "a", encoding="utf-8") as f:
            f.write(json.dumps(line, ensure_ascii=False) + "\n")
        return True
    except OSError:
        return False
