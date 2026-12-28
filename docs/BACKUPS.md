# Backups & recovery

pocket-homeserver has backup scripts in [`scripts/ops/`](../scripts/ops/). You can start
them from `./pocket.sh` → **Backups & restore**, from the [admin panel](ADMIN.md), or by
hand. The archives go to `${BACKUP_DIR}` (default `${DATA_DIR}/backups`), each with a
`.sha256` checksum file next to it.

> The archives are **on the same phone**. If the phone or its SD card is lost or dies,
> they are gone too. Copy them somewhere else regularly:
> see [What to copy off the phone](#what-to-copy-off-the-phone).

## What gets backed up

Your data is in more than one place, so there are four backups:

| Script | What it saves | What stops meanwhile | Output |
|---|---|---|---|
| [`ops/backup-db.sh`](../scripts/ops/backup-db.sh) | the chat: the Matrix database, and the files and pictures people uploaded in chat | the chat server | `${BACKUP_DIR}/db/db-<UTC>.tar.zst` |
| [`ops/backup-apps.sh`](../scripts/ops/backup-apps.sh) | the data of your apps, one archive per app | one app at a time, while its files are copied | `${BACKUP_DIR}/apps/<app>-<UTC>.tar.zst` |
| [`ops/backup-settings.sh`](../scripts/ops/backup-settings.sh) | your settings and keys, [only encrypted](#make-a-key-once). `backup-apps.sh` runs it at its end | nothing | `${BACKUP_DIR}/apps/settings-<UTC>.tar.zst.age` |
| [`ops/backup-all.sh`](../scripts/ops/backup-all.sh) | the whole Debian system: installed programs, their settings, and the chat again. Large and slow | the chat server; everything else keeps running | `${BACKUP_DIR}/rootfs/rootfs-<UTC>.tar.zst` |

The chat archives grow with the files people upload.

> **Coming from v1.1.0 or older? [Make a key](#make-a-key-once), then make these backups
> once now.** Those versions had no backup for the apps' data or for your settings and keys,
> and this page wrongly said that copying `${DATA_DIR}` was enough. Their full backup also failed whenever the server was running. So you may not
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
| `~/.pocket/assistant` | the assistant's chats, its jobs with their reports, and which model it uses; not its keys | `backup-apps.sh`. Without a key: **nothing** |
| `${DATA_DIR}/snappymail`, `${DATA_DIR}/state/sites-forms.db` | webmail settings and address books, messages sent through forms on your sites | `backup-apps.sh` |
| `.env` in the `pocket-homeserver` folder | all your settings, with passwords | `backup-settings.sh`. Without a key: **nothing** |
| `${DATA_DIR}/secrets`, `${DATA_DIR}/auth-gw` | passwords and keys of the panel, the bots, some apps and the sign-in gateway | `backup-settings.sh`. Without a key: **nothing** |

Tailscale's identity, the honeypot's records and the metrics history are not saved either.
Sign the phone in to Tailscale again instead.

`backup-all.sh` copies Pingvin's database while Pingvin runs. If somebody uploads a file
at that moment, the copy can be incomplete.

### Make a key, once

Your settings and keys open everything on this server, so they are only saved encrypted.
The key for that is a pair: the public half stays on the phone and can only lock, the
private half opens and belongs somewhere else. The assistant's chats and reports are only saved
with that key too: they can hold lines of your logs, with names and IP addresses, and whoever
has the memory card could read them. In Termux:

1. `pkg install age`
2. `age-keygen -o ~/pocket-backup-key.txt`. It prints a public key that starts with `age1`.
3. Write that public key into `.env`: `BACKUP_AGE_RECIPIENT=age1...`
4. Move the file `pocket-backup-key.txt` to a computer or into a password manager, and
   delete it on the phone.
5. Run `bash scripts/ops/backup-apps.sh` and look for *settings and keys saved, encrypted*.

From then on every backup is encrypted, to `<archive>.age`. The readable archive of the chat,
an app or the Debian system is on the card for a moment, until it is encrypted; the settings
never are.

> **Without the private key nobody can open these backups, you included.** Keep it in two
> places, and not only on the phone.

### What to copy off the phone

1. `${BACKUP_DIR}`, after a fresh run of `backup-db.sh`, `backup-apps.sh` and `backup-all.sh`,
2. the large files, if they matter to you,
3. only if you have not made a key: `${DATA_DIR}/secrets`, `${DATA_DIR}/auth-gw` and the
   `.env` file.

Without a key the copy contains readable passwords, so keep it somewhere private. With a key,
[the archives can go to online storage](#off-device-encrypted-backup-s3-compatible) by
themselves.

## Back up by hand

```sh
bash scripts/ops/backup-db.sh             # the chat
bash scripts/ops/backup-apps.sh           # every app that has data, then the settings and keys
bash scripts/ops/backup-apps.sh memos     # only this one
bash scripts/ops/backup-settings.sh       # only the settings and keys
bash scripts/ops/backup-all.sh            # the whole Debian system
```

- An app that isn't running stays off. If one app fails, the others are still saved, and
  the script ends with an error that names the one that failed.
- `BACKUP_APPS_SKIP` in `.env` leaves apps out, for example
  `BACKUP_APPS_SKIP="kavita audiobookshelf"`. The name `settings` leaves those out.
- Only one backup runs at a time. A second one stops with a message.
- If a file can't be read, `backup-all.sh` names it and makes **no** archive, rather than
  one with a hole in it. Started from the panel, its messages are in
  `${POCKET_LOG_DIR}/backup-job.log`.

## How many are kept

[`ops/rotate-backups.sh`](../scripts/ops/rotate-backups.sh) runs at the end of every
backup and deletes older archives. Set the numbers in `.env`:

| Setting | Default | Keeps |
|---|---|---|
| `BACKUP_KEEP_DB` | `3` | chat backups |
| `BACKUP_KEEP_ROOTFS` | `4` | full backups |
| `BACKUP_KEEP_APPS` | `7` | backups of each app, and of the settings |

Some stay longer:

- **The last ones with the app's data.** Each backup is looked into while it is made: is the app's
  database there, and does it begin like one? As long as none of the newest seven has it, as many
  older ones stay. This is noted beside the archive, in a small file that ends in `.holds`.
- **The one from before a loss.** If a backup is without the app's data, or its database is less than half
  as large as the time before, or it fails the [test](#prove-that-they-can-be-read-back), the newest good
  one before it stays until you delete it. (Of those kept because of the size, the newest two and the largest.) After a failed test the script goes back until one is proven. The
  file beside it that ends in `.keep` says why. To keep any other archive, make such a file yourself:
  `touch FILE.tar.zst.keep` (without `.age`).
- **Files with a name of your own** in these folders are neither counted nor deleted.

### When an app has lost its data

The page Backups says *its data is gone* or *without its data*, `backup-apps.sh` ends with an error,
and with alerts on you get a message. The app's database is missing, empty or not a database any
more. A full card or a power cut can do that.

1. **Don't start or update the app yet.** Many apps make a new, empty database at their next start.
   They then look as if you had just installed them.
2. **Bring the data back.** Without `--from=` this takes the newest backup that has it. If one failed the
   test and no newer one has passed it, this takes the newest one that did, and says so:

   ```sh
   bash scripts/ops/restore-app.sh vaultwarden                         # only looks
   bash scripts/ops/restore-app.sh vaultwarden --confirm=RESTORE-APP
   ```

3. **Delete the backup that was kept** when everything is there again: on the page Backups, or the
   archive with the files beside it in `${BACKUP_DIR}/apps`. Until then the page reminds you.

- **You wanted to begin anew?** Start the app. The next backup has its new database, and the message
  ends. The last backup with the old data still stays until you delete it.
- **You wanted to update the app?** `update.sh` refuses while the data is missing, and names the backup that
  is kept and the command that brings it back.
- **You removed the app?** Write `ENABLE_...=false` for it into `.env`. Its old backups stay until you
  delete them.
- **The app was started before you noticed?** Then its new, empty database is in the newest backups. If
  it is less than half as large as the old one, the page Backups says *much smaller than before*, and
  with alerts on you get a message. Restore the one that was kept, with `--from=FILE`. If you have only
  tidied up, delete that one, and the message ends.

What this can't see:

- A database that was lost and made anew between two backups, if the new one is more than half as large
  as the old one. A new one isn't always small: Forgejo's has more than 2 MB before anybody uses it.
- Files beside the database that are gone, such as the repositories in Forgejo.
- Damage behind the beginning of a database, until you [test the backups](#prove-that-they-can-be-read-back).

So test them now and then, more often than every seventh backup, and look into your apps after a crash or
a full card.

**From 1.1.1 or older:** those versions deleted the older backups without looking. Before you update,
open each app once and see whether your data is there. If something is missing, copy
`${BACKUP_DIR}/apps` somewhere else first, and set `BACKUP_KEEP_APPS=99` until you have it back.

## Prove that they can be read back

```sh
bash scripts/ops/verify-backup.sh
```

It unpacks the newest backup of the chat and of each app into a scratch folder, checks that the
app's database is there and whole, and deletes the folder. Nothing is stopped or changed. With
`--archive=FILE` it tests an older one. Also in `./pocket.sh` → Backups
& restore → *Prove the backups*. What "proven" means, and what about encrypted backups:
[ALERTS.md](ALERTS.md#can-i-get-my-data-back). With alerts on, you hear when backups stop.

## Restore

First look, then act. Without the confirm phrase, the three restore scripts change nothing.
They check the archive's checksum and refuse a damaged one. What they replace is renamed,
not deleted.

**One app** (also in `./pocket.sh` → Backups & restore → *Restore one app's data*):

```sh
bash scripts/ops/restore-app.sh memos                         # check the newest backup with data in it
bash scripts/ops/restore-app.sh memos --confirm=RESTORE-APP   # put it back
```

`assistant`, `snappymail` (webmail) and `sites-forms` (messages from forms) count as apps here.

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
- If it fails, it puts the system from before back and starts it. If Android ends it
  half-way, nothing but the panel starts until you run it again; `doctor.sh` says how to go
  back instead.

**The settings and keys** are only needed on [a new phone](#on-a-new-phone):
`bash scripts/ops/restore-settings.sh --help`.

For encrypted archives, copy your private key file to the phone and add
`--key="$HOME/pocket-backup-key.txt"` to the command. Delete the file afterwards.

[RESTORE_AND_ROTATION.md](RESTORE_AND_ROTATION.md) lists every option, and how to go back
if you don't like the result.

### On a new phone

You need one full backup, one chat backup, the backups of your apps and settings, and your
private key.

1. **If the old phone still runs,** stop its server: `bash scripts/ops/panic-hard.sh` there.
   Two phones with the same tunnel token would share your visitors between them.
2. **Prepare the new one:** Termux as in [SETUP.md](SETUP.md), steps 1 and 2, this repository,
   and `pkg install age python`.
3. **Make the data folder** on the new card and copy your saved `backups` folder into it. The
   card has another name than the old one: `ls /storage` shows it. Or move the old card itself.
4. **Copy the private key file** into Termux's home folder.
5. **Bring the settings back.** The first `restore-settings.sh` only looks, the second one
   does it:

   ```sh
   D=/storage/XXXX-XXXX/pocket-homeserver      # your data folder on this card
   S="$(ls "$D"/backups/apps/settings-*.age | tail -n 1)"
   bash scripts/ops/restore-settings.sh "$S" --key="$HOME/pocket-backup-key.txt" --data-dir="$D"
   bash scripts/ops/restore-settings.sh "$S" --key="$HOME/pocket-backup-key.txt" --data-dir="$D" --confirm=RESTORE-SETTINGS
   ```

6. **Install:**

   ```sh
   bash scripts/install.sh --reset      # forget what was installed on the old phone
   bash scripts/install.sh
   ```

7. **The Debian system and the chat:**

   ```sh
   bash scripts/ops/restore.sh --key="$HOME/pocket-backup-key.txt" --confirm=ERASE-AND-RESTORE
   ```

8. **Each app** that has a file in `backups/apps`, also `assistant`, `snappymail` and `sites-forms`:

   ```sh
   bash scripts/ops/restore-app.sh memos --key="$HOME/pocket-backup-key.txt" --confirm=RESTORE-APP
   ```

9. **The rest:** copy music, books and the other large folders, and sign in to Tailscale again.
10. **When everything works,** delete the key file and what the restores set aside: everything
    called `*.before-restore-*` in `~/.pocket` and in the data folder, and the Debian system
    that step 6 installed, more than 1 GB. This shows its folder; delete it with `rm -rf`:

    ```sh
    find "$PREFIX/var/lib/proot-distro" -maxdepth 3 -name '*.broken-*'
    ```

Without a key, put your saved `.env` into the `pocket-homeserver` folder in step 5, correct
`DATA_DIR` in it, and copy `secrets` and `auth-gw` into the data folder.

Steps 1 and 3 to 8 were tried in Termux inside containers, with the chat and four apps, and
steps 2 to 5 in a Termux with nothing installed, but not with two real phones. So erase nothing
on the old one until the new one works.

## Scheduled backups (the daemon)

Set `ENABLE_BACKUP_DAEMON=true` in `.env` and run `bash scripts/start-stack.sh`. A small
service then wakes once a day at `BACKUP_DAEMON_HOUR` (UTC, default `4`) and runs what is
due:

| When (UTC) | Runs |
|---|---|
| every day; or Sundays / the 1st of the month with `BACKUP_DB_CADENCE=weekly` / `monthly` | `backup-db.sh`, then `backup-apps.sh` with the settings |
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
BACKUP_AGE_RECIPIENT=age1…        # required, see "Make a key, once"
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

It uploads the `*.tar.zst.age` archives of all four kinds with their checksums, skips
what is already there, and keeps as many as `BACKUP_KEEP_*` says. It refuses to run
without `BACKUP_AGE_RECIPIENT`, so nothing readable leaves the phone.

### Good to know

- **It can use your mobile data.** The monthly full backup is large, and the chat backup
  grows with the files people upload.
- **An archive of 5 GiB or more is not uploaded.** The script says so loudly. Copy that
  one by hand.
- **To restore from there,** download the `.age` and `.sha256` files into
  `${BACKUP_DIR}/db`, `rootfs` or `apps`, then [restore](#restore) as usual.
- **Not included:** your large files.
- Give the storage key access to this one bucket only (write, list, delete).
