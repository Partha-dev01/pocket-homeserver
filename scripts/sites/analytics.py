#!/usr/bin/env python3
"""analytics.py — parse-on-demand traffic stats for Pocket Pages sites
(SPEC-DIFFERENTIATORS.md §9, AD-10/AD-11/AD-12).

Reads the ONE shared JSON access log the sites wildcard vhost writes when
ENABLE_SITES_ANALYTICS=true (rendered by scripts/apps/sites.sh), attributing
lines to sites by request.host at read time. No daemon, no derived database,
no persistent state of any kind (AD-10) — the admin panel calls aggregate()
on a cache-miss and keeps the result in its usual TTL dict.

Privacy (AD-12): the approximate-unique-visitor count is the cardinality of a
truncated-IP set built fresh per aggregation pass and discarded with the
call frame — nothing IP-shaped is ever written to disk by this module, which
is stricter than forms' posture (forms persist a truncated abuse key; a page
view is passive, so analytics never needs a per-visitor record at all).

Also runnable standalone:  python3 analytics.py --log-dir D --domain example.com [--site S] [--days N]
"""

import argparse
import glob
import gzip
import ipaddress
import itertools
import json
import os
import re
import time

# SUB_RE, scripts/sites/lib-sites.sh:43 — a log line whose host does not parse
# to a valid site label (scanner junk, malformed Host headers) is silently
# skipped, never attributed to a site.
SITE_SUB_RE = re.compile(r"^[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?$")

TOP_PATHS = 20

# The panel asks each site whether it answers (_probe_http in admin/app.py). That is no visit.
PANEL_AGENT = b"pocket-homeserver-admin-health/"


def parse_line(line):
    """Byte-for-byte the field extraction scripts/honeypot/honeypot-watcher.py
    :469-507 already proves against this repo's production Caddy output —
    duplicated, not imported: scripts/honeypot/ and scripts/sites/ are
    independent, independently-enabled modules and this repo has no shared
    package between app modules (the same accepted trade-off as
    RESERVED_SUBS' three-way copy, SPEC-MCP-COMPLETION AD-3)."""
    try:
        d = json.loads(line)
    except Exception:
        return None
    req = d.get("request")
    if not isinstance(req, dict):
        return None
    uri = req.get("uri", "")
    if not uri:
        return None
    hdrs = req.get("headers") or {}

    def _first(name):
        v = hdrs.get(name)
        if isinstance(v, list) and v:
            return v[0]
        if isinstance(v, str) and v:
            return v
        return ""

    cf_ip = (_first("Cf-Connecting-IP") or "").strip()
    ip = cf_ip or req.get("client_ip") or req.get("remote_ip") or ""
    return {
        "ip":     ip,
        "host":   req.get("host", ""),
        "uri":    uri,
        "method": req.get("method", ""),
        "status": d.get("status", 0),
        "size":   d.get("size"),
        "log_ts": d.get("ts", 0),
    }


def _truncate_ip(ip):
    """AD-12 — same /24 (v4) / /48 (v6) granularity as forms_db.truncate_ip,
    but the result only ever lives in an in-memory set for one pass."""
    ip = (ip or "").strip()
    if not ip:
        return ""
    try:
        addr = ipaddress.ip_address(ip)
    except ValueError:
        return ""
    addr = getattr(addr, "ipv4_mapped", None) or addr      # ::ffff:203.0.113.9 is an IPv4 address
    bits = 24 if addr.version == 4 else 48
    return str(ipaddress.ip_network(f"{addr}/{bits}", strict=False).network_address)


PIECE = 1 << 20


def _count_lines(f):
    n, last = 0, b"\n"
    for piece in iter(lambda: f.read(PIECE), b""):
        n, last = n + piece.count(b"\n"), piece[-1:]
    return n + (last != b"\n")


