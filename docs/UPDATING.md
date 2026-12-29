# Updating

There are two kinds of updates: a new version of pocket-homeserver itself, and a new
version of one component, such as Memos.

## Update pocket-homeserver itself

Read the [CHANGELOG](../CHANGELOG.md) first: under each version it says what you have to
do. Then, in Termux, in the `pocket-homeserver` folder:

```sh
git pull                               # fetches the new files; installs nothing yet
bash scripts/ops/backup-db.sh          # the chat
bash scripts/ops/backup-apps.sh        # the apps
bash scripts/install.sh --force        # redoes every step, then restarts everything
```

What a version needs stands in the CHANGELOG under Update, and is often much shorter than the last
command. If you are not sure, `bash scripts/install.sh --force` is always enough, but takes longer.
If it is interrupted, or one app stops it, run
`bash scripts/install.sh`: it goes on with the step that was not finished, and restarts
everything at its end.

If an app is in use but switched off in `.env`, the installer names it and does nothing.
Change its line to `=true` to keep the app. To let it go, run
`bash scripts/start-stack.sh --restart` first.

Run this in Termux or over SSH, not from the admin panel: the panel would keep running in
its old version. Its version stands at the end of each of its pages. If the files in the folder
are newer than the panel, the page and `bash scripts/ops/doctor.sh` say so, and what is left to do.

If `git pull` refuses because of `config/versions.env`, you have changed versions with the
tool below. `git checkout config/versions.env` drops those changes and takes the versions
of the new release.

## Where the versions are set

The versions of the components are set in
[`config/versions.env`](../config/versions.env), with an exact `sha256` for most
downloads. Nothing follows "latest", with two exceptions: Caddy comes from its signed apt
repository, and the installer only asks for a minimum version. SearXNG has no releases, so
its first install takes the newest commit. Use the tool below instead of editing the file by
hand.

## See what's pinned

```sh
scripts/ops/update.sh --list
```

Shows every component with its tier, version, and checksum. The ones marked
`by hand` need more than one new value; `scripts/ops/update.sh <component>` says
what to do for each.

## Update a component (safe by default)

The tool is **dry-run unless you pass `--confirm`**:

```sh
# preview the plan (changes nothing)
scripts/ops/update.sh memos
scripts/ops/update.sh memos --to <version> --sha256 <hash>

# apply it
scripts/ops/update.sh memos --to <version> --sha256 <hash> --confirm
```

On `--confirm` it:

1. refuses to start if the app is off, a panic is active, or your `.env` pins the
   same component (a pin there wins, so the new one would never be used),
2. copies the Matrix database, or the app's own data if it has any,
3. writes the new pin (the old `config/versions.env` is kept as `….bak-<UTC>`),
4. re-runs the component's install step. `fetch_verified` checks the download
   **fail-closed**, so a wrong `--sha256` stops here,
5. asks the component for its version and fails if that is still the old one,
6. restarts its services and watches them until each has run for 60 s without a
   crash, or keeps crashing (`DEGRADED`). A crash loop can take a few minutes to
   show.

If a step fails, it puts the old pin and version back, checks that this one runs,
and exits with an error that says how it ended. If the old version does not run
either, it prints the command that puts the copy of the data back. IT-Tools and
Kavita can't report their version; for them step 5 prints a note instead.

> **v1.1.0 and older:** the tool reinstalled the version you already had and still
> said "updated". If you used it before, compare `--list` with what the app itself
> shows, and run the update again.

### Getting the new `sha256`

Download the release artifact for **arm64 / aarch64** and run `sha256sum` on it,
or copy it from the project's published checksums. Gatus, Pingvin, Linkding,
SearXNG and Radicale have no `sha256` — they pin a git tag or a PyPI version, so
omit `--sha256`. SearXNG has no releases: `--to master` fetches the newest commit,
`--to <full commit SHA>` a fixed one.

Hugo builds your sites, so there is no service to watch. The update downloads and
checks it at once; before, a wrong checksum only showed at the next site build.

### Matrix is one-way

A new Matrix server converts the database on its first start, and the older server
can't open it afterwards. So `update.sh matrix` copies the database first (chat is
offline for the time of the copy). If the new server does not run, it reinstalls
the old one. That one starts if the database was not converted yet. If it was, the
tool stops and prints this command with the path of the copy:

```sh
bash scripts/ops/restore.sh --db-only --db=<copy> --confirm=ERASE-AND-RESTORE
```

It replaces only the Matrix database. Messages sent after the copy are not in it;
the converted database is kept next to it as `db.before-restore-<UTC>`.

## Tiers (how a rollback behaves)

| Tier | Components | Rollback behaviour |
|---|---|---|
| binary | cloudflared, maddy, dufs, tailscale | reinstalls the previous version + restarts |
| app | memos, vikunja, freshrss, forgejo, adguard, … | same. The app's data is **snapshotted first**; if the old version can't read it any more, use `bash scripts/ops/restore-app.sh` |
| source | pingvin, searxng | the new version is built while the old one keeps running, which needs room for a second copy. A rollback puts the old build back, with its database, in seconds |
| source | linkding, gatus | rebuilt in place, and rebuilt again on a rollback |
| static | element, it-tools, hugo | files re-deployed; no service to restart |
| schema | Matrix (continuwuity) | **one-way**, see [above](#matrix-is-one-way) |
| by hand | vaultwarden, audiobookshelf, stickers, exobot-ui | no automatic rollback; back up first |

## After updating

```sh
scripts/ops/doctor.sh
```

A read-only check of config, storage tiers, the userland, services/ports, and any
crash-loop (`DEGRADED`) markers — it never prints secret values.

## Notes

- Your own `.env` values still **override** the manifest, so you can pin or hold a
  component there if you need to.

See also the versioning policy in [CONTRIBUTING.md](../CONTRIBUTING.md) and the
failure-mode picture in [docs/RESILIENCE.md](RESILIENCE.md).
