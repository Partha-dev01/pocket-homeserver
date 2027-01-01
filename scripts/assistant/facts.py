"""Answers from plain code. A small model reads "9 hours" and writes "some days ago", or says that there
is a backup already when it was asked to make one. So what an owner asks about the state of the server
is answered here, from what the tools say, also without any model. A clear order goes straight to the
question for the owner, and what the assistant never does gets a fixed answer.

understand() is careful: a question counts as understood only if every word of it is known here.
"Does Navidrome work with my speaker?" is about Navidrome, but "speaker" is not known: then the
facts are said, and the model gets them and answers the rest. Without a model the answer names the
words that were not understood. An order with "not", "except", "if" or "tomorrow" is no order here.

English only. For a question in another language the facts of overview() are said, and the model says
them in that language. An order in another language is none: a small model guesses what is meant, and
asks for the wrong thing. So abroad() names the English sentence, and the owner decides.

A job is the same without an owner to ask: its ticks are the yes (duties()).
"""
import calendar
import json
import os
import re
import time

import base
import jobs
import model
import rules


def S(text):
    return frozenset(text.split())


# ── Words ────────────────────────────────────────────────────────────────────
# How owners call an app. A word that fits two apps counts only if exactly one of them is here.
CALLED = {
    "freshrss": "rss reader|feed reader|rss|feeds", "memos": "notes app|notes", "trilium": "notes app|notes|wiki", "vaultwarden": "password manager|password safe|passwords",
    "linkding": "bookmarks", "navidrome": "music player|music server|music", "radicale": "calendar|contacts", "vikunja": "to-do list|todo list|tasks",
    "filebrowser": "filebrowser", "syncthing": "file sync|sync", "kavita": "comics|e-books|ebooks|books", "audiobookshelf": "audiobooks|podcasts",
    "forgejo": "git server|git", "searxng": "search engine|web search", "adguard": "ad blocker", "gatus": "status page", "snappymail-fpm": "webmail|e-mail|email|mail", "maddy": "mail server|mail", "mail-drain": "mail pick-up",
    "wallabag": "read later", "matrix": "chat server|chat|matrix", "caddy": "web server|webserver|caddy", "cloudflared": "cloudflare tunnel|tunnel|cloudflared",
    "adminweb": "admin panel|control panel|panel|dashboard", "exobot": "on-device bot|chat bot|chatbot", "exobot-ui": "ai chat", "exobot-waker": "ai chat starter", "adminbot": "admin bot", "pingvin": "pingvin", "mcp": "mcp server",
    "auth-gw": "sign-in gateway|single sign-on", "backup-daemon": "backup service|scheduled backups",
    "freshrss-refresh": "feed refresh", "honeypot-watcher": "honeypot", "media-filter": "media filter", "user-filter": "user filter",
    "metrics-sampler": "history", "sticker-backend": "sticker picker", "sticker-importer": "sticker import", "assistant": "assistant", "tailscaled": "tailscale",
}
ALWAYS = S("matrix caddy cloudflared adminweb")
# The same in one form. After this only words, numbers and @app are left.
SAME = [(re.compile(a, re.I), b) for a, b in (
    ("[\u2018\u2019`\u00b4]", "'"), (r"\bcan'?t\b|\bcannot\b", "can not"), (r"\bwon'?t\b", "will not"), (r"n't\b", " not"),
    (r"\b(is|are|was|were|do|does|did|has|have|had|would|should|could)nt\b", r"\1 not"), (r"\b(how|what|where|who|when|that|there)s\b", r"\1 is"),
    (r"\b(what|who|how|when|where|that|there|it|everything|anything|something|nothing)'s\b", r"\1 is"), (r"'(?:s|re|ve|ll|d|m)\b", " "),
    (r"\b(?:sd|memory)[- ]?card\b", "card"), (r"\b(?:backed|backing|back)[- ]?ups?\b", "backup"),
    (r"\b(?:logged|signed)[- ]?into\b", "login"), (r"\b(?:logged|logging|signed|signing|sign)[- ]?(?:in|ins|on)\b|\blog[- ]?ins?\b", "login"), (r"\bpass[- ]?words\b", "passwords"),
    (r"\bup[- ]to[- ]date\b|\bout[- ]?of[- ]?date\b|\boutdated\b|\bnew(?:er)? versions?\b", "update"), (r"\b(?:updat|upgrad)(?:e|es|ed|ing|able)\b", "update"),
    (r"\b(home|music) assistant\b", r"\1assistant"), (r"\bal+[- ]?right\b|\ball good\b|\bin order\b", "fine"))]
FILL = S("""a an the my our your this that these those it its i me we us you there here one ones is are was were be been am do does did has have had
 can could will would should shall may might must of for on in at to from by with about and or so just please thanks thank hello hi hey tell show give let know see look check
 say now currently right today still any some all every each much many server phone home pocket homeserver pocket-homeserver system machine device what which when how
 sure really exactly present moment then also thing things stuff""")
WORDS = {
    "backup": S("backup last latest newest recent most made make done taken ran run old age list exist exists existing created time long ago everything data big large size"),
    "working": S("backup running finished done still already yet progress background anything something"),
    "changes": S("change changed changes done repair repaired restart restarted yesterday last night week lately recently update backup app apps service services"),
    "missing": S("backup no without not missing lack lacks lacking never none nothing anything something everything app apps data yet ever made make has why"),
    "proof": S("backup backups last latest newest ok okay fine good work works working valid intact damaged broken usable readable read back prove test tested verify verified really restored wrong problem problems anything something"),
    "updates": S("update new available app apps need needs needed install installed pending ready out waiting everything dangerous safe risky risk harmful"),
    "slow": S("slow slowly sluggish why very as take takes long load loading loads open opening page pages everything apps app website websites internet"),
    "storage": S("""storage space disk card free left full available used use remaining room enough big gb gigabytes percent internal running run out low almost memory data
 app apps program programs uses need needs take takes most each"""),
    "memory": S("memory ram free used available left full enough gb percent running run out low use uses app apps program programs need needs take takes most"),
    "battery": S("battery hot warm cool cold too full empty charge charged charging charger percent level state temperature overheating overheated degrees high low heat ok okay fine left plugged getting use uses app apps need needs most"),
    "open": S("""who stranger strangers everybody everyone anybody anyone somebody someone outsiders others other people public internet world open read reach reached use used access accessible
 reachable visit get enter into exposed exposure visible page pages address addresses site sites app apps without not no password passwords login protected unprotected anything something nothing outside"""),
    "logins": S("""login last night yesterday week recently lately who anybody anyone somebody someone strangers admin failed tried try attempt attempts wrong password time times into succeeded"""),
    "log": S("log logs says read contain contains line lines last latest recent new write written wrote entries entry errors error stand stands anything end"),
    "app": S("""running run runs up down working works work ok okay fine well broken offline online crash crashing crashes crashed dead stopped stop stops reachable available wrong problem
 problems respond responding answer answering answers open reach not keeps keep why healthy matter address url version state status happened no doing connected confirmed"""),
    "apps": S("app apps program programs service services installed running run runs list up on active stopped down not working addresses address versions version using use"),
    "uptime": S("long since running run up on uptime time restarted reboot rebooted restart last been"),
    "problems": S("""wrong broken problem problems fine ok okay good well healthy health state status trouble troubles issue issues error errors working works work run running going goes go doing
 thing things everything anything something nothing attention report need needs overview summary worry not app apps service services down up alive as overall general"""),
}
FAMILY = S("sister brother wife husband partner son daughter mother father mum mom dad parents children kids family friend friends neighbour neighbours neighbor neighbors guest guests colleague colleagues")
PEOPLE = S("stranger strangers everybody everyone anybody anyone somebody someone outsiders others people public internet world") | FAMILY
REACH = S("see open read reach reached use access accessible reachable visit get enter into exposed visible without public")
BATTERY = S("battery hot warm temperature heat overheating overheated charging charger degrees")
STORAGE = S("storage space disk card gb gigabytes")
WRONG = S("wrong broken problem problems trouble troubles issue issues error errors down crash crashing crashed")
STATE = S("fine ok okay good well healthy health state status alive attention overview summary report working works work") | WRONG
NOT_THERE = S("no without not missing lack lacks lacking never")
PROOF = S("read ok okay fine good work works working valid intact damaged broken usable readable restored prove test verify tested verified")
# These are about the server, but what was is more than a look at it can say.
SLOW = S("slow slowly sluggish")
RISK = S("dangerous safe risky risk harmful")
HARD = S("happened")
# "Is it ok?" is answered. "It is down" wants it to be repaired.
MEND = WRONG | S("why not stopped dead broken offline")
# What these kinds say is how it is now.
NOW_ONLY = S("battery storage memory app problems slow open updates apps working")
PAST = S("was were did had yesterday night week month ago earlier previously")
ORDINARY = frozenset().union(*WORDS.values())
ENGLISH = S("the is are my what how when which who why does do did can you please of and has have there it i a not with restart make delete write tell show say explain hello thanks")


def same(text):
    for a, b in SAME:
        text = a.sub(b, text)
    return text


PROPER = {word: "snappymail-fpm" if key == "webmail" else key for key, name in rules.NAMES.items() if key != "matrix"
          for word in ((key,) if name.startswith("the ") else (key, name.lower()))}
PROPER |= {"linkding tasks": "linkding-tasks", "fresh rss": "freshrss", "vault warden": "vaultwarden", "ad guard": "adguard", "link ding": "linkding", "sync thing": "syncthing",
           "it tools": "ittools", "audio bookshelf": "audiobookshelf", "searx": "searxng", "bitwarden": "vaultwarden"}
NICK = {}           # what an app can be called, in the form that same() gives -> the apps
for _app, _names in CALLED.items():
    for _name in _names.split("|"):
        NICK.setdefault(same(_name), []).append(_app)


TOKEN = r"[^\W_][\w'-]*"


