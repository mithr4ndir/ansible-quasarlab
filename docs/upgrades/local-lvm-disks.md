# VM root disks from truenas-iscsi to local LVM-thin (pve and pve2)

**Superseded, not carried out.** The VM disks went to the NVMe pool of the NAS instead ([tank-split.md](tank-split.md)).

Prepared 2026-12-14. Every number below was read that day with read-only commands
(pvesh, qm config, lvs, smartctl, zfs list and midclt on TrueNAS, PBS job lists).
Re-run section 2 before starting; this file goes stale.

Goal: no running VM boots from the NAS, so a TrueNAS reboot and the freenas-proxmox v2
plugin stop being lab-wide dependencies. This replaces the NFS bridge in
`docs/upgrades/pve9.md` section 3 as the way off the v2 plugin, if the operator chooses
it (section 11).

Execution policy: nothing here runs by itself. Every step marked OPERATOR is started by
the operator. Each step names its rollback point.

## 1. Recommendation

**GO for local LVM-thin, with four conditions met first** (section 3). It is the only
option that takes the NAS out of every VM's boot path. The NFS bridge removes the plugin
but keeps every VM on the NAS: a NAS reboot still stops the whole lab, which is what
Window A and the 2026-09-20 reboot loop were about. Local disks cost HA recovery for
jellyfin, the hourly ZFS snapshots and the NAS mirror. PBS (daily, verified, copied to
the other host every hour) already covers the backup side. The one real regression is
the recovery point for databases, which goes from 1 hour to 24 hours unless a second
backup job is added (condition 2).

