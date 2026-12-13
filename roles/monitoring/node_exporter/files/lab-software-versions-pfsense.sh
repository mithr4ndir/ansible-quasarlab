#!/bin/bash
# Read pfSense's version from its REST API and hand it to lab-software-versions.
#
# pfSense is not an Ansible-managed host and runs no node_exporter, so the
# command center reads it once per run and writes the series into its own
# textfile directory, labelled host="core.home.arpa" because the scrape's
# instance is the command center's.
#
# SECURITY
# - The API key comes from cached_op_read only (slug pfsense_api_key). The
#   unit runs without OP_SERVICE_ACCOUNT_TOKEN, so cached_op_read can never
#   call op: it serves the cached value, fresh or stale, or fails. This
#   collector therefore costs no 1Password quota at all. A missing cache is a
#   failed read, reported as lab_software_remote_check_success 0.
# - The key is written only to a mode 0600 temp file that curl reads as a
#   header file, so it is never on a command line (every command on the
#   command center is mirrored to Discord) and never logged. xtrace stays off.
# - TLS is verified against the pinned webConfigurator certificate, reached by
#   the name in its only SAN, rather than switched off with -k.
# - One request per run. sshguard on pfSense counts failed API logins as an
#   attack, and a block on the command center would cut it off from the GUI.
set -uo pipefail
umask 077

OP_CACHE_LIB="${LAB_SW_OP_CACHE_LIB:?LAB_SW_OP_CACHE_LIB is not set}"
COLLECTOR="${LAB_SW_COLLECTOR:?LAB_SW_COLLECTOR is not set}"
OUTPUT="${LAB_SW_PFSENSE_OUTPUT:?LAB_SW_PFSENSE_OUTPUT is not set}"
CA_FILE="${LAB_SW_PFSENSE_CA:?LAB_SW_PFSENSE_CA is not set}"
API_NAME="${LAB_SW_PFSENSE_API_NAME:?LAB_SW_PFSENSE_API_NAME is not set}"
API_ADDRESS="${LAB_SW_PFSENSE_API_ADDRESS:?LAB_SW_PFSENSE_API_ADDRESS is not set}"
REMOTE_HOST="${LAB_SW_PFSENSE_HOST:-core.home.arpa}"
SECRET_SLUG="pfsense_api_key"
SECRET_OP_PATH="op://Infrastructure/pfSense API/password"

unset OP_SERVICE_ACCOUNT_TOKEN

response=""
# shellcheck source=/dev/null
if source "$OP_CACHE_LIB" && key=$(cached_op_read "$SECRET_SLUG" "$SECRET_OP_PATH") && [[ -n "$key" ]]; then
    header_file=$(mktemp)
    trap 'rm -f "$header_file"' EXIT
    printf 'X-API-Key: %s\n' "$key" > "$header_file"
    unset key
    if ! response=$(curl --silent --show-error --fail --max-time 15 \
            --cacert "$CA_FILE" \
            --resolve "${API_NAME}:443:${API_ADDRESS}" \
            --header @"$header_file" \
            --header 'Accept: application/json' \
            "https://${API_NAME}/api/v2/system/version"); then
        logger -t lab-software-versions "pfSense API request failed"
        response=""
    fi
else
    logger -t lab-software-versions "pfSense API key unavailable from the secret cache (slug ${SECRET_SLUG})"
fi

printf '%s' "$response" | "$COLLECTOR" --pfsense-json - --remote-host "$REMOTE_HOST" --output "$OUTPUT"
