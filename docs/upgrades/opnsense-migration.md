# Replace pfSense 2.8.1 CE with OPNsense on core.home.arpa

**Done.** OPNsense replaced pfSense on 2026-12-28, with the plan in
[opnsense-spare-cutover.md](opnsense-spare-cutover.md). Since 2026-12-29 the router is a
pair, and the former pfSense box is its second half, so **the rollbacks below no longer
exist**. **Do not run `scripts/run-opnsense.sh`** until `roles/opnsense` knows about the
pair: it would turn DHCP on at the standby. See `roles/opnsense/README.md`. The rest of
this file is the plan as written.

Status: prepared 2026-12-13, not executed. The operator starts the window
(reports/upgrades.md, READY FOR OPERATOR GO). Nothing in this document has been
done to the running pfSense; every fact below was read through its REST API
or from its config.xml on 2026-12-13 unless it says otherwise.

Target: OPNsense 26.7 community edition (26.7.11, 2026-12-08, FreeBSD 15.1),
configured by `roles/opnsense` through its REST API.

## 1. Why (licensing, recorded for the decision)

| | pfSense | OPNsense |
|---|---|---|
| Edition change | Netgate blog "pfSense at 20" (Jim Thompson, 2026-10-29): "Starting with release 26.10, there is one edition of pfSense software." CE and Plus are merged. | No change. Community edition plus a separate Business Edition (26.10 BE, 2026-10-28, based on community 26.7.7). |
| License | The post names no license for 26.10. Copyright "Rubicon Communications LLC (Netgate)". It says the PHP and FreeBSD source for 26.10 will be published on GitHub, without saying under what license. | BSD 2-Clause (github.com/opnsense/core LICENSE; copyright Deciso B.V., Ad Schellevis and contributors). |
| Cost | "The full feature set, free on any amd64 hardware." Security fixes free ("We don't charge for security"). Online upgrades to new versions need a subscription, except on Netgate appliances. A reinstall to move versions is free. | Free, online upgrades included. |
| Upgrade path from here | In-place upgrade is described from CE 2.9 only. 2.8.1 is not mentioned. | Fresh install plus configuration (this runbook). |

Reading: pfSense after 26.10 is free to use but no longer has a stated open
source license, and staying current needs a subscription or a reinstall each
release. OPNsense stays BSD licensed with free online updates. That matches the
operator's requirement to stay open source.

Sources: https://www.netgate.com/blog/pfsense-at-20 ,
https://github.com/opnsense/core/blob/master/LICENSE ,
https://docs.opnsense.org/releases/CE_26.7.html (read 2026-12-13).
Whether 26.10 has shipped was not confirmed on 2026-12-13.

The Ansible collection used, `oxlorg.opnsense` (formerly `ansibleguy.opnsense`,
O-X-L), is GPL-3.0. It runs on the control node only and is not distributed, so
its license does not affect the router.

## 2. What is being replaced (inventory, 2026-12-13)

Full config.xml backup: command-center1
`~/backups/pfsense/config-core.home.arpa-20261213.xml`, mode 600, sha256
`6c13ef52cfd957c7ab4ded9efabede93ff7d58b81b91f6d21776165939323cf7`. It holds
password hashes, the WireGuard private key, OpenVPN keys and the no-ip
password: treat it as a secret. Take a fresh one at the start of the window
(step W1), config changes since today would otherwise be lost on rollback.

### Hardware

| | |
|---|---|
| Box | Protectli FW4B (SMBIOS system and board "Protectli FW4B", Ver 1.0) |
| CPU, RAM | Intel Celeron J3160, 4 cores, AES-NI; 8 GB |
| NICs | 4x Intel I211 (igb0 to igb3), 1 Gb/s |
| Disk | one BIWIN 128 GB SSD on SATA port 0 (ada0), ZFS pool `pfSense`, 1.8 GB used |
| Firmware | AMI BIOS 5.11, 2021-06-18, booting UEFI. Boot0000 "pfSense+ (ada0p1)" |
| Console | `primaryconsole video` (HDMI/VGA plus USB keyboard). A UART exists (`/dev/cuau0`, serialspeed 115200 set), physical connector to confirm on site. No IPMI, no BMC, no KVM. |
| Uptime | 206 days |

### Interfaces and gateways

| pfSense | NIC | MAC | Address | Notes |
|---|---|---|---|---|
| WAN | igb0 | 00:e0:97:1d:49:56 | DHCP, 23.121.22.36 (AT&T) | blockpriv and blockbogons on, DHCPv6 on. DHCP server identifier 192.168.1.254 (the AT&T gateway, IP passthrough), so pfSense routes 192.168.1.254 to igb0 |
| LAN | igb1 | 00:e0:97:1d:49:57 | 192.168.1.1/24 | IPv6 track6 from WAN, prefix id 0 |
| OPT1 | igb2 | 00:e0:97:1d:49:58 | DHCP, 73.179.126.153 (Comcast) | blockpriv and blockbogons on |
| OPT2 | igb3 | 00:e0:97:1d:49:59 | none | disabled, cable unplugged |

No VLANs, no bridges, no static routes, no virtual IPs. Gateways: WAN_DHCP
(monitor 23.121.20.1, online, 3 ms), XFINITY (monitor 8.8.8.8, **down, 100 %
loss** on 2026-12-13), plus WAN_DHCP6 and OPT1_DHCP6. Gateway group
`Internets`: WAN_DHCP tier 1, XFINITY tier 2, trigger downlosslatency; it is the
default gateway and the gateway of the LAN allow rule. Outbound NAT automatic.
Dynamic DNS: no-ip free host `frijoles.ddns.net` on the group.

