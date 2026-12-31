#!/usr/bin/env bash
set -uo pipefail

# Automation checkout, NOT the operator working tree. Force-synced to
# origin/main below so scheduled runs only ever apply merged code.
REPO_DIR="${ANSIBLE_AUTOMATION_REPO_DIR:-/var/lib/ansible-quasarlab/repo}"
LOG_DIR="${ANSIBLE_LOG_DIR:-/var/log/ansible-quasarlab}"
LOGFILE="${LOG_DIR}/ansible-$(date +%Y%m%d-%H%M%S).log"
TEXTFILE_DIR="${ANSIBLE_TEXTFILE_DIR:-/var/lib/node_exporter/textfiles}"
ARA_ENV_FILE="${ARA_ENV_FILE:-/etc/profile.d/ara-ansible-env.sh}"
PROM_FILE="${TEXTFILE_DIR}/ansible_run.prom"

mkdir -p "$TEXTFILE_DIR"

# shellcheck source=lib/run-log.sh
source "${REPO_DIR}/scripts/lib/run-log.sh"
prepare_run_log "$LOG_DIR" "$LOGFILE" || { echo "ERROR: cannot create ${LOGFILE}" >&2; exit 1; }

# shellcheck source=lib/sync-repo.sh
source "${REPO_DIR}/scripts/lib/sync-repo.sh"

# Publish a repo-sync failure and bail out. A failed sync must never fall
# through to running playbooks: whatever is on disk is untrusted at that point.
# Written before exiting so the alert says why, instead of waiting for the
# run-staleness alert an hour later.
write_sync_failure_metric() {
    {
        echo '# HELP ansible_run_repo_sync_success Whether the automation checkout synced to its pinned ref (1=success, 0=failure).'
        echo '# TYPE ansible_run_repo_sync_success gauge'
        echo "ansible_run_repo_sync_success{repo=\"$1\"} 0"
    } > "${PROM_FILE}.tmp"
    mv "${PROM_FILE}.tmp" "$PROM_FILE"
    chmod 644 "$PROM_FILE"
}

# Pin the automation checkout to its remote ref. This replaces an older
# `git pull --ff-only` whose return code was never checked: run from a working
# tree parked on a feature branch, the fast-forward failed and the run applied
# the unmerged branch to the whole fleet.
if ! sync_repo_to_remote_ref "$REPO_DIR" main >> "$LOGFILE" 2>&1; then
    echo "FATAL: could not pin ${REPO_DIR} to origin/main; refusing to run." | tee -a "$LOGFILE" >&2
    write_sync_failure_metric ansible-quasarlab
    exit 1
fi

# shellcheck source=lib/op-killswitch.sh
source "${REPO_DIR}/scripts/lib/op-killswitch.sh"
# shellcheck source=lib/op-secret-cache.sh
source "${REPO_DIR}/scripts/lib/op-secret-cache.sh"
# shellcheck source=lib/proxmox-vault.sh
source "${REPO_DIR}/scripts/lib/proxmox-vault.sh"
# shellcheck source=lib/playbook-lock.sh
source "${REPO_DIR}/scripts/lib/playbook-lock.sh"
# shellcheck source=lib/ara-run-links.sh
source "${REPO_DIR}/scripts/lib/ara-run-links.sh"
# If 1P is currently rate-limited (known via the shared lock file),
# skip this run entirely so we do not keep the rolling window pinned.
# Note: the Proxmox token is now in ansible-vault, so the inventory
# plugin no longer needs op. We still honor the kill switch for the
# remaining op-cached secrets (Authentik, Grafana, Claude Bridge).
op_killswitch_check_or_exit
# Proactive check: refuse to start when the account quota is already spent,
# rather than waiting to be told "Too many requests" and pinning the window.
op_preflight_check_or_exit

# Source 1Password service account token for the remaining op-cached
# secrets (and for vault-pass.sh's own op read of the vault password).
export OP_SERVICE_ACCOUNT_TOKEN="${OP_SERVICE_ACCOUNT_TOKEN:-$(cat ~/.config/op/service-account-token 2>/dev/null || true)}"

