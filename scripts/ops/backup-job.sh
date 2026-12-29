#!/usr/bin/env bash
#
# ops/backup-job.sh — what the panel's page Backups starts: one or more of the backup scripts,
# one after the other, with a state and a log that the page shows while they run.
#
#   bash scripts/ops/backup-job.sh [--job=ID] STEP...
#
#   chat          ops/backup-db.sh
#   apps          ops/backup-apps.sh: every app, then the settings and keys
#   app:NAME      only this app
#   settings      ops/backup-settings.sh
#   system        ops/backup-all.sh
#   prove         ops/verify-backup.sh: the newest of each. prove:NAME: only this one,
#                 prove:apps/FILE or prove:db/FILE: this archive in BACKUP_DIR
#   offsite       ops/offsite-push.sh
#
# A step that fails does not stop the next ones, but the job then ends with an error. One job
# at a time, and none while a panic is active. The backup scripts have their own lock as well,
# for backups that somebody starts in Termux or that the daemon makes.
#
# State:  ${POCKET_STATE_DIR}/backup-job.json, log: ${POCKET_LOG_DIR}/backup-job.log (the last job only)

set -uo pipefail
. "$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)/lib/common.sh"
. "${POCKET_ROOT}/scripts/lib/backup.sh"

load_env
require_var DATA_DIR "folder on your large volume / SD card"

OPS="${POCKET_ROOT}/scripts/ops"
STATEFILE="${POCKET_STATE_DIR}/backup-job.json"
LOG="${POCKET_LOG_DIR}/backup-job.log"
job="$(date -u +%Y%m%dT%H%M%SZ)" steps=()
for arg in "$@"; do
  case "$arg" in
    --job=*) job="${arg#--job=}"; [[ "$job" =~ ^[A-Za-z0-9-]{1,40}$ ]] || die "not a job id" ;;
    chat|apps|settings|system|prove|prove:chat|prove:settings|offsite) steps+=("$arg") ;;
    prove:*/*) [[ "${arg#prove:}" =~ ^(db|apps)/[A-Za-z0-9._+:-]+\.tar\.zst(\.age)?$ ]] && [ -f "${BACKUP_DIR}/${arg#prove:}" ] || die "no such archive"; steps+=("$arg") ;;
    app:*|prove:*) is_data_app "${arg#*:}" || die "unknown app '${arg#*:}'"; steps+=("$arg") ;;
    *) die "unknown step: $arg" ;;
  esac
done
[ "${#steps[@]}" -gt 0 ] || die "nothing to do: name at least one step"
[ -z "$(panic_mode)" ] || die "a $(panic_mode) panic is active, so no backup was started"

rc=0; take_lock .backup-job || rc=$?
[ "$rc" -ne 2 ] || die "nothing was started: ${STATE_UNWRITABLE}"
[ "$rc" -eq 0 ] || die "another job of the page Backups is running"
started="$(date -u +%FT%TZ)" current="" results=()

# state STATE [ENDED] — only words from the lists above go in, so nothing has to be escaped.
state() {
  local i list=""
  for i in "${!steps[@]}"; do list+="${list:+,}{\"step\":\"${steps[$i]}\",\"rc\":${results[$i]:-null}}"; done
  printf '{"job":"%s","pid":%s,"state":"%s","step":"%s","started":"%s","ended":"%s","steps":[%s]}\n' \
    "$job" "$$" "$1" "$current" "$started" "${2:-}" "$list" > "${STATEFILE}.tmp" && mv -f "${STATEFILE}.tmp" "${STATEFILE}"
}
cut_off() { state stopped "$(date -u +%FT%TZ)"; exit 130; }
trap 'drop_lock .backup-job' EXIT
trap cut_off INT TERM HUP
mkdir -p "${POCKET_LOG_DIR}"
: > "${LOG}"

run() {
  case "$1" in
    chat)     bash "${OPS}/backup-db.sh" ;;
    apps)     bash "${OPS}/backup-apps.sh" ;;
    app:*)    bash "${OPS}/backup-apps.sh" "${1#app:}" ;;
    settings) bash "${OPS}/backup-settings.sh" ;;
    system)   bash "${OPS}/backup-all.sh" ;;
    prove)    bash "${OPS}/verify-backup.sh" ;;
    prove:*/*) bash "${OPS}/verify-backup.sh" "--archive=${BACKUP_DIR}/${1#prove:}" ;;
    prove:*)  bash "${OPS}/verify-backup.sh" "${1#prove:}" ;;
    offsite)  bash "${OPS}/offsite-push.sh" ;;
  esac
}

bad=0
for i in "${!steps[@]}"; do
  current="${steps[$i]}"
  # Otherwise the page would go on showing how the job before this one ended.
  if ! state running && [ "$i" -eq 0 ]; then die "nothing was started: ${STATEFILE} can't be written. Is the card full?"; fi
  if [ -n "$(panic_mode)" ]; then
    warn "a panic began, so this step was left out: ${current}" 2>>"${LOG}"
    results[$i]=1 bad=1
    continue
  fi
  say "step ${current}" 2>>"${LOG}"
  rc=0; run "${current}" >>"${LOG}" 2>&1 </dev/null || rc=$?
  results[$i]="$rc"
  [ "$rc" -eq 0 ] || bad=1
done
current=""
if [ "$bad" -eq 0 ]; then state "done" "$(date -u +%FT%TZ)"; else state failed "$(date -u +%FT%TZ)"; fi || { warn "the end of the job could not be written into ${STATEFILE}. Is the card full?"; bad=1; }
say "backup job ${job} (${steps[*]}): $([ "$bad" -eq 0 ] && echo done || echo failed), see ${LOG}"
exit "$bad"
