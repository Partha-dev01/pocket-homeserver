# Forgejo — self-hosted git forge (`git.${DOMAIN}`)

Forgejo is a community soft-fork of Gitea: a lightweight, single-binary git forge
(repositories, issues, pull requests, releases, a package/LFS registry, a web code
browser). On pocket-homeserver it serves the browser UI, **git-over-HTTPS**, and the
REST API at `git.${DOMAIN}`, fronted by the loopback Caddy edge and the Cloudflare
Tunnel. It is **optional and OFF by default** — enable it with `ENABLE_FORGEJO=true`.

> ⚠ **Did you turn Forgejo on in v1.1.0 or older? Run `bash scripts/apps/forgejo.sh` now.**
> That version left Forgejo's install page open to everybody on your network (port 3000),
> and whoever filled it in became its administrator. The new script closes it at once. If
> somebody had filled it in, it lists the administrators: check that you know them all.
> It removes nobody. You do that in Forgejo, under Site administration → User accounts.

## How it installs

A single **static Go binary**, fetched as a **raw `linux-arm64` binary** (not a
tarball) from the canonical Codeberg release, pinned by exact version + sha256 and
verified fail-closed. `bash scripts/ops/update.sh --list` shows the version.

It is installed with `install -m 0755` into the userland at `/opt/forgejo/forgejo`
(no extraction step). The only runtime dependency is `git` (ensured in the
userland); no database server is needed (SQLite).

### Runs as an unprivileged user (load-bearing)

Forgejo (like Gitea) **refuses to run as root**. The proot userland logs in as
root, so the script creates a dedicated unprivileged `forgejo` user, pins
`RUN_USER=forgejo` in `app.ini`, chowns the ext4 data bind to it at start, and
launches both the server **and** the admin-create CLI via `su -s /bin/bash forgejo`.

## Loopback / 0.0.0.0 handling (load-bearing)

Forgejo binds whatever `[server] HTTP_ADDR` says. The script pre-seeds `app.ini`
with `HTTP_ADDR=127.0.0.1` + `HTTP_PORT=9128` so it binds **loopback only** — proot
shares the phone's network namespace, so a wildcard bind would expose the forge on
the phone's real Wi-Fi/cellular interfaces. Two fail-closed guards back this up:

1. A **config assert** that requires `HTTP_ADDR=127.0.0.1` and rejects any
   `0.0.0.0` / `::` / `*`.
2. A **post-start `ss -ltnH` wildcard check** on `:9128` — if any listener is on a
   wildcard address the script runs `unsupervise forgejo` and `die`s rather than
   leave a LAN-exposed forge running.

Built-in SSH is also disabled (`DISABLE_SSH=true`, `START_SSH_SERVER=false`) — a
CGNAT phone has no public inbound TCP, so HTTPS is the only viable git transport and
leaving the SSH server's default `0.0.0.0:22` listener up would be pointless attack
surface.

## Sign-in: Cloudflare for the pages, Forgejo's own for git

The default front door is **Cloudflare Access** on `git.${DOMAIN}` plus Forgejo's
own native login; open registration is OFF (`DISABLE_REGISTRATION=true` —
invite/admin-only). The optional Matrix sign-in (`GATED_APPS` in `.env`)
would cover only the browser UI.

**Sharp edge:** `git clone/push https://…`, the REST API (`/api/v1`), and the LFS
batch API send Basic/token auth and **cannot follow a 302-to-login**. Behind
an Access application they need a way through, or only the web UI works:

- **A service token.** The pages keep Cloudflare's sign-in. Add a Service Auth policy to the
  application, and tell each computer that uses `git` to send the token:
  `git config --global http.https://git.example.com/.extraHeader "CF-Access-Client-Id: ..."`, and
  the same once more with `--add` for `CF-Access-Client-Secret`. They are kept as plain text in
  `~/.gitconfig`.
- **Bypass for the whole address.** Works with every program. Forgejo's own login is then the
  only lock, for the pages too.