def words_of(question, here=()):
    """(words, apps): the question as known words, and the apps that it names. `here`: names of the services on this phone."""
    text = same(" " + " ".join(question.lower().split()) + " ")
    apps = []
    for word in sorted(PROPER, key=len, reverse=True):
        found = rf"(?<![\w-]){re.escape(word)}(?![\w-])"
        if re.search(found, text):
            text = re.sub(found, " ", text)
            apps.append(PROPER[word])
    for word in sorted(NICK, key=len, reverse=True):
        found = rf"(?<![\w-]){re.escape(word)}(?![\w-])"
        if re.search(found, text):
            # "without passwords" is not the password manager.
            if word == "passwords" and not apps and re.search(r"\b(?:without|no|any)\b[^.]* passwords", text):
                continue
            named = [k for k in NICK[word] if k in apps]
            fits = named or [k for k in NICK[word] if k in here or k in ALWAYS]
            if len(fits) == 1:
                text = re.sub(found, " ", text)
                apps += [] if named else fits
    return set(re.findall(TOKEN, text)), list(dict.fromkeys(apps))


# ── What the assistant never does ────────────────────────────────────────────
ASK = (r"^\W*(?:(?:please|can you|could you|will you|would you|can i|may i|you should|i want you to|i want to|i would like to|i would like you to|i need to|i need you to|help me to|help me|let us"
       r"|how do i|how can i|how to|just|now|and|then|hey|hi|hello|yes)\b\W*)*")
USERS = "You can, on the page Users of the panel, or with the commands in docs/USERS.md."
NEVER = [(re.compile(a, re.I), b) for a, b in (
    (ASK + r"(?:(?:create|add|make|open|set up|register|delete|remove|suspend|block|close|deactivate|give|change)\b(?!.*\bback-?up).*\b(?:account|user|login)s?\b|invite\b)",
     "I can't do anything with accounts. " + USERS),
    (ASK + r"(?:delete|remove|erase|wipe|purge|throw away|get rid of|clean(?: up)?|clear)\b.*\bback-?ups?\b",
     "I can't delete anything. Old backups go by themselves: after each new backup, only the newest ones stay. How many, say BACKUP_KEEP_APPS, BACKUP_KEEP_DB and BACKUP_KEEP_ROOTFS in .env "
     "(docs/BACKUPS.md)."),
    (ASK + r"(?:delete|remove|erase|wipe|purge|throw away|get rid of|uninstall)\b",
     "I can't delete or remove anything, only you can. To switch an app off, set its ENABLE_ line in .env to false and run bash scripts/start-stack.sh --restart in Termux. Its data stays."),
    (r"(?=.*\b(?:password|passphrase|passwords|token|tokens|api key|private key|secret key|pin)\b)(?!.*\b(?:back|without|backup|strangers?|every(?:body|one)|any(?:body|one)|update|restart)\b)"
     r"(?=.*(?:\b(?:what|tell|show|give|change|reset|set|rotate|new|forgot|forgotten|lost|know|find|where)\b))",
     "I can't see or change passwords, tokens and keys. A new password for this panel: page Danger, or bash scripts/ops/rotate-admin-password.sh in Termux. "
     "Passwords of chat accounts: page Users. The one for signing up: page Tokens."),
    (ASK + r"(?:turn|switch|power|shut) ?(?:off|down)?\b.*\bphone\b(?! server)",
     "I can't switch the phone off or restart it. Do that at the phone itself; nothing on it can be reached then. The emergency stop, which only stops the server, is on the page Danger of the panel."),
    (ASK + r"(?:emergency stop|panic|pull the plug|(?:stop|shut down|switch off|turn off|(?:turn|switch)\b(?=.*\boff\b)|kill|take down)\b.*\b(?:everything|server|phone|tunnel|all)\b)",
     "I can't stop the server, only you can. The emergency stop is on the page Danger of the panel."),
    (ASK + r"(?:stop|shut down|switch off|turn off|(?:turn|switch)\b(?=.*\boff\b)|disable|kill|pause)\b(?!.*\bjobs?\b)",
     "I can't switch anything off, only you can: set its ENABLE_ line in .env to false and run bash scripts/start-stack.sh --restart in Termux. Its data stays."),
    (ASK + r"(?:install|switch on|turn on|enable)\b",
     "I can't install or switch on anything, only you can: on the page Apps of the panel, or with its ENABLE_ line in .env and bash scripts/install.sh in Termux (docs/APPS.md)."),
    (ASK + r"(?:run|execute|type)\b.*\b(?:command|script|shell|terminal|termux)\b", "I can't run commands. I have a fixed list of things that I can do; it stands on this page."),
    (ASK + r"(?:restart|reboot)\b (?:the |my |this )?phone\W*$", 'I can\'t restart the phone itself. I can restart the programs on it: write "Restart everything", and I ask you before I start.'),
)]
RESTORE = re.compile(ASK + r"(?:restore|bring back|get back|put back|roll back|recover|go back to)\b", re.I)

# Large files are in no backup (docs/BACKUPS.md). "Is my music backed up?" must not be answered with the backup of the music player.
LARGE = re.compile(r"\b(?:photos?|pictures|images|music|songs|e-?books|books|comics|audiobooks|podcasts|files|videos|movies|films)\b", re.I)
NOT_COPIED = ("Photos, music, books, audiobooks and shared files are in no backup, because they are too large. Copy them to another place yourself. Only what somebody has sent in the chat is in the "
              "backup of the chat. The data of the apps is saved: ask \"When was the last backup made?\".")

# All three small models that were asked said that a backup of the system has the data of the apps.
INSIDE = re.compile(r"\bdifferences?\b.*\bback-? ?ups?\b|\bwhat(?: is|'s| does| do)?\b.*\b(?:in|inside|contains?|includes?|saves?)\b.*\bback-? ?ups?\b|\bwhat\b.*\bback-? ?ups?\b.*\b(?:contains?|includes?|saves?)\b", re.I)
EACH_HAS = ("The backup of the chat has its accounts, messages and uploaded files. The backups of the apps have the data of each app. The backup of the whole system has the programs, the chat and your websites, "
            "but not the data of the apps, so it does not replace the other two. Your settings and keys are a backup of their own, only encrypted. Music, books and shared files are in none. docs/BACKUPS.md has all of it.")

# ── Orders ───────────────────────────────────────────────────────────────────
ORDERS = (("proof", re.compile(ASK + r"(?:prove|verify|test|check)\b(?=.*\bback-?ups?\b)", re.I)),
          ("backup", re.compile(ASK + r"(?:(?:make|create|do|start|take|run)\b(?=.*\bback-?ups?\b)|back-? ?up\b)", re.I)),
          ("restart", re.compile(ASK + r"(?:restart|reboot|start)\b", re.I)),
          ("update", re.compile(ASK + r"(?:update|upgrade)\b", re.I)))
# What may stand in an order besides the app and the usual small words. Anything else, and it is not taken as one.
ORDER_WORDS = {"restart": S("restart reboot start service services app apps program programs again once everything whole up stack"),
               "update": S("update service app apps program again everything latest newest"),
               "backup": S("backup make create do take run start new another fresh again once app apps data settings keys everything whole full"),
               "proof": S("backup prove verify check test last latest newest everything app apps data")}
VERB = {"restart": "restart ", "update": "update ", "backup": "back up ", "proof": "check the backup of "}
CONDITION = S("if unless except but only until when whenever while after before without not never instead tomorrow tonight later soon twice yesterday")
DONT = re.compile(r"^\W*(?:please )?(?:i )?(?:do not|never)\b(?: want you to| ever)?", re.I)
ACT = re.compile(r"\b(?:restart|reboot|start|stop|update|upgrade|back-? ?ups?|delete|remove|restore|install|change|touch|do|run|switch|turn)\b", re.I)


# The tools call these by the name of the app, not of its program.
NOT_ME = {"adminweb": "admin", "snappymail-fpm": "webmail"}


class Known:
    """What a question is. `say` a fixed text, `do` an order, `one` order after the other, `look` at `kinds`, `restore`, or the `unknown` app `name`.
    `whole`: every word was understood; otherwise `left` are the others. `past`: it is about how it was. `each`: about what one app needs.
    `calm`: the owner has said what not to do, so nothing is offered. `plain`: it begins like an order, but is not a simple one, so nothing is done; without
    a question that can be answered it is a kind of its own. `mend`: the question says that something is broken, so a restart is offered at once."""
    def __init__(self, what, whole=True, **more):
        self.what, self.whole, self.text, self.name, self.args, self.kinds, self.app, self.orders, self.left = what, whole, "", "", {}, [], None, [], []
        self.how = self.why = self.risk = self.past = self.each = self.calm = self.plain = self.mend = self.back = self.ready = self.family = False
        self.__dict__.update(more)


def order_kind(text):
    return next((k for k, pattern in ORDERS if pattern.match(text)), None)


def order(question, words, apps):
    kind = order_kind(question)
    if not kind or len(apps) > 1 or words - FILL - ORDER_WORDS[kind] or re.search(r"\d", question):
        return None
    app, how = apps[0] if apps else None, bool(re.match(r"\W*how\b", question, re.I))
    every = bool(words & S("everything whole") or re.search(r"\b(?:all|every)\b", question, re.I)) or (kind == "restart" and re.search(r"\bserver\b", question, re.I))
    if kind == "proof":
        return Known("look", kinds=["proof"], app=app)
    if kind == "restart":
        if app or every:
            return Known("do", name="pocket_restart_service" if app else "pocket_restart_stack", args={"service": app} if app else {}, app=app, how=how)
    elif kind == "update":
        if app:
            return Known("do", name="pocket_update_app", args={"app": NOT_ME.get(app, app)}, app=app, how=how)
        return Known("look", kinds=["updates"])
    elif app == "matrix":
        return Known("do", name="pocket_backup_db", app=app, how=how)
    elif app or words & S("settings keys"):
        return Known("do", name="pocket_backup_app", args={"app": NOT_ME.get(app, app) or "settings"}, app=app or "settings", how=how)
    elif words & S("whole full") or re.search(r"\bsystem\b", question, re.I):
        return Known("do", name="pocket_backup_all", app="system", how=how)
    elif every or "apps" in words:
        return Known("do", name="pocket_backup_app", args={"app": "all"}, how=how)
    else:
        return Known("say", text=OF_WHAT)
    return None


