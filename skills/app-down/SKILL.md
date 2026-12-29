---
name: app-down
description: Find out why an app or the chat on a pocket-homeserver doesn't work and get it running again. Use when an app is down, slow, shows an error page (502, 1033, 530), an empty page, or crashes again and again.
---
# An app is down

## 1. Look

Call `pocket_app` with the name of the app. `pocket_apps` has the names: an RSS reader is `freshrss`, the chat is `matrix`.

The answer lists problems, causes first. Work on the first one only, then look again.

If there are none, call `pocket_problems`. If that is empty too, the app works inside the phone. Then ask the owner what exactly they see, on which device, and whether other addresses work.

## 2. Understand

| It says | It means | Do |
|---|---|---|
| panic | somebody stopped the server on purpose | nothing. Tell the owner. Only they can end it |
| storage is full | nothing can be saved | skill `storage-full` first. A restart makes it worse |
| the tunnel has no connection | no address works from outside | is the phone online? then `pocket_logs("cloudflared")` |
| caddy is not running | no app can be reached | restart `caddy` |
| Caddy has not loaded this address yet | the app was just installed | restart `caddy` |
| its program is not running | Android stopped it, or it was never started | restart it |
| it has lost its data | its database is gone, empty or damaged | don't restart it: it would make a new, empty one. Skill `back-up-and-restore`, "Lost data" |
| no answer, but its program runs | it hangs, or is still starting | wait two minutes, ask again, then restart it |
| crash-looping | it can't start | read the log. Don't restart before you know why |
| stopped for a backup or restore | normal | wait |

For more of the log: `pocket_logs(log="freshrss", contains="error")`.

## 3. Repair

Tell the owner what you found and what you want to do. After a yes: `pocket_restart_service` with the name of the service. Wait a minute, then `pocket_app` again.

- **At most two restarts of the same service in an hour.** If it doesn't stay up after that, the cause is somewhere else. Say so.
- Everything is down, and there is no panic: `pocket_restart_stack`, once. Nothing can be reached for some minutes.
- Many programs stop at the same time or at night: that is Android. Skill `phone-settings`.
- It broke right after an update: skill `updates`.

**The chat (`matrix`) is crash-looping:** its database may be damaged. Don't restart it again and again. Read `pocket://docs/RESILIENCE` and tell the owner what it says.

## Without these tools

`bash scripts/ops/status.sh`, then the end of the app's log in the `logs` folder of `DATA_DIR`, then `bash scripts/ops/restart.sh freshrss`.

## Never

- Don't delete an app's data, lock files or database files to get it running.
- Don't end a panic.
- Don't say that it works before `pocket_app` says so.
