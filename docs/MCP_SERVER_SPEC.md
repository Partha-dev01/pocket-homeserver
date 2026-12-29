# MCP server: the design

> This is the design of the MCP server, for people who want to know why
> it works the way it does. To use it, read [MCP.md](MCP.md).

## 1. Summary

An optional **Model Context Protocol (MCP)** server lets an MCP
client (Claude Desktop, Claude Code, the claude.ai web connector, or any other MCP host)
observe and operate the stack through a fixed set of tools, for example "show me the
stack status", "tail the Caddy log", "restart the linkding service", "back up the Matrix
database now".

The server is a **thin protocol adapter**. It introduces **zero new privileged
operations**: every mutating tool shells out to an already-vetted `scripts/ops/*` script,
and every read tool reads what the stack already records, or asks an app for a page. Its security
posture is identical to the existing admin panel danger-zone and the operator admin bot.

Like every other optional subsystem in this repo, it is **`ENABLE_MCP=false` by default**,
fully env-driven, and ships with no operator-specific values.

## 2. Motivation

The stack already has three operator surfaces: the web admin panel (`admin/app.py`), the
TUI (`pocket.sh`), and the optional Matrix admin bot (`scripts/adminbot/`). All three
wrap the same `scripts/ops/*` scripts. MCP adds a fourth surface aimed specifically at
**LLM agents**: it lets an operator drive their server from a conversational client
without exposing a shell, with structured tool schemas the model can reason about, and
with the same allowlist/audit/fail-closed guarantees as the existing surfaces.

This is a natural fit for a single-operator phone server: the operator already reaches the
device over SSH (Cloudflare Access OTP + key), so an MCP server invoked over that same SSH
channel needs **no new authentication** and no new public attack surface.

## 3. Goals and non-goals

**Goals**

- Expose a curated, schema-typed tool set over MCP, tiered by risk (read / operate / danger).
- Reuse the existing `scripts/ops/*` + `scripts/bootstrap/*` surface verbatim: add no new
  privileged code paths.
- Work out of the box over **stdio-over-SSH** for the single-operator case, with no extra auth.
- Offer an **optional remote HTTP transport** that is fail-closed behind Cloudflare Access,
  reusing the exact pattern the webmail-admin vhost and the admin panel already use.
- Never return secrets; redact logs; audit every call.
- Built for the interface of the **official MCP Python SDK** (FastMCP). Over HTTP that SDK runs, in a
  Termux-native venv like the admin panel's (`~/pocket-admin`). Over stdio a small module of our own
  is enough, because the SDK can't be installed on most phones (§7).

**Non-goals**

- Not a replacement for the admin panel or TUI: it is an additional, optional surface.
- No multi-tenant / multi-user model. This is a single-operator tool.
- No free-form command execution, no arbitrary file paths, no `shell=True`, ever.
- v1 does not implement server-initiated streaming (SSE push), sampling, or elicitation;
  all tools are simple request/response.

## 4. What it wraps

The server adds nothing that could not be done before. It starts scripts from `scripts/ops/`,
`scripts/sites/` and `scripts/bootstrap/`, and it reads what other parts already write: the
state folder, the logs, Caddy's files for each app, `config/versions.env`, the metrics, the
registry of the websites, and the state of the [alerts](ALERTS.md).

One script is its own: `scripts/mcp/update-app.sh`. It puts limits around `ops/update.sh` that a
person doesn't need (§8.6).

## 5. Core design principle

> **The MCP server is a dumb, well-typed front door to scripts that already exist.**

Concretely:

1. **No new privileged logic.** Every mutating tool is `subprocess.run([ops_script, args…])`
   with a fixed argv, never a string, never `shell=True`.
2. **Closed-world arguments.** A `service` argument is validated against the set of
   currently-supervised services (read from `${POCKET_STATE_DIR}/*.cmd`) before any script
   runs. A `log` argument is validated against a fixed allowlist. There is no argument that
   can name an arbitrary path or command.
3. **Tiered + gated.** Read tools are always on (when the server is on). Operate and danger
   tools are each behind their own env flag and default off. Danger tools additionally
   require a per-call typed confirmation argument, mirroring the admin panel danger-zone.