def _newest(path, most):
    """(how many lines at the beginning to pass over, where to start, how many lines are left) for the last `most` lines."""
    if path.endswith(".gz"):                    # can only be read from its beginning
        with gzip.open(path, "rb") as f:
            n = _count_lines(f)
        return max(0, n - most), 0, min(n, most)
    with open(path, "rb") as f:
        at = end = f.seek(0, os.SEEK_END)
        f.seek(max(0, end - 1))
        need, found = most + (f.read(1) == b"\n"), 0       # the line ends to go back over
        while at and found < need:
            size = min(PIECE, at)
            at -= size
            f.seek(at)
            piece = f.read(size)
            found += piece.count(b"\n")
        if found < need:
            return 0, 0, found + (most + 1 - need)
        for _ in range(found - need + 1):       # one too many in this piece: from its beginning on again
            i = piece.index(b"\n") + 1
            at, piece = at + i, piece[i:]
        return 0, at, most


def iter_log_lines(log_dir, retention_days, max_lines=None, cut=None):
    """Yield lines from sites-access.log + its rotated companions (.gz-aware,
    honeypot-watcher's own --scan-history handling), newest-file-last, with
    files older than the retention window skipped by mtime. AD-11: this is a
    SELECTION filter over what rotation physically kept — it cannot
    manufacture history Caddy already rotated away. A corrupt/truncated .gz
    is skipped, never fatal. With max_lines only the newest ones; the list
    `cut` then gets the files of which lines were left out."""
    cutoff = time.time() - retention_days * 86400
    paths = sorted(
        glob.glob(os.path.join(log_dir, "sites-access*.log")) +
        glob.glob(os.path.join(log_dir, "sites-access*.log.gz")),
        key=lambda p: os.path.getmtime(p) if os.path.exists(p) else 0)
    begin, left = {}, max_lines
    for p in reversed(paths if max_lines is not None else []):
        try:
            if os.path.getmtime(p) < cutoff:
                continue
            begin[p] = _newest(p, left) if left else (0, 0, 0)
        except (OSError, EOFError):
            continue
        skip, at, n = begin[p]
        left -= n
        if (skip or at or not n) and os.path.getsize(p) and cut is not None:
            cut.append(p)
    for p in paths:
        try:
            if os.path.getmtime(p) < cutoff or max_lines is not None and not begin.get(p, (0, 0, 0))[2]:
                continue
            skip, at, n = begin.get(p, (0, 0, None))
            opener = gzip.open if p.endswith(".gz") else open
            with opener(p, "rb") as f:
                f.seek(at)
                # Not more than was counted: visitors go on writing into the newest one.
                yield from (x.decode("utf-8", "replace") for x in itertools.islice(f, skip, None if n is None else skip + n))
        except OSError:
            continue
        except EOFError:
            continue


