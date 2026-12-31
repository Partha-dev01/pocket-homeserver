# MCP server: let an AI look after your server

With this optional module an AI client can look at your server and, if you allow it, repair it.
You ask in plain words: "Why is my RSS reader down?", "Is there a backup of my passwords?",
"Restart the bookmarks". It works with Claude Code, Claude Desktop, claude.ai and every other
client that speaks the **Model Context Protocol** (MCP).

It is off in a new install, and it only looks until you allow more.

- The AI gets a fixed list of tools, no shell. Every tool that changes something runs a script
  from `scripts/` that you could also start yourself.
- What the AI reads (names of apps, states, parts of logs) goes to the company that runs it.
  Passwords and keys are masked. Names, mail addresses and IP addresses are not.
- Every call is written to the same log as the actions of the admin panel.

The server is [`scripts/mcp/pocket-mcp.py`](../scripts/mcp/pocket-mcp.py). Why it is built the
way it is: [MCP_SERVER_SPEC.md](MCP_SERVER_SPEC.md).

## Switch it on

In `.env`, or with `./setup.sh`:

```sh
ENABLE_MCP=true
MCP_TRANSPORT=stdio        # over SSH (recommended) | http | both
```

Then, in Termux:

```sh
bash scripts/steps/87-install-mcp.sh
```

It copies the server to `~/pocket-mcp`. Run this step again after each change to an `MCP_` line in
`.env`, and after an update of pocket-homeserver.

**What it needs:**

| | Needs |
|---|---|
| over SSH (`stdio`), and for the [assistant](ASSISTANT.md) in the panel | nothing more than Python |
| over the internet (`http`, `both`) | the official MCP SDK. A part of it, `pydantic-core`, is written in Rust, and there is no ready-made package for Android. pip builds it on the phone: `pkg install rust binutils` first, and patience |

With `both`, the way over SSH is set up even if the SDK can't be installed. If the SDK is there, it is
used over SSH too. The tools, their limits and their answers are the same.

## Connect over SSH (recommended)

