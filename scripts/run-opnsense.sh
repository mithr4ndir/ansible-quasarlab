#!/usr/bin/env bash
#
# Operator-run wrapper for playbooks/opnsense.yml. Not on a timer, and it
# must never be: a bad firewall push can cut the lab off, so a human starts
# every run and watches it. Runbook: docs/upgrades/opnsense-migration.md
#
# Usage:
#   scripts/run-opnsense.sh [ansible-playbook args...]
#
#   Arguments are passed through to ansible-playbook, e.g. --check, --diff,
#   --tags opnsense_dns, -e opnsense_api_host=192.168.50.1 for the staging VM.
#   -i/--inventory is refused: the inventory is always inventory.opnsense.ini,
#   which holds the router and nothing else.
#
# Secrets, all through cached_op_read (one 1Password read per slug per 48 h):
#   OPNSENSE_API_KEY         op://Infrastructure/OPNsense API/key
#   OPNSENSE_API_SECRET      op://Infrastructure/OPNsense API/secret
#   OPNSENSE_WG_PRIVATE_KEY  op://Infrastructure/OPNsense WireGuard/private_key
#   OPNSENSE_OVPN_SERVER_KEY_B64  op://Infrastructure/OPNsense OpenVPN/server_key_b64
#   OPNSENSE_OVPN_TLS_KEY_B64     op://Infrastructure/OPNsense OpenVPN/tls_key_b64
#
# Exit status: the ansible-playbook exit code; 0 when the kill switch or the
# quota pre-flight skipped the run (both say so on stderr); 1 on a setup
# failure; 2 on bad arguments.
set -uo pipefail

REPO_DIR="${ANSIBLE_AUTOMATION_REPO_DIR:-/var/lib/ansible-quasarlab/repo}"
LOG_DIR="${ANSIBLE_LOG_DIR:-/var/log/ansible-quasarlab}"
LOGFILE="${LOG_DIR}/opnsense-$(date +%Y%m%d-%H%M%S).log"
ARA_ENV_FILE="${ARA_ENV_FILE:-/etc/profile.d/ara-ansible-env.sh}"
PLAYBOOK="opnsense.yml"
INVENTORY="inventory.opnsense.ini"

passthrough=()
for arg in "$@"; do
    case "$arg" in
        -i|--inventory|--inventory-file|-i*|--inventory=*|--inventory-file=*)
            echo "ERROR: $arg is not allowed; the inventory is ${INVENTORY}." >&2
            exit 2
            ;;
        -h|--help)
            sed -n '/^# Usage:/,/^# Secrets/{/^# Secrets/d;s/^# \{0,1\}//;p;}' "$0" >&2
            exit 2
            ;;
        *)
            passthrough+=("$arg")
            ;;
    esac
done

if [[ $EUID -eq 0 ]]; then
    echo "ERROR: run as the ansible user, not root." >&2
    exit 2
fi

# shellcheck source=lib/run-log.sh
source "${REPO_DIR}/scripts/lib/run-log.sh"
prepare_run_log "$LOG_DIR" "$LOGFILE" || { echo "ERROR: cannot create ${LOGFILE}" >&2; exit 1; }

# Merged code only, same as the timers.
# shellcheck source=lib/sync-repo.sh
source "${REPO_DIR}/scripts/lib/sync-repo.sh"
if ! sync_repo_to_remote_ref "$REPO_DIR" main >> "$LOGFILE" 2>&1; then
    echo "FATAL: could not pin ${REPO_DIR} to origin/main; refusing to run." | tee -a "$LOGFILE" >&2
    exit 1
fi

# shellcheck source=lib/op-killswitch.sh
source "${REPO_DIR}/scripts/lib/op-killswitch.sh"
# shellcheck source=lib/op-secret-cache.sh
source "${REPO_DIR}/scripts/lib/op-secret-cache.sh"
export OP_SERVICE_ACCOUNT_TOKEN="${OP_SERVICE_ACCOUNT_TOKEN:-$(cat ~/.config/op/service-account-token 2>/dev/null || true)}"

if op_killswitch_is_active; then
    echo "1Password kill switch is active (${OP_KILLSWITCH_LOCK}); not running ${PLAYBOOK}." | tee -a "$LOGFILE" >&2
    exit 0
fi
op_preflight_check_or_exit

load_cached_secrets <<'SECRETS'
OPNSENSE_API_KEY          opnsense_api_key          op://Infrastructure/OPNsense API/key
OPNSENSE_API_SECRET       opnsense_api_secret       op://Infrastructure/OPNsense API/secret
OPNSENSE_WG_PRIVATE_KEY   opnsense_wg_private_key   op://Infrastructure/OPNsense WireGuard/private_key
OPNSENSE_OVPN_SERVER_KEY_B64 opnsense_ovpn_server_key_b64 op://Infrastructure/OPNsense OpenVPN/server_key_b64
OPNSENSE_OVPN_TLS_KEY_B64    opnsense_ovpn_tls_key_b64    op://Infrastructure/OPNsense OpenVPN/tls_key_b64
SECRETS

if [[ -f "$ARA_ENV_FILE" ]]; then
    # shellcheck source=/dev/null
    source "$ARA_ENV_FILE"
fi

cd "$REPO_DIR" || exit 1

echo "=== Running ${PLAYBOOK} ${passthrough[*]} ===" | tee -a "$LOGFILE"
tmpfile=$(mktemp)
ansible-playbook "playbooks/${PLAYBOOK}" -i "$INVENTORY" "${passthrough[@]}" 2>&1 | tee "$tmpfile"
rc=${PIPESTATUS[0]}
cat "$tmpfile" >> "$LOGFILE"
op_killswitch_scan_playbook_output "$tmpfile" || true
rm -f "$tmpfile"
exit "$rc"
