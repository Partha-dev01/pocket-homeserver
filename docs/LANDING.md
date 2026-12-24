# Landing portal (optional)

A clean, attractive **service directory** served by Caddy at your **apex domain**
(`http://${DOMAIN}`). The cards are generated from your `ENABLE_*` flags: Chat, plus the
eight apps listed below when they are on. Other apps get no card. It is **off by
default** (`ENABLE_LANDING`) and contains **no bait or decoy content** — it is just
a link directory.

## What it is

- A static HTML page (`scripts/landing/index.html.tmpl`) rendered by
  `scripts/landing/regen-landing.sh` — at install time, and again automatically
  on every Pocket Pages deploy/delete: the brand string + these app
  cards (Chat is always shown; Bookmarks, File Share, Feeds, Notes, Tasks,
  Search, Dev Tools, Status appear when their `ENABLE_*` flag is `true`), plus
  a **"your sites" grid** — one card per deployed static site when
  `ENABLE_SITES=true` (see [SITES.md](SITES.md)); the whole section vanishes
  when Sites is off or nothing is deployed. The page shares the admin panel's
  teal brand palette (the hex values are copied verbatim from `admin/app.py`'s
  dark tokens — if you change a brand color in one file, change the other too).
- Served from a dir **inside the userland** (`/opt/landing`) by the core Caddy via
  a drop-in `/etc/caddy/apps/landing.caddy` apex vhost — no process to supervise,
  nothing new listening.
- **Auth-agnostic.** By default the portal is public (a link directory). `landing` in
  `GATED_APPS` in `.env` puts the sign-in of the optional Matrix-SSO gateway in front of
  the whole portal. The vhost has an `/authgw/*` proxy so the page's account
  bar can show your sign-in state when the gateway is enabled (it degrades to
  "signed out" when it is not). See [APP_AUTH.md](APP_AUTH.md).

## Enabling it

```sh
# in .env
ENABLE_LANDING=true
LANDING_BRAND="My Home"      # optional; defaults to ${DOMAIN}
```

Then run the step and restart Caddy. (The installer skips the step if it already ran once
with the flag off.) It renders the page, writes the apex vhost and checks the Caddyfile.

```sh
bash scripts/steps/84-install-landing.sh
bash scripts/ops/restart.sh caddy
```

`LANDING_BRAND` is shown verbatim in the title/header/footer; it is HTML-escaped at
render time, but keep it plain text.

### Manual Cloudflare step

The portal lives at the **bare apex** (`${DOMAIN}`), so add a Cloudflare Tunnel
public hostname for the apex (CNAME-flattened) → `http://localhost:${CADDY_PORT}`,
alongside your subdomain hostnames. If you also run mail on the apex, the records
coexist (MX/TXT are separate from the tunnel hostname).

## Customizing

- **Brand:** `LANDING_BRAND` in `.env`.
- **App cards:** they are generated from the `ENABLE_*` flags — enable/disable an
  app and re-run with `--force` to add/remove its card.
- **Site cards:** generated from the Pocket Pages registry — deploys and deletes
  refresh them automatically (no installer rerun). Every deployed site is
  listed; the portal is public by default, so gate it behind the SSO gateway
  (above) if you don't want a public directory.
- **Look or copy:** edit `scripts/landing/index.html.tmpl` (the `__BRAND__`
  token plus the standalone `POCKET_CARDS` and `POCKET_SITES_SECTION` marker
  lines are the only substitution points), then re-run with `--force` — or just
  `bash scripts/landing/regen-landing.sh` for a content-only re-render (it
  never touches the vhost).

When no optional apps are enabled, the grid still shows the Chat card plus a hint to
enable apps in `.env`.

> Note for contributors: `regen-landing.sh` is the repo's one script that ships
> **with the executable bit** — the deploy/delete hook gates on `[ -x ]` and
> would silently no-op without it.
