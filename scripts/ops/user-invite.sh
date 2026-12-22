#!/usr/bin/env bash
#
# ops/user-invite.sh [N] — make N invites for new chat accounts (default 1).
#
# The same as scripts/bootstrap/mint-invite-token.sh, so that everything about users
# is under ops/user-*. Each invite works once. See docs/USERS.md.
#
# Generalized from a working deployment; review before running on a fresh phone.

set -euo pipefail
. "$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)/lib/common.sh"

exec bash "${POCKET_ROOT}/scripts/bootstrap/mint-invite-token.sh" "$@"
