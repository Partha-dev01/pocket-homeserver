# Web admin panel

A small, phone-friendly control panel for the whole stack — health, device stats,
logs, service restarts, backups, the registration token, and a guarded danger
zone. It is a single Flask app ([admin/app.py](../admin/app.py)) installed by
[scripts/steps/70-install-admin.sh](../scripts/steps/70-install-admin.sh).

It is on by default (`ENABLE_ADMIN=true`); set it to `false` in `.env` to skip it.

## Where it runs (and why)

The panel runs **Termux-native** — NOT inside the proot Debian userland — because
its job is to orchestrate the host: it shells out to the scripts under `scripts/`
(service restarts via `proot-distro`, the backup / rotation / panic scripts),
reads the supervisor pidfiles under `${POCKET_STATE_DIR}`, and `pgrep`s the host
processes for health. None of that works from inside the userland. It binds
`127.0.0.1:${ADMINWEB_PORT}` (default `9000`) and Caddy (in the userland, which
shares the host network namespace) reverse-proxies `${ADMIN_HOST}` to it.

```
you ──HTTPS──> Cloudflare (Access policy) ──tunnel──> Caddy :CADDY_PORT
                                                         └─> 127.0.0.1:9000  (the panel)
```

## Protecting it

Two independent layers, both recommended:

1. **Cloudflare Access (edge).** Add a Zero Trust *self-hosted application* policy
   on `${ADMIN_HOST}` in the Cloudflare dashboard so only your identities can even
   reach the panel. (Not configured by the script — see [APP_AUTH.md](APP_AUTH.md).)
2. **The panel's own login.** A scrypt-hashed password (from `ADMIN_PASSWORD`),
   a signed session cookie with an idle timeout, CSRF on every POST, and a per-IP
   brute-force lockout: 15 minutes after five wrong passwords, longer after each
   further one. With IPv6 a whole `/64` counts as one visitor, and 20 wrong
   passwords from a `/48` make all of it wait 15 minutes, except browsers that
   have signed in since the password was last changed. If somebody in your
   provider's network goes on guessing and keeps a new browser of yours out, sign
   in from another network, for example mobile data instead of Wi-Fi, or through
   the SSH tunnel below: neither is counted with that `/48`.
   Optionally the panel **also** validates the Cloudflare
   Access JWT itself (set `CF_ACCESS_TEAM_DOMAIN` + `CF_ACCESS_MODE=enforce`).

A header-less request on loopback (e.g. an `ssh -L 9000:127.0.0.1:9000` tunnel)
bypasses Caddy/Cloudflare and lands directly on the panel's own login — your
break-glass path if the edge is misbehaving.

## What you can do

| Page | What it shows / does |
|---|---|
| **dashboard** (`/`) | the way from the internet to your apps, live numbers with their last 24 hours, every service with its address, state and restart button — see below |
| **health** (`/health`) | HTTP endpoint probes, cloudflared's live connections to Cloudflare, process liveness; refreshed every 30 s. Nothing here tests your public addresses from outside |
| **stats** (`/stats`) | device / CPU / memory / thermal / network detail |
| **backups** (`/backups`) | whether you could get everything back today; every backup on a line through time; make one, test that it can be read back, delete it; what the rotation removes next; push encrypted backups off-device (when `ENABLE_OFFSITE_BACKUP`): see below |
| **tokens** (`/tokens`) | reveal (password-gated) the Matrix registration token |
| **logs** (`/logs`) | what happened, and when: every log on a strip through time, below it the lines, newest first, by log, level, text and time: see below |
| **metrics** (`/metrics`) | sparklines + a 24h health strip (when `ENABLE_METRICS`) — see [OBSERVABILITY.md](OBSERVABILITY.md) |
| **users** (`/users`) | list / create / reset-password / suspend / deactivate (when `ENABLE_USER_ADMIN`): see [USERS.md](USERS.md) |
| **problems** (`/problems`) | services that are down or keep crashing, each with a restart button; with [alerts](ALERTS.md) on also power, battery, storage and the age of the backups, *Check now* and *Send a test message*; which addresses are open to everybody; a *run doctor* button |
| **calendar** (`/dav`) | how to connect a phone or computer to your calendars and contacts (when `ENABLE_RADICALE`): see [DAV.md](DAV.md) |
| **security** (`/honeypot`) | who probed this server (when `ENABLE_HONEYPOT`) |
| **assistant** (`/assistant`) | ask your server questions and give it jobs; before it changes something it asks you, or it does only what you have ticked for that job (when `ENABLE_ASSISTANT`): see [ASSISTANT.md](ASSISTANT.md) |
| **apps** (`/catalog`) | one-click enable + install of an optional module (when `ENABLE_APP_CATALOG`) — see below |
| **sites** (`/sites`) | whether your pages are online; each site with its visitors and versions through time; publish a zip file, go back to an older version, QR code, delete (when `ENABLE_SITES`): see below |
| **danger** (`/danger`) | rotations + panic kill-switches, behind a two-page typed confirmation |

