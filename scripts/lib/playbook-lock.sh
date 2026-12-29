#!/usr/bin/env bash
#
# One playbook at a time on the control node.
#
# The timers and deploy-on-merge can want the same host at the same moment, and
# two runs on one host fail on the dpkg lock (2026-09-25). The lock is held for
# a single playbook, not a whole run, so a deploy never waits for the full
# hourly run.

ANSIBLE_PLAYBOOK_LOCK="${ANSIBLE_PLAYBOOK_LOCK:-/var/lib/ansible-quasarlab/playbook.lock}"
ANSIBLE_PLAYBOOK_LOCK_TIMEOUT="${ANSIBLE_PLAYBOOK_LOCK_TIMEOUT:-1800}"

# with_playbook_lock COMMAND [ARGS...]
# Returns the command's status, or 75 when the lock stayed busy.
with_playbook_lock() {
    local fd rc
    if ! { exec {fd}>>"$ANSIBLE_PLAYBOOK_LOCK"; } 2>/dev/null; then
        # Not fatal: the timers ran without this lock before, and stopping all
        # enforcement over a lock file would be worse than a rare overlap.
        echo "WARNING: cannot open ${ANSIBLE_PLAYBOOK_LOCK}; running without the playbook lock" >&2
        "$@"
        return
    fi
    if ! flock --timeout "$ANSIBLE_PLAYBOOK_LOCK_TIMEOUT" "$fd"; then
        echo "ERROR: another playbook held ${ANSIBLE_PLAYBOOK_LOCK} for ${ANSIBLE_PLAYBOOK_LOCK_TIMEOUT}s" >&2
        exec {fd}>&-
        return 75
    fi
    # Closed for the command: ssh leaves a ControlPersist process behind that
    # would otherwise keep the lock after the playbook ended.
    "$@" {fd}>&-
    rc=$?
    exec {fd}>&-
    return "$rc"
}
