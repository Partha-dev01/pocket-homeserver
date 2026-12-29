# Troubleshooting

Run all commands in Termux, in the `pocket-homeserver` folder.

## Start here

```sh
bash scripts/ops/doctor.sh       # checks the usual problems and says how to fix them
bash scripts/ops/status.sh       # what is running
./pocket.sh                      # menu → View logs
```

None of them changes anything or shows a password. The log of a service has its name, for
example `matrix.log`, `caddy.log`, `cloudflared.log`. All logs are in the `logs` folder inside
your `DATA_DIR`.

If you don't know what is wrong, this is safe to try. It starts what isn't running and leaves
the rest alone. (It also ends a [panic stop](#it-says-a-panic-is-active).)

```sh
bash scripts/start-stack.sh
```

## Nothing can be reached from outside

- **A Cloudflare page with error 1033 or 530:** the tunnel is not connected. Is the phone
  online? Then look at `cloudflared.log`, and run
  `bash scripts/ops/restart.sh cloudflared`.
- **Error 502:** the tunnel works, but the web server doesn't answer. Look at `caddy.log`,
  and run `bash scripts/ops/restart.sh caddy`.
- **"This site can't be reached", or the name doesn't exist:** the address is missing in the
  Cloudflare dashboard. See [SETUP.md](SETUP.md), step 4.
- **Was the phone restarted?** Unlock it once. Nothing can start before that.

## One app doesn't work

- **An empty white page:** Caddy doesn't know the app's address yet.
  `bash scripts/ops/restart.sh caddy`
- **502 on one address only:** the app isn't running. Look at its log, then
  `bash scripts/ops/restart.sh <app>`.
- **It was there before an update and is gone now:** look at its line in `.env`. An app whose
  switch says `false` is not started any more. Set it to `true` and run
  `bash scripts/start-stack.sh --restart`.
- **A phone app can't sign in, but the browser can:** Cloudflare Access is in the way. See
  [APP_AUTH.md](APP_AUTH.md).
- **Uploads over about 100 MB fail:** that is Cloudflare's limit. See [FILES.md](FILES.md).

## Services stop again and again

- **`signal 9` in Termux, or many services at once:** Android stops them. See
  [ANDROID.md](ANDROID.md).
- **"Crash-looping" or `DEGRADED`:** the service can't start. The last lines of its log
  usually say why.
- **Only the chat server, and its log names a missing `.sst` file:** its database is damaged.
  See [RESILIENCE.md](RESILIENCE.md#recovering-from-a-corrupt-db).
- **Is the storage full?** `df -h ~` shows the internal storage; `doctor.sh` shows the
  free space of `DATA_DIR`.

## "DATA_DIR is not there", or "is not the folder of this server"

The server keeps the list of what runs, its passwords and its backups in `DATA_DIR`. Without that
folder nothing is started, stopped or saved, and no empty one is made in its place. What runs
goes on running.

- **The memory card is loose or broken:** push it in again, or restart the phone. `ls /storage`
  shows whether Android sees it.
- **You renamed or moved the folder:** name it as before, or write its new path into `.env` and run
  `bash scripts/install.sh --force`, because the panel and the start after a reboot have the old path
  written down. Move all of it, also `state` and `binaries`.
- **You want to begin with an empty folder,** for example because the old card is broken: restart
  the phone first, so that nothing runs any more. Then put your saved `backups` folder into the
  new one, if you have it, and run `bash scripts/install.sh --new-data-dir`. The installer makes new passwords and keys, unless you
  bring back the old ones first ([BACKUPS.md](BACKUPS.md#on-a-new-phone), step 5).

Before the old folder gets its name back, look whether a new one has taken it: what still runs may have made
one with only `logs`, `state` and `secrets` in it. Rename that one first, otherwise `mv` puts the old folder inside it:

```sh
D=/storage/XXXX-XXXX/pocket-homeserver      # DATA_DIR in .env
ls "$D"                                     # is there one, and what is in it?
mv "$D" "$D.new"
mv /where/the/old/folder/is "$D"
```

## The installer stops

- **At one app:** set that app's switch in `.env` to `false`, run the installer again, and
  look at the app later. Finished steps are not repeated.
- **`download failed`:** the site that publishes this program doesn't answer, or your
  connection is down. Run the installer again later; it goes on with the same step. The chat
  server has a second source, the release page of this project.
- **`sha256 MISMATCH`:** the download is damaged, or not the file we expect. Run the installer
  again. If it happens again, don't work around it: open an issue.
- **It hangs at "registering the watchdog":** that was a fault up to v1.1.0 if the
  Termux:API app is missing. Press Ctrl-C, [update](UPDATING.md), and run it again.
- **An update was interrupted:** run `bash scripts/install.sh`. It goes on with the step that
  was not finished.
- **"in use, but switched off in .env":** see [UPDATING.md](UPDATING.md#update-pocket-homeserver-itself).
- **It says `skip (already done)`, but you changed something:** see "After you change `.env`"
  in [SETUP.md](SETUP.md#7-install-and-start-the-stack).

## Signing in

- **You can't make the first chat account in the browser.** That is so by design. Run
  `bash scripts/bootstrap/create-admin.sh`.
- **An invite is refused:** each works once, and closing registration cancels unused ones.
  Make a new one: `bash scripts/ops/user-invite.sh`.
- **Somebody can't get into their chat account any more:**
  `bash scripts/ops/user-reset-password.sh <name>` makes a new password and shows it.
- **You forgot the password of the admin panel:** `bash scripts/ops/rotate-admin-password.sh`
  makes a new one and shows it. Changing `ADMIN_PASSWORD` in `.env` does not change it.
- **The panel refuses you although you typed it right:** after five wrong tries it waits 15
  minutes, and twice as long after each further one.

## It says "a panic is active"

Somebody pressed a panic button, in the panel, the menu or through an AI client. Everything
it stopped stays off until you end it:

```sh
bash scripts/start-stack.sh
```

## "Another backup is running"

Then it is true: wait, a full backup can take an hour. A backup that Android stopped in the
middle doesn't block the next one. Only a file that v1.1.0 left behind does, for up to six
hours.

To see whether new files arrive: `./pocket.sh` → Backups & restore → *List existing backups*.

## "A restore was interrupted"

Android stopped a full restore in the middle, so the Debian system is not complete. Nothing
but the admin panel starts, and no backup is made. Run the restore again:

```sh
bash scripts/ops/restore.sh --confirm=ERASE-AND-RESTORE
```

Or go back to the system from before. `bash scripts/ops/doctor.sh` shows the command for that.

## No alert arrives

```sh
bash scripts/ops/alerts.sh test
```

- **"NOT sent":** the reason is in the same line. The address or topic in `POCKET_ALERT_CMD` is
  the usual one.
- **"Sent", but nothing arrives:** look at the app on your phone, for example whether it is
  subscribed to the same ntfy topic.
- **"the checks don't run":** the watchdog is missing. Install the Termux:API app, open it once,
  then run `bash scripts/steps/75-install-boot.sh`.

## Ask for help

[Open an issue](https://github.com/Partha-dev01/pocket-homeserver/issues) with: what you did,
what happened, the output of `doctor.sh`, the last lines of the log, your phone and Android
version. **Take out** passwords, tokens, your domain and people's names first. Found a
security problem? Please report it [privately](../SECURITY.md) instead.