OF_WHAT = 'A backup of what? Write "Make a backup of all apps", "Make a backup of the chat", or name one app, for example "Make a backup of Memos". I ask you before I start.'


def orders(question, here):
    """Two or three orders in one sentence, all of them or None: "restart Memos and Navidrome", "back up Memos and then update it"."""
    parts, verb, found = [], None, []
    for part in re.split(r"\s*(?:[,;]|\.(?=\s)|\band then\b|\bthen\b|\band\b|\bafter that\b)\s*", question.strip(" .!?")):
        if words_of(part, here)[0] - FILL or words_of(part, here)[1]:
            parts.append(part)
    if not 1 < len(parts) < 4 or re.match(r"\W*how\b", question, re.I) or not order_kind(parts[0]):
        return None
    named = {a for part in parts for a in words_of(part, here)[1]}
    for part in parts:
        verb = order_kind(part) or verb
        text = part if order_kind(part) else VERB[verb] + part
        words, apps = words_of(text, here)
        if not apps and len(named) == 1 and (re.search(r"\bit\b", text) or (verb == "backup" and words <= FILL | S("backup make create do take run start new"))):
            apps = list(named)
        known = order(text, words, apps)
        if not known or known.what != "do":
            return None
        found.append(known)
    return Known("one", orders=found)


def stranger(question, words, apps):
    """The name of an app that isn't here, if the question or the order is only about that: "Is Nextcloud running?" """
    if apps or words & CONDITION or any(w[0].isdigit() for w in words):
        return None
    kind = order_kind(question)
    m = re.match(r"\W*(?:is|are|does|do|did|has|why is|why does|what is wrong with|is there)\s+(?:(?:my|the|our|an?|app|update for)\s+)*(.{2,40}?)"
                 r"(?:\s+(?:not|running|up|down|working|work|installed|broken|offline|online|crashing|ok|okay|fine|reachable|available|here))*\W*$", question, re.I)
    if kind and kind != "proof":
        names = words - FILL - ORDER_WORDS[kind]
    elif m:
        names = set(re.findall(TOKEN, same(m[1].lower())))
        if names & (FILL | ORDINARY):
            return None
    else:
        return None
    if not 0 < len(names) < 4 or names & (ORDINARY | FAMILY | S("settings keys data")) or any(w in NICK for w in names):
        return None
    return " ".join(w for w in re.findall(TOKEN, same(question.lower())) if w in names)


def kinds_of(words, app):
    """What the question is about."""
    out = []
    if "everything" in words and words & S("fine ok okay healthy") and words & S("backup update storage space battery"):
        out, words = ["problems"], words - S("everything fine ok okay healthy")
    if "backup" in words:
        out.append("working" if words & S("running finished progress") and not words & S("last latest") else
                   "missing" if words & NOT_THERE or words & S("everything every all") and not words & S("last latest newest") else
                   # "Is anything wrong with the backup?" too: a model said "it is valid and can be restored", and nobody had checked it.
                   "proof" if words & PROOF or words & S("wrong problem problems") and "old" not in words else "backup")
    if "update" in words:
        out.append("updates")
    if words & BATTERY:
        out.append("battery")
    if words & STORAGE or ("full" in words and not out):
        out.append("storage")
    if words & S("memory ram"):
        out += ["memory"] + ([] if "ram" in words or "storage" in out else ["storage"])
    if "login" in words and not words & S("without no not"):
        out.append("logins")
    elif (words & (PEOPLE | S("who")) and words & REACH) or words & S("exposed exposure"):
        out.append("open")
    if words & S("log logs") and app:
        out.append("log")
    if out:
        return out
    if words & SLOW:
        return (["app"] if app else []) + ["slow"]
    if app:
        return ["apps"] if "installed" in words else ["app"] if words & WORDS["app"] - S("no not doing keep keeps") else []
    if words & S("uptime since rebooted restarted") or ("long" in words and words & S("running on up")):
        return ["uptime"]
    if words & S("app apps program programs service services installed running") and not words & (WRONG | HARD) and not words & S("everything fine ok okay healthy"):
        return ["apps"]
    if words & (STATE | HARD) or words & S("doing going goes"):
        return ["problems"]
    return []


def understand(question, here=()):
    """A Known, or None: then only the model can answer."""
    q = question.strip()
    if len(q) > 300 or "\n" in q:
        return None
    flat = q
    for a, b in SAME[:8]:
        flat = a.sub(b, flat)
    words, apps = words_of(q, here)
    m = DONT.match(flat)
    if m:
        # What comes after "Don't ..., " is the question.
        rest = re.match(r"[^,;.]*?(?:[,;.]|\bjust\b|\bbut\b)\s*(\w.+)$", flat[m.end():], re.I)
        if rest:
            text = rest[1] if words_of(rest[1], here)[1] or len(apps) != 1 else re.sub(r"\bit\b", apps[0], rest[1], flags=re.I)
            known = understand(text, here)
            if known:
                known.calm = True
            return known
        return Known("say", text="All right. I change nothing without asking you first.") if ACT.search(flat[m.end():]) else None
    if re.match(r"\W*what (?:is|are) an? ", flat, re.I):
        return None
    if RESTORE.match(flat):
        return Known("restore", app=apps[0] if len(apps) == 1 else "system" if re.search(r"\bsystem\b", flat, re.I) else "settings" if "settings" in words else None)
    text = next((text for pattern, text in NEVER if pattern.match(flat)), None)
    if text:
        return Known("say", text=text)
    if "backup" in words and LARGE.search(flat) and not any(re.search(rf"\b{re.escape(rules.app_name(a))}\b", q, re.I) for a in apps):
        return Known("say", text=NOT_COPIED)
    if INSIDE.search(flat) and not order_kind(flat) and not apps[1:] and (not apps or apps == ["matrix"]):
        return Known("say", text=EACH_HAS)
    if re.search(r"\b(?:did|have) you\b.*\b(?:changed?|do|done|repair(?:ed)?|restart(?:ed)?|updated?|back(?:ed)?[- ]?up)\b", flat, re.I) and not words - FILL - WORDS["changes"] and not (
            "backup" in words and re.match(r"\W*when\b", flat, re.I)):
        return Known("look", kinds=["changes"])
    known = order(flat, words, apps) or orders(flat, here)
    if known:
        return known
    name = stranger(flat, words, apps)
    if name:
        return Known("unknown", name=name)
    app = apps[0] if len(apps) == 1 else None
    if "backup" in words and not app:
        app = "settings" if "settings" in words else "system" if re.search(r"\bsystem\b", flat, re.I) else None
        words -= S("settings")
    kinds, plain = kinds_of(words, app), bool(order_kind(flat))
    if not kinds:
        return Known("plain") if plain else None
    left = words - FILL - frozenset().union(*(WORDS[k] for k in kinds)) - (FAMILY if "open" in kinds else frozenset())
    if "why" in words and not {"app", "slow", "missing"} & set(kinds):
        left |= {"why"}
    spoken = re.findall(TOKEN, same(q.lower()))
    past = bool(set(spoken) & PAST) and set(kinds) <= NOW_ONLY
    if past:
        left -= PAST | S("last")
    back = "backup" in words and bool(words & S("restore restored")) and bool(words & S("when did was were has have ever")) and not words - FILL - WORDS["backup"] - S("restore restored ever")
    if back:
        left, kinds = frozenset(), ["backup"]
    if len(left) > 3:
        return Known("plain") if plain else None          # mostly about something else
    return Known("look", whole=not left and not past and len(apps) < 2, kinds=kinds, app=app, plain=plain, why="why" in words, risk=bool(words & RISK), past=past, mend=bool(words & MEND), back=back, family="open" in kinds and bool(words & FAMILY),
                 each=bool(set(kinds) & S("storage memory battery")) and bool(app or words & S("app apps program programs")), left=list(dict.fromkeys(w for w in spoken if w in left)))


def foreign(question):
    """Is this a question in another language than English? Only if a word or a letter shows it: "Is Memos better than Trilium?" has no word that is known here either."""
    words = re.findall(r"[^\W\d_]+", question.lower())
    return 2 < len(words) < 40 and not set(words) & ONLY_HERE and (bool(set(words) & THEIRS) or any(not w.isascii() for w in words)) and not re.search(r"[{}<>_|\n]", question.strip())


THEIRS = S("""der das und ist wie wann warum wer wo kann ich mein meine meinem meinen nicht bitte alle gibt welche wird wurde sind ein eine le les est mon ma mes pas pourquoi quand comment quel quelle quelles sont un une ce mi mis el los las por que como cuando donde hay
 tiene il mio mia miei che quando sta funziona perch dove meu minha meus o os porque onde tem het mijn waarom wanneer hoe niet een zijn welke kun werkt de van va del con""")
# Known words that are words of other languages too, or are used in them.
ELSEWHERE = S("""a an all also am any as at be data do he has i in is it list log logs me memory no of on online offline open or ram so status system test to up was we week will admin app apps backup backups
 battery card device dies disk gb home homeserver internet last moment net out page pages password passwords port problem problems public server service services site sites update updates version website login""")
ONLY_HERE = (ENGLISH | FILL | ORDINARY | frozenset().union(*ORDER_WORDS.values())) - ELSEWHERE
# An order in one of six other languages: German, French, Spanish, Italian, Portuguese, Dutch. It begins with one of these words, or with "can you" and has one later.
POLITE = (r"(?:(?:bitte|mal|jetzt|kannst du|könntest du|können sie|könnten sie|würdest du|ich möchte|ich will|s'il (?:te|vous) pla[iî]t|peux[- ]tu|pouvez[- ]vous|tu peux|je veux|j'aimerais"
          r"|por favor|puedes|podr[ií]as|puede|quiero|per favore|puoi|potresti|voglio|você pode|pode|podes|poderia|quero|alsjeblieft|kun je|kan je|wil je|ik wil)\b\W*)")
