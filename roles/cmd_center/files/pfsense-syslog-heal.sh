#!/bin/bash
# Restart pfSense's syslogd when Loki says pfSense has gone silent.
#
# Managed by Ansible (roles/cmd_center/tasks/pfsense_syslog_heal.yml). Local
# edits are overwritten.
#
# WHY
# pfSense forwards syslog over UDP to the Vector aggregator (192.168.1.232).
# When the aggregator has no endpoint (k8s down, nightly reboot), the kernel
# answers with ICMP port unreachable and FreeBSD syslogd gets ECONNREFUSED on
# sendto(). Its F_FORW error branch then sets f_type = F_UNUSED: the remote
# target is dropped for the life of the process, and syslogd keeps running.
# Nothing retries. The pfSense Service Watchdog package restarts syslogd only
# if the PROCESS stops, so it covers a crash (2026-12-14 01:01Z) but not this
# silent drop (2026-11-14 to 2026-12-13). This check covers the drop.
#
# WHAT
# 1. Ask Alertmanager for an active, unsilenced, uninhibited LogSourceSilent
#    alert with log_source="pfsense" (k8s-argocd loki log-source rules: no
#    line from host="core.home.arpa" for 30m, held for 30m). None: exit 0.
# 2. Skip if this script restarted syslogd less than COOLDOWN_SECS ago, so an
#    aggregator that is still down does not get a restart every run.
# 3. Look up syslogd's service id and restart it through the pfSense REST API
#    (status/service, action restart). A restart rereads /etc/syslog.conf and
#    re-adds the remote target.
#
# A silence on the alert stops this check too: that is the off switch.
#
# SECURITY
# - The API key comes from cached_op_read only (slug pfsense_api_key, the same
#   entry the pfSense version reader uses). OP_SERVICE_ACCOUNT_TOKEN is unset,
#   so cached_op_read can never call op: this costs no 1Password quota.
# - The key is read only when a restart is due, written to a mode 0600 temp
#   file that curl reads as a header file, never put on a command line (every
#   command on the command center is mirrored to Discord) and never logged.
#   xtrace stays off.
# - TLS to pfSense is verified against the pinned webConfigurator certificate,
#   reached by the name in its only SAN, never switched off with -k.
# - At most two API requests per restart, and at most one restart per
#   cooldown: sshguard on pfSense counts failed API logins as an attack.
# - Alertmanager is read without credentials; its answer only decides whether
#   to act and is never interpolated into a command.
set -uo pipefail
umask 077

TAG=pfsense-syslog-heal
AM_URL="${PSH_ALERTMANAGER_URL:?PSH_ALERTMANAGER_URL is not set}"
OP_CACHE_LIB="${PSH_OP_CACHE_LIB:?PSH_OP_CACHE_LIB is not set}"
CA_FILE="${PSH_PFSENSE_CA:?PSH_PFSENSE_CA is not set}"
API_NAME="${PSH_PFSENSE_API_NAME:?PSH_PFSENSE_API_NAME is not set}"
API_ADDRESS="${PSH_PFSENSE_API_ADDRESS:?PSH_PFSENSE_API_ADDRESS is not set}"
STATE_DIR="${PSH_STATE_DIR:?PSH_STATE_DIR is not set}"
COOLDOWN_SECS="${PSH_COOLDOWN_SECS:-1800}"
LOG_SOURCE="${PSH_LOG_SOURCE:-pfsense}"
SECRET_SLUG="pfsense_api_key"
SECRET_OP_PATH="op://Infrastructure/pfSense API/password"
API_BASE="https://${API_NAME}/api/v2"

unset OP_SERVICE_ACCOUNT_TOKEN

log() { logger -t "$TAG" -- "$*"; }

