# pfSense to OPNsense configuration parity (2026-12-15)

**Done 2026-12-28**, kept as a record of the move.

Gating item for the physical cut-over to the spare FW4B
([opnsense-spare-cutover.md](opnsense-spare-cutover.md)). It answers one
question: does the OPNsense configuration we flash, plus what the role adds in
phase A, match the pfSense that runs the lab today?

## Sources

| Side | Source | How it was read |
|---|---|---|
| pfSense 2.8.1 | `config.xml` pulled 2026-12-15 23:04 UTC through the REST API (`diagnostics/command_prompt`, read only), with the key from the `cached_op_read` cache of `op://Infrastructure/pfSense API/password` | Stored on command-center1 only, `~/stage-opn/pf/config-20261215.xml`, mode 600. Every object class enumerated by a script that prints names and settings, never key material. Live state checked as well: routes, `pfctl` rules and anchors, dpinger, OpenVPN log, WireGuard handshakes. |
| pfSense, 12-13 | `~/backups/pfsense/config-core.home.arpa-20261213.xml` | Diffed against today. The only change since: the Service Watchdog package (watches syslogd), installed 2026-12-14. |
| OPNsense image | `real/cfg-fw4b.xml` from `scripts/opnsense-preseed/mkconfig.py`, as written by the writer stick | Rebuilt for this audit (sha256 below), booted in the test VM, read back through the API. |
| OPNsense role | `roles/opnsense` on this branch, defaults only. `inventory.opnsense.ini` has one host, `core`, and there are no host_vars or group_vars for it: what the FW4B gets is the defaults. | Converged on staging VM 254 (OPNsense 26.7.11p1), then read back class by class through the API. |

Status values: **match** (same object, same effect), **mapped** (different
mechanism or setting, same effect, reason given), **dropped** (deliberately not
carried, reason given), **fixed** (a gap this audit found and closed in this
PR), **open** (a gap that is not IaC and needs an owner decision).

## Matrix

### Interfaces and addressing

| Object | pfSense | OPNsense | Status |
|---|---|---|---|
| Assignments | wan igb0, lan igb1, opt1 igb2, opt2 igb3 | the same four (image) | match |
| VLAN, QinQ, PPP, bridge, LAGG, GIF, GRE, wireless | 0 | 0 | match |
| Interface groups | 2: WireGuard (automatic), ATT (member wan) | wireguard and openvpn groups (automatic) | mapped. ATT is referenced by no rule or service. |
| WAN | DHCP, MTU 1500, no DHCP hostname, block private and bogons | the same (image) | match |
| WAN MAC | igb0 hardware MAC 00:e0:97:1d:49:56 (no spoof); AT&T passthrough is tied to it | spoofmac 00:e0:97:1d:49:56 (image) | match. Verified in the test VM: igb0 reports the cloned MAC. |
| LAN MAC | igb1 00:e0:97:1d:49:57 | the spare's own igb1 MAC | mapped. Cloning it would put two identical MACs on the lab switch during phase A, while pfSense is still up. The new box announces .1 by gratuitous ARP when it takes the address. |
| LAN address | 192.168.1.1/24 | 192.168.1.254/24 in phase A, 192.168.1.1/24 after `cutover.sh` | mapped (by design) |
| OPT1 | DHCP, **live Comcast lease 73.179.126.153** on igb2, gateway 100 % loss | assigned, disabled | dropped (D1, Comcast reported cancelled) |
| OPT2 | no address | assigned, disabled | match |
| IPv6 | LAN track6 from WAN; WAN has no IPv6 (link-local only on igb0 and igb1) | none | dropped, inert on pfSense |
| Virtual IPs, proxy ARP | 0 | 0 | match |
| HA, CARP, pfsync | none | none | match |

### Routing and gateways

| Object | pfSense | OPNsense | Status |
|---|---|---|---|
| Gateways | 4: WAN_DHCP, XFINITY (monitor 8.8.8.8), WAN_DHCP6, OPT1_DHCP6 | WAN_DHCP (default); XFINITY defined but off | mapped. IPv6 gateways dropped (no IPv6). |
| Default gateway | group "Internets", **whose only member is XFINITY** (tier 2) | WAN_DHCP | mapped. The group is down (XFINITY 100 % loss), so pfSense falls back to WAN_DHCP: the live default route is igb0 23.121.20.1 and the LAN rule's route-to resolves to it. Egress seen from cmd-center1: 23.121.22.36. Same path. The role comment that said WAN_DHCP was tier 1 is corrected. |
| Policy routing | LAN default allow uses gateway Internets | no gateway on the rule | mapped, same path as above |
| Static routes | 0 | 0 | match |

