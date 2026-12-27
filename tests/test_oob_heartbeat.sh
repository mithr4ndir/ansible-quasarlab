#!/bin/sh
# Runs workstation/oob/oob-heartbeat.sh against a fake curl and a fake OpenWrt
# network library. No network and no router needed: sh tests/test_oob_heartbeat.sh
set -u
HERE=$(cd "$(dirname "$0")" && pwd)
SCRIPT="$HERE/../workstation/oob/oob-heartbeat.sh"
SHELL_UNDER_TEST="${SHELL_UNDER_TEST:-sh}"
WORK=$(mktemp -d)
trap 'rm -rf "$WORK"' EXIT
failures=0

cat > "$WORK/curl" <<'FAKE'
#!/bin/sh
# KVM requests have no -K. Pings do, and their URL arrives on stdin.
case " $* " in
    *" -K - "*) echo "args $*" >> "$FAKE_LOG"; cat >> "$FAKE_LOG"; exit "$FAKE_PING" ;;
    *) echo "kvm" >> "$FAKE_LOG"; exit "$FAKE_KVM" ;;
esac
FAKE
chmod +x "$WORK/curl"
cat > "$WORK/network.sh" <<'FAKE'
# Like OpenWrt 24.10: reads a variable that was never set, and unsets the
# destination when the network is down.
network_get_device() {
    [ -z "$__NETWORK_CACHE" ] && export __NETWORK_CACHE=dump
    [ "$2" = modem ] || { unset "$1"; return 1; }
    eval "$1=wwan0"
}
FAKE

# run <kvm exit> <ping exit> <ping url> <network>
run() {
    : > "$WORK/log"
    printf "PING_URL='%s'\nKVM_URL='https://kvm/'\nCELL_NETWORK='%s'\nKVM_WAIT=0\n" "$3" "$4" > "$WORK/conf"
    FAKE_LOG="$WORK/log" FAKE_KVM=$1 FAKE_PING=$2 OOB_CONFIG="$WORK/conf" OOB_CURL="$WORK/curl" \
        OOB_NETWORK_LIB="$WORK/network.sh" "$SHELL_UNDER_TEST" "$SCRIPT" > "$WORK/out" 2>&1
    code=$?
}
check() {
    if eval "$2"; then echo "ok   $1"; else echo "FAIL $1"; cat "$WORK/log" "$WORK/out"; failures=$((failures + 1)); fi
}
URL=https://hc-ping.com/abc-123

run 0 0 "$URL" modem
check "a healthy path sends a plain ping" '[ $code = 0 ] && grep -qx "url = \"$URL\"" "$WORK/log"'
check "the ping leaves through the modem" 'grep -q -- "--interface wwan0" "$WORK/log"'
check "the secret is not an argument" '! grep "^args" "$WORK/log" | grep -q abc-123'

run 7 0 "$URL" modem
check "a dead KVM is reported as a failure" '[ $code = 1 ] && grep -qx "url = \"$URL/fail\"" "$WORK/log"'
check "the KVM is tried three times first" '[ "$(grep -c "^kvm" "$WORK/log")" = 3 ]'

run 0 6 "$URL" modem
check "a failed ping is an error" '[ $code = 1 ] && grep -q "could not reach the check" "$WORK/out"'
check "the error does not show the secret" '! grep -q abc-123 "$WORK/out"'

run 0 0 "$URL" gone
check "nothing is sent when the modem is down" '[ $code = 1 ] && [ ! -s "$WORK/log" ]'
check "the log says that the modem is down" 'grep -q "network gone is down" "$WORK/out"'

run 0 0 http://hc-ping.com/abc-123 modem
check "a plain http address is refused" '[ $code = 1 ] && [ ! -s "$WORK/log" ]'

run 0 0 'https://hc-ping.com/a"b' modem
check "a quote in the address is refused" '[ $code = 1 ] && [ ! -s "$WORK/log" ]'

[ "$failures" = 0 ] && echo "all passed" || { echo "$failures failed"; exit 1; }