# Allowlist the values that reach a URL or arithmetic.
[[ "$COOLDOWN_SECS" =~ ^[0-9]{1,6}$ ]] || { log "PSH_COOLDOWN_SECS must be an integer"; exit 2; }
[[ "$LOG_SOURCE" =~ ^[a-z0-9_-]{1,32}$ ]] || { log "PSH_LOG_SOURCE has unexpected characters"; exit 2; }
[[ "$AM_URL" =~ ^https?://[A-Za-z0-9.:-]+$ ]] || { log "PSH_ALERTMANAGER_URL must be scheme://host[:port]"; exit 2; }

# --- 1. Is pfSense silent according to Alertmanager? -------------------------
if ! alerts=$(curl --silent --show-error --fail --max-time 15 --get \
        --header 'Accept: application/json' \
        --data-urlencode 'active=true' \
        --data-urlencode 'silenced=false' \
        --data-urlencode 'inhibited=false' \
        --data-urlencode 'filter=alertname="LogSourceSilent"' \
        --data-urlencode "filter=log_source=\"${LOG_SOURCE}\"" \
        "${AM_URL}/api/v2/alerts"); then
    log "Alertmanager query failed; cannot tell whether pfSense is silent"
    exit 1
fi

if ! firing=$(printf '%s' "$alerts" | python3 -c '
import json, sys
alerts = json.load(sys.stdin)
if not isinstance(alerts, list):
    raise SystemExit(1)
print(sum(1 for a in alerts
          if isinstance(a, dict)
          and (a.get("status") or {}).get("state") == "active"
          and (a.get("labels") or {}).get("alertname") == "LogSourceSilent"
          and (a.get("labels") or {}).get("log_source") == sys.argv[1]))
' "$LOG_SOURCE"); then
    log "Alertmanager answer was not an alert list"
    exit 1
fi

if [[ "$firing" == "0" ]]; then
    exit 0
fi

# --- 2. Cooldown ---------------------------------------------------------------
mkdir -p "$STATE_DIR"
stamp="$STATE_DIR/last-restart"
now=$(date +%s)
if [[ -f "$stamp" ]]; then
    last=$(<"$stamp")
    if [[ "$last" =~ ^[0-9]+$ ]] && (( now - last < COOLDOWN_SECS )); then
        log "LogSourceSilent firing for ${LOG_SOURCE}; restarted $(( now - last ))s ago, waiting for the ${COOLDOWN_SECS}s cooldown"
        exit 0
    fi
fi

# --- 3. Restart syslogd through the pfSense API --------------------------------
# shellcheck source=/dev/null
if ! source "$OP_CACHE_LIB" || ! key=$(cached_op_read "$SECRET_SLUG" "$SECRET_OP_PATH") || [[ -z "$key" ]]; then
    log "LogSourceSilent firing for ${LOG_SOURCE}, but the pfSense API key is unavailable from the secret cache (slug ${SECRET_SLUG})"
    exit 1
fi
header_file=$(mktemp)
trap 'rm -f "$header_file"' EXIT
printf 'X-API-Key: %s\n' "$key" > "$header_file"
unset key

pf_curl() {
    curl --silent --show-error --fail --max-time 60 \
        --cacert "$CA_FILE" \
        --resolve "${API_NAME}:443:${API_ADDRESS}" \
        --header @"$header_file" \
        --header 'Accept: application/json' \
        "$@"
}

# Record the attempt before making it, so a failing API is not retried every
# run (sshguard) and the cooldown holds either way.
printf '%s' "$now" > "$stamp"

if ! services=$(pf_curl "${API_BASE}/status/services"); then
    log "pfSense API: listing services failed"
    exit 1
fi
if ! svc_id=$(printf '%s' "$services" | python3 -c '
import json, sys
data = json.load(sys.stdin).get("data") or []
ids = [s.get("id") for s in data if isinstance(s, dict) and s.get("name") == "syslogd"]
if len(ids) != 1 or not isinstance(ids[0], int) or isinstance(ids[0], bool):
    raise SystemExit(1)
print(ids[0])
'); then
    log "pfSense API: syslogd not found exactly once in status/services"
    exit 1
fi

if ! result=$(pf_curl --request POST --header 'Content-Type: application/json' \
        --data "{\"id\":${svc_id},\"action\":\"restart\"}" \
        "${API_BASE}/status/service"); then
    log "pfSense API: restarting syslogd failed"
    exit 1
fi
if ! printf '%s' "$result" | python3 -c '
import json, sys
d = json.load(sys.stdin).get("data") or {}
raise SystemExit(0 if d.get("name") == "syslogd" and d.get("status") is True else 1)
'; then
    log "pfSense API: syslogd restart did not report running"
    exit 1
fi

log "LogSourceSilent firing for ${LOG_SOURCE}: restarted pfSense syslogd (service id ${svc_id}) to re-add its remote target"
exit 0