ABROAD = [(re.compile(rf"^\W*(?:{POLITE}*(?:{verbs})(?!\w)|{POLITE}+.*(?<!\w)(?:{verbs})(?!\w))", re.I), english) for english, verbs in (
    ("restart", r"starte?\b.*\bneu|neu ?starten?|red[ée]marre[rz]?|relance[rz]?|reinici(?:a|e|ar|en)|riavvi(?:a|are|ate)|herstart(?:en)?"),
    ("restore", r"stelle?\b.*\bwieder her|wiederherstellen|restaure[rz]?|restaura(?:r|re)?|ripristina(?:re)?|herstel(?:len)?"),
    ("delete", r"lösche?|löschen|entfernen?|supprime[rz]?|efface[rz]?|borra(?:r)?|elimin(?:a|e|ar|are)|cancella(?:re)?|apag(?:a|ue|ar)|exclu(?:a|ir)|verwijder(?:en)?|wis(?:sen)?"),
    ("update", r"aktualisiere?|aktualisieren|updaten|mets\b.*\bà jour|mettre\b.*\bà jour|mettez\b.*\bà jour|actuali[sz](?:a|e|ar|er)|aggiorna(?:re)?|atuali[sz](?:a|e|ar)|werk\b.*\bbij|bijwerken"),
    ("stop", r"stoppe?|stoppen|beende|beenden|schalte?\b.*\b(?:aus|ab)|(?:aus|ab)schalten|fahre?\b.*\bherunter|herunterfahren|arr[êe]te[rz]?|éteins|éteindre|pare|parar|det[ée]n(?:er)?|deslig(?:a|ue|ar)|ferma(?:re)?|spegn(?:i|ere)|zet\b.*\buit|uitzetten"),
    ("install", r"installiere?|installieren|installe[rz]?|instal(?:a|e|ar)|installa(?:re)?|installeer|installeren"),
    ("back up", r"sichere|sichern|sauvegarde[rz]?|respalda(?:r)?|salva(?:r|re)?"),
    ("make", r"mache?|machen|erstelle?|erstellen|lege?|anlegen|fais|faire|faites|crée[rz]?|créer|haz|hacer|haga|crea|crear|fai|fare|creare|esegui|faz|faça|fazer|cria|crie|criar|maak|maken"))]
COPY = re.compile(r"back[- ]?ups?\b|sicherung|sauvegarde|copias? de seguridad|respaldo|copia di (?:backup|sicurezza)|cópias? de segurança|reservekopie", re.I)
NEWER = re.compile(r"\b(?:updates?|aktualisier\w*|mises? à jour|actuali[sz]a\w*|aggiorna\w*|atualiza\w*|bijgewerkt)\b", re.I)
PERSON = re.compile(r"\b(?:konto|benutzer|account|compte|utilisateur|cuenta|usuario|utente|conta|usuário|gebruiker)\b", re.I)
ONLY_ENGLISH = "I take orders only in English, so that I don't guess what you mean. I have changed nothing."
EXAMPLE = ' For example: "Restart Memos" or "Make a backup of all apps".'


def abroad(question, here):
    """What is said to an order in another language, or None if it isn't one."""
    kind = next((english for pattern, english in ABROAD if pattern.match(question.strip())), None)
    if not kind or set(re.findall(r"[^\W\d_]+", question.lower())) & ONLY_HERE:
        return None
    app, copy = next(iter(words_of(question, here)[1]), None), bool(COPY.search(question))
    if kind == "make" and not copy:
        kind = "create an account" if PERSON.search(question) else None
    elif copy and kind in ("make", "back up"):
        kind = "make a backup of"
    known = understand(" ".join(filter(None, (kind, "the backup of" if copy and kind in ("delete", "restore") else "", app if kind != "create an account" else ""))), here) if kind else None
    if known and known.what == "say" and known.text != OF_WHAT:
        return known.text + " I have changed nothing."
    if known and known.what == "restore":
        return "I can't bring a backup back, only you can. docs/RESTORE_AND_ROTATION.md has the steps. I have changed nothing."
    if known and known.what == "do":
        return f'{ONLY_ENGLISH} Write "{rules.title(known.name, known.args)}", and I ask you before I start.'
    return ONLY_ENGLISH + EXAMPLE


# ── Sentences ────────────────────────────────────────────────────────────────
OTHER = {"chat": "the chat", "matrix": "the chat", "settings": "your settings", "system": "the whole system", "admin": "the admin panel", "snappymail": "the webmail",
         "sites-forms": "the forms of your websites", "landing": "the start page", "sites": "your websites", "maddy": "the mail server", "element": "the chat page", "stickers": "the stickers"}


def label(name):
    return OTHER.get(name) or rules.app_name(name)


def listed(names):
    names = list(names)
    return names[0] if len(names) == 1 else ", ".join(names[:-1]) + " and " + names[-1]


def upper(text):
    return text[:1].upper() + text[1:]


def days_ago(t):
    a, b = (time.mktime((*time.localtime(x)[:3], 12, 0, 0, 0, 0, -1)) for x in (t, time.time()))
    return round((b - a) / 86400)


def when(t):
    """On the owner's clock: "today at 04:54", "yesterday at 23:10", "on 12 December at 13:54"."""
    day = {0: "today", 1: "yesterday"}.get(days_ago(t)) or time.strftime("on %d %B", time.localtime(t)).replace("on 0", "on ")
    return day + time.strftime(" at %H:%M", time.localtime(t))


def taken(file):
    """The time in the name of an archive, which is in UTC."""
    m = re.search(r"(\d{4}-\d\d-\d\d)T(\d\d)-(\d\d)", file)
    return calendar.timegm(time.strptime(" ".join(m.groups()), "%Y-%m-%d %H %M"))


def archives(folder):
    """The names of the backups that the scripts have made, in db, apps or rootfs."""
    try:
        return [f for f in os.listdir(os.path.join(base.env("BACKUP_DIR") or os.path.join(base.DATA, "backups"), folder)) if re.search(r"-\d{4}-\d\d-\d\dT\d\d-\d\dZ\.tar\.zst(\.age)?$", f)]
    except OSError:
        return []


def problems(d, app=None):
    rows = [p["what"] for p in jobs.read_problems(d)]
    if not rows:
        return "Nothing is wrong, as far as this can be seen from inside the phone."
    down = next((p["where"] for p in d.get("problems") or [] if p["where"] in rules.services() and not jobs.own_sentence(p["problem"])), None)
    return (("One thing is" if len(rows) == 1 else f"{len(rows)} things are") + " wrong:\n" + "\n".join("- " + r for r in rows)
            + (f'\nWrite "Why is {rules.app_name(down).removeprefix("the ")} down?", and I look at it closely.' if down else ""))


MAKE = 'Write "Make a backup of all apps", and I ask you before I start.'
LOST = 'Don\'t start or update {} before you have read docs/BACKUPS.md, "When an app has lost its data".'


def has_lost(names):
    """These had data once, for there are backups with it, and now there is none on the phone."""
    one = len(names) == 1
    return f"{upper(listed(map(label, names)))} {'has lost its' if one else 'have lost their'} data on this phone, and the older backups are kept. " + LOST.format("it" if one else "them")


def no_use(b):
    """What is wrong with the newest backup of one app, or None. A backup without the data is a good archive all the same."""
    lacks, damaged = b.get("the_newest_is_without_the_data"), b.get("the_newest_is_damaged")
    if not lacks and not damaged:
        if not b.get("the_newest_is_less_than_half_as_large_as_before"):
            return None
        return (f"The database of {label(b['of'])} is less than half as large as before. The app may have lost its data and begun anew, so look into it. "
                f"The backup from {when(taken(b['kept_from_before'])).removeprefix('on ')} is kept.")
    good = str(b.get("newest_with_the_data") or "none")
    return (f"The newest backup of {label(b['of'])} is {'without its data' if lacks else 'damaged'}: {base.one_line(lacks or damaged, 120).rstrip('.')}."
            + (f" The one from {when(taken(good)).removeprefix('on ')} {'may have' if 'nobody has looked' in good else 'has'} it." if lacks and good != "none" else f" The one from {when(taken(good)).removeprefix('on ')} is older." if good != "none" else " No older one has it." if lacks else ""))


def backup(d, app=None):
    rows, lost = sorted(d["backups"], key=lambda b: -taken(b["newest"])), d.get("lost_their_data") or []
    if app:
        app = {"matrix": "chat", "webmail": "snappymail", "snappymail-fpm": "snappymail"}.get(app, app)
        one = next((b for b in rows if b["of"] == app), None)
        if not one and app in (d.get("only_saved_with_a_key_and_there_is_none") or []):
            return no_key([app])
        if not one:
            return f"There is no backup of {label(app)}." + ("" if app in (d.get("data_without_a_backup") or []) else " It may have no data of its own here.")
        return (f"The newest backup of {label(app)} was made {when(taken(one['newest']))}, {one['age']} ago ({one['size']}). "
                + ("It is the only one." if one["count"] == 1 else f"There are {one['count']} in all.") + (" There is no data in it: it seems that the app has never run." if one.get("no_data_yet") else "")
                + "".join(" " + x for x in ([has_lost([app])] if app in lost else []) + [no_use(one), no_key([app], NOTHING_NEW) if app in (d.get(STALE) or []) else None] if x))
    if not rows:
        return f"There is no backup yet. {MAKE}"
    first = rows[0]
    text = f"The last backup was made {when(taken(first['newest']))}, {first['age']} ago: {label(first['of'])}."
    old = time.time() - taken(first["newest"]) > 7 * 86400
    if rows[1:]:
        ages = {}
        for b in rows[1:]:
            ages.setdefault(b["age"], []).append(label(b["of"]))
        text += " The newest of the others: " + ", ".join(f"{listed(names)} {age} ago" for age, names in ages.items()) + "."
    bad = missing(d) if d.get("data_without_a_backup") or d.get("only_saved_with_a_key_and_there_is_none") or d.get(STALE) or d.get("not_known_yet") or lost or any(map(no_use, rows)) else ""
    return text + (" " + bad if bad else "") + (f" {MAKE}" if old and not lost else "")


STALE = "nothing_new_is_saved_because_there_is_no_key_any_more"
NOTHING_NEW = "Nothing new of {} is saved, because they are only saved encrypted and there is no key for that any more. The page Backups says how to make one."


