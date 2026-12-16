# Session report, 2026-12-15 to 2026-12-16

One long operator session across the Phase 5 upgrade program. This report lists
every finding, fix and change, each in its own section. Times are UTC unless a
section says otherwise. The ledger of record is
`~/discoveries/lab_expert_council/reports/upgrades.md` on command-center1.

## Summary

| Area | Item | Outcome | PRs |
|---|---|---|---|
| Observability | TrueNAS storage dashboard rendered empty | Fixed | k8s-argocd#323 |
| Observability | 13 dashboards defaulted to a datasource that no longer exists | Fixed | k8s-argocd#326 |
| Observability | No view of per-VM configuration | Collector and dashboard live | ansible-quasarlab#365, k8s-argocd#325 |
| Observability | Gate-8 follow-ups (old storage metrics, Wazuh datasource) | Merged | ansible-quasarlab#352, k8s-argocd#321, k8s-argocd#322 |
| Storage | tank mirror-2 write latency outlier | Root caused: Inland SSDs. Replace all five | ansible-quasarlab#193 (issue) |
| Storage | Capacity map and two-pool design | Planned, merged behind a flag | ansible-quasarlab#361, #362, #363; terraform-quasarlab#58 open |
| Storage | Miami on-site drive swap plan | Written | in docs/upgrades/tank-split.md |
| Proxmox | CPU type host to x86-64-v3 on every VM | Applied, all guests rebooted except k8cluster3 | terraform-quasarlab#59, ansible-quasarlab#364 |
| Proxmox | Live migration Intel to AMD | Proven both ways, 0 lost pings | none |
| Proxmox | Terraform apply rebooted two staging VMs | Incident, fix pending | follow-up PR |
| Proxmox | PVE 9 prerequisites | Merged | ansible-quasarlab#354, #355, #356 |
| Proxmox | PVE 9 window on pve2 | Planned and approved, gated on Kubernetes | none yet |
| Kubernetes | 1.37.4 upgrade | k8cluster2 and k8cluster1 done, k8cluster3 in progress | ansible-quasarlab#358, k8s-argocd#324 |
| Networking | OPNsense parity with the current router | Merged | ansible-quasarlab#359, #360 |
| Networking | Jellyfin playback pauses | Root caused: single-stream WAN throughput | ansible-quasarlab#366 |
| Networking | npm SSH host key mismatch on the laptop | Explained, needs operator confirmation | none |
| Process | Three firing AnsiblePlaybookFailed alerts | Open | ansible-quasarlab#330 (one of them) |
| Workstation | Voice dictation and headset setup | Configured | none |

Stat for context: 196 pull requests were merged across the lab repos from
2026-12-01 to 2026-12-16, 18 of them on 2026-12-16. November had 20.

| Repository | Merged since 2026-12-01 |
|---|---|
| ansible-quasarlab | 112 |
| k8s-argocd | 54 |
| terraform-quasarlab | 20 |
| claude-config | 6 |
| truenas-config-backup | 3 |
| resume | 1 |

---

## 1. Observability and Grafana

### 1.1 TrueNAS storage dashboard rendered empty

**What we found.** Platform / TrueNAS storage and drive health (uid
`nas-truenas-storage`) showed no data in any panel. Its datasource variable had
`"current": {}`. It was the only dashboard with no default at all, so Grafana
had nothing to resolve the panels against.

**Why it mattered.** It is the dashboard for drive health and SMART identity,
and we needed it to look at the Inland SSD latency problem.

**What we did.** k8s-argocd#323 set the default to the real datasource
(`text: Prometheus`, `value: prometheus`).

**Verification.** Argo rolled the ConfigMap. Grafana served the new JSON, read
back through the Grafana API.

**Status and follow-ups.** Done.

### 1.2 Thirteen dashboards defaulted to a datasource that no longer exists

**What we found.** 13 dashboards defaulted their datasource variable to
`Prometheus-K8s`, a datasource name that no longer exists. They only rendered
because Grafana falls back to the default datasource. The per-VM configuration
work spotted it first on Platform / Proxmox VMs.

**Why it mattered.** Same class of bug as 1.1. Any change to the default
datasource would have blanked all 13.

**What we did.** k8s-argocd#326 pointed every one at the real datasource
(name `Prometheus`, uid `prometheus`). 18 lines in 13 files. No query, panel or
other variable changed. No file in the repo mentions `Prometheus-K8s` any more.

