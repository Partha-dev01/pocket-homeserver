---
name: back-up-and-restore
description: Make, check and bring back backups of a pocket-homeserver - chat, apps, settings and the whole system. Use before updates and repairs, for a weekly check, when data is lost or damaged, or when moving to a new phone.
---
# Backups

## What there is

| Name | Contains | Made with | Meanwhile |
|---|---|---|---|
| `chat` | messages, accounts and uploads of the chat | `pocket_backup_db` | the chat is offline |
| an app, for example `vaultwarden` | the data of that app | `pocket_backup_app("vaultwarden")` | that app is offline |
| `settings` | `.env`, passwords and keys, only encrypted | `pocket_backup_app("settings")` | nothing |
| `system` | Debian with all programs, the chat, Pingvin's database, the owner's websites | `pocket_backup_all` | the chat is offline, up to an hour |

`pocket_backup_app("all")` does every app and the settings. **In no backup:** music, books, audiobooks and shared files. The owner copies those.

## Make

1. `pocket_backups_list`: what is old or missing?
2. Ask the owner, and say what will be offline.
3. Start one. Then `pocket_work(wait=45)` until it says `done` or `failed`. Only one runs at a time. Never start it a second time because it takes long.
4. `failed`: read the lines below it. Often the storage is full, skill `storage-full`.
5. `cut off`: Android ended it. Start it once more. If it happens again, skill `phone-settings`.

## Check

`pocket_backup_check` unpacks the newest backups, looks at the databases and deletes the copy. Once a week is enough. For an encrypted backup it can only compare the checksum, because the key is not on the phone. By hand: `bash scripts/ops/verify-backup.sh`.

Read the result word for word. *Proven* means that it was unpacked and its databases are whole. *Checksum is right, but not proven* means that nobody has looked inside. Never call a backup good because it exists or is new.

## Lost data

`pocket_backups_list` says `lost_their_data`, `the_newest_is_without_the_data` or `the_newest_is_damaged`, or `pocket_problems` says that an app has lost its data.

1. Don't restart, update or back up that app. Many apps make a new, empty database at their next start.
2. Tell the owner at once, with the file in `newest_with_the_data`. It is kept until the owner deletes it.
3. `pocket_restore_describe` gives the commands. By hand: `pocket://docs/BACKUPS`, "When an app has lost its data".

## Bring back

No tool does this. `pocket_restore_describe(app="vaultwarden")` gives the commands, also for `chat` and `settings`. The owner runs them.

1. Is it needed? If the app doesn't start, skill `app-down` first. A restore throws away everything since the backup.
2. Say how old the backup is and what will be missing.
3. The owner runs the first command. It checks the backup and changes nothing.
4. Only if that worked: the second command, with the confirm phrase.
5. `pocket_app` to see whether it runs. What was there before is kept next to it, and can be deleted later.

A new phone: `pocket://docs/BACKUPS`, "On a new phone". It starts with the settings.

## Tell the owner once

- The backups are on the same phone. If it is lost or breaks, they are gone too, unless copies are somewhere else.
- `settings` needs a key, once. `bash scripts/ops/backup-settings.sh` says how to make it. The private key belongs somewhere outside the phone.
