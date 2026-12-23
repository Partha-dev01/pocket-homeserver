# Alerts: know when it's broken, and that you can get your data back

Everything here is optional and off in a new install. It runs in the 15-minute round of the
watchdog, so there is no extra program in memory. The watchdog needs the **Termux:API** app
(F-Droid); the same app reads the battery.

## Turn it on

1. Choose a channel in `.env`: `POCKET_ALERT_CMD`. `./setup.sh` asks for ntfy,
   healthchecks.io or Matrix; [OBSERVABILITY.md](OBSERVABILITY.md) describes them. A command
   that you had before keeps working. A command of your own finds the message in
   `$POCKET_ALERT_TEXT`.
2. Set `ENABLE_ALERTS=true` in `.env`. No restart is needed.
3. Try it:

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
| `card` | `DATA_DIR` is gone, for example because the memory card is loose | |
| `disk` | internal storage or `DATA_DIR` nearly full | `ALERT_DISK_FULL=90` (% used) |
| `service` | doesn't run, crashes again and again, or (chat and the web server) doesn't answer twice in a row | |
| `tunnel` | not connected to Cloudflare | |
| `backup` | no new backup of the chat or an app for too long | `ALERT_BACKUP_DAYS` (2, 8 or 32, from your backup schedule) |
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
bash scripts/ops/verify-backup.sh                # chat, and every app that has data
bash scripts/ops/verify-backup.sh vaultwarden    # only one
```

It takes the newest backup, compares the checksum, unpacks it into a scratch folder on internal
storage, checks the databases and deletes the folder. Nothing is stopped and your live data is
not touched. For the chat it checks that every data file of the database is there and has its
full size.

- **proven**: the backup can be read and its databases are without damage. It doesn't start the
  app, so it can't promise that a different version of the app accepts the data.
- **checksum only**: the backup is encrypted and its key is not on this phone, as it should be.
  To prove it, unpack one on the computer that has the key.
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

It sees what your phone sees. If your Access policy lets your home network in without a
sign-in, the check gets in too and reports the app as open. Addresses that you made in
Cloudflare for something other than Caddy are not known to it.

## The state, for programs

Everything above is in one file, `~/.pocket/health/health.json`, also printed by
`alerts.sh status --json`. It has no addresses of channels and no tokens. Times are UTC. A part
is missing until its check has run.

| Field | Content |
|---|---|
| `checked` | time of the last round. Older than an hour: the watchdog doesn't run, so nothing else here is current |
| `alerts_on`, `healthy`, `panic` | messages are on; every service and the tunnel work; `soft`, `hard` or empty |
| `problems` | list of `id` (`kind` or `kind:name`), `since`, `text` for people, `told`. With `over`, it has ended and the message about that still waits |
| `phone` | `battery` (%), `plugged`, `temperature` (°C), `disks` (`used` in %, `free_gb`). `null`: the phone didn't say |
| `services` | name → `running`, `down`, `crashing`, `silent` (doesn't answer) or `stopped` (on purpose) |
| `tunnel` | number of connections as text, or `down`, `crashing`, `stopped`, `unknown` |
| `backups` | name → `file` and `time` of the newest one, or `missing_since` |
| `restore_test` | `time`, and `items`: name → `result`, `detail`, `archive`, `checked`, `proven` (last time it worked) |
| `exposure` | `time`, and `addresses`: host → `app`, `result`, `detail` |
| `message`, `heartbeat` | the last one: `sent`, `error`, and `time` or `last` |