### Services

| Service | pfSense state | OPNsense plan |
|---|---|---|
| DNS | Unbound, all interfaces, recursion, DNSSEC off, 4 host overrides (chair, graphy, jelly, jellysee under herro.me), ACL for 192.168.3.0/24 | Unbound, same, ACLs for both VPN nets (role) |
| DHCP | ISC on LAN, pool .50 to .220, 2 static leases (lab-sw01 .2, qdevice .16), 10 active dynamic leases, no DNS registration | Dnsmasq DHCP only, same pool, same two leases (role) |
| WireGuard | tun_wg0 "WG-REMOTE" 192.168.3.1/24, port 51820, MTU 1500, one peer "Laptop" 192.168.3.2/32, keepalive 25, no PSK | Same keys and addresses, MTU 1420 (role) |
| OpenVPN | ovpns1, UDP4 1194 on the gateway group, TLS plus local user auth, CA "Nebulis-CA", server cert "openvpn_real", user certs ladino and Damians Cert, tunnel 192.168.2.0/24, pushes 192.168.1.0/24, DNS 192.168.2.1, AES-256-GCM, inactive 3600 s | Same server, managed by the role since 2026-12-15 (`openvpn.yml`): CA certificate and server certificate from role files, server key and tls-crypt key from 1Password "OPNsense OpenVPN", certificates imported through the trust API. Users ladino and damian are pre-seeded with their pfSense hashes. Details and the forced differences: opnsense-parity.md. |
| Remote syslog | UDP 192.168.1.232:5514, RFC 5424, everything | syslog-ng TCP 192.168.1.232:5514, RFC 5424 (role). The TCP listener already exists in vector-aggregator. |
| SNMP | community configured, bsnmpd not running | not carried over |
| node_exporter | none, pfSense had no Prometheus target | os-node_exporter on 192.168.1.1:9100 (role) plus a scrape job (k8s-argocd PR, merge after cut-over) |
| sshguard | on (pfSense default) | OPNsense equivalent is built in |
| UPnP and NAT-PMP | **miniupnpd enabled** on LAN, WAN external | not carried over by default (it lets any LAN device open WAN ports). Operator decision D3. |
| pfBlockerNG 3.2.8 | installed, disabled | not carried over |
| REST API package | enabled, KeyAuth, one key "for assigning IPs for labctl", ACL allow all | OPNsense API key for Ansible only. labctl needs porting (D5). |
| Users | admin (uid 0, shell access), ladino, damian, all enabled, no expiry | root plus ladino; damian only if still needed (D6) |
| Certificates | webConfigurator default (only SAN `pfSense-6472a30d900a2`), Nebulis-CA, 4 certs signed by it | new web cert with SAN core.home.arpa and 192.168.1.1; Nebulis-CA and OpenVPN certs imported |

### NAT and filter rules

12 port forwards on WAN, 6 disabled already. Live ones:

| Ports | Target | Carried over |
|---|---|---|
| tcp 80, 443 | 192.168.1.150 (NPM) | yes |
| tcp/udp 27015-27036, 15636-15637 | 192.168.1.144 (Enshrouded) | yes, host not answering ping today |
| udp 27015-27016, 8211 | 192.168.1.141 (Palworld) | yes, host not answering ping today |
| tcp 5045-5055 | 192.168.1.167 | **no**: decommissioned ELK host, not answering, flagged since 2026-08-20 |

31 filter rules. WAN: WireGuard 51820/udp and OpenVPN 1194/udp to self, plus the
NAT-linked pass rules. LAN: allow DNS to self, LAN to 192.168.2.0/24 (logged),
LAN to LAN 5045, ssh, default allow v4 (gateway group) and v6. WireGuard group:
allow all. OpenVPN: DNS (logged), several overlapping allows, then allow
192.168.2.0/24 to any. OPT1: OpenVPN plus the NPM and .167 forwards.

### What in the lab talks to pfSense

| Consumer | How | Effect of the swap |
|---|---|---|
| Every VM and host | gateway 192.168.1.1, and DNS 192.168.1.1 for the k8s nodes, nginx1/2, cmd-center1 and pve (`nameserver` in terraform-quasarlab, `pve_dns_nameservers` in host_vars) | none if the LAN address stays 192.168.1.1 |
| CoreDNS | `forward . /etc/resolv.conf`, node resolver is 192.168.1.1 | cluster DNS for external names stops during the window |
| Loki, Grafana | stream `{host="core.home.arpa"}`, LogSourceSilent rule in loki/values.yaml, dashboard `pfsense-firewall-logs`, "Queries sent to pfSense" panel | hostname kept, so labels match. The filterlog CSV of OPNsense is close to pfSense's but not identical (rule label is a hash); check the dashboard panels after cut-over (V9). |
| Switch alert | SwitchUplinkDown on TL-SG2016P port 16 (the pfSense uplink) | fires while the box is down: silence it |
| Homepage | link https://192.168.1.1 | none |
| labctl | uses the pfSense REST API key "for assigning IPs for labctl" | breaks: pfSense API v2 does not exist on OPNsense (D5) |
| WireGuard laptop, OpenVPN phone | endpoint frijoles.ddns.net / WAN IP | none if keys, port and WAN IP stay |
| Ansible, Terraform | no pfSense role or provider today | new `roles/opnsense` |
| Prometheus | no pfSense target today (snmp-exporter scrapes only the switch) | new `opnsense-node` job |
| Storage and cluster | iSCSI 10.10.12.2 on direct 10 Gb links (pve vmbr1 10.10.12.3, pve2 vmbr1 10.10.12.1, `ip route get 10.10.12.2` = dev vmbr1 on both); corosync ring on 192.168.1.10/.11, same L2 segment; QDevice .16 and PBS .61 on the LAN | **not routed through the router**. VM disks and quorum survive the window, as long as the switch keeps power. |

