# OPNsense cut-over on the spare FW4B, with a helper on site

**Done 2026-12-28.** Since 2026-12-29 the former pfSense box is the second OPNsense router, so the rollback to pfSense no longer exists. Do not run `scripts/run-opnsense.sh` for now, see `roles/opnsense/README.md`.

The plan as of 2026-12-14. It replaces the second-SSD and console-at-the-box plans
in [opnsense-migration.md](opnsense-migration.md) sections 5 to 7:

1. Image the spare FW4B from a USB stick, with no keyboard or screen.
2. Converge and test it on the LAN at 192.168.1.254 while pfSense keeps
   running.
3. Swap one cable. pfSense stays untouched as the rollback: moving the cable
   back and powering it on restores it.

The helper's printed sheet is [opnsense-helper-sheet.md](opnsense-helper-sheet.md).
The operator is remote throughout.

## 1. Facts from the live pfSense box (read-only, 2026-12-14)

Read through the REST API `diagnostics/command_prompt`, read-only commands only.

| | |
|---|---|
| Board | Protectli FW4B Ver 1.0 (`smbios.system.product=FW4B`, `smbios.planar.maker=Protectli`) |
| Firmware | American Megatrends 5.11, 2021-06-18 |
| Boot | `machdep.bootmethod: UEFI`; `kern.disks: ada0` |
| efibootmgr | BootOrder 0000, 0002, 0001. Boot0000 "pfSense+ (ada0p1)" `\EFI\FREEBSD\LOADER.EFI`. Boot0002 "UEFI OS" `\EFI\BOOT\BOOTX64.EFI` (same ESP). Boot0001 "BIWIN SSD" (legacy BBS). No USB entry: AMI adds one only while a stick is inserted. |
| Disk | ada0 "BIWIN SSD", 128 035 676 160 bytes |
| NICs | igb0 00:e0:97:1d:49:56, igb1 :57, igb2 :58, igb3 :59, PCI buses 1 to 4 in order |

| Interface | NIC | pfSense role | Link | Case label |
|---|---|---|---|---|
| WAN | igb0 | **AT&T**, DHCP 23.121.22.36 | up | WAN (port 1) |
| LAN | igb1 | 192.168.1.1/24 | up | LAN (port 2) |
| OPT1 | igb2 | XFINITY, DHCP 73.179.126.153, gateway down (cancelled service) | up | OPT1 (port 3) |
| OPT2 | igb3 | disabled | no carrier | OPT2 (port 4) |

Two corrections to the brief:

- **The WAN modem is AT&T, not Xfinity.** igb0 holds the AT&T lease. Its DHCP
  server identifier is 192.168.1.254 (the AT&T gateway's own address) with
  `fixed-address 23.121.22.36`, which is IP passthrough. The Xfinity cable is
  on OPT1 and its gateway is down. The image clones the igb0 MAC on WAN, so
  passthrough keeps handing the same public address to the new box. Only the
  WAN cable moves at cut-over.
- **pfSense cannot talk to 192.168.1.254 on the LAN.** It holds a host route
  and ARP entry for 192.168.1.254 on igb0 (the AT&T gateway). A box at LAN
  .254 is reachable from every LAN host, but never from pfSense itself. This
  is why the cut-over script checks pfSense by ARP and not by ping. It is also
  why, after cut-over, nothing on the LAN should keep using .254: the new box
  runs the same FreeBSD dhclient and will likely learn the same host route
  (not verified).

Port labels, from Protectli:

- The OPNsense install guide says: "We will assign WAN to port 1 and LAN to
  port 2 to correlate with the written label on the faceplate of the unit."
  It gives the FW4B defaults: WAN igb0, LAN igb1, OPT1 igb2, OPT2 igb3
  (https://kb.protectli.com/kb/how-to-install-opnsense-on-the-vault/).
- The hardware overview's port table gives Port 1 to Port 4 as WAN, LAN,
  OPT1, OPT2 (https://kb.protectli.com/kb/fw2b-fw4b-series-hardware-overview/).
- This matches the live assignment. Not verified by eye: ask the helper for a
  photo of the front before phase A.

### Does the FW4B boot the USB stick before a bootable SSD?

**Not documented, so not assumed.**

- No Protectli source says the AMI BIOS puts USB before the SSD.
- Protectli's install guide says: "While powering up the Vault, hold the
  <F11> key to open boot options" then "Select your USB drive". Its boot-order
  step is for UEFI coreboot units only (VP, V series, FW4C), and the FW4B is
  not in that list (same URL as above).
- The FAQ gives "holding F11 or Delete when you boot the unit to select boot
  options/BIOS menu" (https://kb.protectli.com/faq/).
- The FW4B is listed as tested with OPNsense under both AMI Legacy and AMI
  UEFI. The writer is a hybrid image and boots either way.
- The live box's NVRAM shows the reason for doubt: the pfSense entry is first
  in BootOrder. AMI places a newly inserted stick according to its Boot
  Option Priorities, and the default for those is not published.

So phase A is built for both outcomes:

- **Plan A, the stick wins.** The writer runs, the box powers itself off, and
  the stick carries a log that says `result=OK`.
- **Plan C, the SSD wins.** The spare's own pfSense boots. Because no network
  cable is plugged in, that is harmless: no address conflict and no second
  DHCP server. The helper sees pfSense console text (if a screen is attached)
  or a light still on after 30 minutes. She holds the power button for
  5 seconds. The stick then carries **no** log, which is how the operator
  tells plan C from a failed write.
- **Then plan B, the one-key fallback.** USB keyboard and screen on the spare,
  still no network cable. Hold F11 while pressing power, pick the line naming
  the USB stick (prefer the one starting "UEFI:"), Enter. Everything else is
  unchanged. If F11 shows nothing useful, DEL opens setup. Moving the USB
  entry to Boot Option #1 is the last resort, talked through on the phone.

The power LED is not a reliable signal on its own. Protectli: "It does not
indicate the status for the operating system"
(https://kb.protectli.com/kb/fw2b-fw4b-series-hardware-overview/). The
LED-off signal is a convenience. **The gate is the log on the stick** (A5),
which the operator reads on pve before any cable goes into the spare.

## 2. The images

Built on command-center1 in `~/stage-opn/real/` (directory 700, files 600). They
contain the bootstrap secrets, so they are never copied anywhere else. The
image on pve is deleted after use.

| File | sha256 | What |
|---|---|---|
| `cfg-fw4b.xml` | `3b1ca8b045140cd7ccc0abf1950cdb33d9849b426f9ca54bc96f104599eda549` | config.xml for the real box |
| `preseed-fw4b.raw` (16 GiB) | `36b57ca15622f1c8a6053c8a44462e26a060d1ef76a965408d43eaa5dcd1eb51` | the never-booted OPNsense 26.7 disk with that config |
| `writer-fw4b.img` (3.1 GiB) | `db4abc6ecccabf5ce71a98fc305a0ab671337a81cae0b94e872c8a7c22e3130f` | the writer stick (2026-12-15, parity audit) |

What the pre-seeded image holds, built by `scripts/opnsense-preseed/mkconfig.py`:

```
mkconfig.py --base default-config.xml --secrets real/secrets --nic igb \
  --wan-index 0 --lan-index 1 --opt-count 2 --lan-ip 192.168.1.254 \
  --hostname core --console video --wan-mac 00:e0:97:1d:49:56 \
  --wireguard-defaults roles/opnsense/defaults/main.yml \
  --pfsense-config pf/config-20261215.xml --users ladino,damian --out real/cfg-fw4b.xml
```

- **Interfaces.** igb0 WAN, DHCP, MAC cloned to 00:e0:97:1d:49:56,
  blockpriv and blockbogons as on pfSense. igb1 LAN 192.168.1.254/24.
  igb2 XFINITY and igb3 OPT2 are assigned but disabled.
- **DHCP and RA off** (Dnsmasq disabled, no ranges). The role turns DHCP on
  after cut-over (B7).
- **Root access.** Root ssh with keys only, on LAN, using cmd-center1's key.
  The root password is random, in `real/secrets/root.pw`, for the console
  only.
- **API key** (`real/secrets/api.key`, `api.secret`), in 1Password "OPNsense API" (P2).
- **Users ladino and damian** with their pfSense password hashes, for
  OpenVPN; not administrators. Root's password is in 1Password "OPNsense root".
- **Web GUI certificate** signed by the staging CA (`real/secrets/ca.pem`).
  Its SANs cover core.home.arpa, 192.168.1.1 and 192.168.1.254.
- **WireGuard.** Instance WG-REMOTE, 192.168.3.1/24, port 51820, MTU 1420,
  peer Laptop, all from the role defaults. **The key is the real pfSense tun_wg0 key**
  (1Password "OPNsense WireGuard", P3); the role compares it on every run.
  Nothing is allowed through WAN until the role adds the firewall rules.
- **Console.** Video first, serial second.

The writer, built by `scripts/opnsense-preseed/mkwriter.py`, is the official
OPNsense 26.7 serial installer image. It boots by UEFI and by legacy BIOS, and
carries:

- a payload partition (GPT label `opnpayload`) with a manifest, a log area
  and the zstd payload;
- `/writer.sh` (`scripts/opnsense-preseed/writer.sh`);
- `loader.conf.local` with `init_script="/writer.sh"`, so the live system
  never starts. No NIC is configured, no DHCP is served, and no input is read.

```
mkwriter.py --installer OPNsense-26.7-serial-amd64.img --payload real/preseed-fw4b.raw \
  --payload-zst real/preseed-fw4b.raw.zst --products FW4B \
  --qemu "<qemu or container wrapper>" --kvm --workdir real/w --out real/writer-fw4b.img
```

What writer.sh does, in order:

1. Refuses unless `smbios.system.product` is FW4B.
2. Picks the one disk that is not the stick. It must be `ada*` and between
   100 and 260 GB; zero or two candidates means stop.
3. Verifies the compressed payload's sha256, up to three tries.
4. Runs `gpart destroy -F` and zeroes the first and last 16 MiB. That wipes
   both GPT headers and the old pool's end labels, so an interrupted write
   cannot leave the old pfSense bootable or restorable from the backup header.
5. Writes the image.
6. Re-reads 16 GiB from the disk and verifies the sha256.
7. Runs `gpart recover` to move the backup header to the end of the 128 GB
   disk.
8. Adds a UEFI boot entry "OPNsense". This is not fatal on failure, because
   the image also boots through the removable fallback path.
9. Writes its log to the stick and powers off.

Before step 1, once the stick is found, it overwrites the whole 512 KiB log
area with a fresh `start run=<random id> epoch=<time>` record. A reused stick
therefore never shows an older run's result: an interrupted run leaves a log
with a start record and no result line, and the A5 gate fails it.

On any failure it logs to the stick and halts **without** powering off, so the
light stays on. Powering on again with the stick in reruns the whole thing.

## 3. Writing the stick on pve (operator)

The helper plugs the stick into pve (192.168.1.10). Every command runs on pve
as root.

```
# 0. Before the stick goes in: what USB disks exist already (expect none).
ls -l /dev/disk/by-id/ | grep -i usb- ; lsblk -d -o NAME,SIZE,TRAN,MODEL,SERIAL

# 1. After it goes in: the new entry. Use the WHOLE-DISK link (no -partN).
dmesg | tail -20
ls -l /dev/disk/by-id/ | grep -i usb-
S=/dev/disk/by-id/usb-<vendor>_<model>_<serial>-0:0     # paste the exact name

# 2. Safety checks. Stop if any line is not as described.
readlink -f "$S"                                   # /dev/sdX
lsblk -dn -o TRAN,SIZE,MODEL "$S"                  # TRAN must be usb, size 4G..256G
lsblk -n -o NAME,FSTYPE,MOUNTPOINT "$S"            # nothing mounted
zpool status -P | grep -c "$(readlink -f "$S")"    # 0: not in any ZFS pool
pvs 2>/dev/null | grep -c "$(readlink -f "$S")"    # 0: not an LVM PV
[ "$(lsblk -dn -b -o SIZE "$S")" -ge 4000000000 ] && [ "$(lsblk -dn -b -o SIZE "$S")" -le 256000000000 ] && echo SIZE-OK

# 3. Copy the image to pve and check it arrived intact (from cmd-center1):
#    scp ~/stage-opn/real/writer-fw4b.img root@192.168.1.10:/var/tmp/
#    chmod 600 /var/tmp/writer-fw4b.img on pve
sha256sum /var/tmp/writer-fw4b.img                 # equals the build ledger line

# 4. Write, flush, verify.
dd if=/var/tmp/writer-fw4b.img of="$S" bs=4M conv=fsync oflag=direct status=progress
blockdev --flushbufs "$S"
head -c "$(stat -c %s /var/tmp/writer-fw4b.img)" "$S" | sha256sum   # equals step 3

# 5. Tell the helper she can take the stick (helper sheet, phase A step 1).
```

To read the writer's log later (step A5), scp `scripts/opnsense-preseed/mkwriter.py`
to `/var/tmp` on pve and run it. It only reads:

```
python3 /var/tmp/mkwriter.py --read-log "$S" --not-before "$T0"   # GATE PASS, exit 0: see A5
```

Afterwards: `shred -u /var/tmp/writer-fw4b.img` on pve.

## 4. Phase A: image and converge the spare (operator side)

| # | Step | Pass |
|---|---|---|
| A0 | Photo of both front panels from the helper: WAN, LAN, OPT1, OPT2 printed as in section 1 | labels match |
| A1 | Stop the staging VM (`qm stop 254`, do not destroy): the spare takes .254. Nothing else may use .254 from here on. | `ping -c2 192.168.1.254` no answer |
| A2 | Write the stick on pve (section 3). The image's log area is blank. Then note the time: `T0=$(date -u +%s)` | sha256 matches |
| A3 | Helper sheet phase A, steps 1 to 6 (stick in, power only, wait for power-off) | light off by itself |
| A4 | Helper puts the stick back into pve (sheet step 7) | |
| A5 | **Gate.** `mkwriter.py --read-log "$S" --not-before "$T0"`. The writer blanks the whole log area with a fresh `start run=<random id> epoch=<time>` record before it touches any disk, so a reused stick cannot show an older run's success. The gate passes only for exactly one start record first and exactly one `result=OK` line last, started at or after T0. | `GATE PASS`, exit 0, the `rawsha256` above, `read-back verified` |
| A5a | No log at all: the SSD booted (plan C). Do plan B (F11) with a keyboard and screen, then A2 and A3 again. A start record but no result line: the run was interrupted (power pulled); A2 and A3 again. | |
| A5b | Log ends in FAIL: read the reason. Fix the cause, then A2 and A3 again (A5c). A wiped disk boots nothing, so it is safe to leave. | |
| A5c | **Every new attempt at A3 starts again at A2** (rewrite the stick, new T0). A run that never starts (plan C, the SSD booted) cannot blank the log, so only a fresh stick plus `--not-before` proves the log is from this attempt. | |
| A5d | `GATE FAIL` only because the start is before T0, with everything else OK: the spare's clock is behind (it is the RTC the old pfSense left). Not a pass. Rewrite the stick (A2) and run A3 again so the run is provably new. | |
| A6 | Helper sheet steps 8 and 9: LAN to the switch, WAN to the switch, power on. This is the staging topology from opnsense-migration.md section 4: WAN gets a LAN lease from pfSense and gives the box internet for updates. | |
| A7 | `curl --cacert real/secrets/ca.pem https://192.168.1.254/api/core/firmware/status` with the image's API key. Also check that no DHCP server appeared: `nmap --script broadcast-dhcp-discover` or tcpdump port 67. | 200; only pfSense answers DHCP |
| A8 | Update the firmware to 26.7.11 or later (System, Firmware, or `core/firmware/update`). The role refuses older. | product_version >= 26.7.11 |
| A9 | P2 and P3 exist (created 2026-12-15): 1Password "OPNsense API", "OPNsense WireGuard", plus "OPNsense OpenVPN" and "OPNsense root". P4: `scripts/run-cmd-center.sh --tags packages` (python3-httpx). | `op item get` metadata only |
| A10 | (No manual step any more.) The role creates the OpenVPN server itself, before the firewall rules that need its interface group (docs/upgrades/opnsense-parity.md). | |
| A11 | `scripts/run-opnsense.sh --diff -e opnsense_api_host=192.168.1.254 -e opnsense_lan_address=192.168.1.254 -e opnsense_ssl_ca_file=$HOME/stage-opn/real/secrets/ca.pem --skip-tags opnsense_dhcp`, twice | second run `changed=0` |
| A12 | WireGuard key is the real one: `wireguard/server/search_server` shows pubkey `yMFpw30TMf9d99Fj/3KYm2hIEZ9WAyyYnkM+ia4WKVk=` | equal |
| A13 | Encrypted config backup to `~/backups/opnsense/`, passphrase in 1Password, sha256 in the ledger | |

## 5. Phase B: cut-over (operator side, with the helper on the phone)

Before calling the helper:

- Phase A is complete: changed=0 twice in A11, A12 and A13 done, and the parity checks in opnsense-parity.md hold on the box.
- Nothing but the spare answers on .254 (staging VMs 250 and 254 were destroyed on 2026-12-18).
- The laptop is on mobile data with WireGuard configured.
- Alertmanager silences are created by the operator (W1 in the migration
  runbook).
- A fresh pfSense backup is taken (W2).

The new box changes its own LAN address. `scripts/opnsense-preseed/cutover.sh`
waits until pfSense stops answering ARP for 60 s, takes .1, and reboots. It
then powers itself off after 15 minutes unless the operator confirms. That is
the 15-minute rule, enforced by the box and not only by people.

| T | Who | Step |
|---|---|---|
| T-15 min | operator | `scp scripts/opnsense-preseed/cutover.sh root@192.168.1.254:/root/cutover.sh`, then on the box `chmod 700 /root/cutover.sh && /root/cutover.sh arm 192.168.1.1 192.168.1.1 15 30`. `cutover.sh status` shows armed. It changes nothing while pfSense answers ARP, and gives up after 30 min. |
| T-10 | operator | Call the helper. Sheet phase B in front of her. |
| T 0 | operator | Shut pfSense down: `shutdown -p now` from its console shell or API Command Prompt. WireGuard drops now. |
| T+1 to 3 | helper | Sheet B1 to B4: OLD light off (or 3 min), NEW's WAN cable to the switch out, modem cable from OLD WAN to NEW WAN. |
| T+1 to 2 | new box | pfSense silent 60 s: LAN becomes 192.168.1.1, reboot (about a minute). |
| T+3 to 5 | new box | Up at .1. WAN DHCP from AT&T with the cloned MAC gets 23.121.22.36. WireGuard listens. |
| T+5 | operator | WireGuard from the laptop (same endpoint and public IP). `ssh cmd-center1`, then `ssh root@192.168.1.1 /root/cutover.sh ok`. |
| T+6 | operator | `scripts/run-opnsense.sh --diff -e opnsense_api_host=192.168.1.1 -e opnsense_ssl_ca_file=$HOME/stage-opn/real/secrets/ca.pem --tags opnsense_dhcp,opnsense_monitoring` (`opnsense_lan_address` is the role default, 192.168.1.1). DHCP on, ranges and static leases from the role. Leases are hours long, so clients barely notice the gap. **opnsense_monitoring is required here:** A11 stored node_exporter's `listenaddress` as 192.168.1.254, and `cutover.sh` changes only the interface address, so without this run the exporter keeps trying to bind an address the box no longer owns. |
| T+6 | operator | `curl -s http://192.168.1.1:9100/metrics \| grep -c '^node_'` is above 0, and `curl -m3 http://192.168.1.254:9100/` fails. Then run the same command again: `changed=0`. |
| T+7 to 30 | operator | Verification V1 to V15 (migration runbook section 6), then expire the silences. Tell the helper "done". |

Rollback, at any point up to T+20:

- **The box rolls itself back.** No `cutover.sh ok` within 15 minutes of its
  reboot: it sets LAN back to .254, removes its boot hook and powers off.
- **The helper rolls back** if the operator says "go back", or if 15 minutes
  pass without a call (sheet, "go back"):
  1. Hold NEW's power button.
  2. Move the modem cable back to OLD WAN.
  3. Press OLD's power button.
- pfSense comes back with its own config and MAC: internet in about
  3 minutes, WireGuard to pfSense as before.
- The new box is at .254 again (or off), so the two boxes can never both
  hold .1. Order matters: NEW goes off before OLD goes on.

After a kept cut-over:

- Full converge at the production address, twice:
  `scripts/run-opnsense.sh --diff -e opnsense_api_host=192.168.1.1 -e opnsense_ssl_ca_file=$HOME/stage-opn/real/secrets/ca.pem`.
  Second run `changed=0`.
- Point command-center1's router API readers at OPNsense, by PR to
  `host_vars/command-center1/vars.yml` (merged after the cut-over is kept,
  never before: both work only against the box that holds .1):
  `node_exporter_software_versions_router_api: opnsense` (the version reader
  calls `core.home.arpa` with the "OPNsense API" cache slugs that the converge
  above has just filled, pinned to `opnsense-web-ca.pem`), and
  `cmd_center_pfsense_syslog_heal_enabled: false` (the role then stops and
  removes the heal timer; Monit and syslog-ng over TCP replace it). Check:
  `lab_software_version{software="opnsense"}` appears within 30 minutes and
  `lab_software_remote_check_success{host="core.home.arpa"}` is 1.
- labctl (D5) is not in any repository here; it lives only on the Windows
  workstation. It breaks at the cut-over until it is ported or retired.
- Leave the old FW4B off and cabled-free on the shelf for 7 days: it is the
  rollback.
- Staging VMs 250 and 254 are already gone (destroyed 2026-12-18 with user
  approval, terraform-quasarlab #62 and #63). Nothing may use .254 on the LAN again.
- Update `inventory.opnsense.ini` and docs if anything changed.

## 6. Rehearsal record (2026-12-14, isolated QEMU on command-center1)

Test VM setup:

- q35 machine, SMBIOS manufacturer Protectli, product FW4B.
- Four igb NICs, each on its own isolated slirp network.
- The stick: a copy of `writer-fw4b.img` on xhci USB.
- The target: a blank 128 GiB SATA disk, pre-loaded with an older bootable
  OPNsense disk to stand in for the spare's pfSense.
- No keystroke was sent at any point.

| Run | Result |
|---|---|
| UEFI (OVMF, fresh NVRAM), write | power-on to self power-off **163 s**: payload check 5 s, wipe, write 47 s, read-back verify 62 s, `gpart recover`, boot entry "OPNsense" added **first** in BootOrder. Log on the stick ends `result=OK`, and `--read-log` exits 0. |
| UEFI, first boot of the target, stick removed | power-on to API 200 with TLS verified against the real CA, as core.home.arpa: **37 s**. WAN igb0 with MAC 00:e0:97:1d:49:56 and a DHCP lease. LAN igb1 192.168.1.254. OPT1 and OPT2 disabled. No listener on 67 or 547, Dnsmasq off. WG-REMOTE up on 51820 with peer Laptop. Root ssh by key works. Firmware 26.7 (A8 updates it). |
| Legacy BIOS (SeaBIOS), write | **166 s**, boot method BIOS, `result=OK` |
| Reused stick, 2026-12-15 (rebuilt image `2f3919f3...`, 128 GiB qcow2 target) | Run 1: self power-off at 128 s, `GATE PASS`. Run 2, same stick: power pulled (VM killed) 8 s after the wipe. Gate: `GATE FAIL: run started but never finished`, new run id, exit 1. The old reader passed this case. Run 3, same stick, powered on again: 127 s, `GATE PASS`. With `--not-before` set after run 3 started: `GATE FAIL ... before --not-before`. |
| Legacy BIOS, first boot of the target | login prompt at 75 s |
| Parity rebuild, 2026-12-15 (image `db4abc6e...`, pfSense users and real WireGuard key) | UEFI: self power-off at 132 s, `GATE PASS`, "OPNsense" first in BootOrder; first boot to API 200 with TLS in 41 s, users ladino and damian present and not admins, wg0 up with the pfSense public key, no DHCP service. Legacy BIOS: 126 s and 125 s (two runs, same stick), `GATE PASS`; login prompt at 74 s. |
| `cutover.sh` give up | OLD answering ARP: "gave up ... nothing changed" after the give-up time, state removed |
| `cutover.sh` confirmed, `arm 192.168.1.1 192.168.1.1` | .1 silent 60 s: LAN .254 to .1, reboot, reachable at .1 **97 s** after arming. `cutover.sh ok`: kept, hook and state removed. |
| `cutover.sh` unconfirmed | 2 min window passed: address restored, hook removed, box powered itself off (231 s after arming). The next boot came up at the original address, not armed. |

Found and fixed during the rehearsal:

- **1 MiB reads from the USB stick ended in CAM errors.** With them, the
  `sha256` binary itself failed to page in.
- **128 KiB reads returned 0 bytes after a 63 s stall.** The writer reads the
  stick in 64 KiB blocks now. The first try failed safe: it halted with the
  light on and never started the live system.

Not covered by the VM:

- the FW4B's own AMI boot order (section 1);
- real USB and SSD speeds;
- whether the power LED goes dark on power-off.

## 7. Risks

| Risk | Effect | Mitigation |
|---|---|---|
| SSD boots instead of the stick | the writer never runs | plan C/B above. No cables in during phase A, so it is harmless. Detected by the empty log on the stick. |
| Power LED stays lit after power-off | helper waits 30 min | the gate is the stick log, not the LED |
| Write interrupted (power, stick pulled) | disk without a bootable OS | partition table wiped first, so no stale pfSense. Rerun by powering on with the stick in. |
| Wrong disk written | data loss | the stick holds the payload and is excluded. Exactly one other disk, ada*, 100 to 260 GB, and only on SMBIOS product FW4B. |
| Cloned WAN MAC on the LAN switch in phase A | none seen on staging (that VM's WAN used its own MAC) | pfSense igb0 (the MAC's owner) is on the AT&T segment, not the switch. If pfSense logs MAC complaints, unplug the spare's WAN and do A8 later through a temporary LAN default route on another address. |
| AT&T passthrough bound to the old MAC | no public IP | MAC cloned, so the same lease and address |
| pfSense keeps .1 because the shutdown failed | conflict | cutover.sh takes .1 only after 60 s of ARP silence, and gives up after 30 min |
| Operator cannot reach the box after cut-over | no confirmation | the box reverts and powers off at +15 min; helper rollback |
| Two DHCP servers | lease chaos | DHCP is off in the image and in the role run until after cut-over (B T+6) |
