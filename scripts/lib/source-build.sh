# lib/source-build.sh — replace an app that is built from source inside the userland.
# Sourced after lib/common.sh.
# shellcheck shell=bash
#
# A build takes up to 40 minutes on a phone. The new version is built in
# DIR.pocket-new while the old one keeps running, and only a finished build takes
# DIR's place. The old tree stays as DIR.pocket-prev until update.sh has seen the
# new version run, so a rollback is a rename and not another build.

_sb_run() { proot-distro login debian -- bash -lc "$1" </dev/null; }

# built_from REF DIR — is DIR a finished build of REF?
built_from() {
  _sb_run "
    cd '$2' 2>/dev/null || exit 1
    if [ -f .pocket-ref ]; then [ \"\$(cat .pocket-ref)\" = '$1' ]; exit; fi
    # Built by v1.1.0 or older, which left no mark: ask git.
    [ -d .git ] || exit 1
    for have in \"\$(git describe --tags --exact-match 2>/dev/null)\" \"\$(git rev-parse HEAD)\" \"\$(git rev-parse --abbrev-ref HEAD)\"; do
      [ \"\$have\" != '$1' ] || exit 0
    done
    exit 1"
}

# build_stage REF REPO DIR [DIR2...] — check out REF (tag, branch or commit) in
# DIR.pocket-new. DIR2 is another directory of the same build, such as a virtualenv.
# An interrupted build of the same commit continues where it stopped.
build_stage() {
  local ref="$1" repo="$2" dir="$3" d; shift 2
  for d in "$@"; do
    # Without DIR, an earlier swap was killed half-way: .pocket-prev is the live tree.
    _sb_run "set -e; if [ -e '$d' ]; then rm -rf '$d.pocket-prev'; elif [ -d '$d.pocket-prev' ]; then mv '$d.pocket-prev' '$d'; fi; mkdir -p '$d' '$d.pocket-new'" || return 1
  done
  _sb_run "
    set -e
    cd '$dir.pocket-new'
    [ -d .git ] || git init -q .
    git remote remove origin 2>/dev/null || true
    git remote add origin '$repo'
    git fetch -q --depth 1 origin '$ref'
    if [ \"\$(git rev-parse -q --verify HEAD || true)\" != \"\$(git rev-parse 'FETCH_HEAD^{commit}')\" ]; then
      git clean -xfdq
      for d in ${*:2}; do rm -rf \"\$d.pocket-new\"; mkdir -p \"\$d.pocket-new\"; done
    fi
    git checkout -q -f FETCH_HEAD
    printf '%s\n' '$ref' > .pocket-ref"
}

# in_stage CMD DIR... — run CMD in the userland with each DIR.pocket-new mounted at
# DIR. Virtualenvs and Next.js builds record absolute paths, so they have to be
# built under the name they will run from.
in_stage() {
  local cmd="$1" d binds=(); shift
  for d in "$@"; do binds+=(--bind "$(debian_rootfs)${d}.pocket-new:${d}"); done
  proot-distro login debian "${binds[@]}" -- bash -lc "$cmd" </dev/null
}

# build_swap SERVICE DIR [KEEP...] — stop SERVICE and put the finished build in
# place, with a copy of the KEEP entries (data that lives inside the tree). The old
# tree keeps the originals, so going back also undoes a database migration.
build_swap() {
  local svc="$1" dir="$2" keep; shift 2
  stop_and_wait "$svc"
  for keep in "$@"; do
    _sb_run "[ ! -e '$dir/$keep' ] || { rm -rf '$dir.pocket-new/$keep' && cp -a '$dir/$keep' '$dir.pocket-new/$keep'; }" || return 1
  done
  _sb_run "set -e; rm -rf '$dir.pocket-prev'; [ ! -e '$dir' ] || mv '$dir' '$dir.pocket-prev'; mv '$dir.pocket-new' '$dir'"
}

# build_restore SERVICE DIR — undo build_swap.
build_restore() {
  stop_and_wait "$1"
  _sb_run "set -e; [ -d '$2.pocket-prev' ]; rm -rf '$2.pocket-new'; mv '$2' '$2.pocket-new'; mv '$2.pocket-prev' '$2'; rm -rf '$2.pocket-new'"
}

# build_forget DIR... — the previous build is not needed any more.
build_forget() {
  local d
  for d in "$@"; do _sb_run "rm -rf '$d.pocket-prev'" || true; done
}

# unsupervise only sends the signal; wait until nothing uses the files any more.
stop_and_wait() {
  local pid i
  _supervisor_alive "$POCKET_STATE_DIR/$1.pid" "$1" || return 0
  pid="$(cat "$POCKET_STATE_DIR/$1.pid")"
  unsupervise "$1"
  for i in $(seq 1 75); do
    pgrep -g "$pid" >/dev/null 2>&1 || return 0
    [ "$i" -lt 75 ] || kill -KILL "-$pid" 2>/dev/null || true
    sleep 0.2
  done
}