**Verification.** Every dashboard JSON in the ConfigMaps parses. The repo's CI
tests and `kubectl kustomize` pass. CI green, merged.

**Status and follow-ups.** Done.

### 1.3 Per-VM configuration collector and dashboard

**What we found.** No dashboard showed how each VM is configured. The Proxmox
dashboards show load and health only. The pve exporter has no CPU type, machine
type, BIOS, OS type, agent flag, bridge, VLAN or pending changes.

We also found a pitfall: `qm config <id>` without `--current` merges pending
changes into its output. It reported k8cluster1 as x86-64-v3 while the VM was
still running `host`.

**Why it mattered.** The CPU type rollout needed a way to see, per VM, what is
running and what is only pending.

**What we did.**
- ansible-quasarlab#365 adds the role `roles/monitoring/pve_guest_config`.
  - A timer runs every 5 minutes on pve and pve2.
  - It reads `/etc/pve/nodes/<node>/{qemu-server,lxc}/*.conf` directly. The top
    section is the running config, and the `[PENDING]` section is what
    `qm pending` lists. This avoids the `qm config` pitfall above.
  - It exports only allowlisted keys. `sshkeys`, `cipassword`, `description`,
    `ipconfig` and `smbios1` never reach the textfile, and a test asserts that.
  - Metrics: `pve_guest_config_info`, `pve_guest_config_disks`,
    `pve_guest_config_pending` and `pve_guest_config_last_run_timestamp_seconds`.
- k8s-argocd#325 adds:
  - the dashboard Platform / Proxmox guest configuration (uid
    `platform-proxmox-guest-config`);
  - the alert `PveGuestConfigMetricsMissing`, which routes through Alertmanager
    to Discord, with promtool unit tests.
- Both PRs merged, the collector first. We did not wait for the hourly run. We
  ran `playbooks/monitoring.yml --limit pve,pve2` once from command-center1,
  using the wrapper's environment.

**Verification.** The run ended with `failed=0` on both hosts. The timer is
active on both, and the textfile has 76 lines on pve and 39 on pve2. Prometheus
returned the new series within a minute.

| Host | CPU type | VMs, at first scrape |
|---|---|---|
| pve | x86-64-v3 | 12 |
| pve | host | 5 |
| pve | x86-64-v2-AES | 1 |
| pve2 | x86-64-v3 | 8 |
| pve2 | host | 1 |

**Status and follow-ups.** Done. `tests/test_pve_storage_metrics.py` does not
run on Windows, because its fake sysfs names contain colons. It passes on
command-center1.

### 1.4 Gate-8 follow-ups

**What we found.** These were left over from the TrueNAS plugin swap:
- metrics, alerts and panels for the retired storage;
- a Wazuh OpenSearch datasource that cannot work, because the indexer listens on
  localhost only, by design.

**What we did.**
- ansible-quasarlab#352 dropped the old dataset metrics.
- k8s-argocd#321 retired the old storage alert and its panels.
- k8s-argocd#322 removed the Wazuh OpenSearch datasource.

**Verification.** CI green, merged.

**Status and follow-ups.** Done.

---

## 2. Storage and TrueNAS

### 2.1 tank mirror-2 write latency: the Inland SSDs

**What we found.** `ZfsVdevLatencyOutlier` fired on tank mirror-2. mirror-2 is
two Inland 4TB SSDs: sda in bay 1 (IB24AJ0004S00183) and sdd in bay 4
(IB24AJ0004S00059), firmware VE1R9004.

| Measure | Value |
|---|---|
| Vdev write p99 since 2026-12-14 | 0.66 to 0.84 s |
| The same, before | 0.04 to 0.30 s |
| Sibling vdevs | about 10 ms |
| Device mean await | 1 to 4 ms, normal |
| Writes slower than 67 ms, the two AJ drives | 0.54% and 0.69% |
| The same, the six other drives | 0.02 to 0.10% |
| COMRESET counter, both AJ drives | 332 |
| COMRESET counter, the others | 6 |

- SMART is clean: wear 1%, CRC errors 0. sdd has 3 lifetime command-hang resets.
- Ruled out: cable, slot, allocator, TRIM and scrub.
- Inland has no firmware release. VE1R9204 is the build with the known bus-drop
  problem, so do not flash it.
- Inland 4TB is a white-label QLC drive with a Realtek controller. The same VE1R
  firmware ships under other brands.

