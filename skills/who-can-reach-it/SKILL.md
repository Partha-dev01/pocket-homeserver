---
name: who-can-reach-it
description: Find out which apps of a pocket-homeserver strangers on the internet can open, and close what should not be open. Use after adding an app or changing Cloudflare, for a security check, or when somebody unknown was seen in an app.
---
# Who can reach it?

Every public address can be opened by everybody, unless something in front of it asks for a sign-in: Cloudflare Access, the sign-in gateway, or the app's own login.

## Look

`pocket_exposure` asks each address like a stranger would. By hand: `bash scripts/ops/exposure-check.sh`.

| Result | Meaning |
|---|---|
| OPEN | everybody can use it. Act now |
| shows a page, unknown app | something the owner added. Ask whether it has a login |
| its own login protects it | works. A policy in front is still better, for all but Vaultwarden and Radicale |
| asks for a sign-in | good |
| meant for everybody | the chat, the start page, the owner's websites |
| no answer | nothing is known. It is no all-clear. If it says that the address was OPEN when it last answered, count it as open |

If not one address answers, the phone is offline or the tunnel is down: skill `app-down`. Then nobody knows who can reach what, so don't say that all is closed.

If the owner's Access policy lets the home network in without a sign-in, the check gets in too and reports the app as open. Ask about that first.

## Close

The quickest first:

1. **Now:** the owner removes the public hostname of that app in the Cloudflare dashboard. Nobody gets in, and the app keeps its data.
2. **Properly:** an Access policy for the address, `pocket://docs/APP_AUTH`. Then put the hostname back.
3. `pocket_exposure` again.

Vaultwarden, Radicale and apps on a phone can't use the sign-in page of Cloudflare. They need an exception, not an open door: same guide.

## Somebody was inside

1. If it is serious, the owner stops the server: "soft panic" in the admin panel. It cuts all public addresses.
2. The accounts in that app: is there one the owner doesn't know? Many apps have a list of users in their settings.
3. The owner changes the passwords that were in that app. For Vaultwarden: all that were stored in it, the important ones first.
4. `pocket_audit_recent` shows what was done through the panel and the bots.
5. Keys and tokens of the server: `pocket://docs/RESTORE_AND_ROTATION`.

## Never

- Don't start a panic yourself. Recommend it, and say what it does.
- Don't copy names, addresses or passwords from logs into a report or a public issue.
- Don't open a port in the router. This server doesn't need one.
