# Roadmap

What is planned next, and everything that is there already. Plans can change. Breaking
changes follow [SemVer](https://semver.org).

For the per-release detail (dates, commits, fixes), see the
[CHANGELOG](../CHANGELOG.md).

## Planned

**v1.4: you see who tries your doors, and decide what happens to them**

- a page that shows from which countries scanners come, what they asked for and what became of
  them, instead of today's list
- for each kind of request your choice: nothing, a note, an alert, a wait, a small task, or a
  block that ends by itself
- rules for countries, for the addresses you choose. All of this is off until you turn it on

**v2.0: every page of the panel answers its question first**

- apps: how much memory each one holds, and what one more would take, before you install it
- health: heat, memory, load and battery over the last days, beside what happened then
- users: who has an account, which invites still work, and a new invite with a message to send
- calendar: the steps for each device, and which devices have signed in

**Later, or perhaps never**

- a photo gallery: the candidate can't be kept off the local network safely
  ([MEDIA.md](MEDIA.md))
- chat uploads on the SD card: the chat server has no setting for it

## Shipped

**Install and run**

- an installer that goes on where it stopped, a setup wizard, and a text menu for everything
  (`./pocket.sh`) ([SETUP.md](SETUP.md))
- a web panel: the way from the internet to your apps, health, logs, backups, sites, users, the
  installation of apps, and a danger page with a typed confirmation ([ADMIN.md](ADMIN.md))
- services that crash are started again, a watchdog looks after them about every 15 minutes,
  and everything starts after a reboot once the phone is unlocked ([RESILIENCE.md](RESILIENCE.md))
- updates of one app at a time. Its data is saved first, and for most of them the old version comes
  back if the new one doesn't run ([UPDATING.md](UPDATING.md))
- `doctor`, a check of the whole installation that changes nothing

**Know when it's broken**

- a message when the phone is unplugged, hot or low on battery, when its storage is nearly full,
  or when a service or the tunnel is down, and another one when it is over
  ([ALERTS.md](ALERTS.md), since v1.2)
- a sign of life to an address of your choice, so that somebody notices a dead phone (since v1.2)
- a page in the panel with all logs through time and a search, and one that says what is wrong and
  since when
- charts of the last 24 hours ([OBSERVABILITY.md](OBSERVABILITY.md))

**Ask your server**

- a page in the panel for questions such as "Why is my RSS reader down?" It looks by itself, answers in
  plain words, and asks you before it changes anything. Questions about the state of the server are
  answered without a language model ([ASSISTANT.md](ASSISTANT.md), since v1.3)
- a model if you want one: on the phone, on a computer at home, or at a provider with your own key. The
  page says what leaves your house in each case (since v1.3)
- jobs, such as a report every morning or a restart when an app is down. They work without a model too
  (since v1.3)

**Get your data back**

- backups of the chat, of each app's data, of the settings and keys, and of the whole Debian
  system, by hand or on a schedule. Old ones are deleted ([BACKUPS.md](BACKUPS.md))
- a command and a button that unpack a backup and check the databases in it (since v1.2)
- encrypted copies in any S3-compatible storage
- restoring each of them, with a dry run first, and the way to a new phone
- a script for each password, token and key that you want to replace
  ([RESTORE_AND_ROTATION.md](RESTORE_AND_ROTATION.md))

**Let people in, and keep others out**

- chat accounts and invites, in the panel and on the command line ([USERS.md](USERS.md))
- Cloudflare Access or one Matrix login in front of the apps ([APP_AUTH.md](APP_AUTH.md),
  [MATRIX_AUTH_GW.md](MATRIX_AUTH_GW.md))
- a check which of your addresses answer without a sign-in (since v1.2)
- a honeypot that notices scanners, with an optional limit for each address
  ([HONEYPOT.md](HONEYPOT.md)), and filters for the chat ([FILTERS.md](FILTERS.md))
- a threat model that says what is protected and what isn't ([SECURITY.md](SECURITY.md))

**Apps**

- files: Dufs, FileBrowser, Syncthing, Pingvin Share ([FILES.md](FILES.md), [APPS.md](APPS.md))
- notes, tasks and reading: Memos, Trilium, Vikunja, Linkding, FreshRSS, Wallabag
  ([APPS.md](APPS.md), [NOTES.md](NOTES.md), [READLATER.md](READLATER.md))
- passwords, calendar and contacts: Vaultwarden, Radicale ([VAULT.md](VAULT.md), [DAV.md](DAV.md))
- music, books and audiobooks: Navidrome, Kavita, Audiobookshelf. For Jellyfin there is only a
  description ([MEDIA.md](MEDIA.md))
- tools: SearXNG, IT-Tools, Gatus ([APPS.md](APPS.md))
- Pocket Pages: static sites on your own subdomains, with rollback, forms and deploys by git push
  ([SITES.md](SITES.md))
- Forgejo, AdGuard Home, Tailscale, and an address for a program of your own
  ([FORGEJO.md](FORGEJO.md), [ADGUARD.md](ADGUARD.md), [TAILSCALE.md](TAILSCALE.md),
  [PROXY_ROUTES.md](PROXY_ROUTES.md))
- mail with webmail, and a start page with your apps ([EMAIL.md](EMAIL.md),
  [WEBMAIL.md](WEBMAIL.md), [LANDING.md](LANDING.md))

**Around the chat, and for AI clients**

- bots with a model at a provider or on the phone ([CHATBOTS.md](CHATBOTS.md)), a bot that takes
  commands only from you ([ADMINBOT.md](ADMINBOT.md)), stickers ([STICKERS.md](STICKERS.md)),
  and rooms to start with ([BOOTSTRAP.md](BOOTSTRAP.md))
- an MCP server with three levels: look, repair, emergency. AI programs see which apps are there and why
  one is down, read their logs, and back up and update them if you allow it ([MCP.md](MCP.md))
