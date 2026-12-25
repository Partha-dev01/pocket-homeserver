#!/usr/bin/env bash
#
# ops/exposure-check.sh: which of my addresses are open to everybody?
#
#   bash scripts/ops/exposure-check.sh
#
# Asks every address that Caddy serves over the internet, the way a stranger would: through
# Cloudflare and without a sign-in. Three apps and the AI page have no login of their own;
# without Cloudflare Access or the sign-in gateway in front they are open to everybody.
# Exit code 1 if one of them is, 2 if not one address answered. An open address that gives no
# answer stays open until it is seen closed. With ENABLE_ALERTS=true it also runs once a day
# (--if-due), and a new open address is an alert. See docs/ALERTS.md.

set -uo pipefail
. "$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)/lib/common.sh"

load_env
require_cmd python3
export POCKET_HEALTH_FILE="${POCKET_HEALTH_FILE:-$HOME/.pocket/health/health.json}"
exec python3 "${POCKET_ROOT}/scripts/ops/exposure-check.py" "$(debian_rootfs)/etc/caddy" "$@"
