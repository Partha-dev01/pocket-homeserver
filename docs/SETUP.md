# Setup guide

This guide takes a spare Android phone from nothing to a running Matrix
homeserver reachable at `https://chat.${DOMAIN}`. It is written for someone who
has not done this before; every step says *what* you are doing and *why*.

In all these guides, `${DOMAIN}`, `${DATA_DIR}` and the like stand for your own values from
the file `.env` (step 6). Type your value instead, for example `chat.example.org`.

## Prerequisites

- **A spare Android phone** you can leave plugged in, with an SD card or enough free
  internal storage. No root required. How much memory you need depends on the apps you
  turn on; we have not measured it.
- **A domain name** whose DNS you can move to Cloudflare.
- **A free Cloudflare account.**
- **Basic terminal comfort** (copy/paste commands, edit a text file).

## Overview

You will: prepare the phone, install a Linux userland on it, create a Cloudflare
Tunnel, fill in one config file, run the installer, create your chat account, and
verify. In order:

1. Prepare the phone
2. Install Termux + add-ons
3. Install the Debian userland
4. Set up Cloudflare (domain + tunnel)
5. Prepare storage
6. Configure `.env`
7. Install and start the stack
8. Create the first chat account
9. Enable the apps you want
10. Verify

> **The easy way.** From step 6 onward you can do everything from one interactive
> menu: run `./pocket.sh` and pick **Configure**, then **Install**. The same menu
> later handles status, restarts, backups, logs, and stopping the stack. The
> numbered steps below explain what each menu item does under the hood — read them
> once, then drive it from the menu.

## 1. Prepare the phone

The phone must keep running the stack in the background indefinitely, so disable
the power features that would kill it:

- Exempt the terminal app from **battery optimization / Doze**.
- Allow **autostart / background activity** for it (wording varies by vendor).
- Grant **storage access** so it can use the SD card.
- Set a **strong screen lock** and confirm **device encryption** is on.

Keep the phone on a charger. Menus differ between makers; the goal is that Android never
stops the terminal app. [ANDROID.md](ANDROID.md) has the details, among them a limit since
Android 12 that can stop parts of your server.

## 2. Install Termux + add-ons

Install [Termux](https://termux.dev) and its add-ons **from F-Droid** (not the
Play Store builds, which are outdated and incompatible):