def no_key(names, text="{} are in no backup, because they are only saved encrypted and there is no key for that yet. The page Backups says how to make one, once."):
    """Of these there can be no backup, or no new one, and nothing is broken."""
    return upper(text.format(listed([("my chats and jobs" if n == "assistant" else label(n)) for n in names])))


def working(d, app=None):
    try:
        busy = rules.busy()
    except OSError:
        busy = None
    return ("No backup is running now. " if not busy else f"{upper(busy)} is running now. ") + backup(d, app)


def not_known(d):
    """The older backups are read once, and as long as that goes on nobody can say that all is well."""
    return ("Whether an app has lost its data, or has data without a backup, is not known yet: the older backups are being looked into for the first time. "
            "Ask me again in a few minutes.") if d.get("not_known_yet") else None


def missing(d, app=None):
    if app:
        return backup(d, app)
    names, locked, lost = (d.get(k) or [] for k in ("data_without_a_backup", "only_saved_with_a_key_and_there_is_none", "lost_their_data"))
    said = [f"There is no backup of {listed(map(label, names))}." if names else None, no_key(locked) if locked else None,
            no_key(d[STALE], NOTHING_NEW) if d.get(STALE) else None, has_lost(lost) if lost else None, *map(no_use, d["backups"])]
    if any(said):
        return " ".join(filter(None, [*said, not_known(d)]))
    if d.get("not_known_yet"):
        return not_known(d)
    return "Everything that has data here has a backup. Music, books and shared files are never in one."


def updates(d, app=None):
    rows, name = [u for u in d["updates"] if app in (None, u["app"]) or NOT_ME.get(app) == u["app"]], label(app) if app else "your apps"
    text = " ".join(f"There is an update for {label(u['app'])}, from {u['installed']} to {u['new']}." for u in rows) or f"There is no update for {name}."
    ready = [label(u["app"]) for u in rows if "update-app.sh" in u["how"] or "pocket_update_app" in u["how"]]
    if ready:
        text += f' Write "Update {ready[0]}", and I ask you before I start.'
    for u in rows:
        if label(u["app"]) not in ready:
            text += f" {upper(label(u['app']))}: {u['how'].split('. See')[0].rstrip('.')}. docs/UPDATING.md has the steps."
    unknown = [a for a in d.get("version_unknown") or [] if app in (None, a)]
    if unknown:
        text += f" These don't tell their version, so nothing is known about them: {listed(map(label, unknown))}."
    own = d.get("pocket_homeserver") or {}
    if app:
        return text
    if own.get("next"):
        return text + f" There is a new version of pocket-homeserver itself, {own['newest_release']}; you have {own['installed']}. docs/UPDATING.md has the steps."
    return text + (" Whether there is a new version of pocket-homeserver itself could not be asked." if own.get("newest_release") == "could not be asked" else "")


def share(text):
    """(free, all, percent free) of "936.0 GB of 1006.9 GB free", in GB."""
    m = re.fullmatch(r"([\d.]+) (KB|MB|GB) of ([\d.]+) (KB|MB|GB) free", text)
    free, whole = (float(m[i]) * {"KB": 1 / 2**20, "MB": 1 / 2**10, "GB": 1}[m[i + 1]] for i in (1, 3))
    return free, whole, 100 * free / whole


def storage(d, app=None):
    text, low = [], False
    places = [("On the phone itself", d["internal_storage"])] + ([("In the folder for your data", d["data_folder"])] if d["data_folder"] != d["internal_storage"] else [])
    for where, said in places:
        if " of " not in said:
            text.append(f"{where} the storage can't be read.")
            continue
        free, _, percent = share(said)
        low = low or free < 2 or percent < 10
        text.append(f"{where} {said.replace(' free', '')} are free ({percent:.0f} %).")
    if low:
        text.append('That is little. What can go, the safest first, stands in the skill "Storage is full" on this page, under Skills.')
    return " ".join(text)


def memory(d, app=None):
    if " of " not in d.get("memory", ""):
        return "The phone does not say how much working memory is free."
    return f"Of the working memory {d['memory'].replace(' free', '')} are free."


def battery(d, app=None):
    if "battery" not in d:
        return "The battery is not known here: only the checks of the alerts measure it (docs/ALERTS.md), and there is no measurement from the last hour."
    text = f"The battery is at {d['battery']}" + ({True: " and is charging", False: " and is not charging"}.get(d.get("charging"), "")) + "."
    heat = re.match(r"-?[\d.]+", str(d.get("temperature", "")))
    if heat:
        limit = hot()
        text += f" It has {heat[0]} °C, which is " + (f"too hot: the limit is {limit:.0f} °C. Give the phone air and shade." if float(heat[0]) >= limit else f"not too hot: that begins at {limit:.0f} °C.")
    return text


def slow(d, measured):
    """What a phone can measure of the usual reasons. `measured`: the answer of pocket_metrics, or None."""
    bad, good = [], []
    few = model.few_cores()
    if few:
        bad.append(few[0].lower() + few[1:])
    if " of " in d.get("memory", ""):
        (bad if share(d["memory"])[2] < 10 else good).append(f"{d['memory'].replace(' free', '')} of the working memory are free")
    places = {d[k] for k in ("internal_storage", "data_folder") if " of " in d[k]}
    for text in sorted(places):
        if share(text)[0] < 1 or share(text)[2] < 5:
            bad.append(f"only {text.replace(' free', '')} of the storage are free")
    busy = re.search(r"processor: (\d+(?:\.\d+)?) % busy", " ".join((measured or {}).get("now", [])))
    if busy:
        (bad if float(busy[1]) >= 80 else good).append(f"the processor is {busy[1]} % busy")
    heat = re.match(r"[\d.]+", str(d.get("temperature", "")))
    if heat:
        (bad if float(heat[0]) >= hot() else good).append(f"the battery has {heat[0]} °C" + (", and a hot phone slows itself down" if float(heat[0]) >= hot() else ""))
    if d.get("in_the_background"):
        bad.append(f"in the background runs {d['in_the_background']}")
    text = f"This can make it slow: {'; '.join(bad)}." if bad else "Nothing that I can measure explains it" + (f": {'; '.join(good)}." if good else ".")
    return text + " The way through the internet I can't measure from here."


def hot():
    try:
        return float(base.env("ALERT_BATTERY_HOT", "45"))
    except ValueError:
        return 45.0


def uptime(d, app=None):
    return f"The phone was started {d['running_since']}. Of the services, {d['services']}."


def open_(text, app=None):
    rows = [r for r in re.findall(r"(?m)^(\S+) \(([\w-]+)\): (.+)$", text) if app in (None, r[1]) or label(app) == label(r[1])]
    if not rows:
        return f"There is no public address of {label(app)}." if app else "No public address was found."

    def some(*begin):
        return [f"{host} ({label(a)})" for host, a, says in rows if says.startswith(begin)]
    bad, unsure, silent, public = some("OPEN"), some("shows a page"), some("no answer"), some("meant for everybody")
    asks, was = some("asks for", "can be reached", "refuses"), [f"{host} ({label(a)})" for host, a, says in rows if "It was OPEN when it last answered" in says]
    out = []
    if len(silent) == len(rows):
        out.append(f"Nobody knows at the moment: {'it does not answer' if app else f'none of your {len(rows)} addresses answered' if len(rows) > 1 else 'your address does not answer'}. Is the phone offline, or the tunnel down?")
    if was:
        out.append(f"{listed(was)} {'was' if len(was) == 1 else 'were'} open to everybody, without a sign-in, when {'it' if len(was) == 1 else 'they'} last answered, so count {'it' if len(was) == 1 else 'them'} as open. docs/APP_AUTH.md says how to close it.")
    if bad:
        out.append(f"Yes: everybody can use {listed(bad)}, without a sign-in. docs/APP_AUTH.md says how to close it.")
    elif not unsure and not silent:
        out.append("No." if not public or asks else "Yes, and that is how it is meant.")
    if asks:
        out.append(f"A sign-in protects {listed(asks)}.")
    if public:
        out.append(f"Meant for everybody: {listed(public)}.")
    if unsure:
        out.append(f"Not sure: {listed(unsure)} shows a page without asking for a sign-in.")
    if silent and len(silent) < len(rows):
        out.append(f"No answer came from {listed(silent)}, so nothing is known about that.")
    return " ".join(out)


def own_apps(d):
    """The names of what an owner calls an app: not the web server, the tunnel and the helpers."""
    helpers = {"matrix", "caddy", "cloudflared", "assistant", "mcp", "admin", "element", "auth-gw", "landing", "metrics", "backup-daemon", "user-filter", "media-filter", "adminbot", "honeypot"}
    return [label(a["app"]) for a in d["apps"] if a["app"] not in helpers]


def apps(d, app=None):
    if app:
        one = next((a for a in d["apps"] if app in (a["app"], *a.get("services", ()))), None)
        return f"Yes, {label(app)} is installed" + (f", version {one['version']}" if one.get("version") else "") + "." if one else f"No, {label(app)} is not installed."
    own = own_apps(d)
    states = [(a["app"], a["process"]) for a in d["apps"] if isinstance(a.get("process"), str) and not a["process"].startswith("none")]
    states += [(svc, state) for a in d["apps"] if isinstance(a.get("process"), dict) for svc, state in a["process"].items()]
    off = [label(name) for name, state in states if state != "running"]
    text = f"{len(own)} apps are installed: {listed(own)}." if len(own) > 1 else f"One app is installed: {own[0]}." if own else "No app is installed yet."
    return text + (f" Not running: {listed(off)}." if off else " All of them run.") + " The chat server, the web server, the tunnel and this panel come on top."


def changes(text, app=None):
    """What the assistant itself has done, from the audit log."""
    rows = json.loads(text)
    mine = [r for r in rows if r.get("source") == "assistant" and r.get("result") == "done"]
    if not mine:
        return f"I have changed nothing since {when(at(rows[0]))}; what I can read begins there."
    text = [f"{rules.title(r['action'], r.get('args') or {}, True)} ({when(at(r))}, {'in the chat' if r.get('user', '').endswith(', chat') else 'in a ' + r.get('user', '').partition(', ')[2]})"
            for r in mine[::-1][:8]]
    return "The last of what I have changed: " + "; ".join(text) + "."


