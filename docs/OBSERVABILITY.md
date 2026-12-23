# Observability & alerts

Two small, optional pieces let you *see* the phone's health over time and get
*told* when something breaks: a metrics sampler that feeds the admin panel's charts,
and messages. Both are off by default and open no port. What you get messages about is in
[ALERTS.md](ALERTS.md).

## Metrics sampler → admin charts

Set `ENABLE_METRICS=true` (in `.env` or via `./setup.sh`). Then start the sampler (the
installer skips this step if it has run once with the flag off):

```sh
bash scripts/steps/88-install-metrics.sh
```

[`scripts/ops/metrics-sampler.py`](../scripts/ops/metrics-sampler.py) is then
supervised like any other service. Once a minute it reads a few cheap, host-side
numbers and appends one compact JSON line to a **capped ring file**:

| Metric | Source |
|---|---|
| CPU busy % | `/proc/stat` deltas |
| memory / swap used % | `/proc/meminfo` |
| load (1m) | `/proc/loadavg` |
| disk used % | `statvfs(DATA_DIR)` |
| temperature | hottest `/sys/class/thermal/thermal_zone*` |
| battery % | `termux-battery-status` (best-effort; needs Termux:API) |
| DEGRADED count | number of `*.degraded` markers (the 24h health strip) |

The [web admin panel](ADMIN.md) reads it on the **`/metrics`** page: inline-SVG
sparklines per metric (current + 24h min/avg/max) and a **24h health strip** (green
when every service was healthy, red when one was crash-looping, grey for gaps).

Tuning (all optional, in `.env`):

```sh
POCKET_METRICS_POLL_S=60     # sample interval (min 5)
POCKET_METRICS_RING=5760     # samples kept (5760 ≈ 4 days @ 60s)
POCKET_METRICS_BATTERY=true  # poll the battery (self-disables if Termux:API absent)
```

### The "Problems" view + doctor button

Independent of the sampler, the panel surfaces trouble loudly:

- the dashboard shows a broken app, tunnel or web server in its card at the top, with
  a restart button (anything else as a banner), and a **Problems** tab with the number
  appears as soon as a service is crash-looping (`DEGRADED`) or down;
- the **`/problems`** page lists each unhealthy service with its crash-loop marker,
  a restart button, and a link to its log;
- a **run doctor** button runs [`ops/doctor.sh`](../scripts/ops/doctor.sh) (the
  read-only preflight) right from the dashboard / problems page;
- the **log viewer** (`/logs/<name>`) takes a case-insensitive `filter` and a line
  count, so you can grep a service's log without a shell.

### Storage tier & resource notes

- The ring file lives on **ext4** (`~/.pocket/metrics/metrics.jsonl`), **not** the
  exFAT SD card — the sampler trims it with an atomic `rename`, which exFAT/FUSE
  refuses, and this keeps churn off the removable card. This mirrors how the
  honeypot DB is pinned to ext4. Override with `POCKET_METRICS_LOG` if needed (point
  the panel at the same path).
- It reads a handful of files once a minute and keeps a small ring file. It makes **no** network call and opens **no** port.

## Messages: the channel (`POCKET_ALERT_CMD`)

One command in `.env` sends every message. `./setup.sh` writes it for you:

| Channel | What setup writes |
|---|---|
| none | empty: no messages |
| ntfy | `curl ... -d "${POCKET_ALERT_TEXT:-...}" <your topic>` |
| healthchecks.io | `curl ... <your ping address>/fail`. It can only say "something is wrong" and "fine again" |
| Matrix | `bash ".../scripts/ops/alert-matrix.sh"`, see below |

It is used for two things:

- **A service that crashes again and again** is reported at once, by the supervisor that keeps it
  running ([RESILIENCE.md](RESILIENCE.md)). `$POCKET_ALERT_SERVICE`, `$POCKET_ALERT_RC` and
  `$POCKET_ALERT_FAILS` say which one, its exit code and how often. This is on as soon as there
  is a command.
- **Everything else**, such as power, battery, storage, the tunnel or old backups, with
  `ENABLE_ALERTS=true`. The message is in `$POCKET_ALERT_TEXT`. See [ALERTS.md](ALERTS.md).

You can write a command of your own. It runs with `sh -c`, has 30 seconds, and has to end with 0
only if the message went out. Then `bash scripts/ops/alerts.sh test` tells you the truth.

Tell nobody your ping address or ntfy topic. Whoever knows it can read or fake your
messages. It stays in `.env`.

### Matrix ([`ops/alert-matrix.sh`](../scripts/ops/alert-matrix.sh))

The access token is not in `.env` but in a file of its own. Create it when the stack is up:

```sh
# ${DATA_DIR}/secrets/alert-matrix.env   (chmod 600)
ALERT_MATRIX_HS=http://127.0.0.1:8448          # the chat server on this phone
ALERT_MATRIX_TOKEN=<access token of an account that is in the room>
ALERT_MATRIX_ROOM=!internalRoomId:your.domain  # the internal id, not an alias
```

This channel can't tell you that the chat server or the tunnel is down.
