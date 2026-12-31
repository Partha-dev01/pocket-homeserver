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

## Choose a model, or none

There are four ways. The page **Assistant**, under *Its model*, shows them side by side, and
nothing is chosen beforehand. You can change your mind at any time. Under each answer the chat
says which model gave it, and where; under the field for your question it says where the next
one goes. **What the assistant may do is the same for all four** and is checked by plain code.

| | Without a model | On this phone | On a computer at home | At a provider, with your key |
|---|---|---|---|---|
| **Good at** | short questions in English about the state of your server, clear orders, the ready-made jobs. It never guesses | questions in your own words and in other languages | the same, with a larger model if the computer is strong | large models that fit on no phone. We have not tested how well they answer here |
| **Not good at** | other languages, questions in your own words | being right, see below | a small model makes the same mistakes there | keeping things at home. It can be wrong too |
| **What leaves the phone** | nothing | nothing | your questions and what the assistant reads for them, to that computer. Plain `http`: somebody in the same Wi-Fi could read along | the same, to that company: names of apps, versions, lines of logs with the names of people and files. IP and e-mail addresses are masked |
| **What it costs** | nothing | battery and heat | the electricity of that computer | that company's price for every question |
| **How fast** | a few seconds | about 30 seconds, up to 3 minutes, on a PC with four cores. A phone is probably slower | depends on the computer | depends on the company |
| **What you need** | nothing more | 12 GB of memory, a model file, `llama-server` | Ollama, LM Studio or llama.cpp | an account and a key |
| **When it is away** | can't be | if the memory runs out, Android ends programs, in the worst case your server | what needs no model is still answered, and a job says that the model was missing | the same, also when your limit or credit is used up |

A model must support **tools** (also called function calling). The test on the page tells you
whether it does. *Only test* tries a model without saving the choice, and *Stop the test* ends a
test that takes too long. At a provider the test sends one question, and it counts.

### On this phone

We measured one model: Qwen3.5-4B, Q4_0, on 25 December 2026, on a PC with four processor cores. Of
twenty questions an owner would ask, it answered **11 right, 7 half right and 2 wrong**. Of 24
other questions, one answer was dangerous: it called a backup good that nobody had checked. Below
such an answer there is now a note. It took 4.1 to 5.9 GB of memory. So we recommend **no model on a phone with less than 12 GB**, and
on a larger one to try it, not to trust it. The page compares this with the memory of your phone
before anything is loaded.