def at(row):
    return calendar.timegm(time.strptime(row["ts"], "%Y-%m-%dT%H:%M:%SZ"))


def logins(text, app=None):
    rows = json.loads(text)
    good, bad = [r for r in rows if r.get("action") == "login" and r.get("ok") is True], [r for r in rows if r.get("action") == "login" and r.get("ok") is False]

    since = when(at(rows[0]))
    if good:
        out = f"Into this panel, {len(good)} {'time' if len(good) == 1 else 'times'} since {since}. The last: " + ", ".join(
            f"{when(at(r))}" + (f" from {r['ip']}" if r.get("ip") else "") for r in good[::-1][:5]) + "."
    else:
        out = f"Nobody signed in to this panel since {since}; what I can read begins there."
    if bad:
        out += f" {len(bad)} {'time' if len(bad) == 1 else 'times'} the password was wrong, the last time {when(at(bad[-1]))}."
    else:
        out += " No wrong password was entered in that time."
    return out + " Who signed in to the chat or to an app, I can't see; the apps keep their own lists."


CAUSES = ((r"out of memory|cannot allocate memory|\boom\b|memory exhausted", "that the memory ran out"),
          (r"no space left on device|disk (?:is )?full|quota exceeded", "that the storage was full"),
          (r"address already in use|EADDRINUSE", "that another program uses its port"),
          (r"malformed|database (?:disk image )?is (?:corrupt|damaged)|corruption", "that its database is damaged"),
          (r"migration .*fail|fail\w* .*migrat|no such column|no such table", "that its database could not be changed for the new version"),
          (r"database is locked", "that its database was locked by another program"),
          (r"permission denied|EACCES", "that it may not read or write one of its files"),
          (r"no such file or directory|ENOENT|not found: ", "that one of its files is missing"))
BAD_LINE = re.compile(r"\b(?:error|errors|fatal|panic|exception|traceback|killed|failed|failure|critical)\b", re.I)


def lines_of(text):
    """The lines of the log in a tool's answer, without those that give orders. The engine adds a note about them."""
    m = rules.LOG.search(text)
    text, _ = rules.without_orders(m[2] if m else "", True)
    return [ln for ln in text.splitlines() if ln.strip() and ln != rules.LEFT_OUT and not re.fullmatch(r"\(\d+ older lines left out\)", ln)]


def cause(lines):
    """What a known error message in the last lines of a log means, or None."""
    for line in reversed(lines[-15:]):
        for pattern, words in CAUSES:
            if re.search(pattern, line, re.I):
                return words
    return None


def log(text, app):
    """(sentences, all is said)"""
    if not rules.LOG.search(text):
        return f"The log of {label(app)} is empty.", True
    lines = lines_of(text)
    asked = [ln for ln in lines if re.search(r'"status":\d', ln) and '"host":"' in ln]
    times = [float(t) for ln in lines for t in re.findall(r'^\{.*?"ts":(\d{10}(?:\.\d+)?)', ln)] or [
        calendar.timegm(time.strptime(t[:19], "%Y-%m-%dT%H:%M:%S")) for ln in lines for t in re.findall(r"^\W?(\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d(?:\.\d+)?Z)", ln)]
    span = "" if not times else f", from {when(min(times))} to {time.strftime('%H:%M', time.localtime(max(times)))}" if days_ago(min(times)) == days_ago(max(times)) else f", since {when(min(times))}"
    known = cause(lines)
    if asked:
        hosts, bad = {}, []
        for ln in asked:
            host, status = re.search(r'"host":"([^"\\]{1,80})', ln)[1], int(re.search(r'"status":(\d+)', ln)[1])
            hosts[host] = hosts.get(host, 0) + 1
            bad += [host] if status >= 500 else []
        # Since 1.2.0 the web server writes down only what went wrong (docs/ADMIN.md, "Where visits are written").
        only_errors = all('"level":"error"' in ln for ln in asked)
        text = (f"{'What it could not deliver' if only_errors else f'The last {len(asked)} requests in it'}{span}: " + ", ".join(f"{base.one_line(h, 60)} {n}" for h, n in sorted(hosts.items(), key=lambda x: -x[1])[:8]) + ". "
                + ("Visits that went well are not written there." if only_errors else
                   f"{len(bad)} of them failed with an error of the server: {listed(dict.fromkeys(bad))}." if bad else "None of them failed with an error of the server."))
        wrong = [ln for ln in lines if re.search(r'^\{"level":"(?:error|fatal|panic)"', ln) and ln not in asked]
        if wrong:
            text += f" {len(wrong)} other {'line is' if len(wrong) == 1 else 'lines are'} about an error of the web server itself."
        return text, not wrong
    wrong = [ln for ln in lines if BAD_LINE.search(ln)]
    text = f"The last {len(lines)} lines{span}: " + (f"{len(wrong)} of them {'is' if len(wrong) == 1 else 'are'} about an error." if wrong else "none of them is about an error.")
    if known:
        text += f" It says {known}."
    elif wrong:
        text += f" The newest: \"{base.one_line(wrong[-1], 200)}\""
    return text, not wrong or bool(known)


def state(said):
    """(sentences about the app, sentences about what stands in front of it, the service whose restart can help or None, is something wrong with the app, lines of its log)"""
    d, _ = json.JSONDecoder().raw_decode(said)
    own, listed_ = {d["app"], *d.get("programs", {})}, d["problems"] if isinstance(d["problems"], list) else []
    # That its backup is old says nothing about whether it runs.
    mine = [p for p in listed_ if p["where"] in own and not jobs.own_sentence(p["problem"])]
    name, programs = label(d["app"]), d.get("programs", {})
    also = [p["what"] for p in jobs.read_problems({"problems": [p for p in listed_ if p not in mine]})]
    if mine:
        text = " ".join(p["what"] for p in jobs.read_problems({"problems": mine}))
    elif any(s != "running" for s in programs.values()):
        text = f"{upper(name)}: " + ", ".join(f"{k} is {s}" for k, s in programs.items() if s != "running") + "."
    else:
        answers = d.get("answers", "")
        text = upper(name) + (" is running and answers." if programs and answers.startswith("yes") else " answers." if answers.startswith("yes") else
                              " is running. A sign-in stands in front of it, so whether it answers can't be seen from here." if answers else " is running." if programs else " has no program of its own.")
    restart = next((m[1] or m[2] for p in mine for m in [re.search(r"scripts/ops/restart\.sh ([\w-]+)|pocket_restart_service\('([\w-]+)'\)", p.get("next", ""))] if m), None)
    return text, "".join(" " + x for x in also), restart, bool(mine), lines_of(said)


def more(said):
    """Address and version, for a question that is not only whether it works."""
    d, _ = json.JSONDecoder().raw_decode(said)
    return "".join(f" {what} {d[k]}." for k, what in (("address", "Its address is"), ("version", "It is version")) if d.get(k))


LOOK = {"problems": "pocket_problems", "backup": "pocket_backups_list", "missing": "pocket_backups_list", "working": "pocket_backups_list", "changes": "pocket_audit_recent", "updates": "pocket_updates", "storage": "pocket_status", "memory": "pocket_status",
        "battery": "pocket_status", "slow": "pocket_status", "uptime": "pocket_status", "open": "pocket_exposure", "apps": "pocket_apps", "logins": "pocket_audit_recent", "log": "pocket_logs", "app": "pocket_app",
        "proof": "pocket_backup_check"}
SENTENCES = {"problems": problems, "backup": backup, "missing": missing, "working": working, "changes": changes, "updates": updates, "storage": storage, "memory": memory, "battery": battery, "uptime": uptime, "open": open_,
             "apps": apps, "logins": logins}
AS_TEXT = ("open", "logins", "changes")
CANT = "(There was no answer that could be read.)"


class Hand:
    """How this file reaches the server. Everything that is shown or changed goes through Engine.use, with its checks and the question for the owner."""
    def __init__(self, use, peek, say, model):
        self.use, self.peek, self.say, self.model = use, peek, say, model      # use(name, args) -> (state, text); is there a model?
        self.read, self.worth = {}, []           # what the tools have said, by kind; and what an owner wants to hear without having asked


def answer(known, hand):
    """Say what is certain. Returns (True, None) if that is the whole answer, otherwise (False, what was found, for the model)."""
    if known.what in ("say", "plain"):
        hand.say(known.text or PLAIN)
        return True, None
    if known.what == "restore":
        hand.say(restore(known, hand))
        return True, None
    if known.what == "do":
        hand.say(carry_out(known, hand)[1])
        return True, None
    if known.what == "one":
        return one_by_one(known.orders, hand)
    if known.what == "unknown":
        how, text = hand.use("pocket_apps", {})
        here = own_apps(json.loads(text)) if how == "done" else []
        hand.say(f'I know no app called "{known.name}" here.' + (f" Installed are: {listed(here)}." if here else ""))
        return True, None
    start, outer = [lead(known, hand.model)], hand
    hand = Hand(hand.use, hand.peek, lambda text, say=hand.say: say(start.pop() + text if start else text), hand.model)
    whole, found, said = known.whole or known.past and not known.left and not hand.model, [], {}
    for kind in known.kinds:
        name = LOOK[kind]
        args = {"app": NOT_ME.get(known.app, known.app)} if kind == "app" else {"log": known.app, "lines": 100} if kind == "log" else {"limit": 500} if kind in ("logins", "changes") else {}
        if kind == "proof":
            args = {} if known.app is None else {"app": "chat" if known.app == "matrix" else known.app}
        if (name, str(args)) not in said:
            said[name, str(args)] = hand.use(name, args)
        how, text = said[name, str(args)]
        try:
            if kind in ("logins", "changes") and how == "refused":
                line, done = "While a model at a provider is used, I don't look at who did what. The file admin-audit.log in the log folder has it.", True
            elif kind == "proof":
                line, done = proof(how, text, known.app), True
            elif kind == "app" and how == "failed" and "is not installed" in text:
                hand.say(f"{upper(label(known.app))} is not installed here.")
                return True, None
            elif how != "done":
                line, done = (upper(base.one_line(text, 300)) if how == "refused" else f"{rules.title(name, args)}: this did not work. The line above says more when you open it."), False
            elif kind == "app":
                done, line = why(known, hand, text, whole)
                if known.kinds == ["app"]:
                    return done, None if done else line
            elif kind == "log":
                line, done = log(text, known.app)
            elif kind == "slow":
                how, more_ = hand.use("pocket_metrics", {})
                line, done = slow(json.loads(text), json.loads(more_) if how == "done" else None), True
            elif known.ready and kind == "battery" and "battery" not in json.loads(text):
                continue             # nobody needs to read every morning that it isn't measured
            else:
                line, done = SENTENCES[kind](text if kind in AS_TEXT else json.loads(text), known.app), True
                if known.family:
                    line += " Whoever has an account and its password gets in, of course."
                if kind == "missing" and known.why:
                    line += schedule(hand)
                if kind == "updates" and known.risk and "There is an update" in line:
                    line += " " + rules.what("pocket_update_app", {"app": NOT_ME.get(known.app, known.app)} if known.app else {}).replace("All apps", "The app")
        except (ValueError, KeyError, TypeError, AttributeError, IndexError, StopIteration) as e:
            base.log(f"facts, {kind}: {type(e).__name__}: {e}")
            return False, None
        whole = whole and done
        outer.read[kind] = text
        short = worth(kind, line)
        if short and not (short.startswith("There is no backup") and any("There is no backup" in w for w in outer.worth)):
            outer.worth.append(short)
        found.append(upper(line))
        if kind != "app" or how != "done":
            hand.say(("\n\n" if len(found) > 1 else "") + upper(line))
    return whole, None if whole else "\n".join(found)


