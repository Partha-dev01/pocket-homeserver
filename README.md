<div align="center">

<img src="docs/img/logo.svg" alt="" width="72" height="72">

# pocket-homeserver

Turns a spare Android phone into a home server for chat, files, notes, passwords and music,<br>
on your own domain. The phone stays unrooted, and you open no port on your router.

[![License: MIT](https://img.shields.io/badge/license-MIT-2c8e72)](LICENSE)
[![Latest release](https://img.shields.io/github/v/release/Partha-dev01/pocket-homeserver?sort=semver&label=release&color=2c8e72)](https://github.com/Partha-dev01/pocket-homeserver/releases)
[![CI](https://img.shields.io/github/actions/workflow/status/Partha-dev01/pocket-homeserver/ci.yml?branch=main&label=ci)](https://github.com/Partha-dev01/pocket-homeserver/actions/workflows/ci.yml)

<picture>
  <source media="(prefers-reduced-motion: reduce) and (max-width: 600px) and (prefers-color-scheme: dark)" srcset="docs/img/drawer-narrow-dark-still.svg">
  <source media="(prefers-reduced-motion: reduce) and (max-width: 600px)" srcset="docs/img/drawer-narrow-light-still.svg">
  <source media="(prefers-reduced-motion: reduce) and (prefers-color-scheme: dark)" srcset="docs/img/drawer-dark-still.svg">
  <source media="(prefers-reduced-motion: reduce)" srcset="docs/img/drawer-light-still.svg">
  <source media="(max-width: 600px) and (prefers-color-scheme: dark)" srcset="docs/img/drawer-narrow-dark.svg">
  <source media="(max-width: 600px)" srcset="docs/img/drawer-narrow-light.svg">
  <source media="(prefers-color-scheme: dark)" srcset="docs/img/drawer-dark.svg">
  <img src="docs/img/drawer-light.svg" alt="Drawing of an open drawer, seen from the front. Between a ruler, a pencil, a screwdriver and scissors stands a phone on its charging cable. On its screen the services start one after the other, until all nine are running, among them matrix, caddy, vaultwarden and memos." width="100%">
</picture>

[Setup guide](docs/SETUP.md) &nbsp;/&nbsp; [Changelog](CHANGELOG.md) &nbsp;/&nbsp; [Something doesn't work](docs/TROUBLESHOOTING.md)

</div>

You install it from [Termux](https://termux.dev), a terminal app, and run it from a text menu or a web page.
Inside is a normal Debian system without Docker. It ran live on a phone before it became a public project.

## What runs on it

Chat is always there. Everything else is off until you turn it on. Most apps get an address of their own, such as
`notes.example.org`.

| For | Apps |
|:--|:--|
| <img src="docs/img/icons/chat.svg" alt="" width="20" align="absmiddle"> Chat | [Matrix with Element](docs/USERS.md): private rooms for the people you invite |
| <img src="docs/img/icons/folder.svg" alt="" width="20" align="absmiddle"> Files | [Dufs](docs/FILES.md): your files in the browser or as a network drive<br>[Syncthing](docs/FILES.md): keeps folders the same on several devices<br>[Pingvin Share](docs/APPS.md): send somebody a file as a link |
| <img src="docs/img/icons/note.svg" alt="" width="20" align="absmiddle"> Notes and tasks | [Memos](docs/APPS.md): quick notes<br>[Trilium](docs/NOTES.md): a wiki for yourself<br>[Vikunja](docs/APPS.md): to-do lists and boards<br>[Linkding](docs/APPS.md): bookmarks |
| <img src="docs/img/icons/lock.svg" alt="" width="20" align="absmiddle"> Private things | [Vaultwarden](docs/VAULT.md): passwords, with the Bitwarden apps<br>[Radicale](docs/DAV.md): calendar and contacts for your phone |
| <img src="docs/img/icons/book.svg" alt="" width="20" align="absmiddle"> Reading | [FreshRSS](docs/APPS.md): news feeds<br>[Wallabag](docs/READLATER.md): articles saved for later<br>[Kavita](docs/MEDIA.md): e-books and comics |
| <img src="docs/img/icons/media.svg" alt="" width="20" align="absmiddle"> Listening | [Navidrome](docs/MEDIA.md): your music, also in Subsonic apps<br>[Audiobookshelf](docs/MEDIA.md): audiobooks and podcasts |
| <img src="docs/img/icons/globe.svg" alt="" width="20" align="absmiddle"> Publishing | [Pocket Pages](docs/SITES.md): upload a zip, get a website, go back to an older version<br>[Forgejo](docs/FORGEJO.md): git repositories<br>[Your own services](docs/PROXY_ROUTES.md): an address for anything else you run on the phone |
| <img src="docs/img/icons/search.svg" alt="" width="20" align="absmiddle"> Tools | [SearXNG](docs/APPS.md): asks several search engines for you and keeps no history<br>[IT-Tools](docs/APPS.md): converters and generators for developers<br>[Gatus](docs/APPS.md): a status page |
| <img src="docs/img/icons/network.svg" alt="" width="20" align="absmiddle"> Network | [Tailscale](docs/TAILSCALE.md): reach the phone from your own devices, past Cloudflare<br>[AdGuard Home](docs/ADGUARD.md): encrypted DNS that filters ads |
| <img src="docs/img/icons/plug.svg" alt="" width="20" align="absmiddle"> Extras | [Mail and webmail](docs/EMAIL.md), [chat bots](docs/CHATBOTS.md), [stickers](docs/STICKERS.md), a [start page](docs/LANDING.md) |

FileBrowser can be installed too, but its developers have archived it. Take Dufs for something new.

## How a request gets to the phone

<p>
<picture>
  <source media="(prefers-reduced-motion: reduce) and (max-width: 600px) and (prefers-color-scheme: dark)" srcset="docs/img/request-narrow-dark-still.svg">
  <source media="(prefers-reduced-motion: reduce) and (max-width: 600px)" srcset="docs/img/request-narrow-light-still.svg">
  <source media="(prefers-reduced-motion: reduce) and (prefers-color-scheme: dark)" srcset="docs/img/request-dark-still.svg">
  <source media="(prefers-reduced-motion: reduce)" srcset="docs/img/request-light-still.svg">
  <source media="(max-width: 600px) and (prefers-color-scheme: dark)" srcset="docs/img/request-narrow-dark.svg">
  <source media="(max-width: 600px)" srcset="docs/img/request-narrow-light.svg">
  <source media="(prefers-color-scheme: dark)" srcset="docs/img/request-dark.svg">
  <img src="docs/img/request-light.svg" alt="Diagram: you, anywhere, reach Cloudflare over HTTPS. From there the request goes through a tunnel that the phone opened. It passes your router, which has no port open, and ends at cloudflared on the phone. The web server Caddy then passes the request to the right app: chat, files, notes, passwords, music or books." width="100%">
</picture>
</p>

The phone calls Cloudflare and keeps that connection open. Requests for your domain come back through it, so
this also works on mobile data, or with a provider that gives you no public address. On the phone, the web
server Caddy looks at the name and passes the request to the right app. The apps listen on the phone itself,
not on your network. Syncthing is the exception: if you turn it on, its sync port is open there.
[More about the design](docs/ARCHITECTURE.md)

## What you need

- An Android phone with a 64-bit ARM processor that can stay on its charger, with an SD card or enough free
  storage. How much memory it needs depends on the apps you turn on. We haven't measured it.
- A domain, and a free Cloudflare account that manages its DNS. The installer asks for a tunnel token and
  doesn't go on without one.
- Termux, Termux:Boot and Termux:API, all three from [F-Droid](https://f-droid.org/en/packages/com.termux/).
  The Termux in Google Play is a different build and doesn't work here.
- Some patience with a command line. You'll copy and paste more than you type.

## Start

1. **Prepare.** Set the phone up so that Android leaves Termux alone ([docs/ANDROID.md](docs/ANDROID.md)),
   and make a tunnel in the Cloudflare dashboard ([docs/SETUP.md, step 4](docs/SETUP.md)).
2. **Install.** In Termux:

   ```bash
   pkg upgrade && pkg install git
   git clone https://github.com/Partha-dev01/pocket-homeserver
   cd pocket-homeserver
   ./pocket.sh
   ```

   Choose *Configure*. It asks for your domain, the token and the apps you want. Then choose *Install*. If it is
   interrupted, start it again: it goes on where it stopped.
3. **Sign in.** Choose *Chat accounts* and make the first one, which is the administrator. Then open
   `https://chat.` followed by your domain.

Some apps are built on the phone. That can take 40 minutes or more for one app, so start with a few.

## Before you start

- **It is one phone.** If it breaks, loses its connection or runs out of power, everything on it is offline,
  and it can't tell you. A [heartbeat](docs/ALERTS.md#heartbeat-somebody-else-notices-when-the-phone-is-dead)
  lets another service notice that it is silent.
- **Backups are your job.** None are made until you start one or turn on the daily ones, and they are stored
  on the same phone. [Copy them somewhere else](docs/BACKUPS.md).
- **Cloudflare can see the traffic.** HTTPS ends at Cloudflare, not on your phone. What is encrypted before it
  leaves your device stays unreadable there, such as encrypted chat rooms and the entries in Vaultwarden.
- **Your addresses are public.** SearXNG, IT-Tools and Gatus have no login of their own. Put
  [Cloudflare Access](docs/APP_AUTH.md) in front of them, and better in front of the rest too. Menu 13 asks each
  of your addresses without a sign-in and names the ones that are open.
- **Android stops background programs.** What crashed is started again, and every 15 minutes or so a watchdog
  looks for what Android has stopped. After a reboot you have to unlock the phone once.
- **Batteries age.** One that is always full ages faster and can swell. Keep the phone cool, look at its
  back now and then, and leave the drawer open.
- **Nobody outside has audited it.** The [threat model](docs/SECURITY.md) says what is protected and what isn't.

## Looking after it

`./pocket.sh` is the menu, in Termux or over SSH. Each entry runs a script that you can also run by hand.

<p align="center">
<img src="docs/img/pocket-tui.gif" alt="Recording of a terminal. pocket.sh shows its menu with fourteen entries. Somebody opens Status, which lists nine running services, then restarts Memos, then looks at the entries for chat accounts and for alerts." width="100%">
<br><sub>The program is real. The domain and the services behind it are examples.</sub>
</p>

<details>
<summary>The menu as text</summary>

```text
 1) Configure / reconfigure          8) Stop / panic
 2) Install / bring up the stack     9) Rotate credentials
 3) Re-run everything (force)       10) Update components
 4) Status                          11) Doctor / diagnostics
 5) Restart a service               12) Chat accounts
 6) Backups & restore               13) Alerts
 7) View logs                       14) Assistant
```

</details>

The [web panel](docs/ADMIN.md) at `admin.example.org` shows the way from the internet to your apps. The light stops
where something is broken, and the restart button is next to it.

<p align="center">
<picture>
  <source media="(prefers-color-scheme: dark)" srcset="docs/img/panel-dashboard-dark.webp">
  <img src="docs/img/panel-dashboard-light.webp" alt="The dashboard of the web panel. A line leads from the internet through the tunnel and the web server to 17 apps, all running. Below it are uptime, load, memory and temperature with their last 24 hours." width="100%">
</picture>
<br><sub>The real panel, with example data.</sub>
</p>

| When you want to | Do this |
|:--|:--|
| see if everything is well | open the web panel, or menu 11 |
| hear about it when something breaks | menu 1 asks where to send messages: ntfy, healthchecks.io or Matrix. Menu 13 sends a test. You get one message when something starts and one when it is over: [what you hear about](docs/ALERTS.md) |
| save your data | menu 6, or the page Backups of the panel: the chat, the apps, or the whole system. [Restoring](docs/BACKUPS.md) is in menu 6 too, not in the panel |
| know that a backup can be read back | menu 6, *Prove the backups*, or the page Backups. It unpacks the newest ones and checks the databases in them. [What that proves, and what it doesn't](docs/ALERTS.md#can-i-get-my-data-back) |
| update an app | menu 10 shows the versions and the command. The update saves the app's data first and goes back if the new version doesn't run. [Some can't go back](docs/UPDATING.md#tiers-how-a-rollback-behaves), among them the chat server and Vaultwarden |
| take it off the internet at once | menu 8, or the danger page of the panel. It stays off, also after a reboot, until you start it again |

<p align="center">
<picture>
  <source media="(prefers-color-scheme: dark)" srcset="docs/img/panel-backups-dark.webp">
  <img src="docs/img/panel-backups-light.webp" alt="The page Backups of the web panel. To the question whether you could get everything back today it answers: almost everything. It names what is missing: settings and keys are in no backup, and the newest backup of FreshRSS is older than 2 days. Below, each app has a line through the last week with a point for each backup and a check mark for each one that was read back." width="100%">
</picture>
<br><sub>The page Backups says what you could get back today, and what not. Example data.</sub>
</p>

### Ask it

The page [Assistant](docs/ASSISTANT.md) of the panel takes questions such as "Why is my RSS reader down?" or "Which of
my apps have no backup?". It looks by itself, answers in plain words, and asks you before it restarts, backs up or
updates something. Deleting, restoring and passwords stay with you. It is off until you set `ENABLE_ASSISTANT=true`.

<p align="center">
<picture>
  <source media="(prefers-color-scheme: dark)" srcset="docs/img/panel-assistant-dark.webp">
  <img src="docs/img/panel-assistant-light.webp" alt="The page Assistant of the web panel. To the question why the RSS reader is down it answers that FreshRSS keeps crashing since 06:21, that its log says that its database was locked by another program, and that a restart alone will not help. To the order to back up all apps it asks for permission first, with the buttons Allow once and Don’t. Beside the chat stands what it may do: look by itself, restart, back up and update only after asking, delete and restore never." width="100%">
</picture>
<br><sub>The real assistant without a language model, with example data.</sub>
</p>

Short questions in English about the state of the server need no language model. If you want one, it can run on the
phone, on a computer at home, or at a provider with your own key, and the page says what leaves your house in each
case. Jobs work without a model too: a report every morning, a check of the backups every week, a restart when
something breaks. A job changes something only if you have ticked that for it.

AI clients that speak MCP, such as Claude Desktop or Claude Code, can look after the server over SSH. They may only
read until you allow more ([docs/MCP.md](docs/MCP.md)). This is off by default too.

## Guides

| I want to | Read |
|:--|:--|
| set it up | [Setup](docs/SETUP.md), [Android settings](docs/ANDROID.md), [Troubleshooting](docs/TROUBLESHOOTING.md) |
| choose apps | [All apps](docs/APPS.md), and the guides linked in the table above |
| let people in, and keep others out | [Accounts and invites](docs/USERS.md), [Protecting apps](docs/APP_AUTH.md), [One login for all apps](docs/MATRIX_AUTH_GW.md), [Security](docs/SECURITY.md), [Honeypot](docs/HONEYPOT.md) |
| keep it running | [Backups](docs/BACKUPS.md), [Restore and new passwords](docs/RESTORE_AND_ROTATION.md), [Updates](docs/UPDATING.md), [Crashes and recovery](docs/RESILIENCE.md), [Alerts](docs/ALERTS.md), [Assistant](docs/ASSISTANT.md), [History and message channels](docs/OBSERVABILITY.md) |
| do more with the chat | [Rooms to start with](docs/BOOTSTRAP.md), [Bots](docs/CHATBOTS.md), [Admin bot](docs/ADMINBOT.md), [Stickers](docs/STICKERS.md), [Filters](docs/FILTERS.md) |
| run my own mail | [Mail server](docs/EMAIL.md), [Webmail](docs/WEBMAIL.md) |
| understand or change it | [Architecture](docs/ARCHITECTURE.md), [MCP design](docs/MCP_SERVER_SPEC.md), [Roadmap](docs/ROADMAP.md), [Contributing](CONTRIBUTING.md), [For AI agents](AGENTS.md) |

## Contributing and licence

Bug reports help most when they say which phone, which Android version and which step. See
[CONTRIBUTING.md](CONTRIBUTING.md). Please report security problems [privately](SECURITY.md).

[MIT](LICENSE). The apps it installs have licences of their own.
