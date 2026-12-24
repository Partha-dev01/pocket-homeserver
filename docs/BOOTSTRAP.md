# Matrix bootstrap — seed an admin, Spaces, and rooms (optional)

pocket-homeserver ships an **optional, idempotent** Matrix bootstrap: a set of
small helpers that run *after* the homeserver is up and seed the things a fresh
server usually wants — an admin account, a community **hub Space** with a few
rooms, an **admin-only announcements** room, and (optionally) avatars.

It is **off by default**. Enable it with `ENABLE_BOOTSTRAP=true` in `.env`.

Every helper is **idempotent**: rooms are detected by alias and reused, and the welcome
message is posted only once. Re-running is safe.

## What it does

The install step `scripts/steps/79-install-bootstrap.sh` self-gates on
`ENABLE_BOOTSTRAP` and runs the helpers in order:

| Helper | What it does |
|---|---|
| `scripts/bootstrap/create-admin.sh` | Makes the first chat account, which is the administrator. If accounts exist already, it signs in to the administrator's instead. Saves an access token in `${DATA_DIR}/secrets/admin-credentials.env` (`0600`), which the other helpers read. |
| `scripts/bootstrap/create-spaces.sh` | Creates the hub Space + a few public rooms + one private, E2EE room, and links the public rooms into the Space. Writes an audit trail. |
| `scripts/bootstrap/create-announcements.sh` | Creates a public room where everyone can read but only the admin can post (power level 100), links it into the Space, posts a one-time welcome. |
| `scripts/bootstrap/make-avatars.py` + `set-avatars.py` | (Optional, `BOOTSTRAP_AVATARS=true`) Generate simple circular avatars and set them on the admin user, the Space, and the announcements room. |

There is also a standalone helper you run on demand:

| Helper | What it does |
|---|---|
| `bash scripts/bootstrap/mint-invite-token.sh [N]` | Makes `N` invites (default `1`, at most 99). Each works once. Also saved in `${DATA_DIR}/secrets/invite-tokens.txt` (`0600`). `scripts/ops/user-invite.sh` is the same. |

All helpers run **Termux-native** and talk to the homeserver over the loopback
client-server API (`http://127.0.0.1:8448`). None of them enter the proot userland.

## Prerequisites

The homeserver must be **running** (the helpers wait for it). Nothing else: registration
can stay closed. If there is no chat account yet, the first helper makes it.

## Enabling it

1. Set in `.env`:

   ```sh
   ENABLE_BOOTSTRAP=true
   # The localpart of the Matrix admin (defaults to "admin").
   ADMIN_MATRIX_USER=admin
   # Optional: generate + upload avatars (needs Pillow: pip install Pillow).
   BOOTSTRAP_AVATARS=false
   ```

2. (Re-)run the installer. The bootstrap step self-gates on the flag:

   ```sh
   ./pocket.sh        # menu → Install   (or: bash scripts/install.sh --force)
   ```

   Or run the bootstrap step directly once the stack is up:

   ```sh
   bash scripts/steps/79-install-bootstrap.sh
   ```

## Customizing the structure

The Space, rooms, and copy are a **template** — override them from `.env` (the
helpers read these from the environment, with neutral defaults):

```sh
MATRIX_SPACE_ALIAS=hub
MATRIX_SPACE_NAME="Community Hub"
MATRIX_SPACE_TOPIC="The landing space for community chat."

MATRIX_PRIVATE_ROOM_ALIAS=private      # set "" to skip the private E2EE room
MATRIX_PRIVATE_ROOM_NAME="Private room"

MATRIX_ANNOUNCE_ALIAS=announcements
MATRIX_ANNOUNCE_NAME=announcements
MATRIX_ANNOUNCE_WELCOME="Welcome to #announcements. Only the admin can post here."
```

To change the public child rooms, edit the `PUBLIC_ROOMS=( ... )` array near the
top of `scripts/bootstrap/create-spaces.sh` (one `alias|name|topic` row each).

## Inviting users

```sh
bash scripts/ops/user-invite.sh 5     # five invites, one per person
```

Send each person one invite, privately. They choose **Create an account** at
`https://chat.${DOMAIN}` and enter it as the registration token. An invite works once. It
has no end date; `bash scripts/ops/close-registration.sh` cancels the ones nobody has used.

Or make the account yourself: `bash scripts/ops/user-create.sh alice`. The server makes a
password and prints it.

## Secrets and security

- `${DATA_DIR}/secrets/admin-credentials.env` holds an **access token of the
  administrator's account**. Whoever can read the file can act as the administrator. An SD
  card doesn't protect files from other apps that may read it, so protect the card.
- A password you type into `create-admin.sh` is not saved. One that it made for you is in
  the same file, in the line `ADMIN_PASS`.
- Invites also appear in the history of the `#admins` room.
- The web admin panel reads the same `admin-credentials.env` / `registration-token.txt`
  files (see `docs/ADMIN.md`).