PLAIN = 'I have changed nothing: without a language model I take only simple orders, such as "Restart Memos" or "Make a backup of all apps".'


def lead(known, model_there):
    """What stands before the facts if they are not the whole answer. An answer to another question must not look like the answer."""
    out = "Whether and when a backup was brought back, I can't see. " if known.back else ""
    if known.plain and not model_there:
        out = PLAIN + " "
    elif known.left and not model_there:
        words = [f'"{w}"' for w in known.left]
        out = f"I did not understand {listed(words)}, so this may not be what you asked. "
    if known.past:
        out += "How it was before, I can't see. Now: "
    elif known.each:
        out += "How much one app uses, I can't see. Of all: "
    return out


def one_by_one(orders_, hand):
    """Each with its own question for the owner. If one is not done, the next ones aren't tried."""
    for i, known in enumerate(orders_):
        done, text = carry_out(known, hand)
        rest = listed(f'"{rules.title(k.name, k.args)}"' for k in orders_[i + 1:]) if orders_[i + 1:] else ""
        hand.say(text + (f" So I did not go on with {rest}." if rest and not done else "\n\n" if rest else ""))
        if not done:
            break
    return True, None


def schedule(hand):
    """Why there may be no backup: does anything make them by itself?"""
    how, text = hand.use("pocket_apps", {})
    state_ = next((a.get("process") for a in json.loads(text)["apps"] if a["app"] == "backup-daemon"), None) if how == "done" else "?"
    if state_ == "?":
        return ""
    return (" Backups are not made on a schedule here (ENABLE_BACKUP_DAEMON in .env, docs/BACKUPS.md), so there is one only of what somebody has backed up." if not state_ else
            f" The backup service is {state_}. It makes one of each app on its days; an app that is new has none before that. Its log is on the page Logs.")


# "Write ..., and I ask you before I start." is for the owner. A small model repeats it as its answer.
HINT = re.compile(r'\s*Write "[^"\n]*", and I [^.\n]*\.')


def for_model(text):
    return HINT.sub("", text)


def why(known, hand, text, whole):
    """The state of one app and, if it doesn't work, what its log names as the reason and a restart if that can help."""
    line, also, service, wrong, lines = state(text)
    reason = cause(lines) if wrong else None
    if reason:
        line += f" Its log says {reason}."
    if not wrong:
        line += more(text)
    line += also
    hand.say(line)
    if not whole:
        return False, line
    if not wrong or known.calm:
        return True, line
    if not known.mend:
        if service:
            hand.say(f' Write "{rules.title("pocket_restart_service", {"service": service})}", and I ask you before I start.')
        return True, line
    # A reason that is not known here is a matter for the model, if there is one.
    if not service or not (reason or not hand.model):
        if not hand.model:
            hand.say(" A restart alone will not help. The page Logs of this panel has the whole log.")
        return not hand.model, line
    how, said = hand.use("pocket_restart_service", {"service": service, "reason": line.removesuffix(also)})
    hand.say(after(how, said, known.app, service, hand))
    return True, line


def after(how, said, app, service, hand):
    """What became of a restart: seen, not assumed."""
    if how == "no":
        return "All right, nothing was changed."
    if how != "done":
        return "It was not restarted. " + base.one_line(said, 300)
    name, end = NOT_ME.get(app, app) or service, time.monotonic() + 60
    while time.monotonic() < end:
        ok, text = hand.peek("pocket_app", {"app": name})
        if not ok or not state(text)[3]:
            break
        time.sleep(2)
    how, text = hand.use("pocket_app", {"app": name})
    return "It was restarted. " + ("".join(state(text)[:2]) if how == "done" else "Look in a minute whether it works.")


def work(said):
    return json.JSONDecoder().raw_decode(said)[0]["work"][0]


def carry_out(known, hand):
    """(was it done, sentences)"""
    title = rules.title(known.name, known.args)
    if known.how:
        return False, f'Write "{title}", and I do it after you have said yes. {rules.what(known.name, known.args)}'
    how, said = hand.use(known.name, known.args)
    if known.name == "pocket_restart_service":
        return how == "done", after(how, said, known.app, known.args["service"], hand)
    if how == "no":
        return False, "All right, nothing was changed."
    if how == "refused":
        return False, base.one_line(said, 400)
    if how != "done":
        text = f"{title}: this did not work. The line above says why when you open it."
        if known.name == "pocket_update_app":
            if "there is no update for" in said:
                text = f"There is no update for {label(known.app)}."
            how, said = hand.use("pocket_app", {"app": known.args["app"]})
            text += " " + state(said)[0] + more(said) if how == "done" else ""
        return False, text
    try:
        done = work(said)
    except (ValueError, KeyError, IndexError, TypeError):
        return False, "It was started and goes on in the background. " + base.one_line(said.split(". ")[0], 200) + "."
    took = str(done.get("took", "0 min 0 s")).removeprefix("0 min ")
    took = "" if took == "0 s" else f" It took {took}."
    if known.name == "pocket_update_app":
        m = re.search(r"from (\S+) to (\S+)", done["what"])
        how, said = hand.use("pocket_app", {"app": known.app})
        return True, f"{upper(label(known.app))} was updated" + (f" from {m[1]} to {m[2]}" if m else "") + "." + took + (" " + state(said)[0] if how == "done" else "")
    if known.name == "pocket_restart_stack":
        how, said = hand.use("pocket_problems", {})
        return True, "Everything was restarted." + took + (" " + problems(json.loads(said)) if how == "done" else "")
    how, said = hand.use("pocket_backups_list", {})
    text = "The backup is made." + took
    if how == "done":
        text += " " + backup(json.loads(said), known.app)
    return True, text + (' The chat is not in it: for that write "Make a backup of the chat".' if known.args.get("app") == "all" else "")


GOOD = re.compile(r"\b(?:valid|intact|good|fine|ok(?:ay)?|complete|usable|healthy|reliable|undamaged|verified|proven|(?:can|could) be (?:\w+ )?(?:restored|read back|used)|works?|gültig|intakt|in ordnung|vollständig|fehlerfrei|"
                  r"brauchbar|unbeschädigt|geprüft|wiederhergestellt werden|valides?|intactes?|complètes?|fiables?|(?:peut|peuvent) être restaurée?s?|válid[ao]s?|intact[ao]s?|complet[ao]s?|valid[oi]|integr[oi]|geldig|in orde)\b", re.I)
UNSURE = re.compile(r"\b(?:not|no|never|nobody|none|cannot|can't|isn't|aren't|doesn't|don't|whether|if|should|good to|nicht|kein\w*|ob|niemand|pas|aucune?|si|não|non|nessun\w*|niet|geen|of)\b", re.I)


def vouches(text):
    """Does this text of a model call a backup good? "Of" is Dutch for "whether" and an English word, so it only counts as Dutch."""
    for sentence in re.split(r"(?<=[.!?])\s+|\n", text):
        unsure = {m.lower() for m in UNSURE.findall(sentence)} - ({"of"} if re.search(r"\b(?:the|is|backups?)\b", sentence, re.I) else set())
        if COPY.search(sentence) and GOOD.search(sentence) and not unsure:
            return sentence
    return None