## 3. Translation decisions (review before the window)

| # | Decision | Default in the role | Why |
|---|---|---|---|
| D1 | Second WAN (XFINITY) | off (`opnsense_xfinity_enabled: false`) | down with 100 % loss today, service reported cancelled. Set true to rebuild the pair; the gateway group itself is a GUI step. |
| D2 | DHCP server | Dnsmasq, same pool | Dnsmasq pings before offering, like ISC on pfSense. Kea does not by default, and the pool contains about 20 static cloud-init addresses, so with an empty lease table Kea could hand one out. Better still, later: move the pool to a range with no static hosts. |
| D3 | UPnP / NAT-PMP | not installed | open port mapping for any LAN device. Install os-upnp only if a game or console needs it. |
| D4 | Forward to 192.168.1.167 | dropped | dead host. |
| D5 | pfSense API consumers | split | In this repo: the version reader has an OPNsense path behind `node_exporter_software_versions_router_api`, and the syslogd heal is removed when turned off (spare runbook, after a kept cut-over). labctl itself is not in any repository on command-center1 or GitHub (Windows workstation only): it calls the pfSense API and needs an OPNsense backend (Kea or Dnsmasq host API) or retirement. |
| D6 | User damian | not created | create in the GUI if still needed; OpenVPN cert "Damians Cert" is imported either way. |
| D7 | Redundant rules | dropped | LAN DNS-to-self, ssh, LAN to OpenVPN net and LAN to LAN 5045 are covered by the LAN allow; OpenVPN overlapping allows collapse to DNS plus allow-all from 192.168.2.0/24. |
| D8 | WireGuard MTU | 1420 | the laptop already uses 1420. |
| D9 | DDNS frijoles.ddns.net | GUI, os-ddclient | no module; the WAN IP is stable with a cloned MAC, so DDNS only matters after an AT&T change. |
| D10 | IPv6 | track WAN DHCPv6 on LAN, as now | set in bootstrap B4. |

## 4. Staging (now, remotely)

Build the whole configuration on an OPNsense VM before touching the box, so the
window is an install plus an import, not a build.

Neither Proxmox host has a spare physical NIC (pve: enp0s25 in vmbr0, enp11s0
in vmbr1; pve2: enp5s0 in vmbr0, enp3s0 in vmbr1) and vmbr0 is not VLAN aware,
so the staging VM lives on the existing LAN bridge with addresses that cannot
collide:

1. VM `opnsense-stage` on pve: 2 vCPU, 2 GB, 16 GB disk, OPNsense 26.7 DVD
   image. vNIC 1 (vtnet0, "LAN") on vmbr0 with LAN address **192.168.1.254/24,
   DHCP server disabled**. vNIC 2 (vtnet1, "WAN") on vmbr0 as a DHCP client
   (double NAT through pfSense, fine for testing). Terraform:
   terraform-quasarlab `proxmox/opnsense-stage` (VM 254, OVMF like the FW4B,
   links down until the console shows .254 and DHCP off). The disk is the
   pre-seeded image from section 7 with `--nic vtnet --wan-index 1
   --lan-index 0 --opt-count 1 --lan-ip 192.168.1.254 --hostname core-stage`.
   The hostname differs from `core` so that staging syslog never lands in
   Loki as `host="core.home.arpa"`, which would hide a silent pfSense from
   LogSourceSilent.
2. Bootstrap it as in section 6 (B1 to B7), with 192.168.1.254 in place of
   192.168.1.1 and the DHCP range left disabled: `-e opnsense_api_host=192.168.1.254`
   and set the Dnsmasq range task to disabled by running with
   `--skip-tags opnsense_dhcp` until the box itself.
3. Update the firmware first (System, Firmware, Updates, or
   `POST /api/core/firmware/update`): the 26.7 release image's web server
   breaks every API response over 64 KB and the role refuses to run below
   `opnsense_min_version` (26.7.11). Then
   `scripts/run-opnsense.sh --diff -e opnsense_api_host=192.168.1.254 -e opnsense_lan_address=192.168.1.254 -e opnsense_ssl_ca_file=<staging CA> --skip-tags opnsense_dhcp`,
   twice: the second run must report `changed=0`. On a box that was never
   converged `--check` cannot pass (the WireGuard server needs the peer the
   same run creates, and the gateway module trips over the not yet saved
   dynamic WAN gateway); use it from the second run on.
4. Test from a throwaway VM whose gateway and DNS are 192.168.1.254:
   `dig @192.168.1.254 jelly.herro.me` (192.168.1.150), `dig @192.168.1.254 example.com`,
   outbound HTTPS, and `curl -s 192.168.1.254:9100/metrics | head`.
5. Export the configuration, encrypted, with the passphrase in 1Password.
   This file is the import for the window.

Never enable the staging VM's DHCP server on vmbr0: two DHCP servers on one
segment is the split-DHCP failure in the risk table.

### Converged on staging (2026-12-14)