# Decrypt the Proxmox API token from ansible-vault and export
# PROXMOX_TOKEN_SECRET. This MUST happen before resolve-inventory.sh
# and before any ansible-playbook invocation that resolves the
# dynamic Proxmox inventory, since the plugin loads in subprocess
# scope and reads the env var at fork time. Closes issue #124.
if ! load_proxmox_token_from_vault; then
    echo "ERROR: failed to decrypt Proxmox API token from ansible-vault." >&2
    echo "       See docs/vault.md for recovery steps." >&2
    exit 1
fi

# Pre-populate the remaining op-cached secrets the downstream
# playbooks need. Each cached_op_read call returns the cache value if
# it is fresh (TTL default 12h), otherwise calls `op` once and
# updates the cache. The Proxmox token is intentionally NOT in this
# list anymore (it is in ansible-vault, see above).
load_cached_secrets <<'SECRETS'
AUTHENTIK_PG_PASSWORD               authentik_pg_password                  op://Infrastructure/Authentik/PostgreSQL Password
AUTHENTIK_SECRET_KEY                authentik_secret_key                   op://Infrastructure/Authentik/Secret Key
AUTHENTIK_ADMIN_BOOTSTRAP_TOKEN     authentik_admin_bootstrap_token        op://Infrastructure/Authentik/Admin Bootstrap Token
AUTHENTIK_ADMIN_EMAIL               authentik_admin_email                  op://Infrastructure/Authentik/Admin Email
AUTHENTIK_GRAFANA_OIDC_SECRET       authentik_grafana_oidc_secret          op://Infrastructure/Grafana SSO client/password
GRAFANA_PG_PASSWORD                 grafana_pg_password                    op://Infrastructure/PostgreSQL Grafana DB/password
CLAUDE_BRIDGE_APP_PG_PASSWORD       claude_bridge_app_pg_password          op://Infrastructure/PostgreSQL Claude Bridge App/password
CLAUDE_BRIDGE_MIGRATE_PG_PASSWORD   claude_bridge_migrate_pg_password      op://Infrastructure/PostgreSQL Claude Bridge Migrate/password
SECRETS

# Source ARA callback plugin environment (records runs to ARA database)
if [[ -f "$ARA_ENV_FILE" ]]; then
    # shellcheck source=/dev/null
    source "$ARA_ENV_FILE"
fi

# Tag every playbook of this run with one ARA label so the alerts can link to
# this run's report and not to whichever run of the same playbook happens to be
# newest. Must come before the first ansible-playbook. See lib/ara-run-links.sh.
ara_tag_run proxmox

cd "$REPO_DIR" || exit 1

# Resolve inventory with fallback to cache
source "${REPO_DIR}/scripts/resolve-inventory.sh"

# Leave out the hosts of a maintenance window that is running now. Read once,
# so every playbook of this run sees the same set. See lib/maintenance-window.sh.
# shellcheck source=lib/maintenance-window.sh
source "${REPO_DIR}/scripts/lib/maintenance-window.sh"
MAINTENANCE_LIMIT="$(maintenance_limit_args)"
[[ -n "$MAINTENANCE_LIMIT" ]] && echo "Maintenance window active, running with ${MAINTENANCE_LIMIT}" >> "$LOGFILE"

start_time=$(date +%s)
exit_code=0
declare -A playbook_results
declare -A playbook_failed_hosts
declare -A playbook_changed_hosts
declare -A playbook_total_changed