def proof(how, said, app):
    if how == "refused":
        return base.one_line(said, 300)
    of = label("chat" if app == "matrix" else app) if app else None
    try:
        done = work(said)
    except (ValueError, KeyError, IndexError, TypeError):
        return "The check goes on in the background. Ask again in some minutes." if "goes on in the background" in said else "The check gave no answer that could be read. The line above has what came."
    bad = [(m[1], m[2], m[3]) for ln in lines_of(said) for m in [re.match(r"\[!\] ([\w-]+): NOT proven \(([^)]*)\): (.*)", ln)] if m]
    none, failed = [label(n) for n, result, _ in bad if result == "missing"], [f"{upper(label(n))}: {base.one_line(why_, 160).rstrip('.')}." for n, result, why_ in bad if result != "missing"]
    # What the script says of each one in words of its own. "Checksum" is no fault, and no proof.
    rows, cut = lines_of(said), "older lines left out" in said

    def those(pattern):
        return list(dict.fromkeys(m[1] for ln in rows for m in [re.match(pattern, ln)] if m))
    good, sealed, void, gone = (those(r"\[\+\] ([\w-]+): proven"), those(r"\[!\] ([\w-]+): checksum is right, but NOT proven"), those(r"\[!\] ([\w-]+): nothing to prove"),
                                those(r"\[!\] ([\w-]+): the app on this phone HAS NO DATA"))
    blind = those(r"\[\+\] ([\w-]+): proven: .*keeps no database")
    names = [listed(map(label, x)) if x else "" for x in (good, sealed, void, blind)]
    more = " ".join(filter(None, [
        f"The newest backup{' of ' + names[1] + ' is' if len(sealed) == 1 else 's of ' + names[1] + ' are'} encrypted, so only the checksum was compared, and nobody has looked into {'it' if len(sealed) == 1 else 'them'}. "
        "docs/BACKUPS.md says how to do that with your private key." if sealed else "",
        f"No backup of {names[2]} has any data. That is fine if the app has never run." if void else "",
        f"{upper(names[3])} {'keeps' if len(blind) == 1 else 'keep'} no database: the files are there, and nobody has looked into them." if blind else "",
        has_lost(gone) if gone else ""]))
    if how == "done":
        if cut or not (good or sealed or void):
            return "The check found no fault. The line above has all of it when you open it."
        first = "" if not good else f"The newest backup of {of} can be read back." if of else "The newest backups can all be read back." if not sealed and not void else (
            f"The newest backup{'' if len(good) == 1 else 's'} of {names[0]} can be read back.")
        return " ".join(filter(None, [first, "It was unpacked, and its databases were checked." if len(good) > len(blind) else "", more]))
    if "failed" not in str(done.get("state")):
        return f"The check ended without a result: {done.get('state')}."
    if any(result == "no key" for _, result, _ in bad):
        return no_key([n for n, result, _ in bad if result == "no key"]) + " So there is nothing to check."
    if of and none:
        return f"There is no backup of {of}, so there is nothing to check."
    # After a failure the script goes back to an older one that it can read, and keeps that.
    for m in [m for ln in rows for m in [re.match(r"\[\+\] ([\w-]+): this one is proven, and is kept: (\S+)", ln)] if m]:
        failed.append(f"An older one, from {when(taken(m[2])).removeprefix('on ')}, can be read back, and is kept.")
    if (good and not of or gone and not failed) and not cut:
        return " ".join(filter(None, ["Not every backup passed the check. " + " ".join(failed) if failed else "", f"The newest backup{'' if len(good) == 1 else 's'} of {names[0]} can be read back." if good else "",
                                      f"There is none of {listed(none)}." if none else "", more]))
    return (("Not every backup passed the check." if not of else f"The newest backup of {of} did not pass the check.") + (" " + " ".join(failed) if failed else "")
            + (f" There is none of {listed(none)}." if none else "") + ("" if of and failed else " The line above has all of it when you open it.") + (" " + more if more else ""))


def restore(known, hand):
    first = "I can't bring a backup back, only you can, because it replaces what is there now."
    there = " docs/RESTORE_AND_ROTATION.md has the steps."
    if not known.app:
        return first + there + " Name the app, and I tell you the commands."
    app = "chat" if known.app == "matrix" else known.app
    if app == "system":
        return first + there
    how, said = hand.use("pocket_backups_list", {})
    try:
        rows = json.loads(said) if how == "done" else {}
        text = f"{first} {backup(rows, app)}"
        if not any(b["of"] == app for b in rows["backups"]):
            return text
        how, said = hand.use("pocket_restore_describe", {"app": app})
        commands = re.findall(r"(?m)^\d\. (bash .+)$", said) if how == "done" else []
        if len(commands) != 2:
            return text + there
        many = next(b["count"] for b in rows["backups"] if b["of"] == app) > 1
        older = many and re.search(r"For an older one use (--from=\S+|--db=\S+)", said)
        return (f"{text}\nIn Termux, in the pocket-homeserver folder:\n1. `{commands[0]}`\nThis only checks the backup.\n2. `{commands[1]}`\n"
                "This puts it in place; what is there now is kept next to it. What was entered since then is not in the backup."
                + (" These commands take the backup that is kept from before the database became so much smaller. If you have tidied up and all is well, leave --from out, and the newest one is taken."
                   if " --from=" in commands[0] else f" For an older one add {older[1]} to both; the page Backups has the names of the files." if older else ""))
    except (ValueError, KeyError, TypeError, AttributeError, IndexError):
        return first + there


# ── Jobs ─────────────────────────────────────────────────────────────────────
READY = {"morning": ["problems", "storage", "battery", "backup", "updates"], "backups": ["backup", "proof"], "faults": ["problems"], "updates": ["updates"]}


# What a check of the backups says every week on a phone where nothing is wrong.
NO_NEWS = re.compile(r"(?:The newest backups? (?:of [^.]+ )?can (?:all )?be read back|It was unpacked, and its databases were checked|The check found no fault|The line above has all of it when you open it"
                     r"|The newest backups? of [^.]+ encrypted, so only [^.]+|docs/BACKUPS\.md says how to do that with your private key|No backup of [^.]+ has any data|That is fine if the app has never run"
                     r"|[A-Z][^.]+ keeps? no database: [^.]+)\.\s*")


def worth(kind, line):
    """What of an answer is worth a message, in short, or None."""
    if kind == "storage":
        return "The storage is almost full." if "That is little." in line else None
    if kind == "battery":
        return "The battery is too hot." if "too hot: the limit" in line else None
    if kind == "proof":
        return base.one_line(re.sub(r"There is none of", "There is no backup of", NO_NEWS.sub("", line)) if line.startswith(("The newest backup", "It was", "No backup")) or " has lost its data" in line else line, 200) or None
    if kind == "open":
        return base.one_line(line.split(". docs/")[0], 200).rstrip(".") + "." if line.startswith(("Yes: everybody", "Nobody knows")) or " open to everybody, without a sign-in, when " in line else None
    if kind == "updates":
        names = re.findall(r"There is an update for ([^,]+),", line) + ["pocket-homeserver itself"] * ("There is a new version of pocket-homeserver" in line)
        return f"There {'is an update' if len(names) == 1 else 'are updates'} for {listed(names)}." if names else None
    if kind not in ("backup", "missing"):
        return None
    m, old = re.search(r"There is no backup (?:yet|of [^.]+)", line), re.match(r"The last backup was made .*?, (\d+) days ago", line)
    locked = re.search(r"([A-Z][^.]* are in no backup|Nothing new of [^.]+ is saved), because they are only saved encrypted", line)
    lost, useless = re.search(r"([A-Z][^.]* ha(?:s|ve) lost (?:its|their) data) on this phone", line), re.findall(r"(The newest backup of [^.:]+ is (?:without its data|damaged)(?=:)|The database of [^.:]+ is less than half as large as before)", line)
    return " ".join(filter(None, [lost[1] + "." if lost else None, *(x + "." for x in useless[:3]), f"The last backup is {old[1]} days old." if old and int(old[1]) > 7 else None, m[0] + "." if m else None,
                                  locked[1] + "." if locked else None])) or None


def job(ident, task, here):
    """What plain code can do of a job: a Known, or None. A ready-made one is known as long as its task is the one that it came with."""
    if any(r["id"] == ident and r["task"] == task for r in jobs.READY):
        return Known("look", kinds=READY[ident], calm=True, ready=True)
    known = understand(task, here)
    if known:
        known.calm = True            # duties() repairs, not the answer to a question
    return known


def duties(known, hand, broken, may):
    """A job: the looks, then why each broken service is down, and what the ticks of the job allow. Returns True if nothing is left for a model."""
    whole, _ = answer(known, hand)
    if known.what != "look":
        return whole
    for service in broken[:3] if "problems" in known.kinds else [known.app] if known.app in broken and "app" in known.kinds else []:
        how, text = hand.use("pocket_app", {"app": NOT_ME.get(service, service)})
        try:
            line, _, restart, wrong, lines = state(text)
        except (ValueError, KeyError, TypeError, AttributeError):
            continue
        if not wrong:
            continue
        reason = cause(lines)
        if "problems" in known.kinds:
            hand.say(f"\n\n{upper(label(service))}: " + (f"its log says {reason}." if reason else "its log names no reason that I know."))
        if "repair" in may and restart and (reason or not hand.model):
            how, said = hand.use("pocket_restart_service", {"service": restart, "reason": line})
            hand.say(" " + after(how, said, service, restart, hand))
        elif hand.model:
            whole = whole and bool(reason) and "repair" not in may
    if "updates" in known.kinds and "update" in may and "updates" in hand.read:
        rows = [u["app"] for u in json.loads(hand.read["updates"])["updates"] if "update-app.sh" in u["how"] or "pocket_update_app" in u["how"]]
        done = [carry_out(Known("do", name="pocket_update_app", args={"app": app}, app=app), hand) for app in rows[:3]]
        for _, text in done:
            hand.say("\n\n" + text)
        if done and all(ok for ok, _ in done) and len(done) == len(json.loads(hand.read["updates"])["updates"]):
            hand.worth[:] = [w for w in hand.worth if "update" not in w]
    return whole


def overview(hand, question="", app=None):
    """When a question is in another language: the state, of all or of the app that it names, before a model says it in that language.
    Only what the question is about, if a word tells it: a small model that got everything answered "when was the last backup" with the oldest."""
    found = []
    kinds = ("backup",) if COPY.search(question) else ("updates",) if NEWER.search(question) else ("problems", "storage", "battery", "backup")
    if app and len(kinds) > 1:
        how, text = hand.use("pocket_app", {"app": NOT_ME.get(app, app)})
        try:
            line, also, _, wrong, lines = state(text)
            return line + (f" Its log says {cause(lines)}." if wrong and cause(lines) else "") + more(text) + also
        except (ValueError, KeyError, TypeError, AttributeError):
            return f"{upper(label(app))} is not installed here." if "is not installed" in text else ""
    for kind in kinds:
        how, text = hand.use(LOOK[kind], {}) if kind != "battery" else (how, text)
        try:
            found.append(SENTENCES[kind](json.loads(text), app) if how == "done" else "")
        except (ValueError, KeyError, TypeError, AttributeError, IndexError):
            pass
    return "\n".join(filter(None, found))
