#!/bin/sh
# Cut-over helper for the NEW OPNsense box. Copy it to /root/cutover.sh.
#
#   cutover.sh arm OLD_IP NEW_IP CONFIRM_MIN [GIVEUP_MIN]
#       Runs in the background (daemon). Waits until OLD_IP (pfSense) has
#       stopped answering ARP on LAN for 60 s, then sets the LAN address to
#       NEW_IP, installs a boot hook and reboots. Gives up, changing nothing,
#       if OLD_IP still answers after GIVEUP_MIN minutes (default 30).
#   cutover.sh confirm-wait            (run by the boot hook)
#       Waits CONFIRM_MIN minutes for /root/cutover.ok. Present: removes the
#       hook, done. Absent: puts the LAN address back, removes the hook and
#       POWERS THE BOX OFF, so the old router can be powered on again without
#       an address conflict.
#   cutover.sh ok                      operator: confirm (same as touch /root/cutover.ok)
#   cutover.sh status
#
# ARP, not ping: pfSense holds a host route for 192.168.1.254 on its WAN (the
# AT&T gateway's own address), so it never answers a ping from .254 even while
# it is up. It still answers ARP on LAN.
PATH=/sbin:/bin:/usr/sbin:/usr/bin:/usr/local/sbin:/usr/local/bin
export PATH
STATE=/root/cutover.state
LOG=/root/cutover.log
HOOK=/usr/local/etc/rc.syshook.d/start/99-cutover
OK=/root/cutover.ok
SELF=/root/cutover.sh

log() { echo "$(date -u +%Y-%m-%dT%H:%M:%SZ) $*" >> "$LOG"; logger -t cutover "$*"; }
is_ip() { echo "$1" | grep -Eq '^192\.168\.1\.([1-9]|[1-9][0-9]|1[0-9][0-9]|2[0-4][0-9]|25[0-4])$'; }

lan_if() { /usr/local/bin/php -r 'require_once("config.inc"); global $config; echo $config["interfaces"]["lan"]["if"];'; }
lan_ip() { /usr/local/bin/php -r 'require_once("config.inc"); global $config; echo $config["interfaces"]["lan"]["ipaddr"];'; }
set_lan_ip() {
    CUTOVER_IP="$1" /usr/local/bin/php -r '
        require_once("config.inc"); require_once("util.inc");
        global $config;
        $config["interfaces"]["lan"]["ipaddr"] = getenv("CUTOVER_IP");
        write_config("cutover.sh: LAN address " . getenv("CUTOVER_IP"));'
    [ "$(lan_ip)" = "$1" ]
}
# True when $1 answered ARP on the LAN interface just now.
arp_alive() {
    arp -d "$1" >/dev/null 2>&1
    ping -c 1 -t 1 -S "$(lan_ip)" "$1" >/dev/null 2>&1
    arp -n "$1" 2>/dev/null | grep -q ' at [0-9a-f][0-9a-f]:'
}

case "$1" in
arm)
    old=$2; new=$3; confirm=$4; giveup=${5:-30}
    is_ip "$old" && is_ip "$new" || { echo "addresses must be in 192.168.1.1-254" >&2; exit 2; }
    case "$confirm$giveup" in *[!0-9]*|'') echo "minutes must be numbers" >&2; exit 2 ;; esac
    [ -e "$STATE" ] && { echo "already armed: $(cat "$STATE")" >&2; exit 2; }
    [ "$(realpath "$0")" = "$SELF" ] || { echo "install as $SELF first" >&2; exit 2; }
    printf 'old=%s\nnew=%s\norig=%s\nconfirm=%s\n' "$old" "$new" "$(lan_ip)" "$confirm" > "$STATE"
    rm -f "$OK"
    log "armed: take $new when $old is silent for 60 s; confirm within $confirm min; give up after $giveup min"
    daemon -f -o "$LOG" "$SELF" wait-old "$giveup"
    echo "armed; log in $LOG"
    ;;
wait-old)
    . "$STATE"; giveup=$2; start=$(date +%s); silent=0
    while :; do
        if arp_alive "$old"; then silent=0; else silent=$((silent + 1)); fi
        [ $silent -ge 6 ] && break
        if [ $(( $(date +%s) - start )) -ge $((giveup * 60)) ]; then
            log "gave up: $old still answers after $giveup min; nothing changed"
            rm -f "$STATE"; exit 1
        fi
        sleep 10
    done
    log "$old silent for 60 s; LAN $orig -> $new"
    printf '#!/bin/sh\ndaemon -f -o %s %s confirm-wait\n' "$LOG" "$SELF" > "$HOOK"
    chmod 755 "$HOOK"
    set_lan_ip "$new" || { log "could not set LAN address; nothing changed"; rm -f "$HOOK" "$STATE"; exit 1; }
    log "rebooting with LAN $new"
    shutdown -r now
    ;;
confirm-wait)
    . "$STATE"; start=$(date +%s)
    log "booted with LAN $(lan_ip); waiting $confirm min for $OK"
    while [ $(( $(date +%s) - start )) -lt $((confirm * 60)) ]; do
        if [ -e "$OK" ]; then
            log "confirmed; cut-over kept"; rm -f "$HOOK" "$STATE"; exit 0
        fi
        sleep 10
    done
    log "NOT confirmed in $confirm min: LAN back to $orig and power off"
    rm -f "$HOOK" "$STATE"
    set_lan_ip "$orig" || log "could not restore LAN address $orig"
    shutdown -p now
    ;;
ok)
    touch "$OK"; echo "confirmed"
    ;;
status)
    [ -e "$STATE" ] && cat "$STATE" || echo "not armed"
    echo "LAN $(lan_if) $(lan_ip)"; tail -5 "$LOG" 2>/dev/null
    ;;
*)
    sed -n '2,20p' "$0" | sed 's/^# \{0,1\}//'; exit 2
    ;;
esac
