# Roadmap

What is planned next, and everything that is there already. Plans can change. Breaking
changes follow [SemVer](https://semver.org).

For the per-release detail (dates, commits, fixes), see the
[CHANGELOG](../CHANGELOG.md).

## Planned

**v1.2: you know when it's broken, and you can get your data back**

- messages when the phone is unplugged, hot or low on battery, when the storage is nearly
  full, or when a service or the tunnel is down
- a sign of life to an address of your choice, so that you notice a dead phone
- a check that your backups can really be restored
- a check which of your addresses answer without a sign-in

**v1.3: AI clients can help more** ([docs/MCP.md](MCP.md))

- reading the logs of installed apps, seeing which apps are installed and whether they answer,
  and making backups of app data

**Later, or perhaps never**

- a photo gallery: the candidate can't be kept off the local network safely
  ([docs/MEDIA.md](MEDIA.md))
- chat uploads on the SD card: the chat server has no setting for it

## Shipped

- Architecture & security documentation
- Config-driven script framework (library, `.env`, renderer, orchestrator)
- Core stack install + bring-up (userland, cloudflared, Caddy, Matrix, Element)
- Optional-app install scripts + the app-auth model (Cloudflare Access)
- Optional Matrix-SSO auth gateway (advanced, single sign-on)
- Web admin panel (health, controls, backups, danger zone)
- Backups & recovery: the chat, each app's data, the settings and keys, and the whole Debian
  system; retention, restore, the way to a new phone
- Guided `setup.sh` wizard + zero-to-running setup guide
- Interactive control panel (`pocket.sh`) + resumable, status-aware installs
- Platform foundation: a central pinned-version manifest (`config/versions.env`), safe component updates with snapshot + verify-healthy + auto-rollback (`scripts/ops/update.sh`), a read-only `doctor` preflight, and CI gates (shellcheck, `py_compile`, leak scan, `install.sh --check`) ([docs/UPDATING.md](UPDATING.md))
- Reboot survival + self-heal watchdog as install steps (Termux:Boot + JobScheduler)
- A scheduled backup daemon (optional). Daily: the chat, the apps' data and the settings.
  Monthly: the whole Debian system. Old ones are deleted
- Optional honeypot / scanner-detection surface (alert-only; admin Security console)
- Optional privacy & media filters (hide accounts from search; fix media content-type)
- Scripted restore + credential rotation (dry-run restore; rotate tunnel/OIDC/admin-bot keys)
- Optional Matrix bootstrap (hub Space/rooms + announcements)
- Optional cloud-LLM Matrix chat bots (OpenAI-compatible; Groq free tier)
- Optional on-phone LLM bot (advanced / BYO llama.cpp + GGUF; optional web UI)
- Optional sticker picker (Maunium widget + import bot)
- Optional operator admin bot (operator-only Matrix ops bot + panel widget)
- Optional landing portal (apex service directory; cards generated from enabled apps)
- Optional email + webmail (Maddy + R2-drain pipeline + SnappyMail + Matrix-SSO; advanced/BYO)
- Optional MCP server (official MCP SDK; stdio over SSH + optional HTTP behind CF Access; read/operate/danger tiers)
- Observability — metrics sampler + admin sparklines / 24h health strip / problems view + crash-loop alerts
- Off-device encrypted backup (push age-ciphertext to any S3-compatible bucket)
- Matrix user management in the panel (list/create/reset/suspend/deactivate)
- Personal cloud: files & sync (Dufs + WebDAV / FileBrowser accounts / Syncthing P2P; [docs/FILES.md](FILES.md))
- Productivity & security apps: Vaultwarden (password manager) / Radicale (CalDAV/CardDAV + QR connect-card) / Trilium (notes/wiki) / Wallabag (read-later) ([docs/VAULT.md](VAULT.md) · [docs/DAV.md](DAV.md) · [docs/NOTES.md](NOTES.md) · [docs/READLATER.md](READLATER.md))
- Media apps: Navidrome (music/Subsonic) / Kavita (comics/ebooks) / Audiobookshelf (audiobooks/podcasts); Jellyfin docs-only ([docs/MEDIA.md](MEDIA.md))
- Platform & networking: Forgejo (git forge) / AdGuard Home (DoH resolver) / BYO reverse-proxy / Tailscale (userspace mesh VPN) ([docs/FORGEJO.md](FORGEJO.md) · [docs/ADGUARD.md](ADGUARD.md) · [docs/PROXY_ROUTES.md](PROXY_ROUTES.md) · [docs/TAILSCALE.md](TAILSCALE.md))
- In-panel app catalog (enable + install modules from the browser) + optional fail2ban-style rate-jail on the honeypot ([docs/ADMIN.md](ADMIN.md) · [docs/HONEYPOT.md](HONEYPOT.md))
- Pocket Pages: static sites on your own subdomains, with rollback, forms and deploys by git push ([docs/SITES.md](SITES.md))
