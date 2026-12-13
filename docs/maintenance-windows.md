# Maintenance windows

Operator requirement, 2026-12-13: "We should have maintenance windows for the servers
when they get patched, make sure the alerts are muted, and servers don't all restart at
the same time, at least the ones that are in cluster form."

## Why

| When | What happened | Cause |
|---|---|---|
| 2026-12-10 03:00 UTC | All three control-plane nodes rebooted together. etcd lost quorum for about 2 minutes. | unattended-upgrades `Automatic-Reboot` at 03:00 on every host (fixed for k8s in #256) |
| 2026-12-12 20:36 and 20:48 UTC | pve, then pve2, rebooted 12 minutes apart. Every guest went down with its host. k8cluster2 and k8cluster3 went together because both run on pve2. | A by-hand `apt-get dist-upgrade` and reboot of each host, from command-center1 (Proxmox task log: `stopall` then `startall` on each node) |
| 2026-12-13 | The static `nightly-reboot` mute (03:00 to 03:30 on every Discord route) hid a real CrowdSec outage. | A time mute covers every alert, not only the hosts that reboot |

## Rules

1. **No host reboots itself.** `unattended_upgrades_auto_reboot` is false everywhere.
   Packages still install every day. A reboot happens only in the host's window.
2. **One window at a time, and no two members of a cluster in one window.** The Kubernetes
   window holds all three nodes, but `k8s_rolling_reboot.yml` reboots one at a time with
   etcd and API gates, so only one is ever down.
3. **A Proxmox window is also a window for every guest on that host.** It refuses to start
   while the host runs two members of one cluster, or runs command-center1.
4. **Mute with silences, not time intervals.** Each run creates Alertmanager silences for
   the hosts it touches, for the window's length, and expires them when its gates pass.
   Anything else that breaks during the window still alerts.

Clusters (`maintenance_clusters`): k8s control plane (k8cluster1-3, also etcd, and where
Alertmanager runs), HAProxy pair nginx1/nginx2 (API VIP 192.168.1.20), PBS pair
pbs1/pbs2, Proxmox pve/pve2.

## Proposed slots (UTC)

All slots start at 11:30 UTC (03:30 Pacific), after the 10:00 UTC backups.

| Window | Class | When | Length | Hosts |
|---|---|---|---|---|
| standalone | standalone | Tuesday 11:30 | 150 min | authentik, jellyfin, llm1, musicbot, npm, postgresql, timescaleDB, uptime-kuma, wazuh |
| k8s | k8s | Wednesday 11:30 | 120 min | k8cluster1, k8cluster2, k8cluster3 (one at a time) |
| nginx1 | lb | Thursday 11:30 | 60 min | nginx1 |
| nginx2 | lb | Thursday 13:00 | 60 min | nginx2 |
| pbs1 | pbs | Friday 11:30 | 60 min | pbs1 |
| pbs2 | pbs | Saturday 11:30 | 60 min | pbs2 |
| pve | proxmox | 1st Sunday of the month, 11:30 | 120 min | pve and its guests |
| pve2 | proxmox | 3rd Sunday of the month, 11:30 | 120 min | pve2 and its guests |

Not in any window: **command-center1** (it runs the windows; reboot it by hand) and
**truenas** (a NAS reboot stops every NFS and iSCSI client).

The schedule is data, in `group_vars/all/maintenance_windows.yml`.
`tests/test_maintenance_windows.py` checks it with systemd's own calendar parser: no
overlap between any two windows, no two cluster members on the same day (the nginx pair
excepted, 30 minutes apart), the Proxmox hosts never in the same week, no start between
09:00 and 11:00 UTC, every window at least monthly.

## One run

`scripts/run-maintenance-window.sh <window>`, from `ansible-maintenance@<window>.service`,
runs `playbooks/maintenance-window.yml -e maintenance_window=<window>`:

1. **Refuse** unless the window exists. For a Proxmox host, read `qm list` and refuse if it
   runs two members of a cluster or runs command-center1.
2. **Silence** each host it will touch (guests of a Proxmox host included), one silence per
   label, because Alertmanager ANDs the matchers of a silence:
   - `instance =~ "<host>(:[0-9]+)?"`: node_exporter targets use the inventory name.
   - `node = "<host>"`: Kubernetes node alerts, and for a Proxmox host, `PveGuestDown`
     for all its guests.
   - `alertname = PveGuestDown, name = "<host>"`: the guest itself.
   - For a Proxmox host also `instance =~ "<its IP>:[0-9]+"` (the PVE exporter).
   Each comment names the window and the run ID, which is also in the log file name.
3. **Patch** (`apt dist-upgrade`, `NEEDRESTART_MODE=l`), then **reboot only if needed**:
   `/var/run/reboot-required`, or on Proxmox also a newer installed kernel than the
   running one. One host at a time.
   - k8s: patch only, then `k8s_rolling_reboot.yml` (gate, cordon, drain, reboot, gate,
     uncordon, `serial: 1`), unchanged from #266.
   - proxmox: quorum and both nodes online first, then HA maintenance mode on, wait for HA
     guests to leave, reboot, wait for every guest that was running to run again, HA
     maintenance mode off (always, even on failure).
4. **Gate** every touched host, guests included:

   | Class | Gate |
   |---|---|
   | standalone | SSH, node_exporter answers on 9100 |
   | k8s | `k8s_reboot_gates.yml`: nodes Ready with this boot ID, etcd and API pods ready and newer than the reboot, `/readyz` on the node, all etcd members voting and healthy, HAProxy reports the backend UP |
   | lb | haproxy and keepalived active on both, the VIP held exactly once, `/readyz` through the VIP. Before touching one, the same on the other. |
   | pbs | `/mnt/datastore/lab` mounted, PBS lists datastore `lab` |
   | proxmox | Quorate, both nodes online, no node in HA maintenance mode |

5. **Expire** the silences.

If any step fails, the run stops there and the silences run to the end of the window, so a
broken host stays muted for at most the window's length. The failure itself is reported:
the runner writes `ansible_playbook_success{playbook="maintenance-window.yml:<window>"}`,
which `AnsiblePlaybookFailed` reads and no silence matches.

`--check` runs every read (placement, quorum, gates, pending packages) and changes nothing:
no silence, no package, no reboot, no HA maintenance mode.

## Timers and the other runs

- `roles/cmd_center` installs `ansible-maintenance@.service` and one
  `ansible-maintenance-<window>.timer` per window. They stay **disabled** until
  `maintenance_windows_timers_enabled: true`. `cmd_center.yml` is operator-run, so merging
  deploys nothing.
- The runner follows `run-proxmox.sh`: repo pinned to `origin/main`, 1Password kill switch
  and quota preflight, the vault-held Proxmox token, ARA label, cached inventory fallback,
  run log, metrics. It reads no op-cached secret of its own.
- It holds an exclusive lock for the whole run. A second window that comes due while one
  runs fails loudly instead of running late.
- While the lock is held, `run-proxmox.sh` and `run-security.sh` run with
  `--limit all:!<window hosts>`. A rebooting host does not fail their runs, and they do not
  reconfigure a host halfway through its window. A window that died leaves no stale
  exclusion, because the host list only counts while the lock is held.

## What stops today

Checked read-only on 2026-12-13:

- **pve2 window refuses.** pve2 runs k8cluster2 and k8cluster3, and command-center1.
  Migrate one control-plane node and command-center1 to pve first (terraform-quasarlab and
  k8s-core's call).
- **k8s window stops at the placement check** in `k8s_rolling_reboot.yml`, for the same
  reason. Rebooting the guests one at a time is still safe, so the operator can run it by
  hand with `-e k8s_rolling_reboot_ack_shared_host=pve2`, as #266 designed. The timer does
  not pass that flag.
- No host has `/var/run/reboot-required` right now (k8s nodes, LBs, PBS), and both Proxmox
  hosts run their newest kernel, so the first run should patch and reboot nothing.

## Alertmanager

Once the timers are on and one window of each class has run, remove the `nightly-reboot`
time interval and every `mute_time_intervals: [nightly-reboot]` in k8s-argocd
`infrastructure/monitoring/alertmanager-config.yaml`. Nothing reboots at 03:00 any more,
so the mute only hides real alerts. That is a separate k8s-argocd PR, to merge after this
one is deployed.

There is no Discord note at window start and end: `discord-alert-proxy` only accepts
Alertmanager webhooks, so a note would have to be a fake alert. The silences and the run
log record each window instead.

## Rollout

1. Merge. The hourly timer pushes the new unattended-upgrades config: no host reboots
   itself from then on. `RebootRequired` keeps reporting pending reboots.
2. Run each window once by hand with `--check`, then for real, in its slot:
   `ansible-playbook playbooks/maintenance-window.yml -e maintenance_window=nginx1 --check`
3. Set `maintenance_windows_timers_enabled: true` and run `cmd_center.yml --tags ansible_timers`.
4. Merge the k8s-argocd PR that removes the `nightly-reboot` mute.