Full analysis: `~/discoveries/lab_expert_council/reports/tank-mirror2-latency.md`
on command-center1.

**Why it mattered.**
- Three AK drives from the same line already died:
  - IB24AK0004S00013, sdb, bay 2;
  - IB24AK0004S00064, sdc, bay 3;
  - IB24AK0004S00004, sde, bay 5.
- The AJ pair now shows the same family of tail latency.
- VM disks and the Kubernetes NFS share sit on this pool.

**What we did.**
- Decided to replace all five Inland drives and never put two Inlands in one
  mirror again.
- Accepted the alert as truthful, with no silence.
- Updated ansible-quasarlab#193, the issue for the RMA of the three dead AK
  drives.
- Wrote an RMA addendum, `~/rma-inland-ssd-2026-12-addendum.md`, next to the
  original RMA pack `~/rma-inland-ssd-2026-09-16.md`.
- Wrote the finding and the decision to the Memory Bank, project
  ansible-quasarlab.

**Verification.** Read-only Prometheus, SMART and kernel log evidence,
summarized above.

**Status and follow-ups.** The drives come out in Miami (2.3).

### 2.2 Capacity map and the two-pool design (tank split)

**What we found.** Capacity of tank on 2026-12-16:

| Item | Size |
|---|---|
| tank, total | 14.7T |
| tank, allocated | 5.06T |
| tank, free | 9.63T |
| tank/media | 4.66T, 92% of the data |
| VM disks, tank/proxmox_plugin | 289 to 309G used of 1.7T provisioned, 47 to 48 zvols |
| tank/isos | 59G, also holds TPM state of Windows VMs 101, 108 and 114 |
| tank/k8s | 51G: 14G live and 37G of snapshots |
| tank/files | 1.9G |

- tank has four mirrors, each 1.15 to 1.48T used.
- The log vdev is nvme0n1, an SN850X 4TB, with 108M in use.
- A second SN850X 4TB, nvme1n1, is unused.

**Why it mattered.** Small sync writes from VMs and Kubernetes share a pool
with bulk media and slow QLC drives. The two NVMe drives can host the
latency-sensitive data on their own.

**What we did.** Planned only. Every change is merge-inert behind
`tank_split_enabled: false` in `group_vars/all/tank_split.yml`.

- A new pool, `flash`, on the two SN850X drives. It starts on nvme1n1 alone.
  nvme0n1 is removed as tank's log and attached as a mirror only after VMs and
  tank/k8s leave tank.
- Datasets `flash/proxmox_plugin`, `flash/isos` and `flash/k8s`, an iSCSI
  target `proxmox-flash`, and PVE storage `truenas-flash`.
- Nightly replication from flash to `tank/replica`.
- Later, shrink tank with `zpool remove` of mirror-2 and mirror-3. That is
  feasible: all mirrors, ashift 12, device_removal enabled. It leaves about
  7.24T at about 66% full.
- PRs:
  - ansible-quasarlab#361, the role supports more than one storage;
  - ansible-quasarlab#362, runbook;
  - ansible-quasarlab#363, the TrueNAS side: `roles/truenas_tank_split`,
    `playbooks/tank-split.yml` and `docs/upgrades/tank-split.md`.
- #363 first failed ansible-lint (19 role var names without the role prefix).
  It also had a deadlock: retained `unusedN` copies kept extents on tank, so the
  log vdev could never be removed. The fix measures sync activity instead (ZIL
  commits per dataset, two samples 120 s apart).

**Verification.** #363: 31 tests, full suite 2179 passed, CI green on
ansible-lint, pytest and syntax-check. Merged with the flag off. Estimated move:
about 50 minutes in 8 batches.

**Status and follow-ups.** terraform-quasarlab#58 (`storage_pool truenas-flash`)
is not merge-inert, so it merges inside the tank-split window. That window runs
after the PVE 9 windows.

### 2.3 Miami on-site drive plan (week of 2026-12-21)

**What we found.** Bays 1, 3, 4 and 5 can be pulled after mirror-2 and mirror-3
are removed from tank. Bay 2 (sdb, AK 00013) is in mirror-1 with WD sdh, and it
cannot be pulled without a replacement.

**What we did.** Wrote the on-site section in `docs/upgrades/tank-split.md`.
- Remote prerequisites first: VM disks and isos moved, the log vdev removed,
  mirror-2 and mirror-3 removed.
