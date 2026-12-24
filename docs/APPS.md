# Optional apps

Beyond the Matrix homeserver and Element, pocket-homeserver can install a suite
of self-hosted web apps. They are all **optional** and **off by default**. You
turn each one on with its `ENABLE_<APP>` flag in `.env` (the [`setup.sh`](../setup.sh)
wizard asks about each), then run the installer — every enabled app installs its
backend and drops a Caddy vhost, and the edge comes up already aware of it. Each
app's installer lives in [`scripts/apps/`](../scripts/apps/) (e.g. `linkding.sh`)
and is run by [`scripts/install.sh`](../scripts/install.sh) when its flag is on.

```bash
# in .env (or via ./setup.sh)
ENABLE_LINKDING=true
# then:
./scripts/install.sh
```

| App | Hostname | What it is | Served as | Your data |
|---|---|---|---|---|
| **Linkding** | `links.${DOMAIN}` | bookmarks | Django + gunicorn | `~/.pocket/linkding` |
| **Pingvin Share** | `share.${DOMAIN}` | file sharing | NestJS API + Next.js UI | database in the Debian system, uploads in `${DATA_DIR}/pingvin/uploads` |
| **FreshRSS** | `rss.${DOMAIN}` | RSS / Atom reader | PHP + php-fpm | `~/.pocket/freshrss` |
| **Memos** | `notes.${DOMAIN}` | notes / quick capture | single Go binary | `~/.pocket/memos` |
| **Vikunja** | `tasks.${DOMAIN}` | tasks / kanban / GTD | single Go binary (API+UI) | `~/.pocket/vikunja` |
| **SearXNG** | `search.${DOMAIN}` | private metasearch | Python (Flask) + uWSGI | none |
| **IT-Tools** | `tools.${DOMAIN}` | client-side dev toolbox | static site | none (client-side) |
| **Pocket Pages** | `<site>.${DOMAIN}` | static-site hosting: atomic deploys + rollback; opt-in git-push-to-deploy, share/widget deploy, forms, analytics ([docs](SITES.md)) | Caddy wildcard vhost (static) | `/var/www/sites` in the Debian system |
| **Gatus** | `status.${DOMAIN}` | uptime / health dashboard | single Go binary | config only |
| **Wallabag** | `read.${DOMAIN}` | read-later / article saver | PHP + php-fpm | `~/.pocket/wallabag` |
| **Radicale** | `dav.${DOMAIN}` | calendar + contacts (CalDAV/CardDAV) | Python venv | `~/.pocket/radicale` |
| **Trilium** | `wiki.${DOMAIN}` | notes / wiki | bundled Node + better-sqlite3 | `~/.pocket/trilium` |
| **Vaultwarden** | `vault.${DOMAIN}` | password manager (Bitwarden-compat) | Rust binary (image-extracted) | `~/.pocket/vaultwarden` |
| **Navidrome** | `music.${DOMAIN}` | music streaming (Subsonic) | single Go binary | `~/.pocket/navidrome` + your library folder |
| **Kavita** | `books.${DOMAIN}` | manga / comics / ebooks | .NET binary (+libicu) | `~/.pocket/kavita` + your library folder |
| **Audiobookshelf** | `audiobooks.${DOMAIN}` | audiobooks / podcasts | Node (built from source) | `~/.pocket/audiobookshelf` + your library folder |
| **Forgejo** | `git.${DOMAIN}` | git forge (repos / issues / PRs) | single Go binary | `~/.pocket/forgejo` |
| **AdGuard Home** | `dns.${DOMAIN}` | filtering DNS-over-HTTPS resolver | single Go binary | `~/.pocket/adguard` |