### The dashboard

The card at the top shows the way a visitor takes: internet, tunnel, web server, apps.
The light stops where something is broken. That part turns red and says what is wrong,
with the restart button next to it.

- Point at a part, tap it or go there with Tab (arrow keys move between the apps): its
  way lights up and its details open. A click or Enter keeps them open, with buttons for
  the app's page, its log and a restart. Escape closes them.
- **Check now** asks every app once, through the web server on the phone, and shows each
  answer and how long it took. A page that asks for a login counts as an answer. An amber
  mark means: the process runs, but the app didn't answer. The panel waits 10 seconds
  before the next check. Your public addresses are not tested from outside.
- A **restart** counts as done when the app answers again. If it doesn't within 25 seconds,
  the row says so and links to the log.
- The numbers are measured on the phone. Without `ENABLE_METRICS` the small charts start
  empty when you open the page.
- The page updates itself while it is visible, and rests in a hidden tab. Without
  JavaScript, or with reduced motion switched on, everything works without the animations.

### The action surface

Every clickable action maps to a fixed entry in an allow-list (`SCRIPTS_OK`) — no
user input ever reaches a shell. The backing scripts live in
[scripts/ops/](../scripts/ops/):

- **restarts** — `bash scripts/ops/restart.sh <service>` re-supervises a single service from the
  exact command the supervisor recorded at start time; `start-stack.sh --restart`
  cycles the core stack and every app (the panel itself keeps running).
- **backups** — `ops/backup-db.sh`, `ops/backup-apps.sh`, `ops/backup-all.sh`,
  `ops/rotate-backups.sh`; the page starts them through `ops/backup-job.sh`
  (see [BACKUPS.md](BACKUPS.md)).
- **danger** — `ops/rotate-registration-token.sh`, `ops/close-registration.sh`,
  `ops/rotate-admin-password.sh`,
  `ops/panic-soft.sh`, `ops/panic-hard.sh`.

### The backups page

Each thing that is saved has its own line, and each backup is a point on it. A check mark
means that this archive was read back as a test: what its app can't do without is in it, and
the databases are whole. For an app that keeps no database the page says that nobody looked
into its files. A dashed line is a time without a new
backup. Move the pointer over the lines, and each one shows the backup you could go back to
at that moment. Choose a point for its size, its age, and the commands that restore it.

