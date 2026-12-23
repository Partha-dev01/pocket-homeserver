# Backups & recovery

pocket-homeserver has backup scripts in [`scripts/ops/`](../scripts/ops/). You can start
them from `./pocket.sh` → **Backups & restore**, from the [admin panel](ADMIN.md), or by
hand. The archives go to `${BACKUP_DIR}` (default `${DATA_DIR}/backups`), each with a
`.sha256` checksum file next to it.

> The archives are **on the same phone**. If the phone or its SD card is lost or dies,
> they are gone too. Copy them somewhere else regularly:
> see [What to copy off the phone](#what-to-copy-off-the-phone).

## What gets backed up

Your data is in more than one place, so there are three backups:

| Script | What it saves | What stops meanwhile | Output |
|---|---|---|---|
| [`ops/backup-db.sh`](../scripts/ops/backup-db.sh) | the chat: the Matrix database, and the files and pictures people uploaded in chat | the chat server | `${BACKUP_DIR}/db/db-<UTC>.tar.zst` |
| [`ops/backup-apps.sh`](../scripts/ops/backup-apps.sh) | the data of your apps, one archive per app | one app at a time, while its files are copied | `${BACKUP_DIR}/apps/<app>-<UTC>.tar.zst` |
| [`ops/backup-all.sh`](../scripts/ops/backup-all.sh) | the whole Debian system: installed programs, their settings, and the chat again. Large and slow | the chat server; everything else keeps running | `${BACKUP_DIR}/rootfs/rootfs-<UTC>.tar.zst` |

The chat archives grow with the files people upload.

> **Coming from v1.1.0 or older? Make these backups once now.** Those versions had no
> backup for the apps' data, and this page wrongly said that copying `${DATA_DIR}` was
> enough. Their full backup also failed whenever the server was running. So you may not
> have either of them:
>
> ```sh
> bash scripts/ops/backup-apps.sh
> bash scripts/ops/backup-all.sh
> ```

### Where your data is

| Where | What is there | Saved by |
|---|---|---|
| `~/.pocket/<app>`, on the phone's internal storage | the databases, accounts and keys of AdGuard Home, Audiobookshelf, FileBrowser, Forgejo, FreshRSS, Kavita, Linkding, Memos, Navidrome, Radicale, Syncthing, Trilium, Vaultwarden, Vikunja and Wallabag, and the mailboxes (`maddy`) | `backup-apps.sh` |
| the Debian system, also internal storage | the chat with its uploaded files | `backup-db.sh` and `backup-all.sh` |
| the Debian system | your Pocket Pages sites, sticker packs, and Pingvin's database | `backup-all.sh` only |
| `${DATA_DIR}`, usually the SD card | large files: `music`, `books`, `audiobooks`, `files` (FileBrowser), `dufs`, `pingvin/uploads` | **nothing**: copy them yourself |
| `${DATA_DIR}/secrets` | passwords and keys of the panel, the bots and some apps | **nothing**: copy it yourself |
| `${DATA_DIR}/state/sites-forms.db`, `${DATA_DIR}/snappymail`, `${DATA_DIR}/auth-gw` | messages sent through forms on your sites, webmail settings, the sign-in gateway's keys | **nothing**: copy them yourself |
| `.env` in the `pocket-homeserver` folder | all your settings, with passwords | **nothing**: copy it yourself |

Tailscale's identity, the honeypot's records and the metrics history are not saved either.
Sign the phone in to Tailscale again instead.

`backup-all.sh` copies Pingvin's database while Pingvin runs. If somebody uploads a file
at that moment, the copy can be incomplete.

### What to copy off the phone

1. `${BACKUP_DIR}`, after a fresh run of all three scripts,
2. `${DATA_DIR}/secrets` and the `.env` file,
3. whatever else in the table says **nothing** and matters to you, such as the large files.

Keep the copy somewhere private: it contains passwords. The archives can be encrypted
([below](#encrypted-archives-age)), and [encrypted archives can go to online
storage](#off-device-encrypted-backup-s3-compatible) by themselves. That covers point 1
only.

## Back up by hand

```sh
bash scripts/ops/backup-db.sh             # the chat
bash scripts/ops/backup-apps.sh           # every app that has data
bash scripts/ops/backup-apps.sh memos     # only this one
bash scripts/ops/backup-all.sh            # the whole Debian system
```

- An app that isn't running stays off. If one app fails, the others are still saved, and
  the script ends with an error that names the one that failed.
- `BACKUP_APPS_SKIP` in `.env` leaves apps out, for example
  `BACKUP_APPS_SKIP="kavita audiobookshelf"`.
- Only one backup runs at a time. A second one stops with a message.
- If a file can't be read, `backup-all.sh` names it and makes **no** archive, rather than
  one with a hole in it. Started from the panel, its messages are in
  `${POCKET_LOG_DIR}/adminweb-async.log`.

## How many are kept

[`ops/rotate-backups.sh`](../scripts/ops/rotate-backups.sh) runs at the end of every
backup and deletes older archives. Set the numbers in `.env`:

| Setting | Default | Keeps |
|---|---|---|
| `BACKUP_KEEP_DB` | `3` | chat backups |
| `BACKUP_KEEP_ROOTFS` | `4` | full backups |
| `BACKUP_KEEP_APPS` | `7` | backups of each app |

## Encrypted archives (age)

Set `BACKUP_AGE_RECIPIENT` in `.env` to an [age](https://age-encryption.org) **public**
key and install age in Termux (`pkg install age`). Each archive is then encrypted to
`<archive>.age`, and the readable one is removed.

> Keep the **private** key somewhere else, not only on the phone. Without it nobody can
> open these backups, you included.

## Restore

First look, then act. Without the confirm phrase, both restore scripts change nothing.
They check the archive's checksum and refuse a damaged one. What they replace is renamed,
not deleted.

**One app** (also in `./pocket.sh` → Backups & restore → *Restore one app's data*):

```sh
bash scripts/ops/restore-app.sh memos                         # check the newest backup
bash scripts/ops/restore-app.sh memos --confirm=RESTORE-APP   # put it back
```

**Only the chat:**

```sh
bash scripts/ops/restore.sh --db-only
bash scripts/ops/restore.sh --db-only --confirm=ERASE-AND-RESTORE
```

**The whole Debian system and the chat:**

```sh
bash scripts/ops/restore.sh
bash scripts/ops/restore.sh --confirm=ERASE-AND-RESTORE
```

- This needs **one full backup and one chat backup**. If either is missing, it stops.
- It does not touch the apps' data in `~/.pocket`. Restore that per app, as above.
- It stops everything first, the admin panel too. Run it in Termux or over SSH, not from
  the panel.
- For encrypted archives, copy your private key file to the phone and set
  `BACKUP_AGE_IDENTITY` in `.env` to its path. Remove the key afterwards.

[RESTORE_AND_ROTATION.md](RESTORE_AND_ROTATION.md) lists every option, and how to go back
if you don't like the result.

### On a new phone

1. Set up Termux as in [SETUP.md](SETUP.md), steps 1 and 2, and get this repository.
2. Put your saved `.env` into the `pocket-homeserver` folder. Correct `DATA_DIR`: another
   SD card has another name.
3. Copy your saved files into the new `DATA_DIR`: `backups`, `secrets`, and the large
   folders. Leave out `state` (except `state/sites-forms.db`): it holds the installer's
   notes about what is already installed on the *old* phone. If you moved the old card
   itself, run `bash scripts/install.sh --reset` before the next step.
4. Run `bash scripts/install.sh`.
5. Restore the Debian system and the chat, then each app, with the commands above.

If the old phone still works, stop its server before step 4 (`bash scripts/ops/panic-hard.sh`
there): two phones with the same tunnel token would share your visitors between them.

The restore itself is tested. A complete move to another phone is not, so erase nothing on
the old one until the new one works.

## Scheduled backups (the daemon)

Set `ENABLE_BACKUP_DAEMON=true` in `.env` and run `bash scripts/start-stack.sh`. A small
service then wakes once a day at `BACKUP_DAEMON_HOUR` (UTC, default `4`) and runs what is
due:

| When (UTC) | Runs |
|---|---|
| every day; or Sundays / the 1st of the month with `BACKUP_DB_CADENCE=weekly` / `monthly` | `backup-db.sh`, then `backup-apps.sh` |
| the 1st of each month | also `backup-all.sh` |

Daily is the default for a reason: Android can stop the chat server at any time, and that
can damage its database. You then lose what was written since the last backup. See
[RESILIENCE.md](RESILIENCE.md).

The daemon and its backups run at the lowest priority, so your services stay usable. After
a change in `.env`, restart it: `bash scripts/ops/restart.sh backup-daemon`.

**A sign of life.** Set `BACKUP_DAEMON_HC_URL` to a ping address, for example from
[healthchecks.io](https://healthchecks.io). The daemon calls it after each wake, or
`<url>/fail` if the chat or an app backup failed. If the phone dies, the calls stop, and
that service tells you.

**To stop it,** set `ENABLE_BACKUP_DAEMON=false` and run
`bash scripts/start-stack.sh --restart`, or use `./pocket.sh` → Backups & restore →
*Stop the scheduled daemon*. While the switch in `.env` is still `true`, the watchdog
starts it again.

## Off-device encrypted backup (S3-compatible)

The phone can send its **encrypted** archives to any S3-compatible storage: Cloudflare R2,
Backblaze B2, AWS S3, Wasabi, MinIO.

```sh
ENABLE_OFFSITE_BACKUP=true       # in .env (or pick it in ./setup.sh)
BACKUP_AGE_RECIPIENT=age1…        # required, see above
```

Then create a secrets file. These keys never go into `.env`:

```sh
# ${DATA_DIR}/secrets/offsite.env   (chmod 600)
S3_ENDPOINT=https://<account>.r2.cloudflarestorage.com    # HTTPS required
S3_BUCKET=my-pocket-backups
S3_REGION=auto             # 'auto' for R2; a real region for AWS/B2/Wasabi
S3_ACCESS_KEY_ID=…
S3_SECRET_ACCESS_KEY=…
S3_PREFIX=pocket           # optional folder inside the bucket
```

The backup daemon sends new archives after each wake. By hand:
`bash scripts/ops/offsite-push.sh`, `./pocket.sh` → Backups & restore → *Push backups
off-device*, or the panel's **backups** page.

It uploads the `*.tar.zst.age` archives of all three kinds with their checksums, skips
what is already there, and keeps as many as `BACKUP_KEEP_*` says. It refuses to run
without `BACKUP_AGE_RECIPIENT`, so nothing readable leaves the phone.

### Good to know

- **It can use your mobile data.** The monthly full backup is large, and the chat backup
  grows with the files people upload.
- **An archive of 5 GiB or more is not uploaded.** The script says so loudly. Copy that
  one by hand.
- **To restore from there,** download the `.age` and `.sha256` files into
  `${BACKUP_DIR}/db`, `rootfs` or `apps`, then [restore](#restore) as usual.
- **Not included:** `${DATA_DIR}/secrets`, `.env` and your large files.
- Give the storage key access to this one bucket only (write, list, delete).