As defense in depth, `REVERSE_PROXY_AUTHENTICATION_USER` is left empty so a token client cannot
spoof the gateway login header. You set the policy in the Cloudflare dashboard:
[APP_AUTH.md](APP_AUTH.md#programs-that-cant-show-a-sign-in-page).

### First admin

`INSTALL_LOCK=true` disables the web installer, so the first admin is created from
the CLI with `forgejo admin user create --admin --random-password
--must-change-password=false`. The generated password (plus the `SECRET_KEY` and
`INTERNAL_TOKEN`, produced off-argv via `forgejo generate secret`) is stored 0600 at
`${DATA_DIR}/secrets/forgejo.env`. Read `FORGEJO_ADMIN_USER` / `FORGEJO_ADMIN_PASSWORD`
from there, log in, and change the password. Use a Forgejo **access token** as the
git password for HTTPS push/pull.

## Storage (everything on ext4 — load-bearing)

Everything writable lives on **ext4** at `$HOME/.pocket/forgejo` (bind-mounted to
`/opt/forgejo/data`): `forgejo.db` + its `-wal`/`-shm` (SQLite,
`SQLITE_JOURNAL_MODE=WAL`), the git **repositories**, LFS objects, attachments,
avatars, the issue indexer, file sessions, logs, and `app.ini` itself. SQLite WAL
and git's pack writes need real `fsync` + atomic rename + POSIX locks, which the
exFAT SD card cannot provide → corruption — so the script **refuses** to put the
data dir under `DATA_DIR` fail-closed. Forgejo has no read-mostly bulk tier worth
putting on the SD (repos are write-heavy), so nothing lives on the card. Data +
`app.ini` + secrets persist across upgrades and userland rebuilds because they live
on `$HOME/.pocket`.

## CGNAT interaction

No public inbound TCP → git SSH is impossible and is disabled. All git traffic rides
the Cloudflare Tunnel as HTTPS. The tunnel caps a single request body at **~100 MB**:
git-http pushes chunk fine under that, but a single **LFS object > 100 MB** needs
another transport path.

## Upgrades (deliberate, not a silent re-run)

1. Get the hash that Codeberg publishes for the new version
   (`forgejo-<ver>-linux-arm64.sha256`).
2. Run `scripts/ops/update.sh forgejo --to <ver> --sha256 <hash> --confirm`
   ([UPDATING.md](UPDATING.md)). It saves Forgejo's data first, because a new version
   converts the database on its first start and the old one can't read it afterwards.

## Resource & Risk

| Dimension | Assessment |
|---|---|
| **RAM (idle, estimate)** | ~80–150 MB (a Go binary + SQLite). |
| **RAM / CPU (peak)** | Large initial repo imports and the issue indexer are the main CPU/IO spikes — do big imports while on power. |
| **CI / Actions** | **Disabled** (`[actions] ENABLED=false`). Runners are a thermal / low-memory-killer heavy path on a phone — do not enable them here. |
| **Storage** | Binary ~100 MB; repos + LFS grow **unbounded** over time on ext4 — a quiet long-term growth risk. Watch `$HOME/.pocket/forgejo`. |
| **Auth boundary** | ⚠️ `git`, `/api/v1` and LFS can't sign in at Cloudflare: a service token that the program sends, or Bypass. |
| **CF tunnel ~100 MB cap** | A single LFS object > 100 MB cannot traverse the tunnel; ordinary pushes chunk fine. |
| **Upgrade fragility** | Medium: one-way auto-migrations → back up first; bump VER + SHA256 together. |

## Enabling

```ini
# .env
ENABLE_FORGEJO=true
```

Then `./pocket.sh` → Install (or `scripts/install.sh`), restart Caddy if the stack was
already running (`bash scripts/ops/restart.sh caddy`), and in the Cloudflare
dashboard add the public hostname `git.${DOMAIN} -> http://localhost:${CADDY_PORT}`
**and** the way through for `git`, `/api/v1` and LFS (see above). To disable: set
`ENABLE_FORGEJO=false`, then run
`bash scripts/start-stack.sh --restart` ([details](APPS.md#enabling-disabling-and-upgrading)).

## See also

- [APP_AUTH.md](APP_AUTH.md#programs-that-cant-show-a-sign-in-page): how programs get past Cloudflare Access.
- [SECURITY.md](SECURITY.md) — the loopback-only edge model + the body-size cap.
- [BACKUPS.md](BACKUPS.md): how to save Forgejo's data.
- [UPDATING.md](UPDATING.md): version pins and how to change them.

## Git-push-to-deploy (Pocket Pages)

With `ENABLE_SITES_WEBHOOKS=true`, a push to a repo here can deploy a Pocket
Pages site through Forgejo's plain webhooks — setup steps and the security
model live in [SITES.md](SITES.md#git-push-to-deploy-forgejo-webhooks). Two
forge-side facts worth knowing:

- The installer seeds `[webhook] ALLOWED_HOST_LIST = loopback` in `app.ini` —
  Forgejo's webhook SSRF guard defaults to `external` and would otherwise
  silently refuse to deliver to the admin panel's loopback bind.
  If you installed Forgejo before v1.1.0, run `bash scripts/apps/forgejo.sh` once: it adds
  this line to your `app.ini` and leaves a value you set yourself alone.
- The way through Cloudflare Access that this page describes for
  `git.${DOMAIN}` is needed for deploys too: `git push` is the
  trigger, and git clients cannot follow a 302-to-login.