- **The restore itself runs in Termux,** never from the panel. See [BACKUPS.md](BACKUPS.md#restore).
- The buttons start one job at a time, and none while a panic is active or another backup
  runs. The page shows its steps and its log (`${POCKET_LOG_DIR}/backup-job.log`). You can
  leave the page, the job goes on.
- *Yes* on top needs a test of every thing that has data. *Prove the newest backups* runs that
  test. The whole system and large files such as music are not part of it.
- *Prove this one* tests an older archive. If the newest one can't be read back, this shows
  which one you can go back to. What [ALERTS.md](ALERTS.md#can-i-get-my-data-back) calls proven
  is the same here.
- Before you delete the only backup of something, or the only one that was tested, the page
  says so.

### The logs page

Each log has a strip. The bars upwards say how much was written, the ones downwards count its
errors, and the sign of a restart stands where a service ended and was started again. Choose
a bar, or drag over a part, and the list below shows what was written then. A line opens with
the lines around it. *Follow* adds new lines while you look.

- The answer on top speaks only of what was read. If a log was too long, could not be read, or
  there was no time for it, the page says *in what was read* and names it. Errors in a log that
  writes no times are named as errors without a time.
- A log is read from its end: 256 KB for the strips, 8 MB for a search in one log, 1 MB of
  each for a search in all. What was not read is hatched on the strip, or the page says so.
  To search further back, use `grep` in Termux.
- A line has a time or a level only if it says so itself. The page never guesses one. A line
  without a time stands behind the last one that has one.
- A time without a time zone is UTC or the phone's own time: the one that fits the last change
  of the file.
- *Its last lines as plain text* shows 20 to 2000 lines as they stand in the file, to copy.
- The visits to your sites and what scanners asked for have views of their own. They are not
  among the other lines.

### Where visits are written

The web server writes the visits to the chat (`caddy-access.log`), the start page, MCP and, with
`ENABLE_SITES_ANALYTICS=true`, your sites (`sites-access.log`) into files in `${POCKET_LOG_DIR}`. Visits to
the other apps are written nowhere by it. Only when an app doesn't answer, its own log (`caddy.log`) names the
address, without what stands behind the question mark and without the headers of the request.

**From 1.1.1 or older:** the visits to every other app were written down too, with the whole address:
into `caddy.log`, or into `sites-access.log` if the analytics of your sites are on. Some apps
put a sign-in behind the question mark of an address. This page never showed that part, but it is in the
files. `bash scripts/steps/70-install-admin.sh`, which every update of the panel runs, ends it, and
`bash scripts/ops/doctor.sh` says if it is still so. The old lines stay until you delete them:

```sh
rm /path/to/logs/caddy.log /path/to/logs/sites-access*      # the folder is DATA_DIR/logs, or POCKET_LOG_DIR in .env
bash scripts/ops/restart.sh caddy
```

With `sites-access.log` you also delete the numbers of visits to your sites so far. If you gave somebody a
copy of these files, or an app with such a sign-in is open to others, change its passwords and keys.

### The danger zone

Destructive actions require a **two-page confirmation**: an impact-review page,
then a final page that needs three independent inputs — a per-action typed phrase,
the literal word `yes`, and your admin password re-entered. Every attempt is
audit-logged (timestamp + IP + user-agent) to `${DATA_DIR}/logs/admin-audit.log`.

- **Soft panic** stops only the Cloudflare Tunnel (public access off; loopback
  still works) — fully reversible with `start-stack.sh`.
- **Hard panic** stops the whole stack *except the panel itself*, so you can
  recover from the loopback PWA.
- Both panics hold until you end them: run `bash scripts/start-stack.sh` without options,
  or use **End the panic**, which appears on this page during one. The watchdog, a
  reboot, a restart button, the admin bot and MCP clients cannot end a panic.
- During a panic the dashboard, health and problems pages say so and link to the way
  out. What the panic stopped is shown as stopped, not as a failure; anything it
  should have stopped but that still runs is a problem.
- **Rotate admin password** mints a new panel password, shown once.
- **Close registration** stops new accounts on the chat server and restarts it. The
  registration token and open invites stop working; rotating the token opens it again.
- **Rotate registration token** makes one token that any number of people can use, opens
  registration for whoever has it, and restarts the chat server. To let in one person, use
  an invite instead ([USERS.md](USERS.md)). It can't make the first chat account.

## App catalog / module manager (optional)

When `ENABLE_APP_CATALOG=true`, the panel grows a **catalog** page (`/catalog`) that
lets you enable and install an optional module from the browser instead of editing
`.env` and re-running the installer by hand. It is **off by default** because it is,
by design, a remote-install surface — so it is built fail-closed:

- **Fixed allow-list, never user input → argv.** Installable modules come from a
  fixed in-code table (`APP_CATALOG`); the submitted module name is validated only
  against that table (an unknown key is a hard `400`). The script that runs is the
  table's derived `install-<module>` `SCRIPTS_OK` entry — the request value never
  reaches a command line.
- **Password re-auth on every install.** Even inside an authenticated session, a
  catalog install re-prompts for the admin password (the same danger-confirm bar as
  the danger zone), and the CSRF token is checked. A bad password is audit-logged and
  refused.
- **Only `ENABLE_*` is written, atomically.** Enabling a module writes its
  `ENABLE_<APP>=true` flag to `.env` via a writer restricted to `ENABLE_*` keys, with
  an atomic `0600` replace (the same envq/permissions discipline as `setup.sh`). It
  never touches secrets or any other key.
- **Detached install, secrets redacted in the log.** The installer runs **detached**
  (a long build won't hang or LMK-kill the single-worker panel); its combined output
  goes to `${POCKET_LOG_DIR}/adminweb-async.log`, viewable at `/logs/adminweb-async`.
  Because install scripts `load_env` the full `.env` (including `CF_TUNNEL_TOKEN`,
  `ADMIN_PASSWORD`, …), **every served log is passed through `redact_secrets()` at a
  single chokepoint** — secret *values* from both the environment and the `.env` file,
  plus token-shaped strings, are scrubbed before any log is rendered.
- The panel reads the `ENABLE_*` switches from `.env` whenever that file changes, so
  the module shows up at once: first as *not started yet*, then with its state.
- **Restart the web server when the install is done** (dashboard, `caddy`). Caddy
  learns new addresses only when it starts; until then the module's web address
  shows an empty page, and its health probe says so.
- Data deletion / uninstall stays **CLI-only** — the catalog only enables + installs.

## Sites (Pocket Pages) section (optional)

When `ENABLE_SITES=true`, the panel grows a **sites** page (`/sites`) — the
browser front-end to the [Pocket Pages pipeline](SITES.md). On top it says whether
your pages are online: the panel asks each site on the phone, and whether the tunnel
to Cloudflare is connected. It can't look from outside, and says so.

Below, each site has a line through time: bars for the visitors of each day (with
`ENABLE_SITES_ANALYTICS`), and a point for each version that is kept. Choose a point to
see which files it changed, and to put it online again. The panel's own questions don't
count as visits.

Like the catalog, the page is a remote-change surface and is built fail-closed:

- **Deploying** = drop a `.zip` (pre-built sites only — build tiers stay
  CLI-only), enter the site name and **re-enter your admin password** (the
  catalog's re-auth bar). The body is streamed straight to a server-allocated
  staging path in 1 MiB chunks with a hard cap (`SITES_MAX_UPLOAD_MB`), never
  buffered in memory. Then the real `site-deploy.sh` runs **detached**, and the page
  shows its steps and its log. You can leave the page, it goes on. One version of a site
  at a time: while one is being published, a second one is refused. If two are on their way, the one that you began last
  wins, also if the other one takes longer to arrive. Without JavaScript a plain form does the same, with the same limits.
- **Names** are DNS-label-validated against the same regex + reserved list the
  pipeline enforces, before they ever touch a path or argv.
- **Going back** to an older version is one CSRF-checked POST, then the pipeline's
  instant pointer swap.
- **Delete** mirrors the danger zone: impact review, then typed phrase
  (`delete site`) + `yes` + your password. Runs `site-delete.sh <name> --yes`
  and is audit-logged like every other mutation here.
- **QR share** renders a QR of the site's public URL on demand — nothing
  secret is ever encoded.
- **Per-site opt-in pages** (each behind its own flag, linked from the site's
  details only when enabled): a **webhook setup** page (`ENABLE_SITES_WEBHOOKS`) that
  provisions/rotates the site's git-push-to-deploy secret — shown **once**,
  stored 0600 server-side; a **forms inbox** (`ENABLE_SITES_FORMS`) with
  spam/ham views and CSRF-checked delete; and an **analytics** page
  (`ENABLE_SITES_ANALYTICS`) aggregated on demand from the shared access log
  (no daemon, no client JS). How each feature works end-to-end is in
  [SITES.md](SITES.md).
- **If something doesn't fit together**: *Read it again* (re-derives the registry from the
  on-disk release tree if they ever disagree) and *Set it up again*
  (re-renders + validates the wildcard vhost — how you pick up a
  `SITES_SPA_MODE` change from the browser).

The panel limits every request body (`MAX_CONTENT_LENGTH`, a little above the upload
cap), and a request may take up to 180 s, so that a large upload over the tunnel can
finish.

## Operations

- **Restart the panel:** `bash scripts/ops/restart.sh adminweb` (it runs detached —
  the running worker is the one being replaced).
- **Version:** each page ends with the version of pocket-homeserver that the panel runs. If the
  files in the folder are newer after `git pull`, the page says what is left to do ([UPDATING.md](UPDATING.md)).
- **Logs:** `${POCKET_LOG_DIR}/adminweb.log`, `backup-job.log` for the last job of the backups
  page, and `adminweb-async.log` for everything else that is started from the panel, such as
  installs; a line with the time stands before each. The audit trail is `${DATA_DIR}/logs/admin-audit.log`.
- **Re-run the installer** any time (`bash scripts/steps/70-install-admin.sh`) — it
  is idempotent and preserves a password you rotated from the danger zone.

## Network throughput via Shizuku (optional)

Android (SELinux) denies the Termux app domain a few `/proc`/`/sys` files —
notably `/proc/net/dev`. So on most phones the panel's **network interfaces**
panel shows *“restricted — the OS blocks /proc/net/dev for this app.”* That is
expected and harmless; everything else (uptime, load, CPU, memory, thermals) is
read without it.

If you want live per-interface RX/TX and throughput, install
[Shizuku](https://shizuku.rikka.app/) and its `rish` shell-uid bridge at
`~/.shizuku/rish`. The panel then reads `/proc/net/dev` as shell uid (2000) and
labels the panel *“via Shizuku.”* This is **entirely optional and best-effort**:

- Without Shizuku (the default) the bridge is a no-op — nothing changes, no error.
- Shizuku's service **stops on every reboot** (a non-root limitation), so the
  network panel reverts to “restricted” until you re-enable Shizuku. The panel
  handles this gracefully (it never blocks on the bridge).
- Nothing else in the stack depends on it; it only enriches one read-only panel.

## Design invariants (don't "fix" these)

- **gunicorn runs a SINGLE worker, with NO `--preload`.** The brute-force lockout
  counters live in process memory and are persisted to disk; a second worker would
  diverge them, and `--preload` would make recycled workers revert to a stale
  startup snapshot of the counters. With one worker `--preload` saves nothing.
- **Binds `127.0.0.1` only.** Public reach is exclusively via the tunnel → Caddy.
- **Scripts are an allow-list**, run via fixed argv (no `shell=True`, no user input
  to a shell). Backup deletes validate the bucket + basename and enforce realpath
  containment.

## See also

- [APP_AUTH.md](APP_AUTH.md) — Cloudflare Access vs the optional Matrix-SSO gateway.
- [BACKUPS.md](BACKUPS.md) — the backup scripts the panel triggers, and restore.
- [SECURITY.md](SECURITY.md) — the wider threat model and operator checklist.