`~/.pocket` is in your Termux home folder, on the phone's internal storage. It is **not** in
`${DATA_DIR}`: copying `${DATA_DIR}` does not save your apps. Use
`bash scripts/ops/backup-apps.sh`; see [BACKUPS.md](BACKUPS.md#where-your-data-is). Dufs,
FileBrowser and Syncthing are described in [FILES.md](FILES.md).

> The **"platform & networking"** modules are documented separately because they
> don't all fit the one-app-one-hostname shape: **Forgejo** (git forge —
> [FORGEJO.md](FORGEJO.md)) and **AdGuard Home** (DoH-over-tunnel resolver —
> [ADGUARD.md](ADGUARD.md)) are normal hostname'd apps and appear in the table above;
> the **BYO reverse-proxy** ([PROXY_ROUTES.md](PROXY_ROUTES.md)) generates a vhost for
> *any* loopback service you already run (dynamic hostnames, no binary); and
> **Tailscale** ([TAILSCALE.md](TAILSCALE.md)) is a userspace mesh VPN with **no public
> hostname at all** (it is its own transport and bypasses the Cloudflare edge — read its
> trust-boundary note). All are opt-in and off by default; each has a full **Resource &
> Risk** section in its dedicated doc.

> The **"productivity & security"** set (Wallabag/Radicale/Trilium/Vaultwarden)
> and the **"media"** set (Navidrome/Kavita/Audiobookshelf) are heavier
> and each has a dedicated page with a full **Resource & Risk** section and the auth
> details: [READLATER.md](READLATER.md), [DAV.md](DAV.md), [NOTES.md](NOTES.md),
> [VAULT.md](VAULT.md), and [MEDIA.md](MEDIA.md) (the three media apps + a photo-gallery
> note + the Jellyfin "why docs-only" note). The media **library** can be on the SD card.
> Several speak **native/token auth**:
> **Vaultwarden, Radicale**, and the media apps' **Subsonic / OPDS / mobile** clients —
> and need a Cloudflare Access **service-token** (or a per-path bypass) rather than the
> interactive login gate (see [APP_AUTH.md](APP_AUTH.md)).

## How they all work (the common pattern)

Every app follows the same model, so once you understand one you understand all:

- **Loopback only.** The backend binds `127.0.0.1` (or `${CADDY_BIND}`); it is
  never exposed directly. The core Caddy reverse-proxies the public hostname to
  it, and Cloudflare Tunnel is the only ingress.
- **Self-contained vhost.** Each installer writes `/etc/caddy/apps/<app>.caddy`
  inside the userland (the core Caddyfile imports `/etc/caddy/apps/*.caddy`) and
  runs `caddy validate` fail-closed, so a bad vhost never takes the edge down.
- **Data outside the Debian system.** Databases are in `~/.pocket/<app>`, so
  reinstalling Debian keeps them. An SD card can't hold them: its file system has no
  file locks, and databases break on it. Pingvin is the exception, its database is
  inside the Debian system.
- **Checked downloads.** Every version is pinned, and downloaded programs are checked
  against a `sha256`. Linkding, Pingvin, SearXNG, Gatus and Audiobookshelf are built
  from source at a pinned version, Radicale comes from PyPI: those have no such
  checksum (see [SECURITY.md](SECURITY.md)).
- **Supervised + idempotent.** Each long-running app runs under the same
  supervisor as the core stack (restarted on crash, survives reboot), and every
  installer is safe to re-run.

## How they're protected

By default the public hostname is gated at the edge by **Cloudflare Access**, and
apps that have their own login keep it. Nobody can sign up by themselves. Navidrome, Kavita,
Audiobookshelf and Trilium would make their first visitor the administrator, so the installer
sets them up with `ADMIN_USER` and `ADMIN_PASSWORD` before they get an address.

Optionally you can put the **Matrix-SSO gateway**
in front instead, for one login across all your apps. Both are explained in
**[APP_AUTH.md](APP_AUTH.md)**; `GATED_APPS` in `.env` names the apps that ask for it.

### Somebody else was first

Up to v1.1.0 the first visitor of Navidrome, Kavita, Audiobookshelf, Trilium and Memos became
the administrator. Run the app's installer again: it takes an app that nobody has claimed, and
otherwise names the administrators. If you can still sign in, delete the accounts you don't
know in the app. If not, set the app up anew, here with Navidrome as the example:

```bash
bash scripts/ops/panic-soft.sh                        # nobody gets in from outside for now
mv ~/.pocket/navidrome ~/.pocket/navidrome.stranger   # the stranger's data, for you to look at
mkdir ~/.pocket/navidrome
bash scripts/ops/restart.sh navidrome                 # leave this line out for Kavita
bash scripts/apps/navidrome.sh                        # makes your account
bash scripts/start-stack.sh                           # back online
```

Your music, books and audiobooks are in other folders and stay. Trilium's notes are in the
folder that you moved.

---

## Linkding — bookmarks (`links.${DOMAIN}`)

A self-hosted bookmark manager. Built from the pinned upstream git tag into a
Python virtualenv inside the userland and served with gunicorn.

- **Login:** Linkding's own Django login. The installer creates an initial
  superuser from `ADMIN_USER` / `ADMIN_PASSWORD`; public sign-up is off.
- **Data:** `~/.pocket/linkding` (SQLite DB, the Django `SECRET_KEY`, cached
  favicons/previews). The persisted secret key means sessions survive restarts.

## Pingvin Share — file sharing (`share.${DOMAIN}`)

Share files via expiring links. A NestJS backend (`127.0.0.1:8080`) plus a
Next.js frontend (`127.0.0.1:3333`); Caddy fronts both and splits `/api/*` to the
backend.

- **Login:** Pingvin's own accounts; self-registration is off and the hostname is
  additionally gated at the edge.
- **Data:** uploaded files are in `${DATA_DIR}/pingvin/uploads`. The database is inside
  the Debian system (`/opt/pingvin/data`), so only `ops/backup-all.sh` saves it.
- ⚠ **First run is very slow** — two `npm install`s plus a Next.js and a Nest
  build on a phone can take 15–40+ minutes. It is the heaviest step in the whole
  stack; the build caps the V8 heap so it can't OOM-kill the live stack. Re-runs
  skip the build unless the pinned version changed.
- ⚠ **Loopback-bind hardening:** upstream's backend defaults to `0.0.0.0` (all
  interfaces, i.e. LAN-exposed). The installer patches it to bind loopback,
  fail-closed — keep that patch on upgrades.

## FreshRSS — RSS / Atom reader (`rss.${DOMAIN}`)

A PHP feed reader. The pinned source tarball is installed to `/opt/freshrss` and
served by a dedicated php-fpm pool via Caddy's `php_fastcgi`. The pool listens on a
Unix socket that only the Termux user can open, not on a port: FastCGI has no login,
and every Android app can reach a loopback port. Wallabag and webmail do the same.

- **Login:** FreshRSS's native form login (`auth_type=form`); open registration
  and anonymous access are off. The installer creates an initial admin from
  `ADMIN_USER` / `ADMIN_PASSWORD` (idempotent) — change the password after first
  login. If you choose another sign-in or let visitors read, a second run keeps that.
- **Data:** `~/.pocket/freshrss` (SQLite DB, config, feed cache). Upgrades keep
  the existing `data/` dir.

## Memos — notes / quick capture (`notes.${DOMAIN}`)

A lightweight note / micro-blog app. A single static Go binary at `/opt/memos`,
supervised on `127.0.0.1:9110`.

- **Login:** Memos' own accounts. Upstream ships with open sign-up and makes the
  first account the admin, so on a new install the installer creates the admin from
  `ADMIN_USER` / `ADMIN_PASSWORD` and turns sign-up off. On an install that already
  has accounts it changes nothing, but warns while sign-up is open: switch on
  **Disallow user registration** in Memos' settings.
- **Data:** `~/.pocket/memos` (SQLite DB + uploads).

## Vikunja — tasks / kanban / GTD (`tasks.${DOMAIN}`)

A task manager. The pinned arm64 *"-full"* build bundles the REST API and the Vue
frontend in one binary at `/opt/vikunja`.