def daily(log_dir, domain, retention_days, zone_s, max_bytes, deadline):
    """Requests and visitors for each day: {"days": {site: {day: [requests, visitors]}}, "since": the first moment that
    was read, or None}. A day is a number, days since 1970 in the time zone zone_s seconds before UTC. The newest file is
    read first and from its end, until max_bytes are read or time.monotonic() has reached the deadline: the page
    needs the last days, not the first ones. The visitors' shortened addresses only live as long as this call."""
    now, days, uniq, since = time.time(), {}, {}, None
    suffix, left = "." + domain.lower(), max_bytes
    paths = []
    for p in glob.glob(os.path.join(log_dir, "sites-access*.log")) + glob.glob(os.path.join(log_dir, "sites-access*.log.gz")):
        try:
            paths.append((os.path.getmtime(p), p))
        except OSError:
            continue
    for mtime, p in sorted(paths, reverse=True):
        if mtime < now - retention_days * 86400 or left <= 0 or time.monotonic() > deadline:
            break
        try:
            if p.endswith(".gz"):
                with gzip.open(p, "rb") as f:
                    raw = f.read(left + 1)
                if len(raw) > left:                 # only its beginning fits, and that would leave a hole
                    break
            else:
                with open(p, "rb") as f:
                    size = f.seek(0, os.SEEK_END)
                    f.seek(max(0, size - left))
                    raw = f.read(left)
                if size > left:
                    raw = raw.partition(b"\n")[2]
        except (OSError, EOFError):
            continue
        left -= len(raw)
        for line in reversed(raw.split(b"\n")):
            if time.monotonic() > deadline:
                left = 0
                break
            if PANEL_AGENT in line:
                continue
            ev = parse_line(line)
            if ev is None or not isinstance(ev["log_ts"], (int, float)) or not 0 < ev["log_ts"] < now + 86400:
                continue
            ts = ev["log_ts"]
            since = ts if since is None else min(since, ts)
            host = str(ev["host"] or "").lower().split(":", 1)[0]
            label = host[:-len(suffix)]
            if not host.endswith(suffix) or not SITE_SUB_RE.fullmatch(label):
                continue
            day = int((ts + zone_s) // 86400)
            days.setdefault(label, {}).setdefault(day, [0, 0])[0] += 1
            uniq.setdefault((label, day), set()).add(_truncate_ip(ev["ip"]))
    for (label, day), some in uniq.items():
        days[label][day][1] = len(some)
    return {"days": days, "since": since}


def aggregate(lines, domain, max_lines=200000):
    """Bucket parsed lines per site label. Returns
    {"sites": {label: {...}}, "truncated": bool, "lines_seen": int, "since": the
    first moment that was counted, or None}."""
    suffix = "." + domain.lower()
    sites = {}
    uniq = {}
    truncated = False
    seen, since = 0, None
    for line in lines:
        seen += 1
        if seen > max_lines:
            # Signaled, never silent (§9.5) — the caller renders the partial
            # marker instead of under-reporting quietly.
            truncated = True
            break
        if PANEL_AGENT.decode() in line:
            continue
        ev = parse_line(line)
        if ev is None:
            continue
        host = (ev["host"] or "").lower().split(":", 1)[0]
        if not host.endswith(suffix):
            continue
        label = host[:-len(suffix)]
        if not SITE_SUB_RE.fullmatch(label):
            continue
        if isinstance(ev["log_ts"], (int, float)) and ev["log_ts"] > 0:
            since = ev["log_ts"] if since is None else min(since, ev["log_ts"])
        s = sites.setdefault(label, {
            "requests": 0, "status_2xx": 0, "status_3xx": 0,
            "status_4xx": 0, "status_5xx": 0, "bytes_hint": 0,
            "paths": {},
        })
        s["requests"] += 1
        status = ev["status"] or 0
        if 200 <= status < 300:
            s["status_2xx"] += 1
        elif 300 <= status < 400:
            s["status_3xx"] += 1
        elif 400 <= status < 500:
            s["status_4xx"] += 1
        elif status >= 500:
            s["status_5xx"] += 1
        # `size` is NOT independently confirmed against this repo's pinned
        # Caddy (§16) — best-effort, degrades to 0 when absent, never errors.
        if isinstance(ev.get("size"), (int, float)):
            s["bytes_hint"] += int(ev["size"])
        # Path only, query string dropped — a query string is where accidental
        # PII (tokens, search terms, emails) lands (§9.3).
        path = ev["uri"].split("?", 1)[0][:200]
        s["paths"][path] = s["paths"].get(path, 0) + 1
        t = _truncate_ip(ev["ip"])
        if t:
            uniq.setdefault(label, set()).add(t)
    for label, s in sites.items():
        s["top_paths"] = sorted(
            s.pop("paths").items(), key=lambda kv: (-kv[1], kv[0]))[:TOP_PATHS]
        s["approx_unique_visitors"] = len(uniq.get(label, ()))
    # The truncated-IP sets die here with the call frame (AD-12).
    return {"sites": sites, "truncated": truncated, "lines_seen": seen, "since": since}


def main():
    ap = argparse.ArgumentParser(description="Pocket Pages analytics-lite")
    ap.add_argument("--log-dir", required=True)
    ap.add_argument("--domain", required=True)
    ap.add_argument("--site", default=None)
    ap.add_argument("--days", type=int, default=30)
    ap.add_argument("--max-lines", type=int, default=200000)
    args = ap.parse_args()
    cut = []
    agg = aggregate(iter_log_lines(args.log_dir, args.days, args.max_lines, cut), args.domain,
                    max_lines=args.max_lines)
    agg["truncated"] = agg["truncated"] or bool(cut)
    if args.site:
        agg = {"sites": {args.site: agg["sites"].get(args.site, {})},
               "truncated": agg["truncated"], "lines_seen": agg["lines_seen"], "since": agg["since"]}
    print(json.dumps(agg, indent=2, sort_keys=True))


if __name__ == "__main__":
    main()
