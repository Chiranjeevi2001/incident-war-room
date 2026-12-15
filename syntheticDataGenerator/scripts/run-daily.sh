#!/bin/bash
# Run from any working directory. Use only an operator-controlled shell env file.
set -euo pipefail
umask 077
component=$(cd "$(dirname "$0")/.." && pwd)
cd "$component"

env_file=${PAYLOOM_ENV_FILE:-.env.local}
if [[ -n ${PAYLOOM_ENV_FILE:-} || -e "$env_file" ]]; then
    set -a
    source "$env_file"
    set +a
fi

interpreter=${PAYLOOM_PYTHON:-"$component/.venv/bin/python"}
log_dir=${PAYLOOM_LOG_DIR:-"$component/var/receipts"}
mkdir -p "$log_dir"
receipt="$log_dir/$(TZ=Asia/Kolkata date +%F).log"

run_daily() {
    local status=0
    printf '%s publish-day started\n' "$(TZ=Asia/Kolkata date '+%FT%T%z')"
    "$interpreter" -m payloom publish-day "$@" || status=$?
    printf '%s publish-day exited %s\n' "$(TZ=Asia/Kolkata date '+%FT%T%z')" "$status"
    return "$status"
}
run_daily "$@" 2>&1 | tee -a "$receipt"
