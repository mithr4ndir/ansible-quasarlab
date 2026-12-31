# opnsense

Configures the OPNsense router through its REST API: gateways, DNS, DHCP,
WireGuard, OpenVPN, firewall rules, port forwards, remote syslog, Monit and
node_exporter. Applied by `playbooks/opnsense.yml` through
`scripts/run-opnsense.sh`. No timer runs it.

## How to run it

Merging changes nothing on the router. A person runs it, dry run first:

```bash
scripts/run-opnsense.sh --check   # read what would change
scripts/run-opnsense.sh           # change core1
ssh root@192.168.1.3 pair-sync    # copy it to core2 now, not within the hour
deploy-on-merge ack opnsense.yml  # clears MergeNeedsManualRun
```

- It talks to the shared address and stops before any change unless core1 holds
  it. On the standby a run would turn DHCP on, and two DHCP servers would answer.
- **`opnsense_port_forwards` is the complete list.** Any other forward on the
  router is deleted, also one made in the web GUI. An empty list is refused.
- Everything else is only added or updated. A rule, lease or host override
  dropped from `defaults/main.yml` must still be deleted on core1 by hand.
- "OpenVPN tls-crypt key" can report a change when only the comment lines around
  the key differ.

## The pair

| | Address |
|---|---|
| core1 | 192.168.1.3 |
| core2 | 192.168.1.4 |
| shared, held by the router in charge (CARP) | 192.168.1.1 |

- WAN and DHCP run only on the router in charge.
- Open connections are copied to the other router (pfsync), so they survive a takeover.
- **Change settings on core1 only.** `pair-sync` copies them to core2 every hour.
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
