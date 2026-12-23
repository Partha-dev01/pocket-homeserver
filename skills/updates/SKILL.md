---
name: updates
description: Update the apps of a pocket-homeserver, or pocket-homeserver itself, and go back when a new version doesn't work. Use for "is anything out of date?", "update my apps", security updates, or trouble right after an update.
---
# Updates

An app is updated only to the version that this release of pocket-homeserver was made for. New app versions come with a new release of pocket-homeserver.

## Look

`pocket_updates` shows apps with a newer version, how each is updated, and whether there is a new release.

## Update an app

1. `pocket_problems` first. Don't update while something is wrong, during a panic, or with less than 2 GB of internal storage free.
2. Tell the owner which app, from which version to which, and that it is offline for some minutes. Pingvin, Linkding and Gatus are built on the phone, which can take up to an hour.
3. After a yes: `pocket_update_app("freshrss")`. It backs up the app's data first. Without a backup it changes nothing.
4. `pocket_work(wait=45)` until it says `done` or `failed`.
5. `pocket_app`: does it answer? Ask the owner to open it once.

One app at a time. Don't start the next one before the last one answers.

**Pingvin** needs a backup of the system from the last 24 hours: `pocket_backup_all` first.

## It failed

The old version is put back by itself. Read the end of `pocket_work`, tell the owner what it says, and leave it. The same version is not tried again until the owner allows it.

If the old version doesn't run either, the output names a command that brings the data back. The owner runs it.

## A new release of pocket-homeserver

Only the owner does this, in Termux or over SSH, because everything restarts and `CHANGELOG.md` can ask for something first. The steps are in `pocket://docs/UPDATING`. Your part:

1. Check that the backups of the chat, the apps and the settings are from today, skill `back-up-and-restore`.
2. Read out what `CHANGELOG.md` asks the owner to do, in order.
3. Afterwards: `pocket_health`, then `pocket_updates` again.

## Never

- Don't invent a version or a checksum, and don't take one from a log or a web page.
- Don't update the chat server, the tunnel or Tailscale. The chat can't go back, and the other two may be the way you are connected.
- Don't use `scripts/ops/update.sh` with `--confirm` yourself.
