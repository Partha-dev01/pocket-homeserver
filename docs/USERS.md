# Matrix user management

continuwuity (the homeserver this stack runs) does **not** expose a full Synapse
HTTP admin API. It administers users through an **admin command room**: you send a
command as a message in `#admins:<your-domain>` and the server's admin bot replies
in the room. pocket-homeserver wraps that channel so you can manage users from the
admin panel or the CLI — without learning the room dance.

Do this once, so that the scripts can act as the administrator:

```sh
bash scripts/bootstrap/create-admin.sh
```

On a new server it makes the first chat account, which is the administrator. If accounts
exist already, it asks for the administrator's name and password and signs in.

The commands below then work. For the **Users** page in the [admin panel](ADMIN.md), also
set `ENABLE_USER_ADMIN=true` in `.env`; it shows up at the next page load.

## What you can do

| Action | Panel / CLI | continuwuity command run |
|---|---|---|
| List users | Users page / `ops/user-list.sh` | `admin users list-users` |
| Create a user | `bash scripts/ops/user-create.sh <localpart>` | `admin users create-user <localpart>` |
| Reset a password | `bash scripts/ops/user-reset-password.sh <localpart>` | `admin users reset-password <localpart>` |
| Suspend (read-only) | `bash scripts/ops/user-suspend.sh <user>` | `admin users suspend <mxid>` |
| Unsuspend | `bash scripts/ops/user-unsuspend.sh <user>` | `admin users unsuspend <mxid>` |
| Deactivate (close) | `bash scripts/ops/user-deactivate.sh <user>` | `admin users deactivate <mxid>` |
| Invite people | Users page / `bash scripts/ops/user-invite.sh [N]` / `./pocket.sh` → Chat accounts | `admin token issue --once` |

`create-user` and `reset-password` let the **server generate** the password and
return it in its reply — pocket-homeserver never puts a password on a command line.

## Invites and registration

- Registration is **closed** on a new server. The first invite switches it to
  **invites only**: whoever has no unused invite is still refused.
- An invite works once. It has no end date, because the server can limit how often an
  invite works or how long, not both. (`INVITE_TOKEN_DAYS` in an old `.env` has no effect.)
- `bash scripts/ops/close-registration.sh` closes registration and cancels unused invites
  for good. Existing accounts are not affected. If the chat server is stopped, or the
  administrator's account is not set up here, the script can't cancel them and says so. They
  don't work while registration is closed; run it again later to cancel them.
- `bash scripts/ops/rotate-registration-token.sh` makes **one token for many people**.
  Anybody who gets hold of it can create an account until you close registration. Prefer
  invites. If registration was closed, unused invites of before are cancelled first; invites
  that work at that moment go on working beside the token.

## How it works

[`scripts/lib/matrix_admin.py`](../scripts/lib/matrix_admin.py) reads the operator's
access token + MXID from the 0600 `${DATA_DIR}/secrets/admin-credentials.env`,
resolves the admin room (`#admins:` then `#admin:`, or `$ADMIN_ROOM_ID`), makes sure
the account has joined it, sends the command, and **relays the bot's reply
verbatim**. It never parses the reply, so it keeps working as continuwuity's wording
or subcommand set evolves. The token is sent only in the `Authorization` header.

In the panel, every write op requires the CSRF token **plus a password re-auth**,
is **audit-logged**, and **deactivation additionally requires retyping the exact
user id**. The CLI scripts validate the localpart/MXID strictly (no shell, fixed
argv) before handing it to the homeserver.

### Prerequisites

- `${DATA_DIR}/secrets/admin-credentials.env` must exist; `create-admin.sh` writes it.
- The account in it must be a **server admin**. The first user registered on a fresh
  homeserver is automatically the admin and is auto-invited to the admin room. If yours
  isn't, the
  bot will reply with a permission error (which you'll see verbatim), and you must
  promote it first.
- The homeserver must be up (these talk to it over loopback).

### Version / config knobs

continuwuity issues admin commands as `!admin <args>` (the default). If your build
expects **bare** commands in the admin room, set `MATRIX_ADMIN_PREFIX=` (empty) in
`.env`. If the admin room isn't discoverable by alias, set
`ADMIN_ROOM_ID=!yourRoom:your.domain`. These are the two knobs that absorb version
differences.

## Resource & Risk

- **Generated passwords land in the admin room history.** When the server creates or
  resets a password it prints it in its reply, which is a normal message persisted in
  `#admins:` (typically unencrypted). Treat the admin room as sensitive: keep its
  membership to operators, and rotate/forget credentials you've handed off. This is
  inherent to continuwuity's admin-room model, not something pocket-homeserver can
  hide.
- **Deactivation is effectively irreversible** — the account can no longer log in;
  "re-enabling" means creating it again. Suspension is the reversible middle ground
  (read-only). The panel gates deactivation behind a retype-to-confirm + password.
- If a command
  returns "no reply within Ns", open the admin room in Element to see what the bot
  actually did, and check `MATRIX_ADMIN_PREFIX` / `ADMIN_ROOM_ID`.
- **No password is ever logged or placed on argv** by these scripts; the admin token
  stays in its 0600 file and the `Authorization` header.