- **Termux** — the terminal environment.
- **Termux:Boot** — runs a launcher on boot; the installer uses it to bring the
  whole stack back up after a reboot (see [Reboot survival](#reboot-survival)).
- **Termux:API** — provides wake-lock and `termux-job-scheduler`, which the
  installer uses for the self-heal watchdog.

Open **Termux:Boot** and **Termux:API** once after installing them, so that Android
allows them to run. The `termux-api` package inside Termux is something else than the app;
the installer adds it for you.

Then update packages, install git, and clone this repository — inside Termux:

```bash
pkg upgrade && pkg install git
git clone https://github.com/Partha-dev01/pocket-homeserver
cd pocket-homeserver
```

Run the remaining steps from inside that `pocket-homeserver` directory.

## 3. Install the Debian userland

The server software runs in a Debian userland provided by `proot-distro` (no root
needed). You don't run this by hand — the installer's first steps
([`scripts/steps/00-prereqs.sh`](../scripts/steps/00-prereqs.sh) and
[`10-install-userland.sh`](../scripts/steps/10-install-userland.sh)) install
`proot-distro` and Debian for you in step 7. `proot-distro` decides where Debian goes;
`ROOTFS_DIR` in `.env` does not change that.

## 4. Set up Cloudflare (domain + tunnel)

1. **Add your domain to Cloudflare** and move its nameservers to the two
   Cloudflare nameservers shown. Wait for the zone to go active.
   *If the domain already serves a live site, export its existing DNS records
   first and re-create anything important before flipping nameservers.*
2. **Create a Tunnel:** in the Cloudflare dashboard → **Zero Trust / Cloudflare
   One** → Networks → Tunnels → Create tunnel → connector "Cloudflared". Copy the
   **tunnel token** (a long `eyJ...` string) — this becomes `CF_TUNNEL_TOKEN`.
3. **Add one public hostname per subdomain you expose.** Every hostname points at
   the same local reverse proxy — `http://localhost:${CADDY_PORT}` — and Caddy
   routes by hostname. At minimum you need `chat.${DOMAIN}` (Matrix/Element). Add
   `admin.${DOMAIN}` for the admin panel (step 10), and one more for **each app
   you enable** in step 9, following the same pattern:

   | Public hostname | Service |
   |---|---|
   | `chat.${DOMAIN}` | `http://localhost:${CADDY_PORT}` |
   | `admin.${DOMAIN}` | `http://localhost:${CADDY_PORT}` |
   | `<app>.${DOMAIN}` (e.g. `links`, `search`, …) | `http://localhost:${CADDY_PORT}` |

   The app subdomains are listed in [APPS.md](APPS.md); add a row only for the apps
   you turn on. You can come back and add hostnames as you enable more apps.

### Protect your apps with Cloudflare Access

The phone has no inbound ports, but a **public tunnel hostname is reachable by
anyone on the internet** until you put an identity gate in front of it. That gate
is **Cloudflare Access** (in the same Zero Trust / Cloudflare One dashboard). For
each hostname you expose, add an Access **application + policy**:

- **Zero Trust / Cloudflare One → Access → Applications → Add an application →
  Self-hosted**, set the application domain to the hostname (e.g.
  `admin.${DOMAIN}`), and add a policy that *Allows* only your trusted identities
  (an email allow-list, a one-time PIN, or your IdP).

> ⚠️ **Three apps have NO login of their own — SearXNG (metasearch), IT-Tools
> (developer toolbox), and Gatus (status page).** For these, **Cloudflare Access
> is the only thing standing between the internet and the app.** If you expose any
> of them without an Access policy, you publish an open service. The apps that *do*
> have a native login (bookmarks, RSS, notes, tasks, file sharing) should still be
> behind Access as well — it is defense in depth. Full details, including the
> optional Matrix-SSO single-sign-on alternative, are in [APP_AUTH.md](APP_AUTH.md).

## 5. Prepare storage

Pick a large volume for backups, logs, media libraries and shared files. On most phones
this is the SD card, at something like `/storage/XXXX-XXXX`. `DATA_DIR` will be a folder on
it (e.g. `/storage/XXXX-XXXX/pocket-homeserver`).

The phone's **internal storage** needs room too. The Debian system, the databases of all
apps, and the files people upload in chat are there, not in `DATA_DIR`. See
[BACKUPS.md](BACKUPS.md#where-your-data-is) for what is where.

## 6. Configure `.env`

The easy path — run the interactive menu from the repo root and choose
**Configure** (or run the wizard directly):

```bash
./pocket.sh     # menu → Configure   (or:  ./setup.sh)
```

It asks a handful of questions (domain, storage path, tunnel token, admin login,
which apps to enable), then writes a complete `.env` for you — with `0600`
permissions, your secrets never echoed back, and an existing `.env` backed up
first. It can offer to launch the installer when it finishes, and you can re-run
it any time.

Prefer to do it by hand? Copy the template and edit it instead:

```bash
cp .env.example .env
```

Either way, the values you must set before first start:

| Variable | What to put |
|---|---|
| `DOMAIN` | your apex domain (DNS on Cloudflare). Everybody's chat name contains it, and the chat server can't be renamed later |
| `DATA_DIR` | folder on your large volume / SD card |
| `CF_TUNNEL_TOKEN` | the tunnel token from step 4 |
| `ADMIN_USER` / `ADMIN_PASSWORD` | the admin panel login (use a strong password) |

Review the rest (timezone, app toggles, backup retention) and leave the
defaults if unsure. `.env` is gitignored — your secrets stay local.

## 7. Install and start the stack

From the menu, choose **Install / bring up the stack** — or run the installer
directly (the wizard in step 6 can also launch it for you):

```bash
./scripts/install.sh --check   # preview the ordered plan, change nothing
./scripts/install.sh           # run it
```

This installs everything, then starts the chat server, the web server (Caddy), the
tunnel, the admin panel and the apps you turned on. Each one is restarted if it dies.
Some apps are built on the phone, which can take 15 to 40 minutes or more
([APPS.md](APPS.md)).

The installer **remembers what's already done**: each completed step is recorded
on your data volume and skipped next time, so re-runs are fast and an interrupted
install resumes where it left off. Run it again any time — it's the same command
that brings the whole stack back up after a reboot. `./scripts/install.sh
--status` shows what's installed and running; `--force` redoes everything and restarts it;
`--reset` forgets what is done, which you need if you moved the card to another phone.

**After you change `.env`:** a plain re-run installs newly enabled *apps*, but skips every
other step that is done, and running services keep their old settings. This applies any change:

```bash
bash scripts/install.sh --force     # restarts everything at its end
```

## 8. Create the first chat account

The first chat account is the **administrator** of your chat server. Make it with:

```bash
bash scripts/bootstrap/create-admin.sh
```

(Menu: `./pocket.sh` → **Chat accounts** → *Make the first account*.) It asks for a name
and a password. If you press Enter instead of typing a password, it makes one and tells you
where it is saved. Then open `https://chat.${DOMAIN}` and sign in with them.

You can't create this account in the browser: a new server accepts only a one-time code
from its own log, which the script reads for you.

**Let others in.** Nobody can sign up without an invite from you:

```bash
bash scripts/ops/user-invite.sh       # one invite; "user-invite.sh 3" makes three
```

(Menu: **Chat accounts** → *Invite one person*.) Send each person one invite, privately.
They open `https://chat.${DOMAIN}`, choose **Create an account**, pick a name and a
password, and enter the invite as the *registration token*. An invite works once. It has no
end date: it stays valid until it is used or you close registration.

**Take back unused invites:**

```bash
bash scripts/ops/close-registration.sh
```

This closes registration and restarts the chat server for a moment. Existing accounts are
not affected.

More about accounts: [USERS.md](USERS.md).

> **Coming from v1.1.0 or older?** Run `create-admin.sh` once and sign in with your existing
> first account. Invites need that. If you ever opened registration, close it now: this page
> used to say that running the installer again closes it, and it did not.

## 9. Enable the apps you want

In `.env`, flip the `ENABLE_*` toggles for the apps you want (bookmarks, RSS,
notes, tasks, file sharing, metasearch, a developer toolbox, status page) to `true`,
then re-run the installer. If the server was already running, also restart Caddy so that it
serves the new addresses: `bash scripts/ops/restart.sh caddy`. Each app has its own
subdomain. [APPS.md](APPS.md) says what each one is.

For each app you enable, also add its tunnel **public hostname** and a
**Cloudflare Access** application/policy as described in step 4 — otherwise the app
is unreachable (no hostname) or, for the three apps with no built-in login,
exposed to the internet (no Access).

## 10. Verify

The admin panel lives at `admin.${DOMAIN}`. Make sure you added that tunnel public
hostname **and** a Cloudflare Access application/policy for it (step 4) before
opening it — the panel has its own login too, but Access is the recommended outer
gate. Then:

- Open `https://chat.${DOMAIN}` — Element Web should load and you should be able
  to log in.
- Open the admin panel (`admin.${DOMAIN}`) and confirm services are healthy.
- Confirm the Cloudflare Tunnel shows a healthy connector in the dashboard.
- Ask what a stranger gets at each of your addresses. An app that is `OPEN` needs a Cloudflare
  Access policy (step 4):

  ```sh
  bash scripts/ops/exposure-check.sh
  ```

## Reboot survival

Three layers keep the stack up, all installed for you when `ENABLE_BOOT=true`
(the default), by [`scripts/steps/75-install-boot.sh`](../scripts/steps/75-install-boot.sh):

1. **Per-service supervisor** — while Termux runs, each service runs under a
   supervisor that respawns it if it crashes. (Always on; nothing to configure.)
2. **Termux:Boot launcher** — on a full reboot, `~/.termux/boot/00-pocket-homeserver.sh`
   acquires a wake-lock, clears stale pidfiles, and runs the idempotent
   [`start-stack.sh`](../scripts/start-stack.sh), bringing the whole stack (core +
   every installed app) back up. Needs the **Termux:Boot** addon.
3. **Self-heal watchdog** — [`scripts/watchdog.sh`](../scripts/watchdog.sh) is
   registered with Android's **JobScheduler** (~15 min, persisted), re-running the
   same idempotent bring-up so a service the low-memory killer reaps is revived
   without waiting for a reboot. Needs the **Termux:API** app.

The install step is **fail-soft**: if an addon isn't present yet it tells you what
to install and carries on — reboot survival works without the watchdog. To add it
once the Termux:API app is installed, run `bash scripts/steps/75-install-boot.sh`
(the installer itself skips steps that are done).

> **Android FBE note:** Termux:Boot scripts only run after the *first unlock*
> following a reboot (file-based encryption). That one unlock is the only manual
> step. Verify with `termux-job-scheduler --pending`
> (the watchdog job) and `tail -f ${POCKET_LOG_DIR}/watchdog.log`.

## Something doesn't work

```bash
bash scripts/ops/doctor.sh
```

It checks the most common problems, changes nothing and shows no passwords. Then see
[TROUBLESHOOTING.md](TROUBLESHOOTING.md).

## Next: backups and alerts

Nothing is backed up until you say so. Read [BACKUPS.md](BACKUPS.md) before you put
anything important on the phone.

Then [ALERTS.md](ALERTS.md): a message when the phone loses power, a service is down or backups
stop, and a check that a backup can be read back.
