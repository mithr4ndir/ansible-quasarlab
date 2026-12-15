#!/bin/sh
# OPNsense pre-seeded image WRITER. Runs on the writer USB stick, from the
# FreeBSD loader's init_script hook, before /etc/rc: the live system never
# starts, so it never configures a NIC and never serves DHCP.
#
# With no input it:
#   1. checks the hardware is an allowed model (smbios.system.product),
#   2. finds the one internal disk (ada*, not the stick, size in range),
#   3. verifies the compressed payload on the stick (sha256),
#   4. wipes the old partition table, the first and the last 16 MiB
#      (so an interrupted write cannot leave the old pfSense bootable,
#      and GPT cannot restore it from the backup header),
#   5. writes the payload, re-reads the disk and verifies sha256,
#   6. fixes the backup GPT header for the larger disk, adds a UEFI boot entry,
#   7. writes its log to the stick and powers off. Power LED off = done.
# The whole log area is overwritten with a fresh "start run=" record before
# anything else happens, so a stick reused after an earlier run can never
# show that run's result: an interrupted run leaves a log with no result line.
# On any failure it halts WITHOUT powering off: the LED stays on. Powering
# on again with the stick still in simply runs the whole thing again.
#
# Payload partition (GPT label opnpayload): sector 0 holds the manifest
# (key=value lines), 512 KiB..1 MiB receives this log, the zstd stream
# starts at 1 MiB. Built by mkwriter.py.
PATH=/sbin:/bin:/usr/sbin:/usr/bin
export PATH
P=/dev/gpt/opnpayload
LOG=""

say() {
    echo "WRITER: $*" > /dev/console
    LOG="${LOG}$(date -u +%Y-%m-%dT%H:%M:%SZ) $*
"
}
savelog() {
    # Always the full 512 KiB, zero padded: nothing of an older log survives.
    # obs reblocks the pipe, so a short read never puts zeros mid-log.
    [ -c "$P" ] || return 0
    { printf '%s' "$LOG"; dd if=/dev/zero bs=64k count=8 2>/dev/null; } | head -c 524288 \
        | dd of="$P" ibs=512 obs=64k oseek=8 conv=notrunc 2>/dev/null
}
fail() {
    say "FAIL: $*"
    say "result=FAIL; halting without power-off, the power LED stays on"
    savelog
    sync
    halt
    while :; do sleep 3600; done
}
field() {
    # Manifest value for key $1, only if it matches the allowed characters.
    printf '%s\n' "$MANIFEST" | sed -n "s/^$1=\([A-Za-z0-9 ,._()+-]*\)\$/\1/p" | head -1
}

RUN=$(od -An -N8 -tx1 /dev/random | tr -d ' \n')
say "start run=$RUN epoch=$(date -u +%s), boot method $(sysctl -n machdep.bootmethod 2>/dev/null)"
sleep 5  # let USB and AHCI finish attaching
[ -c "$P" ] || fail "payload partition $P not found"
savelog  # invalidates any earlier run's log before anything else happens
MANIFEST=$(dd if="$P" bs=512 count=1 2>/dev/null | tr -d '\000')
[ "$(field magic)" = "OPNWRITER1" ] || fail "manifest magic missing"
ZSIZE=$(field zsize); ZSHA=$(field zsha256)
RSIZE=$(field rawsize); RSHA=$(field rawsha256)
PRODUCTS=$(field products); MINB=$(field min_disk_bytes); MAXB=$(field max_disk_bytes)
for v in "$ZSIZE" "$RSIZE" "$MINB" "$MAXB"; do
    case "$v" in ''|*[!0-9]*) fail "manifest number missing or malformed" ;; esac
done
[ $((RSIZE % 1048576)) -eq 0 ] || fail "raw size not a MiB multiple"
say "payload $(field name), raw $RSIZE bytes, sha256 $RSHA"

PRODUCT=$(kenv -q smbios.system.product)
ok=0
OLDIFS=$IFS; IFS=,
for p in $PRODUCTS; do [ "$p" = "$PRODUCT" ] && ok=1; done
IFS=$OLDIFS
[ $ok -eq 1 ] || fail "hardware '$PRODUCT' is not in the allowed list '$PRODUCTS'"
say "hardware $PRODUCT, BIOS $(kenv -q smbios.bios.vendor) $(kenv -q smbios.bios.version)"