- Then pull bays 1, 3, 4 and 5.
- For bay 2, buy one new 4TB 2.5" SATA TLC SSD before the trip. Run
  `pool.replace`, wait for the resilver of about 2.3T (1.5 to 2.5 hours), then
  pull.
- Carry both RMA documents and the five serials.

**Status and follow-ups.** If the windows slip, the pulls wait for the next
trip.

---

## 3. Proxmox and VMs

### 3.1 CPU type host to x86-64-v3

**What we found.**
- Every VM ran `cpu: host`.
- pve is an Intel Xeon E5-2678 v3 and pve2 is an AMD Ryzen 9 5950X.
- With `host`, a VM cannot live-migrate between them.
- The maintenance window planner refused to plan pve2 at all, because
  command-center1 could not move.

**Why it mattered.** Without live migration, every host window means shutting
guests down. x86-64-v3 still exposes AVX2, FMA and BMI2 to the guests.

**What we did.**
- terraform-quasarlab#59 changed the module default (`modules/proxmox/vm`
  `cpu_type`) from `host` to `x86-64-v3`. It was applied per stack through
  `tf-cached-secrets.sh`, with zero 1Password reads.

  | Stack | VMs changed |
  |---|---|
  | authentik | 1 |
  | command-center | 1 |
  | jellyfin | 1 |
  | kubernetes | 3 |
  | llm | 1 |
  | nginx | 2 |
  | pbs | 2 |
  | wazuh | 1 |
  | opnsense-stage | 2 |

  Nothing was added or destroyed.
- ansible-quasarlab#364 added `roles/pve/guest_cpu` for the hand-made guests
  and the templates. The 17:15Z hourly run applied it.
  - Already stopped, so nothing to reboot: 101, 106, 108, 114, and templates
    102, 9000, 9001 and 9002.
  - Running with the change pending: 100, 104, 107, 117 and 119.
- `qm reboot` applies a pending change. A reboot from inside the guest does
  not.

Staged reboots, one VM at a time from the laptop, each with Alertmanager
silences:

| VM | Host | Downtime |
|---|---|---|
| pbs2 (120) | pve2 | 34 s |
| pbs1 (103) | pve | 50 s |
| llm1 (121) | pve | 38 s |
| wazuh (116) | pve2 | 27 s |
| authentik (118) | pve2 | 23 s |
| jellyfin (115) | pve2 | 23 s |
| nginx1 (112) | pve | 24 s |
| nginx2 (113) | pve2 | 31 s |
| uptime-kuma (117) | pve | 46 s |
| musicbot (107) | pve | 36 s |
| timescaleDB (104) | pve | 38 s |
| postgresql (119) | pve | 38 s |
| npm (100) | pve | 41 s |
| command-center1 (105) | pve2 | about 30 s to SSH |

- None needed a forced stop.
- The Kubernetes VIP stayed up through nginx1 and nginx2: nginx1 held it while
  nginx2 rebooted.
- k8cluster1, k8cluster2 and k8cluster3 get their reboot inside the 1.37.4
  drains (4.1), so each node is drained once.

**Verification.** Every guest shows `cpu: x86-64-v3` in
`qm config <id> --current`, with nothing pending. Each guest's uptime proves it
really restarted. Inside k8cluster2, the guest flags show avx2, fma, bmi2 and
movbe.

**Status and follow-ups.**
- Only k8cluster3 is left, inside its drain.
- The nginx1 and nginx2 health check in the reboot procedure must test TCP 6443
  (haproxy). Neither VM runs a web server on 80 or 443.

### 3.2 Incident: a Terraform apply rebooted two staging VMs

**What we found.** The #59 apply rebooted opnsense-ddtest (250) and
opnsense-stage (254). That stack does not set `automatic_reboot = false`, so it
gets the provider default of `true`. The shared VM module already sets `false`.

**Why it mattered.** On a production stack, the same apply would have rebooted
production VMs without a window.

**What we did.** Both came back on x86-64-v3, and the incident is in the ledger.

**Status and follow-ups.** A PR sets `automatic_reboot = false` on the
opnsense-stage stack. Until it merges, re-plan that stack carefully before any
apply.

### 3.3 Live migration proven between Intel and AMD

**What we found.** It was not known whether a live move between the two hosts
works with the new CPU type.

