# opnsense

Configures the OPNsense router through its REST API: gateways, DNS, DHCP,
WireGuard, OpenVPN, firewall rules, port forwards, remote syslog, Monit and
node_exporter. Applied by `playbooks/opnsense.yml` through
`scripts/run-opnsense.sh`. No timer runs it.

## Do not run it for now

The router is a pair since 2026-12-29 and this role does not know that yet. A
run would turn DHCP on at the standby, so two DHCP servers would answer on the
LAN. Teach the role about the pair first, then remove this section and the
warnings in `AGENTS.md`, the root `README.md`, `docs/runbooks.md` and
`docs/upgrades/opnsense-migration.md`.

## The pair

| | Address |
|---|---|
| core1 | 192.168.1.3 |
| core2 | 192.168.1.4 |
| shared, held by the router in charge (CARP) | 192.168.1.1 |

- WAN and DHCP run only on the router in charge.
- Open connections are copied to the other router (pfsync), so they survive a takeover.
- **Change settings on core1 only.** `pair-sync` copies them to core2 every hour.
- The role never deletes a port forward. After dropping one from `defaults/main.yml`,
  delete it on core1 too (Firewall, NAT, Destination NAT) and press Apply.
- Measured by pulling the power: takeover 18 s, return 14 s.

core2 is the box that ran pfSense until 2026-12-28, so there is no way back to
pfSense.

## What is not in this repo yet

The pair settings and `pair-sync` are not managed here. The alerts are in
k8s-argocd: `RouterExporterDown`, `RouterSettingsSyncStale` and
`RouterSettingsDrift`.

## More

- Values and the reason for each: `defaults/main.yml`.
- How the move from pfSense went: `docs/upgrades/opnsense-migration.md`.
- Logs: "Router syslog" in `docs/runbooks.md`.