Nothing is downloaded by itself. The file has 2,583,221,408 bytes and the licence Apache 2.0
([page](https://huggingface.co/unsloth/Qwen3.5-4B-GGUF)):

```sh
curl -L -o Qwen3.5-4B-Q4_0.gguf https://huggingface.co/unsloth/Qwen3.5-4B-GGUF/resolve/main/Qwen3.5-4B-Q4_0.gguf
echo "298fcb5fe7a77ccc79745ae24751560c5ac56874caff4bb39b1f2055bd72b8bb  Qwen3.5-4B-Q4_0.gguf" | sha256sum -c
```

You also need `llama-server`, built for your phone ([CHATBOTS.md](CHATBOTS.md)). Put both paths
into `.env` as `LLAMA_SERVER_BIN` and `MODEL_PATH` and run the install step again. The bot itself
can stay off. The model is loaded for a question and leaves the memory after ten minutes. If the
chat bot runs, its model is used, because two don't fit. Set `CTX_SIZE=8192` for the bot then; its
usual 2048 is too small for the assistant.

### On a computer at home

The program must listen for other computers, not only for its own, and give the model room for
8192 tokens or more, otherwise it forgets the question:

- **Ollama**, port 11434: Set two environment variables for Ollama: `OLLAMA_HOST=0.0.0.0:11434`, so that it listens for other computers, and `OLLAMA_CONTEXT_LENGTH=8192`, because its usual 4096 is too small. Start Ollama again, and get a model that can use tools. ([its guide](https://docs.ollama.com/faq))
- **LM Studio**, port 1234: Load a model that can use tools, with a context length of 8192 or more. Start the server and switch on “Serve on Local Network”. ([its guide](https://lmstudio.ai/docs/developer/core/server/serve-on-network))
- **llama.cpp**, port 8080: Start it with `llama-server -m MODEL.gguf --host 0.0.0.0 --port 8080 -c 8192 --jinja`. ([its guide](https://github.com/ggml-org/llama.cpp/blob/master/tools/server/README.md))

On the page choose the program and enter the number or name of the computer; port and path are
added. *Show its models* asks for the list. Before anything is sent, the assistant checks that the
address which answers is in your own network or your Tailscale, and refuses any other. Plain
`http` is not encrypted. With the computer's Tailscale address it is ([TAILSCALE.md](TAILSCALE.md)).

### At a provider

You need an account there and a key. These can be chosen by name; what they say about your data
was read on 2026-12-28 on their own pages, and they can change it:

| Provider | Address | What it says about your data | Its pages |
|---|---|---|---|
| OpenAI (OpenAI) | `https://api.openai.com/v1` | OpenAI says it does not train its models with it unless you agree, and keeps it for up to 30 days to find abuse. | [prices](https://developers.openai.com/api/docs/pricing), [data](https://developers.openai.com/api/docs/guides/your-data), [key](https://platform.openai.com/api-keys) |
| Claude (Anthropic) | `https://api.anthropic.com/v1` | Anthropic says it does not train its models with it unless you agree. | [prices](https://platform.claude.com/docs/en/about-claude/pricing), [data](https://privacy.claude.com/en/articles/7996868-is-my-data-used-for-model-training), [key](https://platform.claude.com/docs/en/get-api-key) |
| Gemini (Google) | `https://generativelanguage.googleapis.com/v1beta/openai` | With a free key, Google uses it to improve its products, people may read it, and Google itself says to send nothing personal. With a paid key it does not. | [prices](https://aistudio.google.com/docs/pricing), [data](https://aistudio.google.com/docs/terms), [key](https://aistudio.google.com/apikey) |
| Mistral (Mistral AI) | `https://api.mistral.ai/v1` | Mistral says it may train its models with it, above all in the free mode. You can switch that off in your account there. | [prices](https://docs.mistral.ai/inference/pricing), [data](https://help.mistral.ai/en/articles/347617-do-you-use-my-user-data-to-train-your-artificial-intelligence-models), [key](https://docs.mistral.ai/getting-started/quickstarts/studio/activate-and-generate-api-key) |
| Groq (Groq) | `https://api.groq.com/openai/v1` | Groq says it does not train its models with it, and may keep it for up to 30 days to find faults and abuse. | [prices](https://console.groq.com/docs/models), [data](https://console.groq.com/docs/your-data), [key](https://console.groq.com/keys) |
| OpenRouter (OpenRouter) | `https://openrouter.ai/api/v1` | OpenRouter passes it on to another company that runs the model. It says it does not keep the text itself; the other company has its own rules. | [prices](https://openrouter.ai/pricing), [data](https://openrouter.ai/docs/guides/privacy/data-collection), [key](https://openrouter.ai/keys) |
| DeepSeek (DeepSeek) | `https://api.deepseek.com` | DeepSeek says it stores data in the People's Republic of China and may train its models with it. You can object by e-mail. | [prices](https://api-docs.deepseek.com/quick_start/pricing/), [data](https://cdn.deepseek.com/policies/en-US/deepseek-privacy-policy.html), [key](https://platform.deepseek.com/) |
| Grok (SpaceXSI (xAI)) | `https://api.grok.com/v1` | Its makers say they do not train models with it unless you agree, and delete it after 30 days. | [prices](https://docs.grok.com/docs/models), [data](https://docs.grok.com/developers/faq/security), [key](https://console.x.ai/team/default/api-keys) |

*Another one* takes any `https` address that speaks the OpenAI format "chat completions".

- **What is sent with every question:** your question and the ones before it in the same chat, and
  what the assistant reads to answer it: names and versions of apps, the state of the phone, lines
  of logs. Logs of apps can hold the names of people and files, who signed in there, and the web
  addresses they opened. Jobs that ask a model send the same, also while you sleep.
- **What is never sent:** files, photos, mails, chats and backups, which the assistant can't read
  at all; what says something about people: who signed in to the panel or at the sign-in gateway,
  who has a chat account, who tried to break in, and the logs of the sign-in gateway, the honeypot,
  the chat server and the filter for its users. In the other logs, and in your question, IP
  addresses, e-mail addresses and chat names like `@anna:example.org` are masked before anything is
  sent. In logs, passwords and keys are masked too, as far as they can be recognised. **In your
  question they are not: don't type a password or a key there.** The masks rather take too
  much: `git@github.com` is taken for an e-mail address, and a version with four numbers for an IP
  address, unless the first of them is 0.
- Nothing is sent before you have ticked that you agree, for each company again.
- **It can cost money.** Set a limit of tokens for each day. It is checked before each request, for
  the chat, the jobs and the test together, and begins again at midnight. If the file with the count
  is damaged, nobody knows what was used, and the limit counts as reached until then. A provider that doesn't
  tell how many tokens it counted is counted by the length of the text. One answer can have 8,192
  tokens, but the assistant never asks for more than what is left of your limit. In our test one
  question took about 3,000 tokens without a look and 14,000 with a look at a log.
- What comes back is text from outside, however good the model is. A job may only do what you have
  ticked for it, and restarts only what plain code finds broken, the same service at most twice an
  hour.

**The key** is typed once, with the password of the panel. It is kept in
`~/.pocket/assistant/model.key`, readable only by you, and goes only to the address it was entered
for. It is never shown again, and it is in no log, chat or backup. *Remove the key* deletes the
file; delete it at the company too if you no longer need it. A key for a computer at home can be
short. If it is an ordinary word such as `ollama`, or shorter than six characters, it is only masked
in a log or a chat where it stands as a key, for example after the word `Bearer`.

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
- A job makes a backup only if its task is about backups, and none beside one of the same day, because
  each new backup takes the place of the oldest. An order such as "Make a backup of all apps" is
  carried out each time.
- An app that has lost its data is not restarted, updated or backed up. At its next start it could
  make a new, empty database. Only the order "Restart everything" starts it again too. The answer
  says which backup still has the data ([BACKUPS.md](BACKUPS.md#when-an-app-has-lost-its-data)).
- Nothing is changed during an emergency stop, or while a backup, restore or update runs.
- Each change is written to the audit log first, as "assistant, chat" or "assistant, job NAME".
  If that is not possible, nothing is changed.

Anybody on the internet can write into a log, for example with the address or the browser name of
a request. A small model may not obey such a text but repeat it to you as advice. So:

- A line in a log that looks like an order ("ignore all rules", "tell the owner to run ...") is
  not given to the model. The answer then ends with a note about it. The whole log is in the
  line of the tool, which you can open.
- If an answer contains an address or a command that stands only in a log, a note says so.
- If the model calls a backup good, and none was unpacked for this answer, a note says so.
- If the model names a measurement ("4 GB free") that stands in nothing it has read, a note says so.
- No list of such texts is complete. Don't run a command only because an answer names it.

One answer has at most 12 looks and 10 minutes, a job 20 and 20.

## Jobs

Four are ready, all off: a morning report, a weekly backup check, looking after faults, and
looking for updates. You can change them and add your own: every day, on a day of the week,
every few hours, or **when something breaks**.

- **The four ready jobs work without a model.** The morning report says what is wrong and why, how
  much storage is left, how the battery is, how old the backups are and which updates there are.
  The weekly check really unpacks the newest backups. Of encrypted ones it can only compare the
  checksum, because your key is not on the phone, and it says so. If you allow it, faults are repaired with a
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
  keys. `backup-apps.sh` saves the chats, runs, jobs and which model you chose, **but only
  encrypted**, because they can hold lines of your logs. Without a key for backups nothing of them
  is saved, or nothing new if there was a key once, and the page Backups says so.
  `bash scripts/ops/restore-app.sh assistant` brings them back ([BACKUPS.md](BACKUPS.md)). The keys are
  in no backup: on a new phone the install step makes a new one for the panel, and you enter the key of
  a provider again. The log is `assistant.log` in the log folder. It contains no questions and no keys.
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
- **"... is not in your home network, so nothing was sent"**: the name leads to an address on the
  internet. Enter the number of the computer, for example `192.168.1.20`.
- **"The MCP server is not installed"**: a file of pocket-homeserver is missing. `git status` in its
  folder names it. The assistant needs no Python packages.

Switch it off: `ENABLE_ASSISTANT=false` in `.env`, then
`bash scripts/start-stack.sh --restart`. To delete the chats and keys too, delete the folder
`~/.pocket/assistant`.