**What we did.** Migrated authentik (118) from pve2 to pve and back, with
`qm migrate --online`, while pinging it from the laptop.

| Direction | Duration | Transfer speed | Pause | Pings lost |
|---|---|---|---|---|
| pve2 to pve | 15 s | 514 MiB/s | 84 ms | 0 |
| pve to pve2 | 17 s | 411 MiB/s | 73 ms | 0 |

**Verification.** The authentik health endpoint returned 200 afterwards. The
guest did not restart: `last -x` shows a single boot. Note that `qm status`
uptime counts the local QEMU process age, so it resets on every migration.

**Status and follow-ups.** Done. Maintenance windows can now move guests
instead of shutting them down.

### 3.4 command-center1 reboot with the expert sessions held

**What we found.** command-center1 (105) hosts herdr and all the expert
sessions. Rebooting it mid-work would cut every session.

**What we did.**
- Waited until no session was working.
- Saved the herdr layout and the agent list, plus the session ids, under
  `~/discoveries/lab_expert_council/reports/herdr-*-before-105-reboot*`.
- Stopped every SSH watcher pointed at the host.
- Ran `qm reboot 105` from pve2 directly from the laptop.

**Verification.**
- SSH was back in about 30 seconds, and `cpu: x86-64-v3` is current.
- No systemd unit failed.
- herdr restored 15 workspaces by itself and relaunched every agent with
  `claude --resume <original id>`, so no context was lost.

**Status and follow-ups.** Done. One run was affected: the 17:16Z hourly
ansible-proxmox run was preempted by the reboot. The next run applied #364.

### 3.5 PVE 9 prerequisites

**What we did.**
- ansible-quasarlab#354 removed truenas-iscsi from the evacuation's shared
  storages.
- ansible-quasarlab#355 retargeted the boot gate `wait-truenas-api` from REST
  to the WebSocket API and TCP 3260.
- ansible-quasarlab#356 is the pve2 window runbook (`docs/upgrades/pve9.md` 7.2).

**Verification.** The boot gate was checked live on both hosts: the drop-in is
present and new probe lines appear.

**Status and follow-ups.** Merged.

### 3.6 PVE 9 window on pve2: planning and decisions

**What we found.**
- The preflight is clean apart from the known items:
  - `systemd-boot` must be removed;
  - the `AnsibleInventory` `VM.Monitor` privilege stays FAIL by design until
    both hosts run 9;
  - the NVIDIA driver must be purged.
- Root has 28G free, and the LVM volume group has 16G free, enough for a 15G
  snapshot.
- Memory: pve has 125G with 85G free. pve2 had 71G in use.

**What we did.** The user approved pve2 first. Decisions:
- **Live-migrate to pve:**
  - command-center1, with its local disk (`--with-local-disks` to SSD1);
  - jellyfin;
  - wazuh;
  - authentik;
  - k8cluster3, after its drain.
- **Down for the window:** k8cluster2, drained first (option B), plus nginx2
  and pbs2. nginx1 keeps the VIP.
- **etcd** keeps two of three members all the time.
- **llm1 (121)** is shut down at window start and restarted after DONE. It is
  configured for 48G but used about 11G. A model load mid-window could have run
  pve out of memory. Without it, pve peaks around 78G.
- **Moving back** from pve (PVE 8) to pve2 (PVE 9) is supported live. Only 9 to
  8 is not.
- **Window silences** run until 20:48Z, with ids 3558bf4e, 23433213 and
  35d2ae3e.
  - There are three, matching on instance, node and name, for pve2 and VMs 105,
    109, 111, 113, 115, 116, 118, 120 and 121.
  - AnsiblePlaybookFailed is excluded from all three.
- **Ansible timers** are paused right before step 1.

**Status and follow-ups.** The window starts after the Kubernetes upgrade writes
its final DONE. pve stays on 8 until its own window.

---

## 4. Kubernetes

### 4.1 Kubernetes 1.36.8 to 1.37.4

**What we found.** The cluster was ready. etcd 3.6.17 and Calico 3.33.1 were
done the day before. ansible-quasarlab#358 carries `kube_version 1.37.4-1.1`
and the runbook.

**What we did.**
- Started on the user's go at 17:26Z.
- Order: k8cluster2, k8cluster1, k8cluster3. One node at a time, each with a
  fresh off-node etcd snapshot first.
