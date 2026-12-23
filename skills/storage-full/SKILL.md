---
name: storage-full
description: Find out what fills the storage of a pocket-homeserver phone and make room without losing data. Use when storage is nearly full, when backups, uploads or restarts fail with "no space left", or when several apps break at once.
---
# Storage is full

There are two places, and they fill up for different reasons:

- **Internal storage** holds Debian, all databases and the chat with its pictures. When it is full, databases break. This is urgent.
- **The data folder** (`DATA_DIR`, usually the memory card) holds backups, logs and large files.

## 1. Which one, and how much

`pocket_status` shows both. Tell the owner to upload nothing until there is room.

## 2. What fills it

No tool measures folders, so the owner runs this in Termux, in the `pocket-homeserver` folder:

```sh
( . ./.env; du -sh ~/.pocket/* "$DATA_DIR"/* 2>/dev/null | sort -h | tail -15 )
```

`pocket_backups_list` shows the size of the backups.

## 3. Make room, the safest first

1. **Old backups.** `pocket_rotate_backups` deletes what is beyond the numbers the owner has set. To keep fewer, the owner lowers `BACKUP_KEEP_DB`, `BACKUP_KEEP_APPS` or `BACKUP_KEEP_ROOTFS` in `.env` first. Always keep at least two of each.
2. **Downloaded installers** in the `binaries` folder of `DATA_DIR`. They are fetched again when needed.
3. **Copies from an earlier restore**: folders and files with `.before-restore-` or `debian.broken-` in their name. Only when the owner is sure that the restored data is right.
4. **Large logs** in the `logs` folder of `DATA_DIR`. Don't delete the log of a running service: its program goes on writing into the deleted file and nothing gets free. Empty it instead: `: > "$DATA_DIR/logs/freshrss.log"` with the name of the log.
5. **The owner's own files**: music, books, uploads. They decide. Say which folder is largest.
6. **An app nobody uses**: skill `add-or-remove-an-app`.

After each step look at `pocket_status` again. Aim for 2 GB free on internal storage.

## 4. Afterwards

Restart what broke while it was full, one service after the other, and check each with `pocket_app`. Then make a backup, skill `back-up-and-restore`: backups from that time may be missing.

## Never

- Don't delete anything in `~/.pocket` or in Debian by hand. That is the owner's data.
- Don't delete the newest backup of anything.
- You only name the commands that delete. The owner runs them.
