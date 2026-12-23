# Security

The threat model pocket-homeserver is designed around, the layered defenses that
follow from it, and a short checklist for anyone deploying. This is reusable
guidance, not an audit of any one deployment.

## Threat model

The design assumes a small, invite-only server (chat plus personal web apps) run
by one operator for a handful of trusted users, reachable only through a
Cloudflare Tunnel. Federation is off. The phone has no inbound ports and no
public IP.

| Threat | Likelihood | Impact | Primary mitigation |
|---|---|---|---|
| Opportunistic scanner / botnet | High | Low | No inbound ports; registration is closed or needs a token |
| Automated scraper / enumeration | Medium | Low | No federation = no cross-server enumeration; closed room directory |
| Compromised member device | Medium | Medium | Admin kick / token revoke |
| Malicious invited member | Low–Med | Medium | Moderation, small trust set |
| Tunnel token leak | Low | High | Token kept secret + chmod 600; rotate on suspicion; Cloudflare 2FA |
| Server software RCE / 0-day | Very Low | High | Memory-safe server; update cadence; least-privilege userland (no root) |
| Carrier / network MITM | Low | High | Tunnel is mutually authenticated by design; TLS at the edge |
| Phone physical theft | Low | High | Device encryption + strong screen lock + remote wipe |

The two structural facts that shrink the attack surface the most: **no inbound
ports** (the phone only ever dials out), and **no federation** (the server talks
to no other Matrix server).

## Trust boundaries

```
 untrusted internet
        │
   Cloudflare edge        ← TLS ends here; Access (identity gate), if you set it up
        │  mutually-authenticated tunnel
   cloudflared / Caddy    ← plain-HTTP loopback origin (tunnel terminates TLS); security headers
        │
   app login / optional SSO ← native app login by default; optional Matrix-SSO forward-auth gate
        │
   loopback services      ← "same host, same user" trust; nothing binds public
```

Everything past the tunnel is loopback. The trust between loopback services is
"same host, same user": an attacker with a shell on the phone already has
everything, so there is nothing to encrypt *between* local services. The
meaningful boundaries are the **edge**, the **auth gate**, and the **admin
panel**.

## Defense in depth

### Edge (Cloudflare)
- Proxy ("orange-cloud") the hostname; the phone's IP is never published.
- **Tunnel only** — no DNS A record to the origin. The single path in is the
  outbound tunnel the phone opened.
- Cloudflare terminates TLS, so it can read the traffic. The hop to the phone goes
  through the encrypted tunnel. Caddy sends HSTS with a long max-age.
- You can add WAF managed rules, a rate-limit rule on the login endpoint and bot checks
  in the Cloudflare dashboard. The installer sets up none of them.
- **Request-body cap (~100 MB on the free plan).** Proxied requests through the
  tunnel cap the body at roughly 100 MB, so a single-request upload larger than
  that fails at the edge (downloads are unaffected). This shapes the file apps —
  see [FILES.md](FILES.md) for the cap and its workarounds (chunked WebDAV, the
  off-tunnel Syncthing path, or a LAN session).

### Matrix homeserver
- `allow_federation = false` — the single most important setting.
- `allow_registration = false` until you open it with
  `scripts/ops/rotate-registration-token.sh`. Then anyone who has the token can
  create an account, until you run `scripts/ops/close-registration.sh`.
- Strangers can't list rooms or look up people: Caddy refuses the room list without a
  sign-in, and the server asks for one before it shows a profile.
- An upload size cap of 50 MB. The shipped config sets no rate limits of its own.

### Reverse proxy (Caddy)
- Binds loopback only and serves plain HTTP there; TLS ends at the Cloudflare edge.
- Security headers: HSTS, `X-Content-Type-Options: nosniff`, `X-Frame-Options`,
  a strict `Referrer-Policy`, and the `Server` header removed.
- By default no app is gated here: the `forward_auth` block in each vhost is commented
  out, and Cloudflare Access plus the app's own login protect it. If you turn on the
  **forward-auth gate**, one detail is critical: **client-supplied auth headers must be stripped before the
  gate**, and upstream header rewrites must happen *after* it — otherwise a
  client could forge identity headers, or a header strip could break authed
  requests. Always verify a gate change with both an authenticated and an
  unauthenticated probe.

