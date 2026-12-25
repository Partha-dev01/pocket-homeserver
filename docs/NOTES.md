# Trilium — notes / wiki (`wiki.${DOMAIN}`)

Trilium Notes (the maintained **TriliumNext** fork) is a hierarchical
notes/personal-wiki app with rich text, code notes, attributes, and full-text
search. It is **optional and OFF by default** — enable it with `ENABLE_TRILIUM=true`.
It lives on `wiki.${DOMAIN}` (the lighter **Memos** app already owns
`notes.${DOMAIN}`; the two are independent and can both be enabled).


## How it installs

`scripts/apps/trilium.sh` downloads the **official first-party arm64 SERVER
tarball** (`TriliumNotes-Server-v<ver>-linux-arm64.tar.xz`, sha256-pinned in
`config/versions.env`). That asset is built in TriliumNext's own CI and **bundles
its own Node runtime + a prebuilt arm64 `better-sqlite3`** — so there is **no
node-gyp / npm compile** on the supported path (this is what makes it feasible on a
phone, where a from-source Node build would be heavy and fragile). The from-source
build path is **explicitly unsupported**.

It runs via the bundled Node on loopback
`127.0.0.1:9121`; Caddy fronts the edge.

### GLIBCXX boot-smoke (fail-closed)

The bundled `better-sqlite3` is a dynamically-linked native module, so it needs a
new-enough `libstdc++`. The install runs a **one-time boot-smoke** — it loads the
module with the bundled Node and **fails closed with a clear message** if the
userland's `libstdc++`/GLIBCXX is too old, instead of starting a service that keeps
crashing.

## Auth model

Trilium's **browser UI** is cookie/session based, so it works behind:

- its **own password login** (the default, `TRILIUM_NOAUTH=false`). The installer sets the
  password to `ADMIN_PASSWORD` from `.env` before Trilium has an address. Change it in Trilium;
  a second run doesn't touch it. And/or
- the **Cloudflare Access** edge policy, and/or
- the optional **Matrix sign-in** (`GATED_APPS` in `.env`). If — and only if — you front it with the gateway and have confirmed the
  loopback bind holds, you may set `TRILIUM_NOAUTH=true` so the gate is the sole
  auth.

> `noAuthentication=true` is a **footgun** if the loopback bind or the gate ever
> fails open — then the instance is unauthenticated. We **default it OFF**; enable
> it only behind a confirmed gate.

**ETAPI (the REST API) + the desktop/mobile SYNC client** are native-token clients
that **cannot** follow a 302. If you use them, keep native auth ON and give
`wiki.${DOMAIN}` a **Bypass** policy in Cloudflare Access: Trilium's password is then the
only lock. A script of yours that can send headers can use a service token instead. See
[APP_AUTH.md](APP_AUTH.md#programs-that-cant-show-a-sign-in-page).

### Loopback bind (load-bearing)

Trilium **defaults to `0.0.0.0`** (confirmed in its source). The launcher forces
`TRILIUM_NETWORK_HOST=127.0.0.1` and the install **asserts** it fail-closed —
otherwise the instance would be LAN-exposed. `TRILIUM_NETWORK_TRUSTEDREVERSEPROXY=loopback`
lets Trilium read `X-Forwarded-*` from the loopback Caddy.

## Storage (document.db on ext4 — load-bearing)

`document.db` (+ WAL/SHM) and the whole data dir live on **ext4** at
`$HOME/.pocket/trilium` (bind-mounted to `/opt/trilium/data`), never on exFAT —
`better-sqlite3` + WAL need real `fsync`, atomic rename, and locks. Attachments are
stored **inside** the data dir/DB (there is no external blob tier), so plan for the
DB to grow on ext4.

## Upgrades

A new version converts the database on its first start, and that is **one-way**.
`scripts/ops/update.sh trilium --to <version> --sha256 <hash> --confirm` saves the data
first ([UPDATING.md](UPDATING.md)). The hash is on the GitHub release page. If you use the
desktop or mobile sync client, upgrade those at the same time.

Scripts that run on the server and the SQL console are off by default since Trilium 0.104.

## Resource & Risk

| Dimension | Assessment |
|---|---|
| **RAM (idle, estimate)** | ~120–220 MB (a persistent Node/Express + better-sqlite3 process), heavier than the Go/PHP apps; upstream's stated minimum is 256 MB. |
| **RAM (peak, estimate)** | ⚠️ **300–600 MB+** during the built-in **OCR** (image/PDF/Office text extraction) and spreadsheet note types, large imports, or FTS reindex. These are **heavy on-demand** ops. Use them sparingly on a phone. |
| **CPU / LMK / thermal** | Idle is benign. OCR / big import / reindex are the LMK + thermal hotspots; the supervisor backoff + WAL recover a kill cleanly. |
| **Storage (estimate)** | ~250–350 MB installed (bundled Node + node_modules). `document.db` grows with notes/attachments (no SD offload). |
| **Supply chain** | Strong: official CI-built, sha256-pinned first-party arm64 asset (no node-gyp). Source build is unsupported. |
| **On-device risk** | The GLIBCXX check above is the most likely point of failure. |
| **Auth boundary** | Browser UI = the login gate is fine; **ETAPI and the sync client need a way through Cloudflare Access** (see above). |
| **CF tunnel ~100 MB cap** | Bulk note/attachment imports can exceed it — do large imports on loopback/LAN. |

## Enabling

```ini
# .env
ENABLE_TRILIUM=true
# Optional: set true ONLY when fronting Trilium with the Matrix-SSO gateway.
TRILIUM_NOAUTH=false
```

Then `./pocket.sh` → Install, restart Caddy if the stack was
already running (`bash scripts/ops/restart.sh caddy`), add the `wiki.${DOMAIN}` public hostname (and an
Access policy) in the Cloudflare dashboard, and sign in. To
disable: set `ENABLE_TRILIUM=false`, then run
`bash scripts/start-stack.sh --restart` ([details](APPS.md#enabling-disabling-and-upgrading)).

## You already have notes in the desktop app

A new Trilium on the phone starts with a document of its own, and Trilium can't sync two
different documents. Bring yours to the phone first:

1. In the desktop app, set a password if you have none, and make a backup
   (*Options*, *Backup*). Both need the same Trilium version.
2. On the phone's Trilium, sign in and choose *Options*, *Database*, *Start over*. Then run
   `bash scripts/ops/restart.sh trilium`.
3. Open it again, give the password, and choose to restore a backup. Pick the file from step 1.
   It replaces what was on the phone, and from now on the password is the one of your desktop app.
4. In the desktop app, enter the address of the phone's Trilium under *Options*, *Sync*.
   Through Cloudflare Access this needs the exemption for the sync client described above.

## See also

- [APP_AUTH.md](APP_AUTH.md#programs-that-cant-show-a-sign-in-page): how programs get past Cloudflare Access.
- [SECURITY.md](SECURITY.md) — the loopback-only edge model + the ~100 MB body cap.
- [BACKUPS.md](BACKUPS.md): how to save `document.db`.
- [UPDATING.md](UPDATING.md) — version pins.