### Firewall

| Object | pfSense | OPNsense | Status |
|---|---|---|---|
| Aliases | 0 | 0 | match |
| Schedules | 0 | 0 | match |
| Floating rules | 0 | 0 | match |
| Anti-lockout | automatic (web GUI on LAN) | automatic, and the role refuses to touch rules without it | match |
| Automatic WAN rules | block private, block bogons, default deny | the same automatic set | match |
| WAN rules | 14: WireGuard, OpenVPN, 12 NAT-linked (5 disabled) | Allow WireGuard, Allow OpenVPN, 6 NAT-linked | mapped. Not carried: 5 rules already disabled, and the forward to 192.168.1.167 (ELK host, decommissioned). |
| LAN rules | 6 | 2 from the role plus the 2 OPNsense default LAN allow rules | mapped. DNS to self, LAN to the OpenVPN net, LAN to LAN 5045 and ssh are subsets of the default allow. pfSense needed DNS to self only because of the route-to on the default rule. |
| OpenVPN rules | 6, three of them logged (VPN to LAN, RDP, ssh) | OpenVPN DNS (logged), **OpenVPN to LAN (logged)**, OpenVPN remote access | fixed. The logged VPN to LAN rule is new in this PR, so traffic from the VPN into the LAN is still logged. |
| WireGuard rules | 1 | 1 | match |
| OPT1 rules | 4 | 0 | dropped with OPT1 |
| Separators | 1 | 0 | dropped, cosmetic |

### NAT

| Object | pfSense | OPNsense | Status |
|---|---|---|---|
| Port forwards | 12 (7 enabled) | 6 | mapped. Not carried: 5 disabled, 192.168.1.167 decommissioned. **Fixed:** the role never created any of them (see Findings). |
| NAT reflection | `purenat` on every forward (9 `rdr on igb1` rules live) | `purenat` on every forward | fixed in this PR |
| Outbound NAT | automatic | automatic | match |
| 1:1, NPt | 0 | 0 | match |

### DHCP and DNS

| Object | pfSense | OPNsense | Status |
|---|---|---|---|
| DHCP server, LAN | ISC: .50 to .220, lease 7200 s default, domain from system | Dnsmasq: same range, 7200 s, home.arpa (role, after cut-over) | mapped (Dnsmasq pings before offering, like ISC) |
| Static mappings | 2: lab-sw01 .2, qdevice .16 | 2, same MAC and IP | match |
| DHCP options | none beyond defaults | defaults | match |
| DHCPv6 and RA | configured but off (ramode disabled) | off (image) | match |
| DHCP relay | none | none | match |
| Resolver | Unbound, all interfaces, recursion, DNSSEC off | Unbound, same | match |
| Host overrides | 4 (chair, graphy, jelly, jellysee .herro.me) | 4, same values | match |
| Domain overrides | 0 | 0 | match |
| Resolver ACLs | WireGuard 192.168.3.0/24, OpenVPN implicit | wireguard-remote, openvpn-remote | mapped (both explicit) |
| Hide identity and version | on | on | fixed in this PR (`version.bind` and `id.server` now answer empty on staging) |
| DHCP registration in DNS | off | off | match |
| Custom options | empty | empty | match |
| DNS forwarder | off | Dnsmasq serves DHCP only, DNS port 0 | mapped |
| System DNS servers | 1.1.1.1, 8.8.8.8 | 1.1.1.1, 8.8.8.8 (image) | match |
| Dynamic DNS | 1: noip-free frijoles.ddns.net on Internets | 0 | dropped. The name resolves to nothing (1.1.1.1 and 8.8.8.8, 2026-12-15), so the free host has lapsed, and the AT&T address is pinned to the cloned MAC. |

### VPN and certificates

