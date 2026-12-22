#!/usr/bin/env bash
#
# sites/install-hugo.sh — install the pinned Hugo now instead of with the next build.
#
# site-deploy.sh installs it on the first `--build hugo` and whenever the pin has
# changed. ops/update.sh uses this script, so that a wrong checksum shows while you
# update and not when you publish a site.

set -euo pipefail
. "$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)/lib/common.sh"
load_env
. "${POCKET_ROOT}/scripts/sites/lib-sites.sh"

sites_build_lock_acquire
trap sites_build_lock_release EXIT
msg="$(install_hugo)" || die "Hugo: ${msg:-could not be installed (see above)}"
ok "Hugo: ${msg}"
