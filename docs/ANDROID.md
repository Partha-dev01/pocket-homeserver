# Android settings

Android is made to save battery, so it stops apps that run in the background. Your server is
such an app. These settings make it leave Termux alone. The names of the menus differ from
phone to phone.

## Before you install

1. **Install Termux, Termux:Boot and Termux:API from the same place**, best from
   [F-Droid](https://f-droid.org/en/packages/com.termux/). Apps from different sources don't
   work together. The Termux in Google Play is a different, limited build: don't use it.
2. **Open each of the three once.** Android doesn't let an app start by itself before that.
3. **Turn off battery optimization** for all three: Settings → Apps → the app → Battery →
   *Unrestricted* (or *Don't optimize*).
4. **Allow autostart** and background activity, if your phone has such a setting. Many
   phones from Xiaomi, OnePlus, Oppo, Huawei and Samsung have extra settings that stop
   apps. [dontkillmyapp.com](https://dontkillmyapp.com) shows where they are for each maker.
5. **Let Termux use the storage.** Run `termux-setup-storage` in Termux and allow it.
6. **Keep the phone on its charger**, somewhere cool and in the open. A battery that is
   always full ages faster and can swell. Look at the phone now and then. If its back bulges,
   switch it off and stop using it.

## Android 12 and newer: the limit on programs

Since Android 12, the system allows 32 such background programs ("child processes") for
**all apps together**. A server with several apps easily needs more. Android then kills some
of them. It also kills programs that use a lot of CPU for a while.

**How it looks:** Termux says `[Process completed (signal 9) - press Enter]`, or services
stop again and again for no visible reason.

**Android 14 and newer:**

1. Settings → About phone → tap *Build number* seven times. This turns on the developer
   options.
2. Settings → System → Developer options → turn on **Disable child process restrictions**.
3. Leave the developer options on. If you turn them off, the limit is back.

**Android 12L and 13:** there is no switch. You need a computer with
[adb](https://developer.android.com/tools/adb) and USB debugging on the phone. Run this once:

```sh
adb shell "settings put global settings_enable_monitor_phantom_procs false"
```

**Android 12 (the first one):** only the number can be raised, also with adb, and Google's
services may set it back after a restart. This page has the
[commands and their risks](https://github.com/agnostic-apollo/Android-Docs/blob/master/en/docs/apps/processes/phantom-cached-and-empty-processes.md).
Turn USB debugging off again when you are done.

These steps are from that page. We have not tried them ourselves on each Android version.

**Without the setting** the server still works, less reliably. The
[watchdog](SETUP.md#reboot-survival) starts what was stopped again, about every 15 minutes.
Fewer apps mean fewer programs.

## After a restart of the phone

Unlock the phone **once**. Android keeps the storage of apps locked until then, so nothing
can start before that. Then the server starts by itself, if Termux:Boot is installed and was
opened once.

System updates can restart the phone at night. If your phone lets you turn off automatic
system updates, do that and install them yourself when you have time.

To see whether the watchdog is registered:

```sh
termux-job-scheduler --pending      # must list the job 4242
```

## SSH: work on the phone from a computer

Typing on the phone is slow. With SSH you use Termux from a computer in the same network.
pocket-homeserver does not set this up. In Termux:

```sh
pkg install openssh
passwd          # choose a password for the first sign-in
sshd            # start it
whoami          # your user name, something like u0_a123
```

Then on the computer, with the address that the phone shows under Settings → Wi-Fi:

```sh
ssh -p 8022 u0_a123@192.0.2.10
```

**Use a key instead of the password.** Everybody in your Wi-Fi can try passwords:

```sh
ssh-copy-id -p 8022 u0_a123@192.0.2.10          # on the computer
echo "PasswordAuthentication no" > "$PREFIX/etc/ssh/sshd_config.d/keys-only.conf"   # on the phone
pkill sshd; sshd                                # on the phone; ends open SSH sessions
```

Check in a second window that you still get in before you close the first one. Never open
port 8022 in your router. To reach the phone from elsewhere, use
[Tailscale](TAILSCALE.md).

**The admin panel without Cloudflare**, for example during a panic stop:

```sh
ssh -p 8022 -L 9000:127.0.0.1:9000 u0_a123@192.0.2.10
```

Leave that window open and open `http://127.0.0.1:9000` on the computer.

**Start SSH with the phone.** Termux:Boot runs every file in `~/.termux/boot/`:

```sh
printf '#!/data/data/com.termux/files/usr/bin/sh\nsshd\n' > ~/.termux/boot/start-sshd
```

An [AI client over SSH](MCP.md) needs the same setup, with an entry in `~/.ssh/config`:

```
Host phone
  HostName 192.0.2.10
  Port 8022
  User u0_a123
```