| Object | pfSense | OPNsense | Status |
|---|---|---|---|
| WireGuard tunnels | 1: tun_wg0 192.168.3.1/24, port 51820 | WG-REMOTE, same address, port and key | match. MTU 1420 instead of 1500 (mapped, the laptop runs 1420). Key from 1Password "OPNsense WireGuard"; public key verified `yMFpw30T...`. |
| WireGuard peers | 1: Laptop 192.168.3.2/32, keepalive 25 | the same | match. Last handshake 15 s before the audit. |
| OpenVPN servers | 1: ovpns1 UDP4 1194, TLS plus local password, tls-crypt, 192.168.2.0/24, pushes 192.168.1.0/24, DNS 192.168.2.1, GCM ciphers, SHA256 | "OpenVPN remote access", same CA, certificate, tls-crypt key, network, routes, DNS, ciphers and digest | fixed. It was a manual GUI step (old A10); the role now creates it, before the firewall rules that need it. On staging the instance runs with status ok. Used: ladino connected on 2026-11-10. Differences forced by the module: bind to all addresses (only the WAN rule admits 1194); automatic mssfix with tun-mtu 1400 (pfSense 1360); no AES-256-CBC fallback for pre-2.4 clients; no fast-io, explicit-exit-notify or 3600 s inactivity push. |
| OpenVPN clients, overrides | 0 | 0 | match |
| IPsec | 0 tunnels (empty mobile client section) | 0 | match |
| CA | Nebulis-CA, with private key | Nebulis-CA, **certificate only** (role) | mapped. The router only verifies client certificates; the CA key stays out of it. |
| Certificates | 5 | openvpn_real (role), web GUI core.home.arpa (image) | mapped. webConfigurator default is replaced by a core.home.arpa certificate. User certificates ladino and Damians Cert belong to the client side. terrdonis_oppon_soaris is referenced by nothing: dropped. |
| CRL | 1, internal, nothing revoked | none | dropped, nothing to revoke |
| Server certificate expiry | openvpn_real: 2027-12-10 | same certificate | match (renew before then) |

### System, users, packages

| Object | pfSense | OPNsense | Status |
|---|---|---|---|
| Hostname, domain | core.home.arpa | core.home.arpa | match (Loki label) |
| Time zone | US/Pacific | America/Los_Angeles | match (same zone) |
| NTP | ntpd defaults, 2.pfsense.pool.ntp.org | ntpd defaults, opnsense pool | mapped |
| Users | admin (root), ladino, damian; ladino and damian in admins | root, ladino, damian, with their **pfSense bcrypt hashes** (image) | fixed. The users were missing, and OpenVPN authenticates against them. Admin rights not carried (mapped): root is the only administrator, with its password in 1Password "OPNsense root". |
| Groups | admins, all | admins (root) | mapped |
| API keys | REST API package key ("for assigning IPs for labctl") | OPNsense API key for Ansible, 1Password "OPNsense API" | mapped. labctl still calls the pfSense REST API: **open (D5)**; the in-repo consumers (version reader, syslogd heal) are switchable by flag. |
| SSH | on, all interfaces (WAN blocked by rules), passwords allowed | on, LAN only, root by key only | mapped, stricter |
| Web GUI | HTTPS, alternate hostnames suchmuchwow.fun and s | HTTPS with a core.home.arpa certificate | dropped. The alternate names are an old DNS-rebinding allowlist entry. |
| Console | video, serial 115200 | video first, serial second | match |
| Hardware offloads | TSO and LRO off, checksum offload on | TSO, LRO and checksum offload off (OPNsense default) | mapped |
| Crypto, powerd | aesni; powerd off | aesni built in; powerd off | match |
| System tunables | none customised | none | match |
| Table entries | 400000 (pfBlockerNG) | default | dropped with pfBlockerNG |
| earlyshellcmd | `service wireguardd start` (pfSense package workaround) | none | dropped (WireGuard is native) |
| Cron | system and package jobs | OPNsense's own | mapped |
| Notifications | none | none | match |
| SNMP | community set, service not enabled | none | match (off on both) |
| Remote syslog | UDP 192.168.1.232:5514, RFC 5424, everything | TCP 192.168.1.232:5514, RFC 5424 | mapped (vector-aggregator TCP listener) |
| Packages | pfBlockerNG 3.2.8 (disabled), OpenVPN client export, WireGuard, REST API, Service Watchdog | built-in OpenVPN export, WireGuard, API; os-node_exporter; Monit | pfBlockerNG dropped (disabled). Service Watchdog: **fixed**, Monit now restarts syslog-ng (see Findings). |
| Traffic shaper | 1 FAIRQ root queue on WAN (920 Mb), no child queues, `pfctl -sq`: "No queue in use" | none | dropped, inert |
| Captive portal | none | none | match |
| UPnP and NAT-PMP | enabled on LAN, **0 active mappings** | none | dropped (D3). Nothing uses it today. |
| IGMP proxy | none | none | match |

## Findings fixed in this PR