- Each node's CPU-type reboot is folded into its drain: kubeadm and kubelet,
  then `qm reboot` while still cordoned, then verify, then uncordon.
- Before k8cluster3, k8s-argocd#324 scaled the six SQLite apps to 0: sonarr,
  radarr, prowlarr, bazarr, jellyseerr and qbittorrent. All six run on
  k8cluster3, and SQLite on NFS must not be evicted mid-write. A scale-to-1 PR
  follows k8cluster3.

**Verification.**
- **k8cluster2, done 17:34Z:**
  - v1.37.4, etcd 3.7.0, cold boot onto x86-64-v3;
  - etcd 3 of 3, uncordoned;
  - VIP soak 0 failures of 30, all gates pass, all pods back.
- **k8cluster1, done 17:45Z:** same checks, all pass. k8cluster3 was the etcd
  leader, so no leadership move was needed first.

**Status and follow-ups.** At the time of writing, k8cluster3 and the scale-to-1
PR are still to come.

### 4.2 False STOP from the upgrade gate script

**What we found.**
- At 17:27Z the upgrade script wrote `STOP: etcd not 3/3 after kubelet
  restart` on k8cluster2.
- etcd was in fact healthy, 3 of 3.
- The post-kubelet check piped `gates.sh` into `grep` under `pipefail`.
  `gates.sh` exits 1 while a node is cordoned, so the check could never pass.

**What we did.** expert-k8s-core verified etcd, apiserver `/readyz`, the VIP and
Argo directly, cleared the STOP in the ledger and continued. The operator
confirmed the same state from the live cluster.

**Status and follow-ups.** The gate check should read the etcd member count
without depending on `gates.sh`'s exit code while cordoned.

---

## 5. Networking and edge

### 5.1 OPNsense parity with the current router

**What we did.**
- ansible-quasarlab#359 compared 78 objects:
  - 40 match;
  - 21 are mapped;
  - 12 are dropped, each with a reason;
  - 5 are fixed, among them the role never creating port forwards, because of a
    whitespace bug from `{% set %}`.
- OpenVPN is now in the role, and all its secrets are in 1Password.
- ansible-quasarlab#360 added the router version reader behind
  `node_exporter_software_versions_router_api: pfsense|opnsense`.

**Status and follow-ups.** `labctl` is in no repo. Port it or retire it before
the cut-over.

### 5.2 Jellyfin playback pauses

**What we found.** The session ran 2026-12-16 04:03 to 05:08Z, which is 8:03 to
9:08 PM Pacific. "Dune" (2021) played in Chrome on a Mac, over the internet
through npm, from the Miami lab.

The file:
- HEVC Main 10, 3840x1604, Dolby Vision Profile 8.1;
- 16.8 Mbps on average;
- six-second chunks with a median of about 17 Mbps and a peak of about 59 Mbps.

From 04:09:20 on it was one Direct Stream. The video was copied untouched, and
only the E-AC-3 7.1 audio was converted to stereo AAC.

Measurements:

| Measure | Value |
|---|---|
| Per-chunk delivery to the client | minimum 25 Mbps, median 59 Mbps |
| Chunks that took longer to arrive than to play | 6, at 04:14, 04:41, 04:44, 04:53 and twice at 05:01 |
| Further chunks near the limit, 4 to 6 s | about 30, between 04:41 and 05:02 |
| Jellyfin VM CPU during Direct Stream | about 2.5% |
| Stream ffmpeg speed | 9.6 to 33 times real time |
| Round trip, laptop to lab | 86 ms |
| One TCP stream, lab to laptop, three runs | 85, 91 and 121 Mbps |
| Lab WAN | AT&T fiber, 1 Gbps symmetric |
| Client Wi-Fi link | Wi-Fi 5, 702 Mbps |

- No errors in the Jellyfin or proxy logs.
- At 04:08 an image-based (PGS) subtitle forced a software 4K burn-in transcode
  for about a minute. That was the only CPU spike.
- npm runs the default TCP congestion control, `cubic`. BBR is not even
  available until its module loads.

**Why it mattered.** The pauses were the browser buffer running dry on chunks
that arrived slower than real time. Server CPU, storage (including mirror-2) and
NFS were not the cause. The limit is one long-distance TCP connection with
default tuning, not raw bandwidth on either end.

**What we did.**
- Turned on BBR with `fq` on npm through the Ansible baseline role. That is ansible-quasarlab#366; see the decision record
  `docs/decisions/2026-12-16-npm-tcp-bbr.md`.