VM 254 `opnsense-stage` (terraform-quasarlab `proxmox/opnsense-stage`),
installed by the pre-seeded image path of section 7 (hostname `core-stage`,
LAN 192.168.1.254 on vtnet0, WAN DHCP on vtnet1, opt1 on vtnet2 assigned with
its link always down), updated 26.7 to 26.7.11p1. Converged from the
fix/opnsense-role-staging branch with `ansible-playbook` (the wrapper runs
merged code only), DHCP tags skipped, a throwaway WireGuard private key and
a throwaway API key and CA. Run 1 applied everything; runs 2 and 3 and a
`--check --diff` run reported `changed=0`. A deliberate drift (different
WireGuard public key) was detected and put back.

Role defects the converge found, all fixed in that branch:

| Defect | Symptom | Fix |
|---|---|---|
| 26.7 release web server (lighttpd 1.4.85) frames HTTP/1.1 chunked responses over 64 KB wrongly | `malformed chunk footer` on `firmware/info`, then on `firewall/filter/get` once a few rules exist | firmware guard, `opnsense_min_version: 26.7.11`; lighttpd 1.4.85_1 in 26.7.11p1 is fine |
| Filter savepoints are gone from the 26.7 API | 404 on `firewall/filter/savepoint`; the 60 s auto-revert the role relied on does not exist | assert the automatic LAN anti-lockout rule first, apply, then prove the API answers |
| `unbound_acl` without description | `Field 'description' must be set` | send the ACL name |
| Gateway on a disabled interface | `gateway_item.interface: Option [] not in list` (XFINITY on opt1, D1 off) | skip disabled gateways |
| Rule on an interface that does not exist yet | `Option [openvpn] not in list` after earlier rules were written | assert every rule interface exists first (openvpn appears after B8) |
| node_exporter plugin | install returned before pkg finished (404 on the next call); every collector off by default | wait for the plugin API; enable cpu, exec, filesystem, loadavg, meminfo, netdev, time, zfs |
| Two tasks never idempotent | node_exporter `set` answers `saved` every time; `wireguard_server` diffs `allowed_ips` every run (collection 26.1.11 vs 26.7.11 field clash) | compare before calling |
| `scripts/run-opnsense.sh` committed 100644 | `Permission denied` | mode 100755 |

Tests from a client with gateway and DNS 192.168.1.254 (a network namespace
on command-center1 at 192.168.1.251 with its own MAC, removed afterwards):

| Test | Result |
|---|---|
| ping 1.1.1.1, HTTPS example.com through .254 | ok, 10 states for .251 in the staging state table |
| DNS through .254: example.com, `jelly.herro.me` | ok, override answers 192.168.1.150 |
| WireGuard render | wg0: port 51820, MTU 1420, 192.168.3.1/24, peer Laptop with the existing public key `bOazFf...+j8=`, 192.168.3.2/32, keepalive 25 |
| node_exporter | listens on 192.168.1.254:9100 only; cpu, memory, filesystem, netdev, load, zfs series present; nothing on the WAN address |
| Loki | `{host="core-stage.home.arpa"}` arrives over TCP 5514. OPNsense sends the FQDN as HOSTNAME, so the box (hostname `core`, domain `home.arpa`) lands in `host="core.home.arpa"`, the stream pfSense writes today: LogSourceSilent and the dashboard keep working with no relabel. Staging uses `core-stage` so it never feeds that stream while pfSense is live. |
| DHCP and RA | nothing listens on 67 or 547 |

Encrypted export of the converged staging config, in OPNsense's own format
(AES-256-CBC, SHA512, PBKDF2 100000, restorable in System, Configuration,
Backups): command-center1
`~/backups/opnsense/config-core-stage.home.arpa-20261214T0823Z.xml.enc`, mode
600, sha256 `81d7be587a925c90ae492e4ceb84d47e1cef5adbf62efb15ce1b89faf6e2aa1a`.
Passphrase: 1Password, Infrastructure, "OPNsense staging config backup
20261214T0823Z". It holds staging throwaway keys only, so it proves the
configuration, not the secrets: for the window the import is re-exported
after P2 and P3 put the real API key and WireGuard key in place.

## 5. Preparation checklist (before GO)

