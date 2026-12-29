#!/bin/sh
# Runs on the cellular router (OpenWrt, busybox ash) from cron, see README.md.
# Tells healthchecks.io that the out-of-band path works. It always leaves
# through the SIM, so one check covers the SIM, its data plan, the router and
# the KVM. When the KVM does not answer it reports a failure right away. When
# the SIM or the router is dead nothing is sent, and the silence is the alarm.
set -u

CONFIG="${OOB_CONFIG:-/etc/oob-heartbeat.conf}"
CURL="${OOB_CURL:-curl}"
NETWORK_LIB="${OOB_NETWORK_LIB:-/lib/functions/network.sh}"

fail() {
    logger -t oob-heartbeat "$1" 2>/dev/null
    echo "oob-heartbeat: $1" >&2
    exit 1
}

[ -r "$CONFIG" ] || fail "cannot read $CONFIG"
PING_URL='' KVM_URL='' CELL_NETWORK='' KVM_TRIES=3 KVM_WAIT=20
# shellcheck source=/dev/null
. "$CONFIG"
[ -n "$KVM_URL" ] && [ -n "$CELL_NETWORK" ] || fail "KVM_URL and CELL_NETWORK must be set in $CONFIG"
# SECURITY: the URL is a secret, so it is never printed, and only https will do.
case "$PING_URL" in
    https://*[!A-Za-z0-9./_-]*) fail "PING_URL has unexpected characters" ;;
    https://?*) ;;
    *) fail "PING_URL must start with https://" ;;
esac

# The logical network keeps its name, the device behind it can change.
[ -r "$NETWORK_LIB" ] || fail "cannot read $NETWORK_LIB"
# OpenWrt's library reads variables it never set, so set -u would end the
# script here. It also unsets CELL_DEVICE when the network is down.
set +u
# shellcheck source=/dev/null
. "$NETWORK_LIB"
network_get_device CELL_DEVICE "$CELL_NETWORK" || CELL_DEVICE=''
set -u
[ -n "${CELL_DEVICE:-}" ] || fail "network $CELL_NETWORK is down"

# Any HTTP answer counts, a login page included. -k because the KVM has a
# self-signed certificate; nothing secret is sent to it.
kvm_answers() {
    try=1
    while :; do
        "$CURL" -sk -o /dev/null --max-time 10 "$KVM_URL" && return 0
        [ "$try" -ge "$KVM_TRIES" ] && return 1
        try=$((try + 1))
        sleep "$KVM_WAIT"
    done
}

suffix=''
kvm_answers || suffix='/fail'

# The URL goes in on stdin, so that it does not show up in the process list.
printf 'url = "%s%s"\n' "${PING_URL%/}" "$suffix" |
    "$CURL" -fsS -o /dev/null --interface "$CELL_DEVICE" \
        --max-time 20 --retry 3 --retry-delay 5 -K - 2>/dev/null ||
    fail "could not reach the check over $CELL_NETWORK"

[ -z "$suffix" ] || fail "the KVM does not answer"