- Recommended to the user:
  - play remotely in Jellyfin Media Player or Infuse, which buffer far more
    than the browser;
  - prefer the SRT subtitle track over PGS;
  - keep 1080p versions at 8 to 10 Mbps for 4K films watched away from home.

**Status and follow-ups.**
- Repeat the single-stream test after BBR is deployed.
- Do not change jellyfin's CPU type back to `host`. x86-64-v3 already exposes
  AVX2, and `host` would break live migration.

### 5.3 npm SSH host key mismatch on the laptop

**What we found.** SSH from the laptop to npm (192.168.1.150) failed host key
verification at known_hosts line 72. npm's host keys are dated 2026-09-20 23:29,
which points to a rebuild then, after the laptop saved the old key. A reboot
does not change host keys.

**What we did.** Nothing. No one bypassed the check, and the investigation used
the Loki copy of the proxy logs instead.

**Status and follow-ups.** The operator confirms npm was rebuilt around
2026-09-20 before replacing the laptop's saved key.

---

## 6. Process and incidents

### 6.1 Three firing AnsiblePlaybookFailed alerts

**What we found.** Three were firing during the session, all from before it:
- `maintenance-window.yml:standalone`, from 2026-12-15 11:30Z. The cause is the
  empty `delegate_to` on the skipped command-center1 offline-move task.
  ansible-quasarlab#330 fixes it. The alert clears at the next standalone run,
  2026-12-22 11:30Z.
- `maintenance-window.yml:k8s`. This is likely the same bug, but not confirmed.
- `wazuh.yml`. This one is new and not yet investigated.

**What we did.** Excluded AnsiblePlaybookFailed from every window silence, per
the runbook, so these keep firing.

**Status and follow-ups.** Look at the k8s and wazuh ones after the pve2 window.

### 6.2 Working pattern that held up

- Long reboots and migrations ran from the laptop straight to the Proxmox hosts,
  not through command-center1. That way, a command-center1 reboot could not cut
  them.
- Every step got a line in the ledger, and every PR merged only on green CI.
- Background watchers polled the ledger. A timestamp filter needs the trailing
  `Z` and a date guard, or it trips on the header row.

---

## 7. Workstation and voice tooling

**What we found.**
- The operator moved the session from the terminal to the Claude desktop app, to
  use voice.
- Speech recognition was garbling sentences.
- Claude's spoken replies lost their first word.

**What we did.**
- Identified the headset: a Jabra Evolve2 65 Flex on a Jabra Link 390 dongle.
- Installed Jabra Direct with `winget install --id Jabra.Direct`.
- Turned off Windows audio enhancements on the Jabra microphone, which cleaned
  up recognition.
- Turned off on-head detection, but the clipping stayed. It comes from the
  wireless link waking up. Quiet background audio reduces it, and only a wired
  connection removes it.
- Kept "Boom arm, mute" on: it is a headset-level mute that works in every app.
- Firmware 1.6.2 is current.

**Status and follow-ups.** Done.

---

## Open items

**Operator actions:**
- Buy one 4TB 2.5" SATA TLC SSD before the Miami trip, for bay 2.
- Send the RMA for the three dead AK drives, and add the two AJ drives under
  the addendum.
- Add the `RENOVATE_TOKEN` secret, then merge ansible-quasarlab#325,
  k8s-argocd#315 and terraform-quasarlab#50.
- Port or retire `labctl` before the OPNsense cut-over.
- Rotate the TrueNAS root password.
- Create a read-only TrueNAS API key for the Homepage widget, replacing the key
  it uses today.
- Confirm the npm rebuild date, then replace the laptop's saved host key for
  192.168.1.150.

**Pending work:**
- Kubernetes 1.37.4 on k8cluster3, then the scale-to-1 PR for the six SQLite
  apps.
- The opnsense-stage `automatic_reboot = false` fix PR.
- The pve2 PVE 9 window, then the pve window, then the tank-split window, with
  terraform-quasarlab#58 merged inside it.
- The Miami drive pulls, the week of 2026-12-21.
- Investigate the k8s-window and wazuh.yml AnsiblePlaybookFailed alerts.
- Switch the nginx health check in the reboot procedure to TCP 6443.
- Fix the false-STOP etcd check in the Kubernetes upgrade gate script.
