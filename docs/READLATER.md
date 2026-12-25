# Wallabag — read-later / article saver (`read.${DOMAIN}`)

Wallabag is a self-hosted "read it later" service (like Pocket/Instapaper): save a
web article, Wallabag fetches a clean, readable copy you can read later, tag, and
search. It is **optional and OFF by default** — enable it with `ENABLE_WALLABAG=true`.


## How it installs

Wallabag is a PHP/Symfony app (pure PHP — architecture-independent), so it reuses
the same **php-fpm** machinery as FreshRSS. `scripts/apps/wallabag.sh` downloads the
official **bundled release tarball** (`wallabag-<ver>.tar.gz`), which already ships
`vendor/` — so there is **no `composer install`** on the phone (the heavy step that
helped rule out Nextcloud). It is served by a dedicated php-fpm pool on a Unix socket
(`/run/pocket/wallabag.sock` in the userland) via Caddy's `php_fastcgi`, with the Symfony front controller at
`web/app.php`.

### Checksum note (load-bearing)

Upstream publishes only an **MD5** (on the release blog, not on GitHub). MD5 is
collision-broken, so this repo pins its **own computed sha256** (`WALLABAG_SHA256`
in `config/versions.env`) and verifies fail-closed — the upstream MD5 is only a
courtesy cross-check. To upgrade, download the asset, `sha256sum` it yourself, and
bump the pin.

## Auth model

Wallabag's **browser UI** is a classic server-rendered Symfony app, so it tolerates
the interactive **Cloudflare Access** edge gate **and** the optional Matrix
sign-in (`GATED_APPS` in `.env`). Open self-registration is
**disabled** (`fosuser_registration: false`) — an admin creates accounts.

> **The REST API + the official mobile app / browser extension** authenticate with
> **OAuth2 bearer tokens** and **cannot** follow a 302-to-login. To use them, give
> `read.${DOMAIN}` a **Bypass** policy in Cloudflare Access: Wallabag's login is then the only
> lock. A script of yours that can send headers can use a service token instead. See
> [APP_AUTH.md](APP_AUTH.md#programs-that-cant-show-a-sign-in-page).

### Admin seeding (off-argv)

On a fresh database the install runs `wallabag:install`, then seeds the admin from
`ADMIN_USER`/`ADMIN_PASSWORD` with the **password fed on stdin** (never on a command
line). If `ADMIN_USER` is not `wallabag`, it also closes the default `wallabag` account: it
gets a password that nobody knows and loses its administrator rights. If that fails, Wallabag
stays off.

## Storage (SQLite on ext4 — load-bearing)

Wallabag uses **SQLite** (so the phone carries no separate DB server). The SQLite
DB + Symfony sessions live on **ext4** at `$HOME/.pocket/wallabag` (bind-mounted to
`/opt/wallabag/data`), never on exFAT — SQLite needs `fsync`, atomic rename, and
locks, and exFAT forbids `:` in filenames. SQLite is a single-user-grade backend
here; for heavy/multi-user use, move to Postgres on a real server.

## Upgrades (Symfony discipline — load-bearing)

Symfony apps are upgrade-fragile. `scripts/apps/wallabag.sh` handles this:

1. On an existing DB it **backs up the `.sqlite` file** (timestamped) **before**
   running `doctrine:migrations:migrate`. SQLite migrations are a project-known weak
   spot and are hard to roll back — the backup is your escape hatch.
2. It always **clears + warms the Symfony prod cache** (`cache:clear --env=prod`)
   after a code swap — a stale prod cache is the classic Wallabag 500/white screen.

To upgrade, run `scripts/ops/update.sh wallabag --to <version> --sha256 <hash> --confirm`
([UPDATING.md](UPDATING.md)).

## Resource & Risk

| Dimension | Assessment |
|---|---|
| **RAM (idle)** | Low — `pm = ondemand` means no resident php-fpm children when idle. |
| **RAM (peak, estimate)** | ⚠️ Medium–high: each request boots the full Symfony kernel (~80–150 MB/worker). `memory_limit = 384M`, `pm.max_children = 3`. Large OPML/Pocket **imports and exports** are documented OOM offenders and the realistic peak. |
| **CPU / LMK / thermal** | The `cache:clear` warmup and a big import are the CPU-bound moments; steady-state browsing is light. |
| **Storage (estimate)** | ~250–400 MB extracted Symfony tree + warmed prod cache, all on ext4. Articles (HTML + small images) are stored in the DB/fs and stay small. |
| **Checksum** | Upstream ships only MD5; the repo pins its **own sha256** fail-closed. |
| **Upgrade fragility** | ⚠️ The strongest caveat: mandatory `db:migrate` + `cache:clear` each bump, with a **backup-before-migrate**; SQLite migrations are fragile. |
| **Auth boundary** | Browser UI = the login gate is fine; the **API, the phone app and the extension need a way through Cloudflare Access** (see above). |
| **CF tunnel ~100 MB cap** | A huge Pocket/OPML import through the public hostname can hit it — do big imports on loopback/LAN. |
| **Async worker** | Intentionally **OFF** (no RabbitMQ/Redis — a documented OOM/queue footgun). Article fetch (Graby) is synchronous on save; some sites won't parse (a normal condition, not an install bug). |

## Enabling

```ini
# .env
ENABLE_WALLABAG=true
```

Then `./pocket.sh` → Install, restart Caddy if the stack was
already running (`bash scripts/ops/restart.sh caddy`), add the `read.${DOMAIN}` public hostname (and an
Access policy) in the Cloudflare dashboard, and log in as `ADMIN_USER`. To disable:
set `ENABLE_WALLABAG=false`, then run
`bash scripts/start-stack.sh --restart` ([details](APPS.md#enabling-disabling-and-upgrading)).

## See also

- [APP_AUTH.md](APP_AUTH.md#programs-that-cant-show-a-sign-in-page): how programs get past Cloudflare Access.
- [SECURITY.md](SECURITY.md) — the loopback-only edge model + the ~100 MB body cap.
- [BACKUPS.md](BACKUPS.md): how to save the database; the install script only copies it
  before a migration.
- [APPS.md](APPS.md) — the FreshRSS php-fpm sibling pattern.
