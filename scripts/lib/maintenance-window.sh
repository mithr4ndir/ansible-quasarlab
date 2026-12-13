#!/usr/bin/env bash
#
# Shared state between run-maintenance-window.sh and the other timer runners.
#
# A maintenance window holds an exclusive flock on MAINTENANCE_LOCK for its
# whole run and lists the hosts it is working on, guests of a Proxmox host
# included, in MAINTENANCE_ACTIVE_HOSTS. run-proxmox.sh and run-security.sh
# leave those hosts out, so a host that is rebooting does not fail their runs
# and they never reconfigure a host halfway through its window.
#
# The host list only counts while the lock is held. A window that died leaves
# the file behind, and a lock nobody holds makes it stale, so it is ignored.

MAINTENANCE_STATE_DIR="${MAINTENANCE_STATE_DIR:-/var/lib/ansible-quasarlab/maintenance}"
MAINTENANCE_LOCK="${MAINTENANCE_STATE_DIR}/window.lock"
MAINTENANCE_ACTIVE_HOSTS="${MAINTENANCE_STATE_DIR}/active-hosts"

# maintenance_window_active: exit 0 when a window holds the lock right now.
maintenance_window_active() {
    [[ -e "$MAINTENANCE_LOCK" ]] || return 1
    # Holding the lock ourselves would succeed; failing to get it means a
    # window has it.
    ! flock --nonblock --shared "$MAINTENANCE_LOCK" true 2>/dev/null
}

# maintenance_limit_args: print an ansible-playbook --limit argument that
# leaves out the active window's hosts, or nothing when no window is active.
# Hosts are inventory names, one per line; anything else is dropped.
maintenance_limit_args() {
    maintenance_window_active || return 0
    [[ -r "$MAINTENANCE_ACTIVE_HOSTS" ]] || return 0
    local host pattern="all"
    while IFS= read -r host; do
        [[ "$host" =~ ^[A-Za-z0-9][A-Za-z0-9._-]*$ ]] || continue
        pattern+=":!${host}"
    done < "$MAINTENANCE_ACTIVE_HOSTS"
    [[ "$pattern" == "all" ]] && return 0
    printf -- '--limit=%s\n' "$pattern"
}
