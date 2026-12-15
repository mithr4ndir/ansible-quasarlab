#!/bin/bash
# Hold pve-guests until TrueNAS can serve VM disks, then let it start the VMs.
#
# Every guest disk is on the truenas-plugin storage (official TrueNAS plugin,
# since 2026-12-15). At VM start it talks to the TrueNAS middleware over the
# WebSocket JSON-RPC API (/api/current) and logs in to the iSCSI portal. On a
# cold boot where TrueNAS is still starting (or the storage link is still
# negotiating), both fail and onboot VMs stay stopped. See the 2026-04-13
# incident.
#
# Ready means both:
#   1. the WebSocket handshake on TRUENAS_WS_URL answers 101 Switching
#      Protocols. nginx on TrueNAS answers 502 while middlewared is down, so a
#      101 means the middleware itself accepted the connection;
#   2. a TCP connect to the iSCSI portal TRUENAS_ISCSI_PORTAL succeeds.
# This used to poll the REST API (/api/v2.0/system/info). TrueNAS 27 removes
# REST, and there the old probe would never pass: every boot would wait out
# the full timeout and then go on unguarded.
#
# Env vars (set via systemd drop-in, managed by Ansible role):
#   TRUENAS_WS_URL         default https://10.10.12.2/api/current
#   TRUENAS_ISCSI_PORTAL   host:port, default 10.10.12.2:3260
#   TRUENAS_API_TIMEOUT    seconds to wait total, default 300 (a TrueNAS cold
#                          boot takes 90-120s on its own; 300s covers a power
#                          outage where TrueNAS and pve start together)
#   TRUENAS_API_INTERVAL   seconds between attempts, default 2
#
# Exits 0 on success OR on timeout. We never block pve-guests forever (the
# plugin's own error is more actionable than a hung boot).

set -uo pipefail

WS_URL="${TRUENAS_WS_URL:-https://10.10.12.2/api/current}"
PORTAL="${TRUENAS_ISCSI_PORTAL:-10.10.12.2:3260}"
TIMEOUT_SECS="${TRUENAS_API_TIMEOUT:-300}"
INTERVAL="${TRUENAS_API_INTERVAL:-2}"
PORTAL_HOST="${PORTAL%:*}"
PORTAL_PORT="${PORTAL##*:}"

ws_ready() {
    # curl has no WebSocket client here (7.88), so send the handshake by hand.
    # After a 101 the server keeps the connection open, so curl ends at
    # --max-time with rc 28: the status code is the signal, not the rc.
    # SECURITY: -k because the NAS certificate is self-signed. The probe sends
    # no credential and reads nothing back but the status line.
    local key code
    key=$(head -c 16 /dev/urandom | base64)
    code=$(curl -ks --http1.1 --max-time 2 -o /dev/null -w '%{http_code}' \
        -H 'Connection: Upgrade' -H 'Upgrade: websocket' \
        -H 'Sec-WebSocket-Version: 13' -H "Sec-WebSocket-Key: ${key}" \
        "$WS_URL" 2>/dev/null)
    [[ "$code" == "101" ]]
}

portal_ready() {
    timeout 2 bash -c ": < /dev/tcp/${PORTAL_HOST}/${PORTAL_PORT}" 2>/dev/null
}

deadline=$(( $(date +%s) + TIMEOUT_SECS ))
attempts=0

while [ "$(date +%s)" -lt "$deadline" ]; do
    attempts=$((attempts + 1))
    if ws_ready && portal_ready; then
        logger -t wait-truenas-api "TrueNAS ready (WebSocket $WS_URL answers 101, iSCSI portal $PORTAL open) after $attempts attempt(s)"
        exit 0
    fi
    sleep "$INTERVAL"
done

logger -t wait-truenas-api "TIMEOUT after ${TIMEOUT_SECS}s and $attempts attempt(s) waiting for $WS_URL and $PORTAL; letting pve-guests proceed"
exit 0
