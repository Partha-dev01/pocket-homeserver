#!/usr/bin/env bash
#
# 40-install-matrix.sh — install the Matrix homeserver (continuwuity, a maintained
# conduwuit fork; RocksDB backend) into the Debian userland.
#
# What it does:
#   - downloads the continuwuity static arm64 server binary (pinned version + sha256
#     as a fail-closed supply-chain check) into ${DATA_DIR}/binaries,
#   - copies an existing database (ops/backup-db.sh) before changing its server,
#   - installs it into the userland at /opt/conduwuit/conduwuit,
#   - creates /var/lib/conduwuit/{db,media} in the userland and bind-mounts the
#     media dir onto the large volume (${DATA_DIR}/media),
#   - ensures the rendered conduwuit.toml exists (runs render-config.sh if missing)
#     and deploys it into the userland at /etc/conduwuit/conduwuit.toml.
#
# Registration is closed on a new install. A re-run keeps it as it is: only
# ops/rotate-registration-token.sh opens it and only ops/close-registration.sh
# closes it.
#
# Generalized from a working deployment; review before running on a fresh phone.

set -euo pipefail
. "$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)/lib/common.sh"
. "${POCKET_ROOT}/scripts/lib/registration.sh"

load_env
require_var DATA_DIR "folder on your large volume / SD card"
require_cmd proot-distro
require_cmd curl

in_debian() { proot-distro login debian -- bash -lc "$1"; }

# ── Pinned release ───────────────────────────────────────────────────────────
# The homeserver is the single riskiest service to upgrade silently (DB schema /
# federation), so pin an EXACT continuwuity version + sha256 rather than tracking
# "latest". A fixed hash also lets us fail closed on a corrupt/tampered download.
#
# IMPORTANT: this is continuwuity (the maintained fork hosted on forgejo.ellis.link),
# NOT the original girlbossceo/conduwuit repo and NOT a floating "latest" tag.
#
# To upgrade: snapshot the DB + keep the current rollback binary FIRST, then bump
# CW_VER and CW_SHA256 *together*. Get the new hash from the release checksums, or
# by hashing a binary you already trust:  sha256sum conduwuit-linux-static-arm64
# Both can also be overridden from the environment without editing this file.
#
# The static build runs on any Debian. Since 26.6 the other one needs Debian 13's
# glibc, plus liburing, which the userland doesn't have.
CW_VER="${CW_VER:-26.11.1}"
CW_SHA256="${CW_SHA256:-1f2180cde998b5413bc645056935dcc1f15b21ee79a645b3c3ac124edb05e8c8}"
CW_URL="${CW_URL:-https://forgejo.ellis.link/continuwuation/continuwuity/releases/download/v${CW_VER}/conduwuit-linux-static-arm64}"

CACHE_DIR="${DATA_DIR}/binaries"
CW_LOCAL="${CACHE_DIR}/conduwuit-linux-static-arm64"
mkdir -p "${CACHE_DIR}"

# ── 1. Download to the cache, sha256-verified fail-closed ────────────────────
# fetch_verified (from common.sh) reuses a cached copy that already matches the
# pin, and deletes + aborts on any mismatch.
fetch_verified "${CW_URL}" "${CW_LOCAL}" "${CW_SHA256}"
chmod +x "${CW_LOCAL}"
ok "continuwuity v${CW_VER} ready at ${CW_LOCAL} ($(wc -c < "${CW_LOCAL}") bytes)"

# ── 2. Copy an existing database before its server changes ───────────────────
# A newer server migrates the database on its first start, and the older one then
# refuses to open it. ops/update.sh has already made a copy when it runs this step.
have="$(in_debian '/opt/conduwuit/conduwuit --version 2>/dev/null | head -1' || true)"
case "${have}" in
  ""|*" ${CW_VER} "*) ;;
  *) if in_debian '[ -e /var/lib/conduwuit/db/CURRENT ]' \
        && [ -z "$(find "${BACKUP_DIR}/db" -name 'db-*.tar.zst*' -mmin -60 2>/dev/null | head -1)" ]; then
       say "the server changes from '${have}' to ${CW_VER} — copying the Matrix database first"
       bash "${POCKET_ROOT}/scripts/ops/backup-db.sh" \
         || die "could not copy the Matrix database — not changing the server without a way back"
     fi ;;
esac

# ── 3. Install into the userland ─────────────────────────────────────────────
# proot-distro manages the rootfs path; copy through `proot-distro login` so we
# don't hardcode the install location. Stream the binary in over stdin.
say "installing continuwuity into the userland (/opt/conduwuit/conduwuit)"
in_debian 'mkdir -p /opt/conduwuit'
# Rename it into place: a running homeserver has the old file mapped, and writing
# into that one could crash it in the middle of a database write.
proot-distro login debian -- bash -lc 'cat > /opt/conduwuit/conduwuit.new && chmod +x /opt/conduwuit/conduwuit.new && mv -f /opt/conduwuit/conduwuit.new /opt/conduwuit/conduwuit' \
  < "${CW_LOCAL}" || die "failed to copy the continuwuity binary into the userland"
ver="$(in_debian '/opt/conduwuit/conduwuit --version 2>&1 | head -1' || true)"
[ -n "${ver}" ] && ok "continuwuity: ${ver}" || die "continuwuity binary did not run inside the userland"

# ── 4. Create the data dirs + bind media onto the large volume ───────────────
# The DB lives inside the userland (small, RocksDB). Media can be large, so it
# lives on ${DATA_DIR} and is bind-mounted into the userland at runtime by the
# start step (proot-distro login --bind ${DATA_DIR}/media:/var/lib/conduwuit/media).
# We create both the in-userland mountpoint AND the backing dir on the volume.
say "creating conduwuit data dirs (db in userland, media on the large volume)"
in_debian 'mkdir -p /var/lib/conduwuit/db /var/lib/conduwuit/media' \
  || die "failed to create /var/lib/conduwuit/{db,media} in the userland"
mkdir -p "${DATA_DIR}/media" || die "cannot create ${DATA_DIR}/media on the data volume"
ok "media backing dir ready: ${DATA_DIR}/media (bind-mounted at start time)"

# ── 5. Ensure + deploy the rendered conduwuit.toml ───────────────────────────
RENDERED="${POCKET_ROOT}/config/rendered/conduwuit.toml"
if [ ! -f "${RENDERED}" ]; then
  say "rendered conduwuit.toml missing — running render-config.sh"
  bash "${POCKET_ROOT}/scripts/render-config.sh" || die "render-config.sh failed"
fi
[ -f "${RENDERED}" ] || die "rendered conduwuit.toml still missing at ${RENDERED}"

say "deploying rendered conduwuit.toml into the userland (${MATRIX_TOML})"
registration="$(registration_state || true)"
REG_LINE=""
if [ "${registration}" = "open" ]; then
  REG_LINE="$(matrix_config | grep -E '^[[:space:]]*registration_token[[:space:]]*=' | head -1 || true)"
fi
export REG_LINE
with_registration "${registration:-closed}" < "${RENDERED}" | deploy_matrix_config \
  || die "failed to copy conduwuit.toml into the userland"
unset REG_LINE

ok "Matrix homeserver installed (registration: ${registration:-closed})"
