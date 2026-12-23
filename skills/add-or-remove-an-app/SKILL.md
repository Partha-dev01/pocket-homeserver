---
name: add-or-remove-an-app
description: Help the owner of a pocket-homeserver to install an app such as Vaultwarden, FreshRSS or Navidrome, or to switch one off, without leaving it open to strangers or losing its data. Use for "I want...", "install", "remove", "switch off" or "which apps are there?".
---
# Add or remove an app

No tool installs or removes apps. You explain, the owner does it, you check.

## Which app

`pocket://docs/APPS` lists them all with address and login. `pocket_apps` shows what is there already and what is switched off. Ask what the owner wants to do with it, and suggest one app, not five.

Check first, with `pocket_status`: at least 2 GB of internal storage and about 500 MB of memory should be free. Each app needs memory all the time.

## Add

1. **Protect the address before it exists.** In the Cloudflare dashboard the owner makes an Access policy for the address, for example `music.example.org`. `pocket://docs/APP_AUTH` says how, and which apps need an exception.
   - SearXNG, IT-Tools and Gatus have no login. Without the policy everybody can use them.
   - Some apps make their first visitor the administrator. `pocket://docs/APPS` names them.
2. In `.env`: the switch of the app, for example `ENABLE_NAVIDROME=true`.
3. In Termux: `bash scripts/install.sh`. Finished steps are not repeated. Pingvin can take 40 minutes.
4. `bash scripts/ops/restart.sh caddy`, so that the web server knows the new address.
5. In the Cloudflare dashboard: add the public hostname to the tunnel, as in `pocket://docs/SETUP`, step 4.
6. You: `pocket_app("navidrome")`. The owner opens it at once and makes their account.
7. `pocket_exposure`: does the address ask strangers for a sign-in?

The admin panel can do steps 2 and 3 for many apps, if `ENABLE_APP_CATALOG=true`.

## Switch off

1. Make a backup, skill `back-up-and-restore`.
2. In `.env`: `ENABLE_NAVIDROME=false`. The line must say `false`. Without the line the app still runs.
3. `bash scripts/start-stack.sh --restart`, or `pocket_restart_stack` after a yes. Everything is offline for some minutes.
4. The owner removes the public hostname in the Cloudflare dashboard.

The data stays, and `true` brings the app back.

## Delete for good

Only when the owner says so, and only after they have a backup somewhere else. The app must be switched off. Its data is in `~/.pocket/` in a folder with its name. The owner deletes it, not you.