- **Login:** Vikunja's native login; registration is off and local login is on,
  so new accounts are created by an admin from inside Vikunja. Service/JWT secrets
  are persisted under `${DATA_DIR}/secrets` so users aren't logged out on restart.
- **Data:** `~/.pocket/vikunja` (SQLite DB + attachments).

## SearXNG — private metasearch (`search.${DOMAIN}`)

A privacy-respecting metasearch front-end that queries other engines and returns
aggregated results — it stores no search history and has no user accounts. Built
from source into a venv inside the userland and served via uWSGI.

- **Login:** none of its own — protect the hostname with Cloudflare Access (or the
  SSO gateway) so only your people can use it.
- ⚠ **First run compiles native wheels** (a C toolchain is installed), so it is
  slower than a binary drop-in. Re-runs skip the build.

## IT-Tools — developer toolbox (`tools.${DOMAIN}`)

A large collection of client-side utilities (encoders, converters, generators,
formatters, crypto helpers, …). The prebuilt release is served as a **static
site** by Caddy — there is no backend.

- **Login:** none (it's static). To require a login, put the optional Matrix sign-in
  in front (`GATED_APPS` in `.env`) or Cloudflare Access.
- The installer self-hosts the figlet fonts so the ASCII-art tool works without a
  third-party CDN (a same-origin correctness fix).

## Gatus — uptime / health dashboard (`status.${DOMAIN}`)

A status page. It checks the chat server and itself until you add your own services to
`/opt/gatus/config.yaml` in the userland (installers and updates keep them), and forgets its history when it restarts. Built from source on-device (a pinned Go toolchain compiles the pinned tag), then run in
the userland behind the core Caddy.

- **Login:** the status page has no app-level login by design — decide whether to
  expose it publicly or gate it at the edge.
- ⚠ **First run is slow** — downloading the Go toolchain and compiling on a phone
  can take 10+ minutes. Re-runs skip the build.

---

## Enabling, disabling, and upgrading

- **Enable:** set `ENABLE_<APP>=true` in `.env`, then `./scripts/install.sh`. If the
  server was already running, restart Caddy so that it serves the new address:
  `bash scripts/ops/restart.sh caddy`. Add the public hostname and a Cloudflare Access
  policy ([SETUP.md](SETUP.md), step 4).
- **Disable:** set the flag to `false`, then run `bash scripts/start-stack.sh --restart`
  (everything is unreachable while it runs), or reboot the phone. This works for
  every module with an `ENABLE_` flag, bots and the honeypot included:
  - The service stops and stays off. Its data is kept.
  - Its address goes too: `/etc/caddy/apps/<app>.caddy` is renamed to
    `<app>.caddy.off`. Remove the public hostname in the Cloudflare dashboard
    yourself.
  - Set the flag back to `true` and restart the stack, and both return.
  - A service runs when its flag is missing from `.env`: only `false` turns it off.
  - The auth gateway, a chat filter or the panel stays on, with a warning, while
    Caddy still sends other traffic through it. Take that route out first: the
    `forward_auth` block of the app, the filter routes
    ([FILTERS.md](FILTERS.md)), or the forms of [Pocket Pages](SITES.md).
- **Upgrade:** `scripts/ops/update.sh <app> --to <version> --sha256 <hash> --confirm`
  (never invent a hash — see [SECURITY.md](SECURITY.md)). It backs up the app's
  data, installs the new version and goes back if that one does not run. See
  [UPDATING.md](UPDATING.md).

## See also

- [APP_AUTH.md](APP_AUTH.md) — Cloudflare Access vs the optional Matrix-SSO gateway.
- [MATRIX_AUTH_GW.md](MATRIX_AUTH_GW.md) — the single sign-on gateway in depth.
- [ADMIN.md](ADMIN.md) — health, restarts, and logs for every app from the panel.
- [SECURITY.md](SECURITY.md) — the pinning / verification model and threat model.