1. **The role never created a port forward.** In `port_forwards.yml` the
   `{% set %}` line left a leading space, so the "rule differs" value rendered
   as `" True"`, and `| bool` reads that as False. Staging had none of the six
   forwards after runs that reported changed=0. The unit test stripped the
   string before comparing, so it passed against the bug. The test now
   evaluates the task's real `when:`: it failed on the old template and passes
   on the fix. On staging all six now exist.
2. **NAT reflection** was off (OPNsense's system default). Each forward now
   sets `purenat`, as pfSense does.
3. **OpenVPN in IaC.** CA (certificate only), server certificate and key,
   tls-crypt key and instance, from role files and 1Password "OPNsense
   OpenVPN". `openvpn.yml` runs before `firewall.yml`, so the first role run
   on a fresh image has the openvpn interface group the rule guard asserts.
   This also removes the manual GUI step behind the Codex ordering comment on
   #324.
4. **Users ladino and damian** are carried into the image with their pfSense
   password hashes (`mkconfig.py --pfsense-config --users`). OpenVPN
   authenticates against them, and the API cannot set an existing hash.
5. **Service Watchdog becomes Monit.** The role adds a syslog-ng process check,
   enables Monit and starts it. `monit/service/reconfigure` does not start a
   stopped Monit on 26.7: tested in the VM, syslog-ng stayed dead until Monit
   was started. Then two kills of syslog-ng were each restarted, in about 110 s
   and about 120 s.
6. **Unbound hides its identity and version**, as on pfSense.
7. **Logged VPN to LAN rule**, as on pfSense.
8. **The WireGuard key in the image is the real one** (pfSense tun_wg0), no
   longer a throwaway.
9. **1Password items created** (P2, P3 and more): "OPNsense API" (key, secret),
   "OPNsense WireGuard" (private_key), "OPNsense OpenVPN" (server_key_b64,
   tls_key_b64), "OPNsense root" (password). `scripts/run-opnsense.sh` reads
   them through `cached_op_read`.

## Verification

- Staging VM 254 converged from this branch: run 1 failed on the OpenVPN
  fallback cipher (removed), run 2 changed 8, then changed=0. The 12-14
  "STAGING-ONLY dummy" OpenVPN instance held UDP 1194, so it was deleted;
  after that the real instance reports status ok. After the Unbound and Monit
  additions: changed 2, then changed=0 twice.
- API read-back on staging: gateway, 4 host overrides, 2 ACLs, WireGuard
  server and peer, 10 filter rules plus the automatic set, 6 port forwards
  with `purenat`, the OpenVPN instance with Nebulis-CA, openvpn_real and the
  tls-crypt key, Monit with the syslog-ng check, the syslog destination over
  TCP, node_exporter on the LAN address.
- Rebuilt image: `cfg-fw4b.xml` sha256 `3b1ca8b0...a549`, `preseed-fw4b.raw`
  `36b57ca15622f1c8a6053c8a44462e26a060d1ef76a965408d43eaa5dcd1eb51`, writer
  `writer-fw4b.img` `db4abc6ecccabf5ce71a98fc305a0ab671337a81cae0b94e872c8a7c22e3130f`.
- Hands-off writer in the VM: UEFI self power-off at 132 s, `GATE PASS`,
  OPNsense first in BootOrder; first boot to API 200 with TLS verified in
  41 s. Read back: users root, ladino and damian (not admins), WAN igb0 MAC
  00:e0:97:1d:49:56, LAN .254, WireGuard up with the real public key, DHCP
  off. Legacy BIOS: self power-off at 125 s and 126 s (two runs), `GATE
  PASS`, boot to login in 74 s.

## Not knowable until the real WAN is attached

- Whether the AT&T gateway hands 23.121.22.36 to the cloned MAC. Passthrough
  normally keys on the MAC, but that is the BGW's setting, and it cannot be
  read from here.
- How OPNsense handles the WAN lease's DHCP server-id 192.168.1.254, inside
  the LAN subnet. pfSense holds a host route for it on igb0.
- Inbound reachability: WireGuard 51820, OpenVPN 1194 and the six forwards
  from outside, and NAT reflection from LAN to 23.121.22.36.
- Whether ladino's OpenVPN profile names frijoles.ddns.net (dead) or the IP.
  It connected on 2026-11-10, so most likely the IP.
- ladino's and damian's passwords: the hashes are carried byte for byte, but
  only a real login proves them.

## Open, outside IaC

- **D5, labctl** still uses the pfSense REST API ("for assigning IPs") and
  breaks at cut-over unless it is ported to the OPNsense API.
- **Comcast on OPT1** still holds a live lease. If the service is not really
  cancelled, D1 needs revisiting.