# The stick is the disk that holds the payload partition.
PPROV=$(glabel status -s | awk '$1=="gpt/opnpayload"{print $3}')
STICK=$(echo "$PPROV" | sed 's/p[0-9]*$//')
[ -n "$STICK" ] || fail "cannot tell which disk is the stick"
TARGET=""; n=0
for d in $(sysctl -n kern.disks); do
    [ "$d" = "$STICK" ] && continue
    say "disk $d: $(diskinfo -v "$d" 2>/dev/null | awk -F'#' '/mediasize in bytes|Disk descr/{gsub(/^[ \t]+|[ \t]+$/,"",$1); printf "%s; ", $1}')"
    TARGET=$d; n=$((n + 1))
done
[ $n -eq 1 ] || fail "need exactly one internal disk besides the stick ($STICK), found $n"
case "$TARGET" in ada[0-9]*) ;; *) fail "target $TARGET is not a SATA (ada) disk" ;; esac
TSIZE=$(diskinfo "$TARGET" | awk '{print $3}')
TSECS=$(diskinfo "$TARGET" | awk '{print $4}')
[ "$TSIZE" -ge "$MINB" ] && [ "$TSIZE" -le "$MAXB" ] || fail "$TARGET size $TSIZE outside $MINB..$MAXB"
[ "$TSIZE" -gt "$RSIZE" ] || fail "$TARGET smaller than the image"
say "target $TARGET ($TSIZE bytes), stick $STICK"

# Reads from the stick use 64 KiB blocks. On QEMU's emulated USB stick, reads
# of 128 KiB return 0 bytes after a 63 s stall and 1 MiB reads end in CAM
# errors; 64 KiB is the largest that worked, and is safe on any umass device.
# 1 MiB offset = iseek 16.
payload() { dd if="$P" bs=64k iseek=16 2>/dev/null | head -c "$ZSIZE"; }

t0=$(date +%s)
for try in 1 2 3; do
    got=$(payload | sha256 -q)
    [ "$got" = "$ZSHA" ] && break
    say "payload check $try gave '$got'"
done
[ "$got" = "$ZSHA" ] || fail "payload on the stick is unreadable or corrupt"
say "payload verified in $(($(date +%s) - t0))s"

t0=$(date +%s)
gpart destroy -F "$TARGET" >/dev/null 2>&1
dd if=/dev/zero of="/dev/$TARGET" bs=1m count=16 2>/dev/null || fail "cannot wipe the start of $TARGET"
dd if=/dev/zero of="/dev/$TARGET" bs=512 oseek=$((TSECS - 32768)) count=32768 2>/dev/null \
    || fail "cannot wipe the end of $TARGET"
say "old partition table and both GPT headers wiped"
payload | zstd -dcq | dd of="/dev/$TARGET" ibs=64k obs=1m 2>/dev/null \
    || fail "write to $TARGET failed"
sync
say "written in $(($(date +%s) - t0))s"

t0=$(date +%s)
got=$(dd if="/dev/$TARGET" bs=1m count=$((RSIZE / 1048576)) 2>/dev/null | sha256 -q)
[ "$got" = "$RSHA" ] || fail "read-back sha256 $got does not match"
say "read-back verified in $(($(date +%s) - t0))s"

# After the verify: moves the backup GPT header to the end of the larger disk.
gpart recover "$TARGET" >/dev/null 2>&1 || say "gpart recover failed (not fatal)"
say "$(gpart show "$TARGET" | tr '\n' ';')"

# Not fatal: the image also boots through the removable fallback path
# \EFI\BOOT\BOOTX64.EFI, which needs no NVRAM entry.
if [ "$(sysctl -n machdep.bootmethod)" = "UEFI" ]; then
    if mount -t msdosfs -o ro "/dev/${TARGET}p1" /mnt 2>/dev/null; then
        efibootmgr -c -a -L OPNsense -l /mnt/EFI/BOOT/BOOTX64.EFI >/dev/null 2>&1 \
            && say "UEFI boot entry OPNsense added" || say "efibootmgr failed (not fatal)"
        umount /mnt
    else
        say "could not mount the new ESP for efibootmgr (not fatal)"
    fi
    say "$(efibootmgr 2>/dev/null | tr '\n' ';')"
fi

say "result=OK; powering off"
savelog
sync
halt -p
while :; do sleep 3600; done
