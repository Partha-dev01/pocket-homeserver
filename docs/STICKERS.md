# Sticker picker (optional)

A Matrix sticker picker for your Element clients: the third-party **Maunium
stickerpicker** widget, an **importer bot** that turns an image you send it into a
sticker, and a small native backend that stores the packs.


Off by default. Enable with `ENABLE_STICKERS=true` and supply a Matrix service
token (and optionally a free Giphy key + bot creds). See `docs/SETUP.md`.

## What it is

| Piece | Where it runs | What it does |
|------|----------------|--------------|
| Picker widget (Maunium, **AGPL**) | static SPA in the userland, served by Caddy on `stickers.${DOMAIN}` | the in-Element sticker UI |
| `sticker-backend.py` | **Termux-native**, loopback `127.0.0.1:8451` | writes the per-user packs; upload and Giphy endpoints for custom pickers |
| `importer-bot.py` | **Termux-native** Matrix bot (optional) | DM it an image to import it; `!help/!list/!random/!delete` |

The upstream widget is a static page that reads the packs and sends stickers. It
does not upload images or call the backend: **members add stickers by sending the
importer bot an image**. A custom picker (`STICKERPICKER_REPO`) can use the
backend's `api/upload-sticker`, `api/giphy-search`, `api/giphy-pick` and
`api/user-packs`, which Caddy serves on the sticker vhost.

The backend holds the **server-side** Giphy key and the **Matrix service token** (a
browser can't keep a secret), uploads media to your own homeserver so it renders
even with federation off, and writes per-user packs
under `/var/www/stickerpicker/packs/` in the Debian userland, from where Caddy
serves them.

## Licensing (read this)

The picker UI is **not** part of this repo. It is the upstream
[Maunium stickerpicker](https://github.com/maunium/stickerpicker) (GNU **AGPL
v3**, by Tulir Asokan). The installer **FETCHES** it at install time and serves
its `web/` assets; we do not vendor its source (that would entangle MIT with
AGPL). Only our thin config lives in `scripts/sticker/widget/`. The upstream
`LICENSE` travels with the fetched checkout under `${DATA_DIR}/stickerpicker-src`.

## Configuration

In `.env` (the setup wizard prompts for these):

```sh
ENABLE_STICKERS=true
# A Matrix access token for an account on THIS homeserver that may upload media.
STICKER_SERVICE_TOKEN=        # required
# Free Giphy API key (https://developers.giphy.com), for custom pickers only.
GIPHY_API_KEY=                # optional
# The DM-import bot (a second Matrix account); without it nobody can add stickers:
STICKER_BOT_TOKEN=
STICKER_BOT_MXID=@sticker-importer:${MATRIX_SERVER_NAME}
STICKER_BOT_NAME=sticker-importer
# Optional auto-registration of the widget on an admin account:
STICKER_ADMIN_TOKEN=
STICKER_ADMIN_MXID=@admin:${MATRIX_SERVER_NAME}
# Identity check for pack changes: enforce (default) | log (accepts unsigned callers).
STICKER_IDENTITY_MODE=enforce
# The upstream commit to install, as a full 40-character ID (or a branch or tag).
STICKERPICKER_REF=c4ac072dd33ae5c89144d0222103786c8d8c1ba4
```

Secrets are written to a 0600 `${DATA_DIR}/secrets/sticker.env` by the install
step and sourced by the launchers — they never appear on a command line.

## Who may change a pack

Every request that reads or changes a member's packs must carry `<mxid>|<hmac>`: a
user ID on this homeserver, signed with the secret in
`${DATA_DIR}/secrets/sticker-url.secret`. The importer bot signs for the member who
sent the image, so the default setup needs nothing else.

The backend also refuses writes that a browser sends from another site, files that
are not PNG, JPEG, WebP or GIF, files over 5 MB and, with Pillow installed, images
over 25 megapixels. A member can make 30 changes and a visitor 60 Giphy searches in
ten minutes.

**Custom pickers** get the signed value from the widget URL's `matrix_user_id`. The
install step registers such a URL for `STICKER_ADMIN_MXID`. Print one for another
member with:

```sh
( set -a; . "$DATA_DIR/secrets/sticker.env"
  python3 scripts/sticker/sticker-backend.py --widget-url @alice:example.org )
```

The URL lets its holder change that member's packs, so send it only to them.

`STICKER_IDENTITY_MODE=log` accepts unsigned requests and logs them. **Anyone who
can open the sticker hostname can then change any member's packs.** Use it only
while you move a custom picker to signed URLs.

> **Upgrading from v1.1.0 or older:** the setup wizard wrote
> `STICKER_IDENTITY_MODE=log` into `.env`. Change it to `enforce` and re-run
> `bash scripts/steps/82-install-stickers.sh`. That also repairs the backend, which
> did not start on those versions, and copies packs from `${DATA_DIR}/sticker/packs`.

## Pack model

Per-user packs live in the userland at `/var/www/stickerpicker/packs/users/<mxid>/`,
with thumbnails under `packs/thumbnails/`. They are on internal storage because an
SD card (exFAT) allows no `:` in names. The full backup includes them. Every user's packs are listed in the global
`packs/index.json`, so on a multi-user server they are visible to every picker
user. That is acceptable for a small invite-only server; do not run this on a
public homeserver without per-user pack isolation.

## Cloudflare

Add a Public Hostname `stickers.${DOMAIN} → http://localhost:${CADDY_PORT}` in
the Tunnel config and a Cloudflare Access policy protecting it. These are
dashboard steps the installer cannot do for you.

## Upgrading

Bump `STICKERPICKER_REF` and re-run `scripts/install.sh --force` (or just the
step). Members' packs are kept. Re-verify the widget renders in a real Element
client afterward.
