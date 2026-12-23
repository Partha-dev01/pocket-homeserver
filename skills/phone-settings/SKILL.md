---
name: phone-settings
description: Android settings, battery and restarts of the phone that runs a pocket-homeserver. Use when many programs stop at once or at night, on "signal 9", after a restart of the phone, when the battery is hot or empty, or when the watchdog is missing.
---
# Phone settings

Android is made to save battery, so it stops programs that run in the background. The server is such a program. Full steps: `pocket://docs/ANDROID`.

## Programs stop again and again

Signs: several services at once, at night, `signal 9` in Termux, `cut off` in `pocket_work`.

1. `pocket_doctor`: does it say that the watchdog is missing? Then the owner installs the app Termux:API from F-Droid, opens it once and runs `bash scripts/steps/75-install-boot.sh`. The watchdog starts what stopped, about every 15 minutes.
2. Battery settings of Termux, Termux:Boot and Termux:API: *Unrestricted*. Many makers have a second setting for autostart.
3. Android 12 and newer allows only 32 background programs for all apps together. On Android 14 and newer the owner turns on **Disable child process restrictions** in the developer options. On older ones it needs a computer. The guide has the command.
4. If it still happens: fewer apps. Skill `add-or-remove-an-app`.

## After a restart of the phone

- The phone must be unlocked **once**. Before that nothing can start.
- Then it needs some minutes. Ask `pocket_health`.
- Nothing starts: is Termux:Boot installed, and was it opened once?

## Battery

`pocket_status` shows it if alerts are switched on.

| Seen | Do |
|---|---|
| not charging | the owner looks at the charger, the cable and the socket |
| low | start no backup and no update. The phone switches itself off soon |
| 45 °C or more | start nothing heavy. More air, no sun, no cover, not on something soft |
| the back bulges | switch it off and stop using it. This is dangerous. Make a copy of the backups first only if that takes minutes |

## Reach the phone

- At home: SSH on port 8022, see the guide. From elsewhere: Tailscale, `pocket://docs/TAILSCALE`.
- The admin panel during a panic: through SSH, the guide has the line.
- Never open port 8022 in the router.

You can't change Android settings. Name the menu, one step at a time, and ask what the owner sees: the names differ from phone to phone.
