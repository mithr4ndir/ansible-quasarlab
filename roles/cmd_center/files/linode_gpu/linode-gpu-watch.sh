#!/bin/bash
# Start linode_gpu_watch.py with the Linode token held in memory only.
#
# Deliberately not cached_op_read: that keeps a copy of the secret on disk, and
# this token must never be written to a file. The cost is one 1Password read per
# service start. It still goes through the op shim and the kill switch, and the
# unit's RestartSec bounds how often a failing start can retry.
set -uo pipefail

: "${LINODE_GPU_OP_LIB_DIR:?}" "${LINODE_GPU_TOKEN_REF:?}"
TOKEN_FILE="${LINODE_GPU_OP_TOKEN_FILE:-$HOME/.config/op/service-account-token}"

# shellcheck source=/dev/null
source "$LINODE_GPU_OP_LIB_DIR/op-killswitch.sh" || exit 1
# Loaded before the checks below: reading the quota needs it, and is free.
OP_SERVICE_ACCOUNT_TOKEN=$(<"$TOKEN_FILE") || exit 1
export OP_SERVICE_ACCOUNT_TOKEN

if op_killswitch_is_active; then
    echo "1Password kill switch is active, not reading the token" >&2
    exit 1
fi
remaining=$(op_preflight_remaining)
if [[ -z "$remaining" ]] || (( remaining <= OP_PREFLIGHT_MIN_REMAINING )); then
    echo "1Password quota low or unreadable (${remaining:-unknown}), not reading the token" >&2
    exit 1
fi

err=$(mktemp) || exit 1
LINODE_TOKEN=$(op read "$LINODE_GPU_TOKEN_REF" </dev/null 2>"$err")
if [[ -z "$LINODE_TOKEN" ]]; then
    op_killswitch_scan_file "$err"
    rm -f "$err"
    echo "could not read the Linode token from 1Password" >&2
    exit 1
fi
rm -f "$err"
unset OP_SERVICE_ACCOUNT_TOKEN
export LINODE_TOKEN
exec /usr/bin/python3 "$(dirname "${BASH_SOURCE[0]}")/linode_gpu_watch.py"