| # | Step | Owner |
|---|---|---|
| P1 | Buy a second SSD for the FW4B (2.5 inch SATA or mSATA, whichever slot is free; confirm the free slot on site or from Protectli's FW4B manual). OPNsense goes on the new disk, the pfSense disk stays untouched as the rollback. | operator |
| P2 | Create 1Password item "OPNsense API" (fields `key`, `secret`) after bootstrap B7 | operator |
| P3 | Create 1Password item "OPNsense WireGuard", field `private_key`, value copied from `<privatekey>` in the config.xml backup (installedpackages, wireguard, tunnels) | operator |
| P4 | Install the collection and httpx on command-center1: merge the PR, run `scripts/run-cmd-center.sh --tags packages`, then `ansible-galaxy collection install oxlorg.opnsense:26.1.11 -p ~/.ansible/collections`. Until then `tests/test_playbook_syntax.py` fails for `opnsense.yml` on the control node (CI installs the collection itself and passes). | operator |
| P5 | Staging VM built and the role converged twice (section 4) | operator or agent |
| P6 | USB stick with the OPNsense 26.7 DVD or VGA image (checksum verified) and a second stick with the exported config.xml | operator |
| P7 | HDMI monitor and USB keyboard at the box | operator |
| P8 | Lower nothing on the ISP side. Note the AT&T gateway mode (passthrough or bridge): the cloned MAC keeps the same DHCP lease | operator |
| P9 | Tell the household: internet down for up to an hour | operator |

## 6. Window (on site, console at the box)

Time estimate: 45 to 75 minutes of no internet, of which about 30 minutes LAN
DNS and DHCP outage. LAN switching, storage and the Proxmox cluster stay up.

| # | Step | Check |
|---|---|---|
| W1 | Silence alerts for the window: Alertmanager silence, matchers `instance=~"core.home.arpa|192.168.1.1.*"`, `alertname="SwitchUplinkDown"`, `alertname="LogSourceSilent",source="pfsense"`, 2 h, comment "opnsense cut-over <name>" | silence id recorded in reports/upgrades.md |
| W2 | Fresh pfSense config backup: Diagnostics, Backup and Restore, download with extra data, to cmd-center1 `~/backups/pfsense/` | sha256 recorded |
| W3 | Note the current WAN lease (Status, Interfaces): IP, gateway | written down |
| W4 | `shutdown -p now` on pfSense (console option 6). Unplug power. Fit the new SSD, leave the pfSense disk in place. | |
| B1 | Boot the OPNsense installer from USB (F11 boot menu on Protectli AMI). Install to the **new** disk, check the model string, ZFS. Do not touch ada0 (BIWIN). | installer shows the right disk |
| B2 | First boot: assign igb0 WAN, igb1 LAN, igb2 OPT1 (leave disabled per D1). | console menu option 1 |
| B3 | Console option 2: LAN 192.168.1.1/24, no DHCP from the wizard. | |
| B4 | Import the staged config.xml from the second USB stick (console option 13 "Restore a backup", or the installer's import). Reassign vtnet0 to igb1 and vtnet1 to igb0 when asked. Set LAN back to 192.168.1.1 if the staging address came along. | GUI answers on https://192.168.1.1 |
| B5 | Interfaces, WAN: MAC address `00:e0:97:1d:49:56` (the pfSense igb0 MAC; it is igb0's own MAC on the same box, so this only matters if the NIC order differs), DHCP, IPv6 DHCPv6; block private and bogon networks. LAN: IPv6 track WAN, prefix id 0. | WAN gets 23.121.22.36 |
| B6 | System, Trust: web cert with SAN core.home.arpa, 192.168.1.1. Export its CA to cmd-center1 `/var/lib/ansible-quasarlab/opnsense/web-ca.pem` | `openssl s_client -connect 192.168.1.1:443 -CAfile ...` verifies |
| B7 | API key for an `ansible` user with only the privileges the role needs; store in "OPNsense API" (P2), then `scripts/op-secret-refresh.sh opnsense_api_key opnsense_api_secret` | |
| B8 | OpenVPN: nothing by hand. The role creates it (needs 1Password "OPNsense OpenVPN"); users come from the image or, for a fresh install, are created in the GUI with their old passwords | phone connects |
| B9 | Update the firmware to the latest 26.7.x (System, Firmware, Updates); the role refuses anything older than 26.7.11. Then `scripts/run-opnsense.sh --diff`, then once more | second run `changed=0` |
| V | Verification table below, every line | |
| W5 | Expire the silence from W1 | |
| W6 | Leave the pfSense disk in the box for 7 days, unbooted, as the rollback | |

### Verification

| # | Check | Command or method | Pass |
|---|---|---|---|
| V1 | WAN | `curl -sS https://ifconfig.co` from cmd-center1 | 23.121.22.36 |
| V2 | DNS | `dig @192.168.1.1 example.com +short`, `dig @192.168.1.1 jelly.herro.me +short` | answer; 192.168.1.150 |
| V3 | DNS from k8s | `kubectl -n kube-system logs deploy/coredns --since=5m \| grep -c SERVFAIL` | 0 |
| V4 | DHCP | a phone rejoins Wi-Fi and gets an address in .50 to .220 | yes |
| V5 | Static leases | `ping -c2 192.168.1.2` (switch), `ping -c2 192.168.1.16` (QDevice), `corosync-quorumtool -s` on pve | both answer, quorate |
| V6 | Static VMs | `lab-snapshot write`, IP drift table | 0 drift |
| V7 | WireGuard | from the laptop off-LAN: `wg show` latest handshake under 2 min, `ping 192.168.1.88` | yes |
| V8 | OpenVPN | phone connects, gets 192.168.2.x, opens Grafana | yes |
| V9 | Syslog | Loki `{host="core.home.arpa"}` last 5 min | lines present; check the dashboard panels |
| V10 | node_exporter | `curl -s 192.168.1.1:9100/metrics \| grep -c ^node_` and, after the k8s-argocd PR, `up{job="opnsense-node"}` | > 0; 1 |
| V11 | Switch uplink | SwitchUplinkDown resolved | resolved |
| V12 | Jellyfin from outside | `curl -sS -o /dev/null -w '%{http_code}' https://jelly.herro.me` from a phone on mobile data | 200 or 302 |
| V13 | k8s API VIP | `kubectl get nodes` against 192.168.1.20 | Ready |
| V14 | Port forwards | from mobile data, 443 answers; game ports only if the hosts are up | |
| V15 | No second DHCP server | `sudo nmap --script broadcast-dhcp-discover` from cmd-center1, or tcpdump port 67 | one server, 192.168.1.1 |

### Rollback

Fast path (pfSense disk still present): power off, unplug the new SSD (or pick
"pfSense+ (ada0p1)" in the F11 boot menu), boot. pfSense comes back with its
own config and the same WAN MAC. 5 minutes. Then expire nothing; the silence
from W1 still covers it.

Slow path (pfSense disk lost or overwritten): reinstall pfSense CE 2.8.1 from
USB, restore the W2 backup (Diagnostics, Backup and Restore), reinstall the
WireGuard, OpenVPN client export and REST API packages (the restore reinstalls
packages listed in config.xml when the box has internet). 30 to 45 minutes.

## 7. Remote cut-over: methods and risks

The operator prefers on site. This section keeps a remote cut-over open and
says what it would take. Today it is **not** possible without buying
hardware, because everything remote reaches the lab through the router being
replaced.

### Out-of-band access (what exists, what to buy)

| Path | Exists today | Independent of the router | Notes |
|---|---|---|---|
| IPMI or BMC on the FW4B | no | | consumer board |
| Serial console | UART present (`/dev/cuau0`), connector to confirm | yes, if something on site is attached to it | needs a USB-serial adapter on a device with its own uplink |
| KVM over IP (PiKVM, JetKVM, about 100 to 350 USD) | no | only with its own uplink | HDMI plus USB to the FW4B; virtual USB media can boot the installer remotely |
| Cellular uplink | Netgear LAX20 is an LTE router and holds lease .160 on the LAN; whether it has an active SIM and plan is unknown | yes, if it has a SIM | if it does, it can be the OOB uplink for a small device (KVM or a Pi with Tailscale) whose default route points at the LAX20 |
| Xfinity gateway | modem on igb2; XFINITY gateway 100 % loss today, service reported cancelled | n/a | not usable |
| Tailscale or Cloudflare tunnel from a VM | none | **no**: a VM on the LAN still egresses through the router | useless during the window unless its default route goes via the cellular path |
| Someone at home | possible | yes | the simplest OOB: power-cycle and swap a disk on instructions |

Minimum OOB for a remote cut-over: a KVM over IP attached to the FW4B, reached
over a cellular link that does not touch the router, tested end to end before
the window (unplug the FW4B WAN for a minute and drive the KVM).

### Parallel run

OPNsense first as the staging VM on pve (section 4), built and tested on
192.168.1.254 with its DHCP off. The real WAN cannot reach a VM remotely: the
AT&T gateway is cabled straight into igb0, both hosts have no spare NIC, and
moving WAN onto a switch VLAN is a cable change. So a parallel run can prove
the configuration but cannot carry production traffic without hands on site.
With a second SSD (P1) the box itself becomes the parallel system: OPNsense on
disk 2, pfSense on disk 1, switch by boot entry. At no point do two DHCP
servers serve 192.168.1.0/24: the staging VM never enables DHCP, and the box
runs only one OS at a time.

### Automatic rollback

On the box (dual disk, UEFI). The firmware already boots by `BootOrder`
(today `0000, 0002, 0001`, Boot0000 = pfSense on ada0p1). Make OPNsense a
one-shot boot so that any power cycle returns to pfSense:

```
# On pfSense, before shutting down (Diagnostics, Command Prompt or console shell),
# after the OPNsense disk is installed and has its own Boot entry (say Boot0003):
efibootmgr                      # list entries, find the OPNsense one
efibootmgr -n -b 0003           # BootNext: boot OPNsense once, BootOrder unchanged
shutdown -r now
```

Then on OPNsense, arm a timed revert that fires unless an admin cancels it:

```
# OPNsense console shell, right after boot
echo 'shutdown -r now' | at now + 30 minutes     # next boot follows BootOrder = pfSense
atq                                               # note the job id
# when V1 to V15 pass, from an admin session:
atrm <job id>
efibootmgr -a -b 0003 && efibootmgr -o 0003,0000  # make OPNsense permanent
```

For the firewall rules themselves there is no automatic revert any more:
OPNsense 26.7 removed filter savepoints from the API. The role checks for the
automatic LAN anti-lockout rule before it writes a rule (GUI and SSH from LAN
stay open whatever the rules say), then applies and confirms the API still
answers. A remote session that comes in over WAN or a VPN is not covered by
anti-lockout.

Equivalent on the pve side, if a VM were ever the router: `qm start <pfsense
vmid>` from a `systemd-run --on-active=30min` timer on the host, cancelled with
`systemctl stop <unit>.timer`. Not applicable today, since pfSense is bare metal.

What this cannot recover: an OPNsense that hangs before the `at` job is
queued (installer or first boot), a boot entry the firmware drops, or a dead
disk. All three need hands or a KVM.

### ISP side

| Item | Plan |
|---|---|
| WAN DHCP lease | same box, same igb0 MAC `00:e0:97:1d:49:56`; set it explicitly as the WAN MAC anyway so a NIC order change cannot lose the lease. Expect the same 23.121.22.36. |
| Second WAN | off (D1). If kept, its MAC is `00:e0:97:1d:49:58`. |
| WireGuard | same private key (P3), same port 51820, same tunnel address; the laptop needs no change. Endpoint frijoles.ddns.net still resolves to the same IP. |
| OpenVPN | same CA, server cert and TLS key from config.xml; the phone profile keeps working. Exported profiles stay valid. |

### Risk table

| Risk | Likelihood | Impact | Mitigation | Recoverable remotely |
|---|---|---|---|---|
| Lock-out (no GUI, API or VPN after the swap) | medium | total, remote operator loses the lab | on site; or KVM plus cellular OOB; timed revert to pfSense | only with OOB |
| Split DHCP (two servers on the LAN) | low | clients get wrong gateway or DNS | staging VM DHCP never enabled; V15 | yes, if reachable |
| Static VM address handed out by the new DHCP | medium without ping check | address conflict, the 2026-09-20 class of outage | Dnsmasq ping check (D2); V6 drift table | yes |
| Lab DNS outage (CoreDNS and nodes forward to .1) | certain during the window | external names fail in k8s and on hosts | short window; only pve and pve2 list 1.1.1.1 as a second resolver, the k8s nodes (checked on k8cluster1) and cmd-center1 have 192.168.1.1 alone; V3 | yes |
| VM disks and quorum | very low | | iSCSI and corosync do not cross the router (checked) | n/a |
| Monitoring blind spot | certain | no Discord alerts while WAN is down (Alertmanager to Discord needs internet) | W1 silence; check AlertManager after | n/a |
| WAN lease or IP changes | low | NAT, VPN endpoints move | cloned MAC; DDNS updates frijoles.ddns.net | yes, via DDNS |
| Laptop tunnel does not come back | low | remote access lost | same keys; OpenVPN as second path | only if OpenVPN works |
| Installer writes to the pfSense disk | low with care | no fast rollback | check disk model at B1 | no |
| Box fails to boot either disk | very low | total | spare USB installer; restore W2 backup | no |

What cannot be recovered without hands on the box or a KVM: a wrong disk
choice, a hang, firmware boot-order surprises. With the pre-seeded image
(below), install, interface assignment and first boot no longer need a
console. They did before.

### Pre-seeded image: rehearsed 2026-12-14

Question: can an OPNsense image with a pre-seeded `conf/config.xml`, written
raw to a blank UEFI disk, boot to a working LAN, WAN and API with **no console
interaction**? That is what makes a remote one-shot cut-over possible, because
install, interface assignment and first boot are exactly the steps that
otherwise need hands or a KVM.

**Verdict: yes, on OVMF.** Proven twice, with zero keystrokes on the console
and a blank UEFI NVRAM, the state of a new machine:

| Run | Firmware, NICs | Power-on to API 200 (TLS verified, pre-seeded key) | WAN | Other checks |
|---|---|---|---|---|
| local qemu, isolated (slirp only) | OVMF, 4 x Intel 82576 (`igb`), the FW4B driver | 47 s | DHCP lease | LAN igb1 up; XFINITY igb2, OPT2 igb3 disabled; Dnsmasq off |
| same image on a blank **32 GB** disk | as above | 48 s | lease | only "secondary GPT header is not in the last LBA" (`gpart recover`) |
| pve VM 250 `opnsense-ddtest` (terraform-quasarlab `proxmox/opnsense-stage`) | OVMF q35, Secure Boot keys not enrolled, 4 x virtio | **27 s** (image write before it: 52 s) | 192.168.1.212 from pfSense, 27 s | ping 1.1.1.1, DNS, pkg repo OK; nothing listens on 67/547; on-disk sha256 = image sha256 |

Image flavours, OPNsense 26.7 (all four are in the official checksum list):

| Flavour | UEFI on OVMF | Use |
|---|---|---|
| nano (`.img`, preinstalled UFS) | **no**: MBR with a dedicated BSD label, no EFI system partition; OVMF drops to the UEFI shell | BIOS/CSM boxes only. Not for the FW4B, which boots UEFI. |
| serial (`.img`, installer, serial console) | yes | used here: its installer writes "ZFS GPT/UEFI Hybrid" |
| vga (`.img`, installer, VGA console) | not tested; same installer and loader as serial | same as serial, VGA console |
| dvd (`.iso`) | not tested | installer from optical/virtual media |

The image that gets written is **not** an official image. It is a disk that
the official installer produced, never booted, with our config.xml injected.
The installer's layout on 16 GB: EFI 260 MB, freebsd-boot 512 KB, swap 8 GB,
ZFS 7.7 GB. It boots through the fallback path `\EFI\BOOT\BOOTX64.EFI`, so the
firmware needs no boot entry for it.

#### Procedure (exactly as rehearsed)

Tooling: `scripts/opnsense-preseed/mkconfig.py` (tests:
`tests/test_opnsense_preseed.py`). Everything else is stock FreeBSD and qemu.
Throwaway VMs use 192.168.1.250 to .253, the staging VM .254, and never a DHCP
server.

1. **Download and verify** `OPNsense-26.7-serial-amd64.img.bz2`,
   `OPNsense-26.7-checksums-amd64.sha256`, `.sha256.sig` and `OPNsense-26.7.pub`
   from `https://pkg.opnsense.org/releases/26.7/`.
   `sha256sum -c` against the checksum file (serial: `259b4416...7e32`), then
   `openssl base64 -d -in *.sig -out sig.bin; openssl dgst -sha256 -verify OPNsense-26.7.pub -signature sig.bin OPNsense-26.7-checksums-amd64.sha256`
   prints `Verified OK`. The key comes from the same server. Cross-check its
   fingerprint against the OPNsense release announcement before the real window.
   Also downloaded and verified on pve in `isos:/template/iso/opnsense-26.7/`.
2. **Build the golden disk** in a UEFI VM with no network: the serial image as
   disk 1 (read-only), a blank 16 GB raw disk as disk 2.
   - Log in as `installer` / `opnsense`, keep the default keymap, then choose
     Install (ZFS), Proceed anyway (the RAM warning below 3 GB is harmless), stripe.
   - Select the disk with SPACE. At "Last Chance" press **`y`**: Enter means NO.
   - Complete Install. Power off before the target ever boots.
   - Keep this file untouched and work on copies. Booting a copy in place
     changes it: one test image had to be rebuilt because of exactly that.
3. **Generate the config.** The base is `/conf/config.xml` of an installed
   26.7. For the box:
   `mkconfig.py --base default-config.xml --secrets DIR --nic igb --lan-ip 192.168.1.1 --console video --out config.xml`
   For the pve VM: `--nic vtnet --lan-ip 192.168.1.250`.
   - What it writes: WAN on igb0 (DHCP, block private and bogons), LAN on igb1,
     XFINITY on igb2 and OPT2 on igb3 assigned but disabled. Dnsmasq DHCP and RA
     off. No IPv6 on LAN. A root bcrypt password and an ssh key, sshd on LAN with
     keys only. A root API key. The web cert, signed by our CA (the CA key is not
     included). No first-login wizard.
   - For the real window, inject the config exported from the staging VM instead
     (section 4 step 5), with `<if>` renamed to the igb names and the LAN set to
     .1. Then the box comes up already converged.
4. **Inject offline**, so the golden disk never boots. Boot the live serial
   image with a copy of the golden disk and a small FAT disk holding
   config.xml. Log in as root, choose 8 (shell), run `exec /bin/sh`, then:
   ```
   zpool import -f -N -R /tmp/z zroot      # -f: the installer leaves the pool marked in use
   zfs mount zroot/ROOT/default
   mount_msdosfs /dev/vtbd2 /tmp/x
   cp /tmp/x/config.xml /tmp/z/conf/config.xml
   chown wwwonly:wheel /tmp/z/conf/config.xml; chmod 640 /tmp/z/conf/config.xml
   sha256 -q /tmp/z/conf/config.xml        # compare with the generated file
   umount /tmp/x; zfs umount zroot/ROOT/default; zpool export zroot
   ```
   Send one short command per line: over a serial console, long lines get
   truncated. This took 2 min 10 s, scripted.
5. **Write raw**:
   `zstd -c image.raw | ssh <host> 'zstd -dc | dd of=<blank disk> bs=4M conv=sparse,fsync'`.
   `conv=sparse` is correct only on a blank target: use `blkdiscard -f` first,
   or drop `sparse`. Then compare sha256 over the first 16 GiB of the device
   with the image's sha256.
6. **Power on.** Nothing else is needed. On a larger disk run
   `gpart recover <disk>` once afterwards.

#### Gotchas found

- **API key format.** `apikeys` must be `key|crypt($6$)`, exactly two fields.
  `ApiKeyField::get()` matches only lines with two fields, although `add()`
  writes four. A four-field pre-seed boots fine and every API call answers 401.
- **NIC names must be right.** The same igb image booted on virtio NICs did
  not stop at a prompt. It silently remapped to the factory default, LAN on
  vtnet0 (the first NIC, cabled as WAN here) and WAN on vtnet1, and it turned
  on WAN DHCPv6. On the box that would put LAN 192.168.1.1 on the ISP cable.
  The FW4B uses the same FreeBSD igb driver as pfSense, so the names match
  pfSense's (igb0 WAN, igb1 LAN) as long as the config says igb.
- **A stock 26.7 config is dangerous on the LAN.** It serves DHCP from
  Dnsmasq (.100 to .199) and router advertisements, on 192.168.1.1. Every
  staging and throwaway VM is created with its links down (Terraform
  `links_up = false`). The serial console is checked before the links come up.
- **nano will not boot UEFI**: see the table above.

#### What this does and does not settle

Settled: the image path needs no console for install, interface assignment
or first boot, and it comes up with LAN, WAN, API and ssh.

Still unproven on the real box:
- the Protectli AMI firmware booting a second disk by the fallback path, or by
  a `BootNext` entry;
- writing the image to the second SSD from pfSense itself (`fetch` plus `dd`
  to `ada1`; `efibootmgr -c -l ada1p1:/EFI/BOOT/BOOTX64.EFI -L OPNsense`, then
  `efibootmgr -n -b <new>`);
- the timed revert living inside the image, so that it is armed before anyone
  can log in.

Each of these can be rehearsed on a two-disk OVMF VM first.

### Recommendation

**Superseded on 2026-12-14** by the spare-FW4B plan with a helper on site:
[opnsense-spare-cutover.md](opnsense-spare-cutover.md) (operator runbook)
and [opnsense-helper-sheet.md](opnsense-helper-sheet.md) (the helper's
page). The text below is kept for the record.

On site is still the plan. The pre-seeded image changes what a remote
cut-over needs. Install, interface assignment and first boot no longer need a
console (rehearsed above), so a KVM is a safety net rather than a requirement.
A remote cut-over is acceptable only when all of these hold:

1. The second SSD is fitted, with pfSense untouched on the first. This is one
   visit, any time before.
2. The pre-seeded image (the converged staging config, igb names, LAN .1) is
   written to the second SSD from pfSense and verified by sha256.
3. The `BootNext` one-shot plus timed revert has been rehearsed on a two-disk
   OVMF VM, and once on the box: a power cycle must return to pfSense.
4. The staged config has converged twice with `changed=0`.
5. Someone at home can power-cycle the box, or a KVM over IP on a cellular
   path is attached, for the failures the revert cannot catch: a hang before
   the revert is armed, or the firmware ignoring `BootNext`.

Without all five, stay on site.

## 8. After the window

- Merge the k8s-argocd scrape job PR (`opnsense-node`), then confirm `up == 1`.
- Check the pfSense logs dashboard panels against OPNsense filterlog (rename
  the dashboard in the same PR if the panels change).
- Port labctl (D5) or retire it.
- Update memory and docs/lab-current-reference.md: router is OPNsense.
- Remove the pfSense REST API key from 1Password once the pfSense disk is
  wiped (day 7).
