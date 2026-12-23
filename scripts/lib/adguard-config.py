"""adguard-config.py — change the few lines of AdGuardHome.yaml that apps/adguard.sh owns.

AdGuard writes this file itself: rules, clients and settings from its pages are in it.
Only the standard library is on the phone, so this edits lines instead of parsing YAML. It
knows the layout AdGuard writes and stops at anything else, before it has changed a byte.

  adguard-config.py hash FILE USER                    the password hash of USER, or nothing
  adguard-config.py set FILE UI-PORT DNS-PORT USER    hash of USER on stdin; prints what it did
  adguard-config.py binds FILE                        "ADDRESS DNS-ADDRESSES DNS-PORT"
"""
import json
import os
import re
import sys


def unquote(s):
    s = s.strip()
    if s[:1] == '"':
        return json.loads(s)
    return s[1:-1].replace("''", "'") if s[:1] == "'" else s


def indent(line):
    return len(line) - len(line.lstrip(" "))


def content(line):
    return line.strip() and not line.lstrip().startswith("#")


class Config:
    def __init__(self, path):
        self.path = path
        with open(path, encoding="utf-8") as f:
            self.lines = f.read().split("\n")

    def find(self, *keys):
        """(line of the last key, first and one past the last line of what is under it)"""
        start, end, depth = 0, len(self.lines), 0
        at = None
        for key in keys:
            at = next((i for i in range(start, end) if indent(self.lines[i]) == depth
                       and re.match(r"%s:(\s|$)" % re.escape(key), self.lines[i].strip())), None)
            if at is None:
                return None
            start, stop = at + 1, at + 1
            for i in range(at + 1, end):
                if content(self.lines[i]):
                    # A list may stand as far left as its key.
                    if indent(self.lines[i]) < depth or (indent(self.lines[i]) == depth and not self.lines[i].lstrip().startswith("- ")):
                        break
                    stop = i + 1
            end = stop
            depth = next((indent(self.lines[i]) for i in range(start, end) if content(self.lines[i])), depth + 2)
        return at, start, end

    def value(self, *keys):
        found = self.find(*keys)
        return unquote(self.lines[found[0]].split(":", 1)[1]) if found else None

    def items(self, *keys):
        found = self.find(*keys)
        if not found:
            return None
        return [unquote(x.strip()[2:]) for x in self.lines[found[1]:found[2]] if x.strip().startswith("- ")]

    def set(self, value, *keys):
        found = self.find(*keys)
        if found:
            at = found[0]
            self.lines[at] = self.lines[at].split(":", 1)[0] + ": " + value
            return
        parent = self.find(*keys[:-1])
        if not parent:
            sys.exit("%s has no %s" % (self.path, ".".join(keys[:-1])))
        pad = " " * (indent(self.lines[parent[0]]) + 2)
        self.lines.insert(parent[0] + 1, pad + keys[-1] + ": " + value)

    def set_list(self, value, *keys):
        at, start, end = self.find(*keys)
        pad = " " * indent(self.lines[at])
        self.lines[at:end] = [pad + keys[-1] + ":", pad + "  - " + value]

    def users(self):
        """{name: (line of the password)}"""
        _, start, end = self.find("users")
        out, name = {}, None
        for i in range(start, end):
            m = re.match(r"\s*(- )?\s*(name|password):(.*)", self.lines[i])
            if m and m[2] == "name":
                name = unquote(m[3])
            elif m and name is not None:
                out[name] = i
        return out

    def save(self):
        tmp = self.path + ".tmp"
        with os.fdopen(os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), "w", encoding="utf-8") as f:
            f.write("\n".join(self.lines))
        os.replace(tmp, self.path)


def main(what, path, *args):
    c = Config(path)
    if not all(c.find(k) for k in ("http", "dns", "users")) or not c.find("dns", "bind_hosts") or c.value("http", "address") is None:
        sys.exit("%s does not look like a file that AdGuard has written" % path)
    if what == "hash":
        at = c.users().get(args[0])
        print("" if at is None else unquote(c.lines[at].split(":", 1)[1]))
    elif what == "binds":
        print(c.value("http", "address"), ",".join(c.items("dns", "bind_hosts") or ["none"]), c.value("dns", "port"))
    elif what == "set":
        ui, dns, user = args
        hashed, before = sys.stdin.read().strip(), list(c.lines)
        if c.value("http", "address") != "127.0.0.1:" + ui:
            c.set("127.0.0.1:" + ui, "http", "address")
        if not c.find("http", "doh"):
            c.lines.insert(c.find("http")[0] + 1, "  doh:")
        if c.value("http", "doh", "insecure_enabled") != "true":
            c.set("true", "http", "doh", "insecure_enabled")
        if c.items("dns", "bind_hosts") != ["127.0.0.1"]:
            c.set_list("127.0.0.1", "dns", "bind_hosts")
        if c.value("dns", "port") != dns:
            c.set(dns, "dns", "port")
        users, quoted = c.users(), "'" + hashed.replace("'", "''") + "'"
        if user in users:
            at = users[user]
            if unquote(c.lines[at].split(":", 1)[1]) != hashed:
                c.lines[at] = c.lines[at].split(":", 1)[0] + ": " + quoted
                print("the password of %s is the one from .env now" % user)
        else:
            at, _, end = c.find("users")
            c.lines[at] = "users:"
            c.lines[end:end] = ["  - name: '%s'" % user.replace("'", "''"), "    password: " + quoted]
            print("added the administrator %s%s" % (user, "; the others stay: " + ", ".join(users) if users else ""))
        if c.lines != before:
            c.save()


if __name__ == "__main__":
    main(*sys.argv[1:])