Your SSH access to the phone is the sign-in. Nothing new can be reached from the internet.
[ANDROID.md](ANDROID.md#ssh-work-on-the-phone-from-a-computer) shows how to set up SSH.
`phone` below is the name from your `~/.ssh/config`.

**Claude Code:**

```sh
claude mcp add pocket -- ssh phone pocket-mcp
```

**Claude Desktop** (`claude_desktop_config.json`) and most other clients:

```json
{
  "mcpServers": {
    "pocket": { "command": "ssh", "args": ["phone", "pocket-mcp"] }
  }
}
```

If the client says that the server ended, run `ssh phone pocket-mcp` by hand and read what it
prints.

## Connect over the internet (optional)

Only for clients that can't use SSH, such as claude.ai. It publishes an address, so three locks
are in front of it. Each one alone refuses a stranger:

| Lock | Where | Refuses |
|---|---|---|
| 1. Cloudflare Access was passed | Caddy, `403` | requests that did not come through an Access policy |
| 2. The Access token is genuine | the server | forged or expired tokens, and tokens for another address |
| 3. The key of this server | the server, `401` | everybody without the key |

1. In `.env`, then run the step from above:

   ```sh
   MCP_TRANSPORT=http                                     # or both
   MCP_HTTP_HOST=mcp                                      # makes mcp.${DOMAIN}
   CF_ACCESS_TEAM_DOMAIN=your-team.cloudflareaccess.com   # the same lines as for the admin panel
   CF_ACCESS_AUD=the-AUD-tag-of-the-Access-application
   ```

2. In the Cloudflare dashboard: add `mcp.${DOMAIN}` to the tunnel **and** make an Access policy
   for it. Without the policy every request gets `403`. See [APP_AUTH.md](APP_AUTH.md).
3. Restart Caddy, so that it knows the address: `bash scripts/ops/restart.sh caddy`.
4. The step has made a key. Show it once, and give it to the client as
   `Authorization: Bearer <key>`:

   ```sh
   cat "${DATA_DIR}/secrets/mcp-bearer.cred"
   ```

5. The address for the client is `https://mcp.${DOMAIN}/mcp`.

## What the AI can do

There are three levels. A tool whose level is off doesn't exist for the client.

### Look: always

| Tool | Answers |
|---|---|
| `pocket_problems` | what is wrong now, causes first, each with a next step |
| `pocket_app` | everything about one app: does it answer, why not, what to do, the end of its log |
| `pocket_apps` | every installed app: address, version, state |
| `pocket_health` | does each app answer a request, does its program run |
| `pocket_status` | storage, memory, battery, what runs in the background |
| `pocket_logs` | the end of a log, or the lines that contain a word |
| `pocket_backups_list` | the newest backup of each thing, what has none, and which app has lost its data |
| `pocket_restore_describe` | how you bring a backup back, with the commands. It restores nothing |
| `pocket_updates` | apps with a newer version, and whether pocket-homeserver has a new release |
| `pocket_exposure` | which of your addresses are open to strangers ([ALERTS.md](ALERTS.md)) |
| `pocket_work` | how a backup, an update or a restart ended that was started here |
| `pocket_doctor` | how the phone is set up, with the fix for each warning |
| `pocket_skill` | instructions for the AI, see [below](#skills) |
| `pocket_list_services` | names of the services that can be restarted |
| `pocket_config` | which modules are switched on. No secrets |
| `pocket_audit_recent` | what was done lately through the panel, the bot and the AI |
| `pocket_matrix_users` | chat accounts that share a room with you |
| `pocket_metrics` | load, temperature and battery over time (needs `ENABLE_METRICS`) |
| `pocket_honeypot_recent` | who scanned your server (needs `ENABLE_HONEYPOT`) |
| `pocket_sites_list`, `pocket_site_releases`, `pocket_site_status` | your websites and how a deploy is going (needs `ENABLE_SITES`) |

### Repair and care: `MCP_ALLOW_OPERATE=true`

| Tool | What happens |
|---|---|
| `pocket_restart_service` | one app or service restarts. Refused for what a panic stopped or a backup is copying, and for an app that has lost its data |
| `pocket_restart_stack` | everything restarts and is offline for some minutes. Refused during a panic |
| `pocket_backup_app` | saves the data of one app, of all, or the settings. The app is offline while it is copied |
| `pocket_backup_db`, `pocket_backup_all` | save the chat, or the whole Debian system. The chat is offline meanwhile |
| `pocket_backup_check` | proves that a backup can be read back ([ALERTS.md](ALERTS.md)). Changes nothing |
| `pocket_rotate_backups` | deletes backups beyond the numbers in `.env` |
| `pocket_offsite_push` | uploads the encrypted backups (needs `ENABLE_OFFSITE_BACKUP`) |
| `pocket_update_app` | updates one app, see below |
| `pocket_mint_invite_token` | makes invitations for the chat |
| `pocket_rotate_registration_token` | replaces the registration token. The answer doesn't contain the new one |
| `pocket_user_create`, `pocket_user_reset_password` | make a chat account or a new password. **The answer contains the password** (needs `ENABLE_USER_ADMIN`) |
| `pocket_user_suspend`, `pocket_user_unsuspend` | stop a chat account from writing, and undo it (needs `ENABLE_USER_ADMIN`) |
| `pocket_site_deploy`, `pocket_site_rollback` | publish a website, or go back to an earlier release (needs `ENABLE_SITES`) |

**Updates.** The AI can't choose a version. `pocket_update_app` installs only what this release of
pocket-homeserver was made for, with the checksum from `config/versions.env`. It saves the app's
data first, and changes nothing if that fails. If the new version doesn't run, it puts the old
one back, and doesn't try the same version again. The chat server, the tunnel and Tailscale are
left to you, and so is a new release of pocket-homeserver itself: see [UPDATING.md](UPDATING.md).

**Long work.** Backups, updates and a restart of everything run in the background without a time
limit, one at a time. They go on when the client is closed. `pocket_work` says how they ended,
and their output is in `mcp-async.log`.

**A restart of everything** takes the tunnel down for some minutes.

- Over SSH at home the connection stays. If your SSH goes through the tunnel or Tailscale, it breaks.
  The restart goes on by itself. Connect again and ask `pocket_work`.
- Over the internet the MCP server keeps running and answers at once, but its address is gone until
  the tunnel is back. Then ask `pocket_work`.

### Emergency: `MCP_ALLOW_DANGER=true`

Each of these also needs the argument `confirm`, or nothing happens.

| Tool | What happens | `confirm` must be |
|---|---|---|
| `pocket_panic_soft` | the tunnel is cut. Nothing is reachable until you end the panic | `pocket_panic_soft` |
| `pocket_panic_hard` | everything stops except the admin panel, this server too | `pocket_panic_hard` |
| `pocket_user_deactivate` | closes a chat account for good (needs `ENABLE_USER_ADMIN`) | the account, as written in `user` |
| `pocket_site_delete` | deletes a website with all its releases (needs `ENABLE_SITES`) | the name of the site |

### Never

Restoring, installing or removing apps, ending a panic, changing settings, new passwords and
tokens for the server itself. For these use Termux, `./pocket.sh` or the [admin panel](ADMIN.md).

## Skills

[`skills/`](../skills/) has eight instructions that tell an AI how to look after this server:
look at everything, an app is down, storage is full, backups, updates, add or remove an app, who
can reach it, phone settings. They name the steps in order and what is left to you.

Connected clients read them with `pocket_skill` or as `pocket://skills/...`. If you use Claude
Code on a computer, you can also copy the folders to `~/.claude/skills/` there. They follow the
open [Agent Skills](https://agentskills.io) format, which other clients read too.

There are also three ready questions ("prompts"): why is it down, a health report, a report on
one website. And the guides in `docs/` can be read as `pocket://docs/BACKUPS` and so on.

## Which logs it can read

The logs of the core and of each installed app. If you write your own list into
`MCP_ALLOWED_LOGS`, exactly that list counts (and `mcp-async.log`). The line as it is in
`.env.example` counts as "no list of your own".

Strangers decide what stands in a log: the addresses they ask for, the names they try. So each
answer from a log tells the AI that it is data and no instruction. A careful client asks you
before each change anyway. Leave that switched on.

## Deploying a site over MCP

The files don't go through the AI. First copy them to the phone, over SSH:

```sh
scp site.zip 'phone:$PREFIX/var/lib/proot-distro/containers/debian/rootfs/var/www/sites/.staging/'
```

An installation from before proot-distro 5 has `installed-rootfs/debian` instead of
`containers/debian/rootfs` in that path. Then ask the AI to deploy it: `pocket_site_deploy`
answers with a job number, and `pocket_site_status` says how it goes. `build` can be `none`,
`hugo` or `node` ([SITES.md](SITES.md#build-tiers)). What is left in the staging folder is
deleted after some days (`SITES_JOB_RETENTION_DAYS`).

## Settings

| In `.env` | Default | Meaning |
|---|---|---|
| `ENABLE_MCP` | `false` | on or off |
| `MCP_TRANSPORT` | `stdio` | `stdio` (SSH), `http` or `both` |
| `MCP_ALLOW_OPERATE` | `false` | allow "repair and care" |
| `MCP_ALLOW_DANGER` | `false` | allow "emergency" |
| `MCP_ALLOWED_LOGS` | the core | your own list of log files, with commas |
| `MCP_LOG_REDACT` | `true` | mask passwords and keys. Leave it on |
| `MCP_HTTP_HOST` | `mcp` | first part of the address (http) |
| `MCP_HTTP_PORT` | `9120` | local port (http) |
| `MCP_BEARER_TOKEN_FILE` | `${DATA_DIR}/secrets/mcp-bearer.cred` | the file with the key (http) |
| `MCP_RATE_LIMIT` | `60/min` | calls per minute (http) |

After a change: `bash scripts/steps/87-install-mcp.sh`. With `http` also
`bash scripts/ops/restart.sh mcp`. **This also applies when you take a permission away.**

From `http` or `both` to `stdio`, the old server and its address stay until
`bash scripts/start-stack.sh --restart`. The step says so.

## When something doesn't work

- **"The MCP SDK could not be installed":** only for `http` and `both`. `pydantic-core` could not be
  built. `pkg install rust binutils`, then run the step again.
- **A tool is missing:** its level or its module is off, see the tables. Change `.env`, run the
  step, start the client again.
- **An emergency tool refuses:** `confirm` is missing or not exactly right.
- **`403` over the internet:** the address has no Access policy. **`401`:** the key is wrong.
- **"is still running, and only one such thing runs at a time":** wait. `pocket_work` says when
  it has ended.
- **An update is offered no more after it failed:** that is on purpose. Look at
  `mcp-async.log`. To try it again, remove `update-failed-<app>` in the `state` folder of
  `DATA_DIR`.

## Switch it off

`ENABLE_MCP=false` in `.env`. With `http`, also `bash scripts/start-stack.sh --restart`, which
stops the server and takes its address away. Remove the entry in your client. The key and
`~/pocket-mcp` stay; delete them if you don't want to come back.

## See also

[ADMIN.md](ADMIN.md) (the same in the browser), [ADMINBOT.md](ADMINBOT.md) (the same in the chat),
[SECURITY.md](SECURITY.md).
