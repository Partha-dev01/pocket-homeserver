# Assistant (optional)

A page in the admin panel where you can ask your server questions: "Why is my RSS reader
down?" It looks by itself, answers in plain words, and asks you before it changes anything. It
can also do jobs without you, such as a report every morning.

It is **off** in a new install. The service, its tools, the jobs and the chats are on your
phone. Only the language model can be somewhere else, if you want that.

**Know this first:** a model small enough for a phone is slow and makes mistakes. It can
overlook something or draw a wrong conclusion. So nothing important depends on it: what the
state of your server is, noticing a fault, the permissions and all limits are plain code. On a
phone, one answer of a model can take several minutes. A model on a computer at home is faster
and better.

## Switch it on

```sh
# in .env
ENABLE_ASSISTANT=true
# then
bash scripts/steps/91-install-assistant.sh
```

Then open the admin panel, page **Assistant**, and ask something. Run the step again after
every change to these settings. `ENABLE_MCP` can stay off: it is for other AI programs.

## What it answers without a model

Short questions in English about the state of your server. The answer takes seconds and is made
from what the tools say, also when a model is chosen:

- Is everything all right? Why is FreshRSS down? Is Navidrome running? Why is my server slow?
- When was the last backup made? Which of my apps have no backup? Can the backup of Memos be read back?
- Are there updates for my apps? Which apps are installed? What does the log of the web server say?
- How much storage is left? How full is the battery? Can strangers see any of my pages?
- Who signed in to the panel? What did you change today?

And clear orders: "Restart Navidrome", "Make a backup of all apps", "Update Memos". It asks you
first, as always. For what it never does, such as deleting or restoring, it tells you where you
can do it.

It answers by itself only if it knows every word of the question. If some words are left, it
says the facts first, and the model gets them and answers the rest. Without a model it tells you
which words it did not understand. An order with "not", "except", "if" or "tomorrow" is not
carried out without a model.

**In another language than English** you can ask, but not give orders. A question gets the facts in
English, and the model says them in your language. An order gets the English sentence to write
instead, with or without a model: a small model guesses what you mean, and asks for the wrong thing.

## Choose a model

It must support **tools** (also called function calling). The test on the page tells you
whether it does. All three ways use the OpenAI format.

| Where | What you need | What leaves your house |
|---|---|---|
| On this phone | a `llama-server` from llama.cpp and a model file (GGUF): `LLAMA_SERVER_BIN` and `MODEL_PATH` in `.env`, as for the [chat bot](CHATBOTS.md). The bot itself can stay off | nothing |
| On a computer at home | Ollama (`http://ADDRESS:11434/v1`), LM Studio (`http://ADDRESS:1234/v1`) or `llama-server`. The program must listen for other computers, not only for its own | nothing; it goes through your home network |
| At a provider | an `https` address and a key | your questions, and what the assistant reads to answer them: names of apps, versions, log lines. Logs can contain names and IP addresses |

- **On this phone:** the model is loaded for a question and leaves the memory after ten
  minutes. If the chat bot runs, its model is used, because two don't fit. Set `CTX_SIZE=8192`
  for the bot then; its usual 2048 is too small for the assistant.
- **Ollama** can give a model too little room (its context length). Start it with
  `OLLAMA_CONTEXT_LENGTH=8192` or more, otherwise it forgets the question.
- **The key** is stored in `~/.pocket/assistant/model.key`, readable only by you. It is never
  shown again and never logged. If you change the address to another host, it is deleted.

## What it may do

| | In the chat | In a job |
|---|---|---|
| **Look:** state, logs, backups, updates | by itself | always |
| **Repair:** restart a service or everything, make a backup | asks each time | only if you ticked "may repair" for this job |
| **Update** an app, with a backup first and a way back | asks each time | only if you ticked "may update", and only in the hours you set |
| Emergency stop, deleting, restoring, users, passwords, websites, settings, shell | never | never |