What it does **not** decouple: everything that keeps data on the NAS over NFS still goes
down with it. That covers the Kubernetes PVCs on `tank/k8s`, Jellyfin's media, the *arr
apps, `/mnt/terraform-state`, the `NAS` ISO share, and the QDevice VM (192.168.1.16,
which runs on TrueNAS, issue #199). A NAS reboot stops being a VM outage, but it is still a service
outage for those.

## 2. Measured state, 2026-12-14

### 2.1 Local storage

| host | storage | device | size | free | holds today |
|---|---|---|---|---|---|
| pve | SSD1 (lvmthin) | sda Samsung 870 EVO 1TB | 912.8G pool | 897.8G | pbs1 OS 32G, k8cluster1 etcd 20G, uptime-kuma 2x20G |
| pve | SSD2 (lvmthin) | sdb Samsung 870 EVO 1TB | 912.8G pool | 431.1G | **pbs1 datastore `vm-103-disk-0` 600G (59.6% = 358G) and llm1 data disk `vm-121-disk-0` 250G (49.6% = 124G)**: that is the 482G |
| pve | isos (dir, ext4) | sdc Samsung 870 EVO 1TB | 916G | 870G | nothing (56K used) |
| pve2 | ssd_1 (lvmthin) | sda Samsung 860 EVO 1TB | 912.8G pool | 905.7G | k8cluster2 etcd 20G, pbs2 OS 32G |
| pve2 | ssd_2 (lvmthin) | sdc Samsung 860 EVO 1TB | 912.8G pool | 909.2G | k8cluster3 etcd 20G |
| pve2 | nvme_1tb (lvmthin) | WD SN550 1TB | 912.8G pool | 375.3G | command-center1 root 250G, pbs2 datastore 600G |

SMART: all eight SSDs PASSED, 0 reallocated sectors. Wear leveling used: pve sda 31,
sdb 9, sdc 0; pve2 sda 35, sdc 23, the pve2 boot disk sdb (850 EVO 500G) 145. NVMe 2% and
0% used. **No Inland drive is in either Proxmox host.** The bad-batch Inland SSDs of
#174 and #193 (VE1R9204) are TrueNAS `tank` mirror-3. That is a reason to move off the
NAS, not a constraint on the targets.

### 2.2 What is on truenas-iscsi

Running VMs, root disks. "used" is the zvol's referenced bytes; snapshots are on top.

| host | VM | disk | provisioned | used | target |
|---|---|---|---|---|---|
| pve | 100 npm | scsi0 | 53.5G | 3.2G | SSD1 |
| pve | 104 timescaleDB | scsi0 | 53.5G | 4.9G | SSD3 (or SSD1) |
| pve | 107 musicbot | scsi0 | 32.0G | 3.9G | SSD1 |
| pve | 110 k8cluster1 | scsi0 | 150.0G | 30.5G | SSD1 (its etcd disk is already there) |
| pve | 112 nginx1 | scsi0 | 53.5G | 1.9G | SSD1 |
| pve | 119 postgresql | scsi0 | 53.5G | 2.1G | SSD3 (or SSD1) |
| pve | 121 llm1 | scsi0 | 64.0G | 10.4G | SSD1 (data disk stays on SSD2) |
| pve | **total** | | **460.0G** | **56.9G** | |
| pve2 | 109 k8cluster2 | scsi0 | 150.0G | 56.9G | ssd_1 (with its etcd disk) |
| pve2 | 111 k8cluster3 | scsi0 | 150.0G | 56.4G | ssd_2 (with its etcd disk) |
| pve2 | 113 nginx2 | scsi0 | 53.5G | 2.0G | ssd_1 |
| pve2 | 116 wazuh | scsi0 | 103.5G | 30.1G | ssd_2 |
| pve2 | 118 authentik | scsi0 | 53.5G | 4.1G | ssd_1 |
| pve2 | 115 jellyfin (HA moved it here on 2026-12-14) | scsi0 | 53.5G | 6.6G | ssd_1 |
| pve2 | **total** | | **564.0G** | **156.1G** | |

Worst case, a thin target fills to the provisioned size. pve: 460G into SSD1's 897.8G
leaves 438G. pve2: ssd_1 gets 310.5G of 905.7G and ssd_2 253.5G of 909.2G. Both fit even
at full size. SSD2 on pve stays the PBS and llm-data disk and takes no VM root, so a
backup and the disk it protects never share one SSD.

Also on truenas-iscsi:

- **Cloud-init drives** of all 17 running VMs (ide2; ide0 on musicbot), including the
  four that otherwise stay up in Window A (103, 105, 117, 120).
- **Templates** 102, 9000, 9001, 9002 (base disks 10G, 53.5G, 32G, 32G; 4G used in all)
  and their cloud-init drives.
- **Stopped VMs**: 101 windows-2022 (efidisk, ide0 100G), 106 palworld (scsi0 100G,
  14.2G used), 108 ad (efidisk, scsi0 100G), 114 autopilot-win11 (efidisk, scsi0 100G).
- **16 `unusedN` disks**, left behind by earlier resizes and moves, on 100, 104, 105 (two
  of 150G, about 72G each), 107, 109, 110, 111, 112, 113, 115, 116, 117, 118, 119. About
  450G provisioned in all. They are attached to nothing, but the plugin cannot be purged
  while storage.cfg lists them.

### 2.3 What protects these disks today

- TrueNAS periodic snapshot of `tank/proxmox_zfs_vms`: recursive, hourly at :00, kept 1
  week (`pool.snapshottask.query`). No replication task: the snapshots live in the same
  pool.
- `tank` is four 2-way mirrors. mirror-3 is both halves of the bad Inland batch (#174).
- PBS: vzdump job `all 1` at 10:00 UTC to pbs1 (192.168.1.61), mode snapshot, zstd,
  bwlimit 409600 KiB/s, excluding 102, 103, 120, 9000, 9001, 9002. pbs1 prune:
  keep-hourly 1, keep-daily 7, keep-weekly 4, keep-monthly 3. Verify-new on, weekly
  verify job. Every running VM has 12 snapshots from 2026-10-18 to 2026-12-13 10:00 UTC,
  all `verification: ok`. pbs2 (192.168.1.62, on pve2 nvme_1tb) pulls from pbs1 every
  hour at :30, 40 MiB/s, last three runs OK. So each backup exists on both hosts.

## 3. Conditions before the first move (GO gates)

1. **A real restore onto local storage.** OPERATOR: restore the latest backup of 107
   musicbot as a new VMID onto SSD1, without starting its network
   (`qmrestore pbs-lab:backup/vm/107/<time> 9107 --storage SSD1 --unique 1`, then
   `qm set 9107 --net0 virtio,bridge=vmbr0,link_down=1`). Boot it, check the filesystem,
   then destroy it. memory `feedback_pve_disk_backup_flag_vacuous`: a green backup with
   a tiny archive is the known failure, so check the archive size against the table above.
2. **Decide the recovery point for stateful VMs.** Today a bad write in postgresql (119),
   timescaleDB (104) or authentik (118) can be rolled back an hour from the ZFS snapshots.
   After the move, it can only be rolled back to 10:00 UTC. Either accept that, or add a
   second vzdump job for those three every 6 hours (PBS dedup keeps it cheap) and raise
   keep-hourly to match. Lands in Ansible `roles/pve` and `roles/pbs`, by PR.
3. **jellyfin out of HA first** (section 6.2). Otherwise a node failure makes HA try to
   recover vm:115 on the other node with a disk that is not there.
4. **Optional, recommended: turn pve's empty sdc into SSD3.** It holds the `isos` dir
   storage with 56K on it and nothing references it. OPERATOR: `pvesm remove isos`,
   unmount, `wipefs -a /dev/sdc`,
   `pvcreate /dev/sdc && vgcreate SSD3 /dev/sdc && lvcreate -l 100%FREE --thinpool SSD3 SSD3`,
   `pvesm add lvmthin SSD3 --vgname SSD3 --thinpool SSD3 --content images,rootdir --nodes pve`.
   This spreads pve's VMs over two SSDs (databases on SSD3), so one SSD
   failure does not take every pve guest. Without it, use SSD1 for all of pve.

Also check before starting: no maintenance window or backup is due in the next 3 hours
(backups run at 10:00 UTC, windows at 11:30 UTC per `group_vars/all/maintenance_windows.yml`).
Announce the storage work to the other sessions (memory `feedback_check_state_other_sessions`).

## 4. How each disk moves

```
qm disk move <vmid> scsi0 <target-storage> --bwlimit 204800 --delete 0
```

- Online, for a running VM: QEMU mirrors the disk while the guest keeps running, then
  switches over in one short pause. No reboot. A stopped VM gets the same command and
  is copied offline.
- `--delete 0` keeps the source zvol as `unusedN`, so a bad move can be undone with
  `qm set <vmid> --scsi0 truenas-iscsi:<old-vol>,<same options>` until section 8 deletes
  it. The hourly ZFS snapshots are a second fallback for a week.
- `--bwlimit 204800` is 200 MiB/s. The mirror reads the whole virtual size over the 10G
  link that every other VM uses for iSCSI. The limit keeps about 8 Gbit/s for them.
- Thin targets: PVE gives `discard=on` disks `detect-zeroes=unmap`, so zero regions
  should not allocate. Worst case it allocates the full size, which fits (2.2). Run
  `fstrim -av` in the guest afterwards to give back anything allocated.

Duration: the mirror reads the full provisioned size, mostly zeros from a sparse zvol,
which TrueNAS serves from metadata. At the 200 MiB/s cap a 53.5G disk takes about 4.5
minutes, a 150G disk about 13, and all 1024G about 85 minutes of copying. Uncapped,
about 20 to 25 minutes on the wire. Expect the guest to see higher write latency during
its own mirror (every write goes to both sides) and a sub-second pause at the switch.
Other VMs see iSCSI latency rise a little, within the cap.

## 5. Order (OPERATOR, one VM at a time, in daylight)

Each step: silence the guest (Alertmanager, 1h, by `instance` and `name`), move,
check `qm config <vmid> | grep scsi0` shows the new storage, check the guest (SSH,
service up, `dmesg` clean), then `fstrim -av`. Stop on the first surprise.

1. **Stopped VMs first, no risk to anything running:** 106 palworld. Then 101, 108 and
   114, all disks including `efidisk0`, offline. Or delete them if nobody needs them;
   decide before section 8.
2. **Canary, running, low stakes:** 107 musicbot to SSD1. Time it: it calibrates the
   estimate above.
3. **Standalone on pve:** 100 npm (external access: do it off-peak), 112 nginx1 only
   after step 5 below, 121 llm1 root, 104 timescaleDB, 119 postgresql.
4. **Standalone on pve2:** 118 authentik, 115 jellyfin (after condition 3), 116 wazuh (its indexer is write-heavy: expect
   the mirror to take longer than the size suggests).
5. **Load balancers, one at a time:** nginx2 (113) to ssd_1, check that the VIP and
   HAProxy are healthy on both (the `lb` gates in `playbooks/tasks/maintenance_gates_lb.yml`
   by hand), wait 10 minutes, then nginx1 (112) to SSD1.
6. **Control plane, one at a time, etcd healthy in between:** k8cluster1 (110) to SSD1,
   k8cluster2 (109) to ssd_1, k8cluster3 (111) to ssd_2. Before each, check all etcd
   members are healthy and voting. After each, wait for the same, plus 5 minutes of
   `/readyz` through the VIP (the soak from #309). Each node keeps its etcd disk on the
   SSD it already uses, so root and etcd share one SSD per node and no two nodes share
   one.
7. **Cloud-init drives** (6.1), then **templates** (6.3).

## 6. Special cases

### 6.1 Cloud-init drives

If `qm disk move` refuses the cloud-init drive, recreate it on the VM's new storage:
`qm set <vmid> --delete ide2 && qm set <vmid> --ide2 <storage>:cloudinit`
(`ide0` on 107). Proxmox regenerates the same content, so the instance-id does not
change: cloud-init does not re-run and host keys stay (memory
`feedback_cloudinit_user_only_on_first_boot`; same step as `pve9.md` 3.3 step 4).
Includes 103, 105, 117 and 120, whose disks are already local but whose cloud-init
drive is not.

### 6.2 jellyfin and HA

vm:115 is in HA group `gpu-vms` (pve, pve2, nofailback). A planned HA migration still
works with a local disk, because `PVE/HA/Resources/PVEVM.pm` passes
`'with-local-disks' => 1`, but it becomes a 53.5G copy. Recovery after a pve **failure**
cannot work: the disk is on the dead node. The GPU that justified HA left on 2026-05-31.
So remove it: `ha-manager remove vm:115`, and in Ansible drop the "Add jellyfin VM to HA"
task from `roles/pve/ha/tasks/main.yml` (by PR, merged first, or the hourly run puts it back). The maintenance window then treats
jellyfin like any guest that goes down with its host.

### 6.3 Templates

Do not put templates on local storage. Terraform clones them onto either node, and
Proxmox cannot clone from one node's local storage to the other. Move the four base
disks and their cloud-init drives to the `NAS` NFS storage (content `images,iso`, 147G
free; the templates use about 4G), with
`qm disk move <vmid> scsi0 NAS --format qcow2` while they are templates. If Proxmox
refuses a template, clone to a new VMID on NAS, convert that to a template, and retire
the old one, keeping the VMID that Terraform's `template_id` points at. The NAS then
matters only when a VM is created, not when one runs.

### 6.4 The QDevice

corosync-qnetd runs on 192.168.1.16, a VM on TrueNAS. Nothing here changes it. With both
Proxmox nodes up, quorum holds through a NAS reboot (2 of 3 votes). What stays fragile is
a NAS reboot while one Proxmox node is also down: that leaves 1 of 3 votes, and the
surviving node loses quorum. Moving qnetd off the NAS is a separate decision. It is
listed here because "NAS reboot no longer matters" is only true while both nodes are up.

### 6.5 The maintenance window evacuation (#309)

After this, k8cluster3's root disk is node-local too. Its offline move in the pve2 window
then copies 170G instead of 20G. Offline export streams the full size, about 6 minutes
each way at the 512000 KiB/s cap. Update `maintenance_evacuate_local_storage_map` (ssd_1
and ssd_2 to SSD1 already cover it) and remove `truenas-iscsi` from
`maintenance_evacuate_shared_storages` after section 8. The planner's storage-room check
(#310) then counts the 150G root as well.

## 7. Terraform side

`storage_pool` is declared per stack, mostly as `truenas-iscsi` (kubernetes, nginx, llm,
and the `vm_defaults` of authentik, wazuh, jellyfin, command-center, pbs, fleetdm).
The module puts `disks` in `lifecycle.ignore_changes`, so the declared pool does not
reach the plan. **Proven 2026-12-14**: kubernetes (SSD1, ssd_1, ssd_2), nginx (SSD1,
ssd_1) and llm (SSD1), each with `storage_pool` changed, were planned offline
(`-refresh=false` against the real state, through the same local API mock as #46 and
#47). Each planned only the pre-existing desc/description rename: no disk change, no
replace. So:

- Update every `storage_pool` to where the disk really is, after the move, in one PR,
  so the code stops lying. Also fix `proxmox/llm`, which says `data_disk_pool =
  "truenas-iscsi"` while the data disk has been on SSD2 all along.
- The plan must show no `disks` change and no replace. `scripts/check-plan.py` fails on
  any disk change or replace, so run it on the JSON plan of every stack.
- A newly created VM gets its disk on the declared pool, which is what the code should
  say anyway.

## 8. Removing truenas-iscsi and the plugin (OPERATOR, after a week of clean running)

1. Check nothing is left: on both nodes
   `grep -l truenas-iscsi /etc/pve/qemu-server/*.conf` must print nothing except
   `unusedN` lines you have decided to drop.
2. Drop the `unusedN` disks, including the old roots from step 5. Each is a decision to
   delete data, so check each against the table in 2.2 first:
   `qm disk unlink <vmid> --idlist unusedN --force`.
3. Remove stale zvols on TrueNAS only after one more PBS run and the ZFS snapshot
   lifetime have passed.
4. `pvesm remove truenas-iscsi`.
5. Ansible PR, merged **before** the purge: `pve_freenas_v2_plugin: false` for both
   hosts (the toggle from #286). Otherwise the hourly run reinstalls the plugin. Keep
   the TrueNAS boot gate tasks, or remove them in the same PR if no VM waits on the NAS
   any more.
6. `apt-get purge freenas-proxmox` and remove the Cloudsmith repo, on pve, then pve2.
   Then `systemctl restart pvedaemon pveproxy pvestatd` (the plugin is loaded by them),
   and check `pvesm status` lists no truenas-iscsi and no errors.
7. `pve8to9 --full` no longer shows the plugin. `docs/upgrades/pve9.md` section 3 is then
   done, by this route instead of the NFS bridge.

Rollback until step 2: every old zvol is still attached as `unusedN`. After step 2: PBS.

## 9. What is lost, and what replaces it

| lost | replaced by |
|---|---|
| Shared storage: fast live migration, any VM can run on either node | `qm migrate --online --with-local-disks` still works, as a disk copy (minutes, not seconds); the maintenance window evacuation already does it |
| HA recovery of jellyfin (vm:115) after a node failure | nothing; HA removed (6.2). A failed host means jellyfin is down until that host is back or it is restored from PBS on the other |
| Hourly ZFS snapshots, 1 week | PBS daily, 12 days of history plus weekly and monthly, verified, copied to pbs2 hourly; optional 6-hourly job for databases (condition 2) |
| 2-way mirror under every VM disk | one SSD per VM. SMART healthy, low wear, no Inland. A failed SSD loses the VMs on it until restored from PBS on the other host; with SSD3, pve's guests are split over two SSDs |
| The plugin and the NAS in every VM's boot path | gone; that is the point |

Restore time after a failed SSD, from the backup sizes: a 53.5G VM restores in minutes,
k8cluster nodes (170G) in perhaps 15 to 30. A failed control-plane node restores as a
rejoin, not from backup: see `docs/runbooks.md`.

## 10. Rollback

Per VM, until section 8 step 2: `qm disk move <vmid> scsi0 truenas-iscsi` back online, or
reattach the `unusedN` source. Whole plan: stop at any step. VMs already moved stay
local, the rest stay on the NAS. Nothing forces finishing in one go.

## 11. Local LVM-thin vs the NFS bridge

| | local LVM-thin | NFS bridge (`pve9.md` 3.2) |
|---|---|---|
| Unblocks PVE 9 (plugin purged) | yes | yes |
| A NAS reboot stops running VMs | no | **yes, all of them** |
| TrueNAS Window A needs every VM shut down | no, only NFS consumers | yes |
| NFSv4 server wedge (memory `feedback_nfsd_callback_hang_needs_reboot`) hangs VM disks | no | yes, lab-wide |
| Live migration | disk copy, minutes | instant |
| HA recovery after node failure | no | yes |
| Snapshots and redundancy | PBS only, single SSD | ZFS mirror plus hourly snapshots |
| Disk performance | local SATA/NVMe SSD | qcow2 over NFS on 10G, slower for small sync writes (etcd, databases) |
| Data copied | about 213G used (1024G provisioned) | the same |
| Undo | per VM, online | per VM, online |

The NFS bridge is the smaller change and keeps HA and snapshots. But it leaves the very
dependency this work is meant to remove, and adds the NFS wedge as a lab-wide failure
mode for every VM disk. Local LVM-thin removes both, at the price of node-bound VMs.
PBS already makes that price acceptable, and the etcd disks already run node-local today.
