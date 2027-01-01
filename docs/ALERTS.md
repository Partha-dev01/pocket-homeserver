# Alerts: know when it's broken, and that you can get your data back

Everything here is optional and off in a new install. It runs in the 15-minute round of the
watchdog, so there is no extra program in memory. The watchdog needs the **Termux:API** app
(F-Droid); the same app reads the battery.

## Turn it on

1. Run `./setup.sh`. It asks for a channel (ntfy, healthchecks.io or Matrix), whether you want
   these alerts, and for a heartbeat address. Everything else stays as it is. Or edit `.env`:
   `POCKET_ALERT_CMD` is the channel ([OBSERVABILITY.md](OBSERVABILITY.md)), and
   `ENABLE_ALERTS=true` switches the alerts on. A command that you had before keeps working. No
   restart is needed.
2. Try it, here or in `./pocket.sh` → Alerts:

   ```sh
   bash scripts/ops/alerts.sh test      # says whether the message went out
   bash scripts/ops/alerts.sh status    # what is wrong now, the last results
   ```

The Matrix channel can't tell you that Matrix or the tunnel is down. For that you need ntfy
or the heartbeat below.

## What you hear about

You get one message when something starts and one when it is over. If a message can't be sent,
for example without internet, it goes out in the next round.

| Name | When | Setting |
|---|---|---|
| `power` | the phone is not charging: unplugged, or the power is out | |
| `battery_low` | charge at or below the limit; over 10 points above it | `ALERT_BATTERY_LOW=20` (%) |
| `battery_hot` | battery at or above the limit; over 3 degrees below it | `ALERT_BATTERY_HOT=45` (°C) |
| `card` | `DATA_DIR` is gone, empty or can't be written: the memory card is loose, full or broken ([what to do](TROUBLESHOOTING.md#data_dir-is-not-there-or-is-not-the-folder-of-this-server)) | |
| `disk` | internal storage or `DATA_DIR` nearly full | `ALERT_DISK_FULL=90` (% used) |
| `service` | doesn't run, crashes again and again, or (chat and the web server) doesn't answer twice in a row | |
| `interrupted` | a restore was cut off in the middle, and nothing starts until it has run again | |
| `tunnel` | not connected to Cloudflare | |
| `lost` | the database of an app is gone or empty, or its whole folder is ([what to do](BACKUPS.md#when-an-app-has-lost-its-data)) | |
| `smaller` | the database of an app is less than half as large as in the backup before: tidied up, or begun anew ([what to do](BACKUPS.md#when-an-app-has-lost-its-data)) | |
| `backup` | no new backup of the chat, an app or the settings for too long | `ALERT_BACKUP_DAYS` (2, 8 or 32, from your backup schedule) |
| `restore` | the last test of a backup failed (below) | |
| `exposed` | an app without a login is open to everybody (below) | |

Leave some out with `ALERT_SKIP="power backup"`.

The watchdog repairs first and reports what is still wrong after that. What you stopped with
a panic, and what a backup or restore is holding, is not reported. The phone itself (power,
battery, storage) is reported also during a panic.

## Heartbeat: somebody else notices when the phone is dead

A dead phone can't send a message. Set `HEARTBEAT_URL` to an address that expects a call every
15 minutes and warns you when it stops, for example a healthchecks.io check with a period of 15
and a grace time of 30 minutes. It works without `ENABLE_ALERTS`. It is not called while a
service or the tunnel is down, or during a panic. Tell nobody the address: whoever knows it can
make a dead phone look alive. It is never written to a log.

`BACKUP_DAEMON_HC_URL` is something else: it reports the daily backup. Use another address.

## Can I get my data back?

```sh
bash scripts/ops/verify-backup.sh                # chat, every app that has data, the settings
bash scripts/ops/verify-backup.sh vaultwarden    # only one
bash scripts/ops/verify-backup.sh --archive=FILE # this archive instead of the newest
```

On the panel's page Backups each archive has a button for this. An older archive that is fine
doesn't end the alert about a newest one that isn't. Only a test that says *proven* ends it: after
*no space* or *checksum only* nobody knows yet, and the message on the page says so. With encrypted
backups that means one test with your private key.

It takes the newest backup, compares the checksum, unpacks it into a scratch folder on internal
storage, checks the databases and deletes the folder. Nothing is stopped and your live data is
not touched. For the chat it checks that every data file of the database is there and has its
full size.

- **proven**: the backup can be read, the files that the app can't do without are in it, and its
  databases are without damage. The files beside the databases, such as pictures and attachments, are
  counted, but nobody looks into them. Of the repositories in Forgejo and the mails in Maddy it is
  checked that no file holds only zeros, which is what a power cut leaves. Radicale, SnappyMail and Syncthing keep no database that matters:
  for them the script says that the files are there and that nobody looked into them. It doesn't
  start the app, so it can't promise that a different version of the app accepts the data.
- **failed**: the checksum is wrong, the archive can't be read, or a database is missing, empty
  or damaged. The app on the phone may have the same fault: look at it, and keep the older backups.
- **checksum only**: the backup is encrypted and its key is not on this phone, as it should be.
  The settings and keys are always encrypted. To prove such a backup, copy your private key file
  to the phone, add `--key=FILE` to the command, and delete the file again.
- **no data**: not one backup has any data of this app, and its installer never got as far as starting
  it. That is fine if you have never used it. If you have, its data was lost before the first backup.
- **not checked**: reading it was cut short, for example because Android ended the program. That says
  nothing about the backup: run the test again.
- **no space**: it needs room for one unpacked backup plus 300 MB, and says how much.

The full system backup (`rootfs-…`) is not covered. `alerts.sh status` shows when each backup
was last proven.

## Who can reach my apps?

```sh
bash scripts/ops/exposure-check.sh
```

It asks each of your addresses over the internet, without a sign-in, and says what a stranger
gets. SearXNG, IT-Tools, Gatus and the AI page have no login of their own: if one of them
answers, everybody can use it until you put Cloudflare Access in front ([APP_AUTH.md](APP_AUTH.md)).
With `ENABLE_ALERTS=true` it also runs once a day.

No answer is no all-clear. The script and the panel say how many addresses answered. An address
that was open and then gives no answer still counts as open, until the check has seen it closed.

It sees what your phone sees. If your Access policy lets your home network in without a
sign-in, the check gets in too and reports the app as open. Addresses that you made in
Cloudflare for something other than Caddy are not known to it.

## The state, for programs

Everything above is in one file, `~/.pocket/health/health.json` (only the Termux user can read
it), also printed by `alerts.sh status --json`. The panel reads it. It holds no addresses of
channels and no tokens. It is written in one step, so a reader never sees half of it. The rounds
write it with `ENABLE_ALERTS=true` or a `HEARTBEAT_URL`.

- **Is it current?** `checked` is the time of the last round. If it is older than an hour, the
  watchdog doesn't run and nothing else here can be trusted.
- **What is wrong now?** `problems`. An empty list means that nothing is.
- **Is a problem new?** Remember `id` together with `since`. The same `id` with another `since`
  happened again. `id` alone is not enough.
- **Is it over?** Then it is no longer in `problems`, but at the end of `ended`.

All times are UTC, like `2026-12-23T04:00:00Z`. A field is missing until its check has run once.

```json
{
 "version": 1,
 "checked": "2026-12-23T10:15:02Z",
 "healthy": false,
 "problems": [
  {"id": "service:freshrss", "kind": "service", "name": "freshrss", "value": "crashing",
   "since": "2026-12-23T09:45:01Z", "text": "Starts and crashes again and again: freshrss.",
   "told": true, "muted": false}
 ],
 "ended": [
  {"id": "tunnel", "kind": "tunnel", "name": "", "value": "4", "since": "2026-12-23T02:00:03Z",
   "over": "2026-12-23T02:15:02Z", "text": "The tunnel to Cloudflare is not connected. ...",
   "told": true, "muted": false}
 ]
}
```

| Field | Content |
|---|---|
| `version` | 1. New fields can appear at any time; the number changes when the meaning of an old one does |
| `alerts_on`, `panic` | messages are switched on; `soft`, `hard` or empty |
| `healthy` | every service and the tunnel work and there is no panic. The heartbeat goes by this |
| `problems[]` | `kind` is a name from the table above, or `interrupted`. `name` is the service, app, address or disk, or empty. `value` is what was measured. `text` is a sentence for people. `told`: the owner got a message. `muted`: the owner doesn't want one (`ALERT_SKIP`) |
| `ended[]` | the last 50 that are over, newest last: the same fields and `over`. `value` is what was measured then, `text` still says what was wrong. `waiting`: the message about the end couldn't be sent yet |
| `phone` | `battery` (%), `plugged`, `temperature` (°C), `disks` (`phone` and `card`, each with `used` in % and `free_gb`). `null`: the phone didn't say |
| `services` | name: `running`, `down`, `crashing`, `silent` (doesn't answer) or `stopped` (on purpose) |
| `tunnel` | number of connections as text, or `down`, `crashing`, `stopped`, `unknown` |
| `backups` | name: `file` and `time` of the newest one, or `missing_since`. `chat` is the Matrix server, `settings` your `.env` and keys, `system` the full backup |
| `restore_test` | `time`, and `items`. Name: `result` (`proven`, `failed`, `missing`, `checksum only`, `not checked`, `no space`), `detail`, `archive`, `checked`, and `proven`, the last time it worked |
| `archive_test` | the same for older archives that were tested one by one. Name: the file of the archive |
| `exposure` | `time`, and `addresses`. Host: `app`, `detail`, and `result` (`open`, `unsure`, `app`, `login`, `gateway`, `access`, `refused`, `public`, `no answer`). `unanswered`: it was open and has given no answer since. `seen`: when it was last seen open |
| `message`, `heartbeat` | the last one: `sent`, `error`, and `time` or `last` |

A program can send a text of its own through the owner's channel. It ends with 0 if the message
went out. Texts over 4000 characters are cut.

```sh
echo "Morning report: everything runs." | bash scripts/ops/alerts.sh send
```
