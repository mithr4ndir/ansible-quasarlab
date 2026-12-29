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
| standalone | standalone | Tuesday 11:30 | 150 min | authentik, jellyfin, llm1, musicbot, npm, postgresql, scanner1, uptime-kuma, wazuh |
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

1. **Refuse** unless the window exists. For a Proxmox host, plan the evacuation (below),
   refuse if it cannot be done safely, then refuse if the guests that stay still include two
   members of a cluster or command-center1.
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
   - proxmox: evacuate (below), then quorum and both nodes online, stop the HA guests on the
     host, HA maintenance mode on, reboot, HA maintenance mode off and HA guests started again
     (always, even on failure), wait for every guest that was running and every iSCSI target
     that was logged in, gate, then bring the evacuated guests back. HA guests are stopped
     first because maintenance mode moves started ones live, across CPU vendors (#410).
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

A dry run is `ansible-playbook playbooks/maintenance-window.yml -e maintenance_window=<window>
--check`. It runs every read (placement, quorum, gates, pending packages, the evacuation plan)
and changes nothing: no silence, no package, no reboot, no HA maintenance mode, no migration.
The runner script takes only a window name and always runs for real.

## Evacuating a Proxmox host

A host reboot stops every guest on it. Before patching, the window moves off the host every
control-plane member beyond the first (in `maintenance_clusters` order) and command-center1,
and brings them back after the host passes its gates. Planned by
`playbooks/filter_plugins/mw_evacuation.py`, settings `maintenance_evacuate_*` in
`group_vars/all/maintenance_windows.yml`.

Only a Proxmox window plans anything. In every other window (standalone, k8s, lb, pbs) the
plan is empty, and the two localhost evacuation plays end at their first task, a `meta:
end_play`. That task has to come first because ansible-core templates `delegate_to` before
it evaluates `when`. Without it, a task that `when` skips still fails with "Empty hostname
produced from delegate_to", which is how the standalone window failed on 2026-12-15.

Order: shut down sheddable guests on the target if memory is short, move command-center1,
move each control-plane member (`serial: 1`), patch and reboot, then the members back
(`serial: 1`), command-center1 back, and the shed guests started.

Per control-plane move: gates from `k8s_reboot_gates.yml`, then a soak of
`maintenance_evacuate_soak_seconds` (300) in which `/readyz` through the VIP must answer
every 10 seconds without a single miss.

**Live or offline.** pve is an Intel Xeon E5-2678 v3, pve2 an AMD Ryzen 9 5950X. A VM moves
live only between same-vendor hosts, which this cluster does not have. So every move across
the two is offline, whatever the cpu type.

**x86-64-v3 does not change that** (2026-12-16, `docs/upgrades/pve9.md` 0.0):
- Every guest runs x86-64-v3, and five of six moved live from pve2 to pve still
  kernel-panicked within 1 to 3 minutes (`kvm_kick_cpu`).
- A guest patches its KVM hypercalls at boot to VMMCALL (AMD) or VMCALL (Intel), and on
  the other vendor that faults.
- `maintenance_evacuate_cross_vendor_cpu_types` is empty and `maintenance_evacuate_cross_vendor_live`
  is false, and `tests/test_maintenance_evacuation.py` keeps them so.
- Never use HA node maintenance mode for these hosts either, because it live-migrates.

So:
- a control-plane member moves offline: cordon, SQLite apps off, drain, shut down, migrate,
  start, gates with the boot-ID proof, uncordon, soak. One etcd member is down for a few
  minutes, as in a rolling reboot.
- command-center1 cannot, because shutting it down kills the run: the window refuses.
  Move it offline by hand from a laptop before the window (`qm shutdown 105`,
  `qm migrate 105 <target>`, `qm start 105`), with its disk parked on `truenas-plugin`
  first (online `qm disk move`), so the migrate moves only the config.

**Disks.** Disks on `maintenance_evacuate_shared_storages` stay put. Node-local disks move with
`--with-local-disks --targetstorage`, mapped by `maintenance_evacuate_local_storage_map`, and
return to the storage they came from. The k8cluster2/3 etcd
disks are on `ssd_1`/`ssd_2`, local to pve2: about 8G of data over the 10G migration network (10.10.12.0/24, shared with iSCSI). Every move passes
`--bwlimit maintenance_evacuate_bwlimit_kib` (512000 KiB/s, about 4 Gbit/s), because
datacenter.cfg sets no migration limit and an unthrottled copy would starve the iSCSI
disks of every VM. The target storage must have room for each disk at its full virtual
size (a thin pool can fill to that), checked in the plan before anything else.

**Memory.** The target must keep `maintenance_evacuate_reserve_gib` (8) free after the moved
guests arrive, counted at their full memory (balloon is off). If not, guests in
`maintenance_evacuate_sheddable` (llm1) on the target are shut down for the window, only as
many as needed; if that is still not enough, the window refuses before changing anything.
Node memory as Proxmox reports it includes the ZFS ARC on hosts that use ZFS, so free memory
reads low and the plan errs toward shedding or refusing, never toward overcommitting.

**command-center1 moving itself.** The migration runs with `async` on the source Proxmox host
and is polled from there, so the `qm migrate` process does not depend on the SSH session that
started it. A live migration keeps the VM running and its TCP connections survive the
switchover pause. This applies only to a same-vendor pair, which this cluster does not have.
Across pve and pve2 the window refuses on command-center1 (above).

**Failure.** A failed move stops the run and says where the VM is and whether the node is
cordoned. The VM is not moved back automatically. The SQLite apps follow the rolling reboot's
rescue: once their old pods were confirmed gone they are scaled back (the node is cordoned, so
they start elsewhere) and the Argo CD deny window removed; otherwise they stay at 0 and the
message says how to bring them back and when the window expires. If the
host fails its gates, the moved guests stay running on the other host.

**HA resources** (jellyfin, vm:115) and guests with a passed-through device are refused:
`qm migrate` on an HA resource hands off to the HA stack and returns before the move ends.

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

**Since 2026-12-29 command-center1 runs on pve**, with its root disk on `truenas-flash`. The
windows refuse on the host that runs it, so that is now the **pve** window, not pve2. Move it
offline by hand from a laptop first (`qm shutdown 105`, `qm migrate 105 pve2`, then
`qm start 105` on pve2). Only the config moves, so it is down for about 30 seconds. It now
depends on the NAS: shut it down before any NAS reboot and run that work from a laptop.

Checked read-only on 2026-12-13, when command-center1 was still on pve2:

- **pve2 window refuses on command-center1.** k8cluster3 would move offline, but
  command-center1 would have to move live from AMD to Intel, which is never safe
  (`docs/upgrades/pve9.md` 0.0: x86-64-v3 does not fix it). Move it to pve offline, by hand
  from a laptop, before the window. It is down a few minutes each way.
  With command-center1 out of the way, pve2's plan is: k8cluster3 offline to pve (its etcd disk
  ssd_2 to SSD1), and back after.
- **k8s window stopped at the placement check** in `k8s_rolling_reboot.yml`, for the same
  reason, and failed that way on 2026-12-16. Rebooting the guests one at a time is still
  safe, so the window now imports the playbook with `k8s_rolling_reboot_guests_only: true`
  and the check passes there. A hand run of `k8s_rolling_reboot.yml` still stops until the
  operator passes `-e k8s_rolling_reboot_ack_shared_host=pve2`, as #266 designed. Proxmox
  host windows never import it and refuse a shared host on their own.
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