### Host / Termux
- Every listener binds `127.0.0.1`, except **Syncthing**: when enabled, its sync port
  (22000) and discovery port (21027) listen on all interfaces. `ss -ltn` should show no
  other `0.0.0.0` line from this stack. Most apps are also checked after they start: if
  one listens on all interfaces, the installer stops it and aborts. Linkding, Memos,
  SearXNG, Radicale and FileBrowser are set to loopback but don't get that second check.
  It matters most for Go servers, which issue a raw `bind()` syscall and
  can ignore an `LD_PRELOAD` shim — it is the reason Photoview was dropped rather
  than shipped with a wildcard bind (see `docs/MEDIA.md`). Shared implementation:
  `assert_loopback_listener` in `scripts/lib/common.sh`.
- PHP apps (FreshRSS, Wallabag, webmail) use no port at all, but a socket that only the
  Termux user can open. Any app on the phone can reach a loopback port, and PHP's
  interface has no login.
- pocket-homeserver does not set up SSH. If you run `sshd` in Termux, check which
  addresses it listens on, and use keys instead of a password
  ([ANDROID.md](ANDROID.md#ssh-work-on-the-phone-from-a-computer)).
- `cloudflared` is outbound-only by design.

### Server-side request forgery (SSRF)
Some apps fetch user-chosen URLs server-side (an RSS reader subscribing to a
feed; a metasearch image proxy). On the phone, "the intranet" those fetchers can
reach is **loopback** — where the sensitive services live. Mitigations:
- Disable server-side image/content proxying where the app offers the toggle.
- Keep every fetcher behind the auth gate, so only trusted members can drive it.
- Ensure **no sensitive loopback endpoint answers an unauthenticated request** —
  that removes the only response worth relaying. There is no cloud-metadata
  endpoint on a phone, which removes the classic SSRF target.
- A no-root phone cannot impose a network-namespace egress filter, so where an
  app exposes no egress control the residual risk is *accepted*, bounded by the
  small trusted-member set.

### Secrets and supply chain
- Secrets live in mode-`600` files and are kept out of git. An SD card with exFAT
  ignores file modes, so protect the card itself. Most secrets are kept off the command
  line; the FreshRSS installer passes the admin password there for a moment, because
  FreshRSS offers no other way.
- Because the repository is public, a [`tools/leak-scan.sh`](../tools/leak-scan.sh)
  guard scans every change for secrets, keys, public IPs, and deployment-specific
  strings before it is pushed.
- Backups can be encrypted at rest (e.g. with [`age`](https://github.com/FiloSottile/age)).
  **Store the decryption key off the device** — a backup you cannot decrypt is
  not a backup.
- Most downloaded binaries have a pinned version and a `sha256` check, and a mismatch
  aborts the install (the [`verify_sha256` / `fetch_verified`](../scripts/lib/common.sh)
  helpers). Caddy comes from a signed apt repository. Apps built from source and the
  sticker picker are fetched with git and have no such check.

### Physical
- Strong screen lock; device encryption on (default on modern Android).
- Limit USB-debug authorizations to machines you control.
- Enable remote-locate / remote-wipe.

### Deception (optional)
An **optional, off-by-default honeypot** ships with the stack (`ENABLE_HONEYPOT`):
a native watcher that tails the Caddy access log, flags high-confidence scanner
probes (requests for `/.env`, `/.git`, `/wp-login.php`, …), and surfaces them in
the admin panel's Security console — turning scans into signal. It opens no new
listener and changes nothing at the edge by default; Matrix alerts and Cloudflare
edge blocking are each separately opt-in. See [HONEYPOT.md](HONEYPOT.md).

## What this design deliberately does not do

- **No federation** — avoids the largest attack surface and unwanted state/egress.
- **No open room directory** — no anonymous room enumeration.
- **No email-based password reset in the base design** — password resets go
  through the admin. The phone never exposes an inbound SMTP port. An **optional,
  off-by-default email backend** (`ENABLE_EMAIL`) does exist, but it deliberately
  accepts no SMTP on the device: inbound mail arrives via a pull-based Cloudflare
  Email Routing → R2 → drain pipeline into a loopback-only mailbox, and outbound
  goes through a relay. See [EMAIL.md](EMAIL.md).
- **No always-on voice/video relay (TURN)** in the base design.

## Operator checklist

If you do nothing else, do these:

1. **`allow_federation = false`.**
2. **Close Matrix registration** (`scripts/ops/close-registration.sh`) once your
   accounts exist.
3. **All listeners on `127.0.0.1`**, all external traffic via the tunnel.

Then:

- Set a strong, unique `ADMIN_PASSWORD`; never ship the default.
- Keep `CF_TUNNEL_TOKEN` secret; rotate it if you suspect exposure.
- Back up the **backup-encryption key off the device**.
- Use a strong screen lock and enable device encryption + remote wipe.
- Keep the server software and `cloudflared` reasonably current.