4. **Secrets never cross the boundary.** Rotation tools return metadata only ("rotated, new
   token written to <file>"), never the secret. Log output is redacted.
5. **Audited.** Every `tools/call` is written to the same audit log the admin panel uses.

## 6. Runtime and transports

### 6.1 Runtime

- **Termux-native Python 3** (like `admin/app.py`), because operate/danger tools orchestrate
  the *host*: `proot-distro` restarts, supervisor pidfiles under `${POCKET_STATE_DIR}`, and
  `pgrep` of host processes. (The gateway runs in-proot because it has no host role; the MCP
  server, like the admin panel, must be native.)
- Sources `scripts/lib/common.sh` semantics via a small Python env loader (same keys:
  `DATA_DIR`, `POCKET_ROOT`, `POCKET_STATE_DIR`, `POCKET_LOG_DIR`, `BACKUP_DIR`, the
  `ENABLE_*` flags).
- **Dependency, only for HTTP:** the `mcp` SDK is installed into a dedicated venv (e.g. `~/pocket-mcp`) at
  install time from a **version-pinned** `requirements.txt` (`==` pins; **not**
  `--require-hashes`: per the project's standing pip policy, frozen cross-platform hash sets
  are their own liability, so we rely on `==` pins + pip's per-wheel integrity check). The SDK
  pulls `pydantic-core` (a compiled Rust extension). For Android there is no prebuilt wheel, so this
  needs a local Rust build (`docs/MCP.md`). If it fails, the step sets up stdio if that is
  wanted, publishes nothing, and ends with an error.
- `ENABLE_MCP=false` by default. In HTTP mode it is supervised like any other service and
  appears in the admin panel health list; in stdio mode it is launched on demand by the
  client (nothing to supervise).

### 6.2 Transports

Two transports, selected by `MCP_TRANSPORT` (`stdio` | `http` | `both`):

**(1) stdio over SSH: the recommended default.**

The single operator already has SSH to the phone (Cloudflare Access OTP + key). The MCP
client spawns the server over that channel; **the SSH session is the authentication**. No
port is published, no bearer credential is needed, nothing new is exposed.

```jsonc
// client config (e.g. Claude Desktop / Claude Code .mcp.json)
{
  "mcpServers": {
    "pocket": { "command": "ssh", "args": ["phone", "pocket-mcp"] }
  }
}
```

`pocket-mcp` is a tiny launcher installed by `scripts/steps/87-install-mcp.sh` that sources
the env and `exec`s the server in stdio mode. Messages are newline-delimited JSON-RPC on
stdin/stdout; all diagnostics go to stderr (never stdout, which is the protocol channel).

**(2) Streamable HTTP: optional, over the internet.**

For clients that connect over the network (e.g. the claude.ai connector). Served on a
dedicated Caddy vhost `mcp.${DOMAIN}` → loopback `${CADDY_BIND}:${MCP_HTTP_PORT}`, with TLS
terminated at the Cloudflare edge (plain HTTP on the loopback, exactly like every other
vhost in the stack). The apex/subdomain does not collide: core only claims `chat.${DOMAIN}`.

This transport is **fail-closed behind Cloudflare Access**, with three independent gates:

1. **Caddy presence gate** (cheap first line, copied verbatim from `webmail-admin.caddy.tmpl`):
   ```caddy
   @no_cf_jwt not header Cf-Access-Jwt-Assertion *
   respond @no_cf_jwt "Forbidden: Cloudflare Access required" 403
   ```
   Any request that did not pass a Cloudflare Zero-Trust policy (direct-to-origin probe, or a
   published hostname with no Access policy attached) is rejected at the edge proxy.
2. **In-process RS256 JWT validation:** reuse the admin panel's `_cfa_validate()` logic
   (`CF_ACCESS_MODE` / `CF_ACCESS_TEAM_DOMAIN` / `CF_ACCESS_AUD`, JWKS fetch with kid-rotation
   refetch, issuer/exp/nbf/aud checks). The validated Access email becomes the audited caller
   identity.
3. **Bearer credential:** a 0600 credential file (`MCP_BEARER_TOKEN_FILE`, generated at
   install) checked with `hmac.compare_digest`, so a misconfigured Access policy alone cannot
   open the server.

HTTP responses are `application/json` for the request/response tool set (no SSE needed in
v1). Session correlation uses the standard `Mcp-Session-Id` header; protocol
version is negotiated in `initialize` and echoed in the `MCP-Protocol-Version` header.

## 7. Protocol implementation

Built on the **official MCP Python SDK** (`mcp`), using its high-level **FastMCP** server.
The SDK owns the JSON-RPC 2.0 wire protocol, capability negotiation, and both transports
(`stdio` and Streamable HTTP), so `pocket-mcp.py` is just **tool/resource/prompt registrations plus
the security wrapper**. The SDK tracks the current MCP revision; we pin the SDK version (`==`) so
the wire behaviour is reproducible.

**Without the SDK**, `scripts/mcp/small_server.py` takes its place, for stdio only and with the standard
library only. It offers the few names that `pocket-mcp.py` uses, so tools, limits, masking and audit
are the same code in both cases. `tests/test_mcp_small.py` sends both the same lines and compares
the lists, the conversion of arguments and the errors. One difference is on purpose: an unknown
method gets `-32601`, as the specification says, where the SDK answers `-32602`.

Tools are registered with typed signatures (the SDK derives the JSON Schema from the Python
type hints via `pydantic`). Each registration is a thin wrapper that performs the tier
check + argument allowlisting + audit, then `subprocess.run([...])` of the backing ops
script (§5). A tool that is gated off by env is simply **not registered**, so the SDK's
`tools/list` never advertises it.

Capabilities advertised: `tools`, `resources`, `prompts`. Tool-level failures are returned
as an error result (text content + `isError`), distinct from a JSON-RPC protocol error. The
SDK handles both encodings.

**Transports via the SDK:**

- **stdio:** `FastMCP(...).run("stdio")`: the SDK reads/writes newline-delimited JSON-RPC on
  stdin/stdout; all our diagnostics go to stderr.
- **Streamable HTTP:** the SDK exposes an ASGI app (`streamable_http_app()`); we serve it
  with a minimal ASGI server (e.g. `uvicorn`, pinned alongside the SDK) bound to
  `${CADDY_BIND}:${MCP_HTTP_PORT}`. The security wrapper (bearer check + optional in-process
  CF-Access JWT validation) is **ASGI middleware** in front of the MCP app; the Caddy
  `@no_cf_jwt` presence gate sits in front of that at the edge (§6.2).

For HTTP the official SDK was chosen over a server of our own (§13) for spec conformance and
lower maintenance; the cost is the `pydantic-core`/`uvicorn` dependency (§6.1).

## 8. The tools

[MCP.md](MCP.md#what-the-ai-can-do) lists them all. This part says what stands behind them.

### 8.1 Three levels

A tool belongs to "look", "operate" or "danger". Only the tools of an allowed level are
registered, so a client never sees one that it can't call. Each tool also carries the marks of
the protocol (`readOnlyHint`, `destructiveHint`). They are hints for the client. The server never
relies on them.

`confirm` for a danger tool is the tool's name if it always does the same thing. If it has a
target (an account, a site), `confirm` is the target: one fixed word would allow every target.

### 8.2 What is installed

A client has to know what is there before it can help. Nothing keeps a list of that, so the
server puts it together from what the installers leave behind: the recorded launch commands
(`state/*.cmd`) and the files in `/etc/caddy/apps`. Host names and ports come from those files
too, so they stay right when the owner changes them. Versions come from the commands in
`ops/update.sh`. A table in the server adds what a person calls each app and which page it
answers without a sign-in. A test fails when an installer has something that the table lacks.

### 8.3 Does it answer?

A running supervisor proves little: the app behind it can hang or answer with errors. So each app
is asked for a page, all at once, through Caddy and with its host name. If a sign-in stands in
front of the app, that sign-in answers. Then the app is asked at its own port, and where that is
not possible the answer is "can't tell". Problems are listed causes first: a panic, storage, the
tunnel and Caddy come before the single app.

### 8.4 Logs

The files are the core's and those of the installed apps, never a path. Before an answer leaves,
the known forms of passwords and keys are masked, and so is each value in the owner's files with
secrets. An answer has at most 20,000 characters. It stands between two marks with a random
number and says that it is data, so that a line in a log can't pretend to be the end of it.

### 8.5 Long work

Backups, updates and a restart of everything take minutes to hours. With a time limit they were
killed half-way: no archive, services left off. Now they start in a session of their own and the
tool answers at once. Two small files per job in the state folder say what was started and how it
ended, so also a client that connects later can ask `pocket_work`. One job runs at a time. A job
whose process is gone and that left no result was "cut off".

The restart of everything over HTTP is the exception: it stays in the server's process group. By
that `start-stack.sh` sees who asked, and leaves this server running. Over stdio it has a session of
its own like the others, because this server ends with the SSH connection.

Website deploys have a job number and a state file of their own, made by the
[sites scripts](SITES.md). `pocket_site_status` reads them.

### 8.6 Updates

A model must not choose a version or a checksum: both could come from a line in a log. So
`pocket_update_app` takes only the name of the app. The version is the one in
`config/versions.env`, and it is installed only if

- the installed version is older,
- the pin of the installed version is in the git history, so that `update.sh` can go back to it,
- the app's data was copied first (Pingvin: a full backup from the last 24 hours),
- the same version has not failed before.

Left to the owner: Matrix, because its database can't go back; the tunnel and Tailscale, because
they can be the way in; and a new release of pocket-homeserver.

### 8.7 Not there on purpose

Restoring (only described), installing and removing apps, ending a panic, settings, the server's
own passwords and tokens, one-time setup, and every tool that would take the content of a file.

## 9. Resources and prompts

**Resources:** `pocket://status`, `pocket://config`, `pocket://sites`, `pocket://metrics`,
`pocket://docs/{name}` (the guides in `docs/`), `pocket://skills` and `pocket://skills/{name}`.

**Skills** are the files in [`skills/`](../skills/), in the open Agent Skills format. They tell a
model in which order to use the tools and what is left to the owner. Not every client reads
resources, so the tool `pocket_skill` returns them too. A test checks that everything they name
exists.

**Prompts:** `triage(service)`, `health_report`, `deploy_report(site)`. They only look, and tell the
model to ask before it changes something.

## 10. Security model

| Concern | Mitigation |
| --- | --- |
| Arbitrary command execution | fixed argv per tool; `shell=False`; no tool accepts a path or command |
| Argument injection | `service` validated against supervised set; `log` against a fixed allowlist; integers bounded |
| Secret exfiltration | rotation tools return metadata only; `pocket_logs` redacted (leak-scan-style patterns: tokens, keys, bearer values); `pocket_config` filters to `ENABLE_*` + known non-secret keys |
| Unauthorized mutation | operate + danger tiers each behind their own env flag, default off; danger needs a typed confirm |
| Remote exposure (HTTP) | three independent gates: Caddy `@no_cf_jwt` 403, in-process RS256 JWT validation, 0600 bearer credential (`compare_digest`) |
| stdio exposure | authentication is the SSH/CF-Access channel itself; nothing published |
| Abuse / runaway | per-session rate limit (reuse the gateway limiter pattern) |
| Forensics | every `tools/call` written to `admin-audit.log`: time, caller (the address from Cloudflare Access over HTTP; `ssh` or `MCP_CALLER` over stdio), tool, arguments with secrets masked |
| Fail-closed | unknown tool → error; missing flag → tool not listed and call refused; any exception → error result, never a partial side effect |

**Bearer/credential hygiene:** the HTTP bearer credential is generated at install into a
0600 file under `${DATA_DIR}/secrets/`, never echoed, never on argv, never returned by any
tool, the same discipline as `CF_TUNNEL_TOKEN` and the adminbot credential.

## 11. Configuration (`.env`)

All keys default to the safe/off value; the server is inert until `ENABLE_MCP=true`.

| Key | Default | Meaning |
| --- | --- | --- |
| `ENABLE_MCP` | `false` | master gate |
| `MCP_TRANSPORT` | `stdio` | `stdio` \| `http` \| `both` |
| `MCP_HTTP_HOST` | `mcp` | subdomain label → `mcp.${DOMAIN}` (HTTP mode) |
| `MCP_HTTP_PORT` | `9120` | loopback port (HTTP mode; chosen clear of 8443/9090/909x/911x/9095/8451) |
| `MCP_ALLOW_OPERATE` | `false` | enable the operate tier |
| `MCP_ALLOW_DANGER` | `false` | enable the danger tier (still needs per-call confirm) |
| `MCP_BEARER_TOKEN_FILE` | `${DATA_DIR}/secrets/mcp-bearer.cred` | 0600 bearer credential (HTTP mode; generated at install) |
| `MCP_LOG_REDACT` | `true` | redact `pocket_logs` output |
| `MCP_ALLOWED_LOGS` | core set | comma list of log basenames `pocket_logs` may read |
| `MCP_RATE_LIMIT` | `60/min` | per-session call cap |

(HTTP mode also reuses the admin panel's `CF_ACCESS_MODE` / `CF_ACCESS_TEAM_DOMAIN` /
`CF_ACCESS_AUD` for JWT validation: no new CF keys.)

The v1.1.0 tool additions introduce **no new keys**: the sites / user-admin / metrics /
offsite tools inherit their own app's existing flag (`ENABLE_SITES`, `ENABLE_USER_ADMIN`,
`ENABLE_METRICS`, `ENABLE_OFFSITE_BACKUP`) *in addition to* the tier gates above. A tool
whose module is disabled is simply not registered, exactly like the honeypot tool has
always behaved.

## 12. Where it is

| File | What |
| --- | --- |
| `scripts/mcp/pocket-mcp.py` | the server; the installer copies it to `~/pocket-mcp` |
| `scripts/mcp/small_server.py` | the protocol over stdio when the SDK is not there |
| `scripts/mcp/update-app.sh` | updates one app within the limits of §8.6 |
| `scripts/mcp/requirements.txt` | the exact versions of the SDK and of `uvicorn` |
| `scripts/mcp/mcp.caddy.tmpl` | the address for HTTP |
| `scripts/steps/87-install-mcp.sh` | the installer, for both transports |
| `skills/` | the instructions for the AI |
| `tests/test_mcp*.py`, `tests/test_skills.py` | the tests; `test_mcp_stdio.py` talks to the server like a client |

## 13. Decisions

1. **Both transports, SSH as the default.** HTTP exists for claude.ai.
2. **Look by default.** The other levels are the owner's decision, each on its own.
3. **The official SDK for HTTP, a small module of our own for stdio.** The SDK needs
   `pydantic-core`, and for Android nobody offers it ready-made. Over stdio the protocol is a few
   messages. We stay on 1.x of the SDK: it gets security fixes, and 2.x renames the server class.
4. **App logs may be read.** Without them a client can't say why an app is down. An owner who
   doesn't want that writes a list of their own into `MCP_ALLOWED_LOGS`.
5. **Texts are sent once.** The SDK would add a structured copy of each text answer.
6. **The caller has a name.** `MCP_CALLER` in the environment of an stdio server goes into the
   audit log. The assistant in the panel sets it. It is a name, not a sign-in.

The sites tools have their own design: [specs/SPEC-MCP-COMPLETION.md](specs/SPEC-MCP-COMPLETION.md).

## 14. Not done yet

- Progress of long work without asking again and again.
- Sign-in with OAuth through the [Matrix sign-in gateway](MATRIX_AUTH_GW.md), instead of
  Cloudflare Access and a key.

## 15. References

- Existing patterns reused: `admin/app.py` (`_cfa_validate`, `log_audit`, `gather_stats`,
  `_proc_alive`, danger-zone confirm), `scripts/email/snappymail/webmail-admin.caddy.tmpl`
  (`@no_cf_jwt` fail-closed), `scripts/gateway/matrix-auth-gw.py` (stdlib HTTP + rate limit +
  OIDC IdP), `scripts/ops/*` (the wrapped operations), `scripts/lib/common.sh` (env + service
  registry).
- Model Context Protocol specification (revision 2025-06-18).