# Run playbooks (don't exit on failure — we still need to rotate logs and write metrics)
# ANSIBLE_RUN_PLAYBOOKS narrows the run to the playbooks a merge affects. Set by
# roles/deploy_on_merge, never by the timers.
for playbook in ${ANSIBLE_RUN_PLAYBOOKS:-proxmox.yml vm_baseline.yml monitoring.yml jellyfin.yml authentik.yml lb_setup.yml deploy-ha.yml scanner.yml decoy.yml}; do
    echo "=== Running ${playbook} ===" >> "$LOGFILE"
    tmpfile=$(mktemp)
    # shellcheck disable=SC2086  # INVENTORY_ARGS is a word list by design
    with_playbook_lock ansible-playbook "playbooks/${playbook}" $INVENTORY_ARGS ${MAINTENANCE_LIMIT:+"$MAINTENANCE_LIMIT"} --diff > "$tmpfile" 2>&1
    rc=$?
    cat "$tmpfile" >> "$LOGFILE"
    playbook_results["${playbook}"]=$rc
    # A run whose op call hit the rate limit trips the kill switch for
    # everything after it. Only the op error line counts, not the phrase
    # anywhere in the output: --diff text once tripped it (issue #160).
    op_killswitch_scan_playbook_output "$tmpfile" || true

    # Parse PLAY RECAP for failed/unreachable hosts
    failed_hosts=""
    if [[ $rc -ne 0 ]]; then
        failed_hosts=$(grep -E '(failed=[1-9]|unreachable=[1-9])' "$tmpfile" \
            | awk '{print $1}' \
            | sort -u \
            | paste -sd ',' -)
    fi
    playbook_failed_hosts["${playbook}"]="${failed_hosts:-unknown}"

    # Parse PLAY RECAP for changed hosts
    changed_hosts=$(grep -E 'changed=[1-9]' "$tmpfile" \
        | awk '{print $1}' \
        | sort -u \
        | paste -sd ',' -)
    total_changed=$(grep -E 'changed=[0-9]+' "$tmpfile" \
        | grep -oP 'changed=\K[0-9]+' \
        | awk '{sum+=$1} END {print sum+0}')
    playbook_changed_hosts["${playbook}"]="${changed_hosts:-none}"
    playbook_total_changed["${playbook}"]="${total_changed:-0}"

    rm -f "$tmpfile"

    if [[ $rc -ne 0 ]]; then
        exit_code=$rc
    fi
done

end_time=$(date +%s)
duration=$(( end_time - start_time ))

# Look the ARA reports up before the metrics block below, so a slow or dead ARA
# can never interrupt the write. Empty on any failure.
ara_links=$(ara_run_link_metrics "${!playbook_results[@]}" 2>> "$LOGFILE")

# Write Prometheus metrics
if [[ $exit_code -eq 0 ]]; then
    success=1
else
    success=0
fi

{
cat <<METRICS
# HELP ansible_run_success Whether the last ansible timer run succeeded (1=success, 0=failure).
# TYPE ansible_run_success gauge
ansible_run_success ${success}
# HELP ansible_run_timestamp_seconds Unix timestamp of the last ansible timer run completion.
# TYPE ansible_run_timestamp_seconds gauge
ansible_run_timestamp_seconds ${end_time}
# HELP ansible_run_duration_seconds Duration of the last ansible timer run in seconds.
# TYPE ansible_run_duration_seconds gauge
ansible_run_duration_seconds ${duration}
# HELP ansible_run_repo_sync_success Whether the automation checkout synced to its pinned ref (1=success, 0=failure).
# TYPE ansible_run_repo_sync_success gauge
ansible_run_repo_sync_success{repo="ansible-quasarlab"} 1
# HELP ansible_playbook_success Whether the last run of each playbook succeeded (1=success, 0=failure).
# TYPE ansible_playbook_success gauge
METRICS

for playbook in "${!playbook_results[@]}"; do
    rc=${playbook_results[$playbook]}
    if [[ $rc -eq 0 ]]; then
        pb_success=1
        hosts="none"
    else
        pb_success=0
        hosts=${playbook_failed_hosts[$playbook]}
    fi
    echo "ansible_playbook_success{playbook=\"${playbook}\",failed_hosts=\"${hosts}\"} ${pb_success}"
done

cat <<'CHANGED_METRICS'
# HELP ansible_playbook_changed_tasks Total changed tasks in the last run of each playbook.
# TYPE ansible_playbook_changed_tasks gauge
CHANGED_METRICS

for playbook in "${!playbook_total_changed[@]}"; do
    hosts=${playbook_changed_hosts[$playbook]}
    total=${playbook_total_changed[$playbook]}
    echo "ansible_playbook_changed_tasks{playbook=\"${playbook}\",changed_hosts=\"${hosts}\"} ${total}"
done

# ARA links, in the same atomic write as everything above. Absent when the
# lookup failed, which the alerts handle by linking to the ARA index instead.
[[ -n "$ara_links" ]] && printf '%s\n' "$ara_links"
} > "${PROM_FILE}.tmp"

mv "${PROM_FILE}.tmp" "$PROM_FILE"
chmod 644 "$PROM_FILE"

# Keep only last 50 log files
ls -t "$LOG_DIR"/ansible-*.log 2>/dev/null | tail -n +51 | xargs -r rm --

exit $exit_code
