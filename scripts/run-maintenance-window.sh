#!/usr/bin/env bash
#
# Run one maintenance window from its timer: ansible-maintenance@<window>.service.
#
#   scripts/run-maintenance-window.sh <window>
#
# Windows are defined in group_vars/all/maintenance_windows.yml and the design
# is docs/maintenance-windows.md. Same guards as run-proxmox.sh: the checkout
# is pinned to origin/main, the 1Password kill switch and quota preflight run
# first, and the result goes to node_exporter for AnsiblePlaybookFailed.
set -uo pipefail

WINDOW="${1:-}"
if [[ ! "$WINDOW" =~ ^[a-z0-9][a-z0-9-]*$ ]]; then
    echo "usage: $0 <window>   (a window name from group_vars/all/maintenance_windows.yml)" >&2
    exit 2
fi
# This script always runs for real. An extra argument is refused, not ignored:
# on 2026-12-24 `run-maintenance-window.sh pve2 --check` ran the window.
if [[ $# -gt 1 ]]; then
    echo "ERROR: only a window name is accepted, not: ${*:2}. Nothing was run." >&2
    echo "For a dry run: ansible-playbook playbooks/maintenance-window.yml -e maintenance_window=${WINDOW} --check" >&2
    exit 2
fi

REPO_DIR="${ANSIBLE_AUTOMATION_REPO_DIR:-/var/lib/ansible-quasarlab/repo}"
LOG_DIR="${ANSIBLE_LOG_DIR:-/var/log/ansible-quasarlab}"
LOGFILE="${LOG_DIR}/maintenance-${WINDOW}-$(date +%Y%m%d-%H%M%S).log"
TEXTFILE_DIR="${ANSIBLE_TEXTFILE_DIR:-/var/lib/node_exporter/textfiles}"
ARA_ENV_FILE="${ARA_ENV_FILE:-/etc/profile.d/ara-ansible-env.sh}"
# One file per window, so a later window never overwrites an earlier failure.
PROM_FILE="${TEXTFILE_DIR}/ansible_maintenance_${WINDOW//-/_}.prom"
PLAYBOOK="maintenance-window.yml"
METRIC_PLAYBOOK="${PLAYBOOK}:${WINDOW}"

mkdir -p "$TEXTFILE_DIR"

# shellcheck source=lib/run-log.sh
source "${REPO_DIR}/scripts/lib/run-log.sh"
prepare_run_log "$LOG_DIR" "$LOGFILE" || { echo "ERROR: cannot create ${LOGFILE}" >&2; exit 1; }

# write_metrics SUCCESS FAILED_HOSTS DURATION [ARA_LINKS]
write_metrics() {
    {
        echo '# HELP ansible_playbook_success Whether the last run of each playbook succeeded (1=success, 0=failure).'
        echo '# TYPE ansible_playbook_success gauge'
        echo "ansible_playbook_success{playbook=\"${METRIC_PLAYBOOK}\",failed_hosts=\"$2\"} $1"
        echo '# HELP ansible_maintenance_window_timestamp_seconds Unix timestamp of the last maintenance window run completion.'
        echo '# TYPE ansible_maintenance_window_timestamp_seconds gauge'
        echo "ansible_maintenance_window_timestamp_seconds{window=\"${WINDOW}\"} $(date +%s)"
        echo '# HELP ansible_maintenance_window_duration_seconds Duration of the last maintenance window run in seconds.'
        echo '# TYPE ansible_maintenance_window_duration_seconds gauge'
        echo "ansible_maintenance_window_duration_seconds{window=\"${WINDOW}\"} $3"
        [[ -n "${4:-}" ]] && printf '%s\n' "$4"
    } > "${PROM_FILE}.tmp"
    mv "${PROM_FILE}.tmp" "$PROM_FILE"
    chmod 644 "$PROM_FILE"
}

# shellcheck source=lib/sync-repo.sh
source "${REPO_DIR}/scripts/lib/sync-repo.sh"
if ! sync_repo_to_remote_ref "$REPO_DIR" main >> "$LOGFILE" 2>&1; then
    echo "FATAL: could not pin ${REPO_DIR} to origin/main; refusing to run." | tee -a "$LOGFILE" >&2
    write_metrics 0 repo-sync 0
    exit 1
fi

# One window at a time, whatever the schedule says. A window still running
# when the next one is due makes the next one fail loudly, not run late.
# shellcheck source=lib/maintenance-window.sh
source "${REPO_DIR}/scripts/lib/maintenance-window.sh"
mkdir -p "$MAINTENANCE_STATE_DIR"
exec 9> "$MAINTENANCE_LOCK"
if ! flock --nonblock 9; then
    echo "FATAL: another maintenance window is still running; ${WINDOW} did not start." | tee -a "$LOGFILE" >&2
    write_metrics 0 window-overlap 0
    exit 1
fi
: > "$MAINTENANCE_ACTIVE_HOSTS"
trap 'rm -f "$MAINTENANCE_ACTIVE_HOSTS"' EXIT

# shellcheck source=lib/op-killswitch.sh
source "${REPO_DIR}/scripts/lib/op-killswitch.sh"
# shellcheck source=lib/op-secret-cache.sh
source "${REPO_DIR}/scripts/lib/op-secret-cache.sh"
# shellcheck source=lib/proxmox-vault.sh
source "${REPO_DIR}/scripts/lib/proxmox-vault.sh"
# shellcheck source=lib/ara-run-links.sh
source "${REPO_DIR}/scripts/lib/ara-run-links.sh"
op_killswitch_check_or_exit
op_preflight_check_or_exit

# For vault-pass.sh. This window reads no op-cached secret of its own.
export OP_SERVICE_ACCOUNT_TOKEN="${OP_SERVICE_ACCOUNT_TOKEN:-$(cat ~/.config/op/service-account-token 2>/dev/null || true)}"
if ! load_proxmox_token_from_vault; then
    echo "ERROR: failed to decrypt Proxmox API token from ansible-vault." | tee -a "$LOGFILE" >&2
    write_metrics 0 vault 0
    exit 1
fi

if [[ -f "$ARA_ENV_FILE" ]]; then
    # shellcheck source=/dev/null
    source "$ARA_ENV_FILE"
fi
ara_tag_run "maintenance-${WINDOW}"

cd "$REPO_DIR" || exit 1
# shellcheck source=resolve-inventory.sh
source "${REPO_DIR}/scripts/resolve-inventory.sh"

# Named in every silence comment, so a silence leads back to this log.
export MAINTENANCE_RUN_ID
MAINTENANCE_RUN_ID="${WINDOW}-$(date -u +%Y%m%dT%H%M%SZ)"
export MAINTENANCE_STATE_DIR

start_time=$(date +%s)
tmpfile=$(mktemp)
echo "=== Running ${PLAYBOOK} for window ${WINDOW}, run ${MAINTENANCE_RUN_ID} ===" >> "$LOGFILE"
# shellcheck disable=SC2086  # INVENTORY_ARGS is a word list by design
ansible-playbook "playbooks/${PLAYBOOK}" $INVENTORY_ARGS --diff \
    -e "maintenance_window=${WINDOW}" -e "maintenance_state_dir=${MAINTENANCE_STATE_DIR}" > "$tmpfile" 2>&1
rc=$?
cat "$tmpfile" >> "$LOGFILE"
op_killswitch_scan_playbook_output "$tmpfile" || true

failed_hosts="none"
if [[ $rc -ne 0 ]]; then
    failed_hosts=$(grep -E '(failed=[1-9]|unreachable=[1-9])' "$tmpfile" | awk '{print $1}' | sort -u | paste -sd ',' -)
    failed_hosts="${failed_hosts:-unknown}"
fi
rm -f "$tmpfile"

duration=$(( $(date +%s) - start_time ))

# ARA knows the playbook by its file name. The alert and the dashboards look the
# link up by the playbook label of ansible_playbook_success, which also names
# the window. Empty on any failure, and looked up before the metrics are written.
ara_links=$(ara_run_link_metrics "$PLAYBOOK" 2>> "$LOGFILE")
ara_links="${ara_links//playbook=\"${PLAYBOOK}\"/playbook=\"${METRIC_PLAYBOOK}\"}"

write_metrics "$(( rc == 0 ? 1 : 0 ))" "$failed_hosts" "$duration" "$ara_links"

# Keep the last 20 logs per window.
ls -t "$LOG_DIR"/maintenance-"${WINDOW}"-*.log 2>/dev/null | tail -n +21 | xargs -r rm --

exit "$rc"