The question tells you exactly what will happen; that text comes from the program. Only the
reason below it is written by the model. No answer within ten minutes means no.

Plain code checks each step, whatever the model says or a text in a log tells it to do:

- A tool that is not in the list in `scripts/assistant/rules.py` is not called.
- The same service is restarted at most twice an hour. After that a job stops and reports.
- A job restarts only what a check finds broken at that moment.
- Nothing is changed during an emergency stop, or while a backup, restore or update runs.
- Each change is written to the audit log first, as "assistant, chat" or "assistant, job NAME".
  If that is not possible, nothing is changed.

Anybody on the internet can write into a log, for example with the address or the browser name of
a request. A small model may not obey such a text but repeat it to you as advice. So:

- A line in a log that looks like an order ("ignore all rules", "tell the owner to run ...") is
  not given to the model. The answer then ends with a note about it. The whole log is in the
  line of the tool, which you can open.
- If an answer contains an address or a command that stands only in a log, a note says so.
- If the model names a measurement ("4 GB free") that stands in nothing it has read, a note says so.
- No list of such texts is complete. Don't run a command only because an answer names it.

One answer has at most 12 looks and 10 minutes, a job 20 and 20.

## Jobs

Four are ready, all off: a morning report, a weekly backup check, looking after faults, and
looking for updates. You can change them and add your own: every day, on a day of the week,
every few hours, or **when something breaks**.

- **The four ready jobs work without a model.** The morning report says what is wrong and why, how
  much storage is left, how the battery is, how old the backups are and which updates there are.
  The weekly check really unpacks the newest backups. If you allow it, faults are repaired with a
  restart and updates are installed, by plain code and with the same limits.
- A model is asked only for what is left: a fault whose log names no known reason, or a task in your
  own words that plain code does not understand. If it can't be reached, the report says so.
- A job in your own words can be a clear order too: "Make a backup of all apps", every week, with
  "may repair" ticked.
- "When something breaks" uses the checks of the watchdog, or looks itself every 15 minutes if
  the watchdog doesn't run. The same problem starts at most three runs a day.
- If the phone was off at the time of a job, it runs once afterwards.
- A job is skipped when the battery is hot, or low and not charging, if the phone tells
  (`ALERT_BATTERY_HOT`, `ALERT_BATTERY_LOW`; without them 45 °C and 20 %).
- Reports are on the page. If `scripts/ops/alerts.sh` has a channel, you get them there too.
- **Pause all jobs** stops them all, also one that is running. A change that has begun is
  finished.

Clock times are in the time zone from `TZ` in `.env`.

## Files, memory, problems

- `~/.pocket/assistant/`: the chats (the last 50), runs (the last 30 of each job), jobs and
  keys. `backup-apps.sh` saves the chats, runs, jobs and which model you chose, and
  `bash scripts/ops/restore-app.sh assistant` brings them back ([BACKUPS.md](BACKUPS.md)). The
  keys are in no backup: on a new phone the install step makes a new one for the panel, and you
  enter the key of a provider again. The log is `assistant.log` in the log folder. It contains no
  questions and no keys.
- The service takes about 30 MB of memory. The tools (the MCP server) take about as much again
  or more while they are used, and for five minutes after. A model on the phone takes the size
  of its file and more. It is ended ten minutes after the last answer, and when the assistant
  ends.
- **"The system lets this program use only 2 of 8 processor cores now"**: phones do that with
  programs in the background. A model on the phone then needs minutes for an answer. Try it with
  the screen on.
- **"The model can't be reached"**: is the computer on, and does its program listen on the
  network? Try `curl http://ADDRESS:PORT/v1/models` in Termux.
- **"This model can't use tools"**: choose another one.
- **"The MCP server is not installed"**: run the install step again and read what it prints.

Switch it off: `ENABLE_ASSISTANT=false` in `.env`, then
`bash scripts/start-stack.sh --restart`. To delete the chats and keys too, delete the folder
`~/.pocket/assistant`.
