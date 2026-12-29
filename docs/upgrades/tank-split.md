# tank-split: VM disks from tank to the flash NVMe mirror

**Done 2026-12-16 and 17.** The VM disks and Kubernetes volumes are on `flash`. The status line below is from before the window.

Decision (user, 2026-12-16): a new pool `flash` (two WD SN850X 4 TB, mirrored)
takes the VM disks. `tank` keeps media only. This file has two owners:
- the Proxmox sections (1 to 7) are expert-proxmox's;
- the NAS sections (pool, datasets, target, snapshots, replication, the SLOG
  removal) are expert-truenas's, in section 8; the Kubernetes section (9) is k8s-core's.

**Status: planning.** Nothing changes until the user picks a window. Every PR
merges inert behind `tank_split_enabled: false` (`group_vars/all/tank_split.yml`).
The window flips that flag in one small PR.

## 1. Names (agreed with expert-truenas, 2026-12-16)

| what | value |
|---|---|
| pool | `flash`: single disk on nvme1 (SN850X 23524A803293) first, then mirrored with nvme0 |
| zvol dataset | `flash/proxmox_plugin` (a sibling layout of `tank/proxmox_plugin`, never nested) |
| ISO dataset | `flash/isos`, NFS export `/mnt/flash/isos` (replaces `/mnt/tank/isos`) |
| iSCSI target | `proxmox-flash`, `iqn.2005-10.org.freenas.ctl:proxmox-flash` |
| portal, initiator group | portal 4 (`10.10.12.2:3260`), initiator group 5: the same as `proxmox-plugin` |
| API user and key | `proxmox_plugin`, the existing key. TrueNAS RBAC authorizes by method, not by dataset |
| PVE storage | `truenas-flash`, type `truenasplugin`, nodes `pve2,pve`, content `images`, shared |
| PVE ISO storage | id `NAS` unchanged; its NFS export path changes |

## 2. Sequencing with the NAS (expert-truenas's rule)

1. NAS (a): create `flash` as a single disk on nvme1. `tank` keeps its SLOG (nvme0) throughout the moves.
2. PVE: register `truenas-flash` and move every disk (sections 4 and 5).
3. NAS (c): remove `tank`'s log vdev only after the VMs **and** k8s have left (dry run: 0 bytes of mapping). The step measures this as sync activity: it refuses while `tank/proxmox_plugin` or `tank/k8s` take more than 12 ZIL commits in 120 s. The idle `unusedN` tank copies commit nothing, so they stay without blocking it.
4. NAS (d): attach nvme0 to `flash`, which makes the mirror (resilver of about 300 GiB, minutes).

**Rule:** every move keeps its tank copy (`qm disk move --delete 0`, kept as
`unusedN`) until (d) has finished resilvering **and** the first replication
(`flash/proxmox_plugin` to `tank/replica/proxmox_plugin`) has completed. That
way there are two copies throughout, and no window where a tank VM runs without
the SLOG.

## 3. What is on truenas-plugin today (read 2026-12-16, re-read after both PVE 9 windows)

`tank/proxmox_plugin`: 47 zvols, **289 GiB used**. Data disks (virtual size):

| node | guest | drives | state |
|---|---|---|---|
| pve | 100 npm | scsi0 54G, cloud-init | running |
| pve | 101 windows-2022 | ide0 100G, efidisk0 | stopped |
| pve | 104 timescaleDB | scsi0 54G, cloud-init | running |
| pve | 107 musicbot | scsi0 32G, cloud-init | running |
| pve | 108 ad | scsi0 100G, efidisk0 | stopped |
| pve | 110 k8cluster1 | scsi0 150G, cloud-init (etcd scsi1 on SSD1 stays) | running |
| pve | 112 nginx1 | scsi0 54G, cloud-init | running |
| pve | 114 autopilot-win11 | scsi0 100G, efidisk0 | stopped |
| pve | 119 postgresql | scsi0 54G, cloud-init | running |
| pve | 121 llm1 | scsi0 64G, cloud-init (scsi1 250G on SSD2 stays) | running |
| pve | 103 pbs1, 117 uptime-kuma | cloud-init only | running |
| pve | templates 102, 9000, 9001, 9002 | base disks 10G, 54G, 32G, 32G, cloud-init | template |
| pve2 | 106 palworld | scsi0 100G | stopped |
| pve2 | 109 k8cluster2 | scsi0 150G, cloud-init (etcd scsi1 on ssd_1 stays) | running |
| pve2 | 111 k8cluster3 | scsi0 150G, cloud-init (etcd scsi1 on ssd_2 stays) | running |
| pve2 | 113 nginx2 | scsi0 54G, cloud-init | running |
| pve2 | 115 jellyfin (HA) | scsi0 54G, cloud-init | running |
| pve2 | 116 wazuh | scsi0 104G, cloud-init | running |
| pve2 | 118 authentik | scsi0 54G, cloud-init | running |
| pve2 | 105 command-center1 | scsi0 250G (parked here 2026-12-16 for the PVE 9 window; home is local `nvme_1tb`), cloud-init | running |
| pve2 | 120 pbs2 | cloud-init only | running |

Not on it, and untouched: the local disks named above; `pbs-lab` (PBS,
`192.168.1.61`, datastore on pbs1's local disks); the Windows TPM state disks
on the `NAS` NFS storage (section 6).

## 4. The window, PVE side (OPERATOR)

Before:
1. Every guest has a PBS backup newer than 24 hours.
2. Silences per `truenas-plugin-swap.md` (the move play silences each guest itself).
3. NAS (a) done: `flash` exists with `flash/proxmox_plugin`, target `proxmox-flash` and its extents mapping.
4. Merge the flag PR (`tank_split_enabled: true`), then wait for, or run, the hourly
   `ansible-proxmox`. It adds the `proxmox-flash` LVM reject and keeps the new
   target's boot records automatic (#361).
5. `scripts/run-truenas-plugin-swap.sh --tags storage --check --diff`, then without
   `--check`. Expect `pvesm status` on both nodes: `truenas-flash truenasplugin active`.
6. Canary, 5 minutes: full clone of template 9001 to `truenas-flash`
   (`qm clone 9001 9103 --full --storage truenas-flash`), boot it, check the agent,
   run `fio` for 2 minutes inside, check dmesg, then `qm destroy 9103`.

Move: section 5, with
`-e '{"pve_truenas_plugin_move_batch": [...], "pve_truenas_plugin_move_cloudinit": true}'`.
The source (`truenas-plugin`), target (`truenas-flash`) and 600 MiB/s are the
role defaults. Verify each batch with
`TNP_SOURCE=truenas-plugin TNP_TARGET=truenas-flash tnp-batch.sh post`
(running, agent, service probe, dmesg). Stop at the first failure or new alert.

After the last batch: `grep -l 'truenas-plugin:' /etc/pve/nodes/*/qemu-server/*.conf`
must list only configs whose sole matches are `unusedN` lines.

Then Terraform: merge terraform-quasarlab #58 (`storage_pool` to `truenas-flash`).
Its disks are in `ignore_changes`, so it needs no apply.

## 5. Batches and estimated times

Updated 2026-12-16 after both nodes went to PVE 9 (same hosts as section 3).
Every move is a same-host ONLINE `qm disk move` between plugin storages: no
guest shutdown, no cross-node migration. Rules:
- two streams at once, one per node (`tnp-stream.sh`), each capped at
  300 MiB/s (`-e pve_truenas_plugin_move_bwlimit_kib=307200`), so the NAS
  sees at most about 600 MiB/s: half of its 10G link, leaving room for the
  running guests, and well inside the single flash NVMe (no SLOG involved);
- a Kubernetes node moves alone, one at a time cluster-wide, at k8s-core's
  "kN GO" (etcd 3/3); its etcd disk is local and stays, only scsi0 moves, no
  drain; Ready, etcd 3/3 and the VIP before the next node;
- nginx1 and nginx2 never move at the same time, VIP check between them;
- cloud-init drives are replaced in place (`pve_truenas_plugin_move_cloudinit: true`);
- 105 command-center1 runs the orchestration: its 250G disk goes back to local
  `nvme_1tb` on pve2 by hand (`qm disk move 105 scsi0 nvme_1tb --delete 0
  --bwlimit 307200`), not to flash, so flash carries 250G less and the
  orchestrator does not depend on the NAS. That is a read from tank only.
  (Reversed on 2026-12-29 by the owner: it is on `truenas-flash`, running on pve.)

Times at 300 MiB/s, full virtual size (the gate 5 moves copied full size):
54G 3.1 min, 100G 5.7, 150G 8.5, 250G 14.

| batch | pve stream | est. | pve2 stream | est. |
|---|---|---|---|---|
| 1 | 101, 108, 114 (stopped Windows, offline copy) | 17 min | 105 scsi0 to local nvme_1tb (by hand) | 14 min |
| 2 | 104, 107, 119, 103, 117 | 8 min | 106 (stopped), 118 authentik | 9 min |
| 3 | 100 npm, 121 llm1 | 7 min | 115 jellyfin (HA), 116 wazuh | 9 min |
| 4 | templates 102, 9000, 9001, 9002, by hand (below) | 8 min | 113 nginx2, 120 (cloud-init only), VIP check | 4 min |
| 5 | 112 nginx1, then the VIP check | 3 min | | |
| 6 | 110 k8cluster1 alone, gates | 9 min | | |
| 7 | | | 109 k8cluster2 alone, gates | 9 min |
| 8 | | | 111 k8cluster3 alone, gates | 9 min |

Batches 1 to 5 overlap across the streams: about 43 min wall (pve is the long
stream). Then the three Kubernetes nodes back to back with gates: about 35 min.
With the section 4 setup and canary (about 15 min) the PVE side is about
1 h 35 min. The k8s PVC moves (section 9) are NAS-local and may overlap.

Rollback per guest: every move keeps the tank copy as `unusedN` (section 2
rule), so a bad guest goes back with `qm disk move <id> <disk> truenas-plugin`
(online) or, stopped, by pointing the disk at the unused volume. Stop the
window at the first failed `tnp-batch.sh post` or new alert.

Templates (the move play refuses templates). On pve, the gate 6 method:
```
qm disk move <id> scsi0 truenas-flash --delete 0
qm set <id> --ide2 truenas-flash:cloudinit
```
PVE writes the copy as a base volume. Prove it with one full clone booted per
template family (9001 and 9002), then destroy the clones.

## 6. ISOs and the Windows TPM state: the NAS NFS storage

PVE storage `NAS` is NFS `10.10.12.2:/mnt/tank/isos`, mounted at `/mnt/pve/NAS`,
content `images,iso`. It holds 13 ISOs and the TPM state of the three Windows
VMs (`NAS:101/vm-101-disk-0.raw`, the same for 108 and 114). Those three also
reference ISOs as cdroms. It is not in Ansible or Terraform: it was created
by hand.

In the window, with 101, 108 and 114 stopped (they are today), after NAS
section 8 has done the final incremental send of `tank/isos` to `flash/isos`
and moved the share to `/mnt/flash/isos`. The export is a fixed parameter of an
NFS storage, so this is a remove and re-add under the same id:
```
pvesm set NAS --disable 1
umount /mnt/pve/NAS                    # on pve and on pve2
pvesm remove NAS
pvesm add nfs NAS --server 10.10.12.2 --export /mnt/flash/isos --path /mnt/pve/NAS --content images,iso
pvesm status --storage NAS             # active on both nodes
pvesm list NAS                         # 13 ISOs and the 3 tpmstate raws
```
Guest configs do not change: the volume ids keep the storage id `NAS`.

Rollback: the same four steps with `--export /mnt/tank/isos`. tank keeps
`tank/isos` until expert-truenas retires it.

Backups: `pbs-lab` is untouched. PBS jobs and vzdump do not name a guest
storage, and the next backups read the disks from `truenas-flash`. One backup
plus a restore test of a moved guest closes the window.

Follow-up, not in the window: bring `NAS` under Ansible
(`community.proxmox.proxmox_storage` knows `nfs`). It is the only hand-made
storage left.

## 7. After the move: truenas-plugin stays, empty; the retire steps

`truenas-plugin` stays defined (both nodes, active) with nothing on it
except the `unusedN` tank copies, until the rule in section 2 releases them.
Retiring it is the user's decision and a later change. When it comes, in order:
1. Release the tank copies: on each guest's node, `qm set <id> --delete unusedN`.
   The plugin frees the zvols on TrueNAS. Then check
   `zfs list -r -t volume tank/proxmox_plugin` is empty.
2. Prove nothing references it:
   - `grep -l 'truenas-plugin:' /etc/pve/nodes/*/qemu-server/*.conf` is empty;
   - `pvesm list truenas-plugin` is empty on both nodes.
3. PR: drop the `truenas-plugin` entry from `pve_truenas_plugin_storages`, and
   from `maintenance_evacuate_shared_storages`.
4. `pvesm remove truenas-plugin`, by hand, or by a retire task added in that PR.
   The role adds entries and never removes one.
5. On each node, delete the `proxmox-plugin` iSCSI node record
   (`iscsiadm -m node -T iqn.2005-10.org.freenas.ctl:proxmox-plugin -o delete`),
   after logging out of the session.
6. NAS (expert-truenas): delete the target `proxmox-plugin` and destroy
   `tank/proxmox_plugin` with its snapshots and snapshot task.

`wait-truenas-api` needs no change: it probes the API and the portal, not a target.

## 8. NAS side (expert-truenas)

Pool creation, datasets, the target, snapshot tasks, NFS exports, the replication to `tank/replica/proxmox_plugin`, the SLOG removal and the mirror attach are in `roles/truenas_tank_split`, run by `playbooks/tank-split.yml` one step at a time, behind the same flag. The NAS steps map onto section 2 as (a) = `pool` + `objects`, (c) = `remove_log`, (d) = `attach`.

### Merging vs the window

- **Merging the planning PRs changes nothing on a running system.**
  - `playbooks/tank-split.yml` is operator-run and on no timer.
  - Its first task ends the play while `tank_split_enabled` is false (`group_vars/all/tank_split.yml`, the same file as #361).
  - Its default step, `plan`, only reads.
  - No hourly playbook includes `roles/truenas_tank_split`, so the hourly converges stay changed=0.
- **The window starts with one small PR** that sets `tank_split_enabled: true`. Then the operator runs one step at a time:

```
ansible-playbook -i inventory.static.ini playbooks/tank-split.yml -e truenas_tank_split_step=<step> --check   # first
ansible-playbook -i inventory.static.ini playbooks/tank-split.yml -e truenas_tank_split_step=<step>
```

### Names (agreed with expert-proxmox and k8s-core, 2026-12-16)

| Object | Name |
|---|---|
| Pool | `flash` |
| Datasets | `flash/proxmox_plugin`, `flash/isos`, `flash/k8s` |
| iSCSI target | `proxmox-flash` (`iqn.2005-10.org.freenas.ctl:proxmox-flash`), portal 4 (10.10.12.2:3260), initiator group 5 reused |
| PVE storage | `truenas-flash` (type `truenasplugin`); ISOs keep the PVE id `NAS` with export `/mnt/flash/isos` |
| API user / key | the existing `proxmox_plugin` user and key. TrueNAS RBAC authorizes by method, not by dataset, so no second key is needed |
| Second-medium copy | `tank/replica/proxmox_plugin`, replication task `flash-to-tank-replica` |

### NAS facts (read-only, 2026-12-16)

| Fact | Value |
|---|---|
| TrueNAS | 25.10.8, 62 GB RAM |
| nvme0n1 | SN850X 24160W805392, 4.0 TB. Today it is `tank`'s **log** vdev (partuuid a1bfbe13..., 16 MB used). 102 TB written, 2% used, 0 media errors |
| nvme1n1 | SN850X 23524A803293, 4.0 TB, 0% used. It carries a stale label of `tank`'s old **L2ARC** (pool_guid = tank, state L2CACHE, removed 2026-09-20). The middleware lists it as **unused**; `pool.create` wipes it |
| LBA format | 512 B in use on both (4K available). ashift 12 makes this irrelevant; no reformat |
| `tank` | 4 mirrors, all ashift 12, 34% full, frag 33%. `device_removal` and `obsolete_counts` enabled. Autotrim on |
| Datasets to move | `tank/proxmox_plugin` 289G used (about 1.7T provisioned), `tank/isos` 59G, `tank/k8s` 51G |
| Also on `tank` | `tank/qdevice-disk` (4G zvol, the TrueNAS VM `qdevice`, the cluster's tie-breaker) and `tank/files` (etcd snapshots from the k8s nodes): both stay |
| Sync writes through the SLOG, 2.6 days | `tank/k8s` 1.56M ZIL commits, 40.7 GB. VM zvols about 1.5M commits (vm-116 alone 0.98M). Media about 0. qdevice 7.4K |

**Key consequence:** tank's SLOG must not go until **both** the VM zvols and `tank/k8s` have left `tank`. Without it, about 6 ZIL commits/s from k8s land on the SATA mirrors, including mirror-2 with its heavy 67 to 268 ms write tail (`reports/tank-mirror2-latency.md`). The `remove_log` step enforces this by measuring sync commits, not by checking which datasets exist.

### Sequence (NAS side)

So that no window leaves the VMs on `tank` without a SLOG, and there are always two copies, `flash` starts as a **single disk** on the free NVMe and becomes a mirror at the end.

| Step | What | Gate before running it |
|---|---|---|
| `plan` | Read and report: pools, unused disks, tank log vdev, load | none |
| `pool` | `pool.create flash` STRIPE on nvme1n1 (serial asserted, must be in the middleware's unused list); autotrim ON; root lz4, atime off | flag PR merged; `--check` clean |
| `objects` | datasets with tank's properties; target `proxmox-flash` on the existing portal and initiator group; snapshot tasks (proxmox_plugin hourly, 1 week; k8s daily, 1 month: same as tank tasks 3 and 2); NFS exports `/mnt/flash/isos` and `/mnt/flash/k8s` (same networks and maproot as today); `tank/replica` and the nightly replication | pool step done |
| `seed_k8s` | One-time LOCAL replication `tank/k8s` to `flash/k8s` (all 32 daily snapshots, properties, ACLs): the API form of `zfs send -R`. Then tell k8s-core "flash/k8s READY" | objects done. **Refused** unless `flash/k8s` is empty (no snapshots, under 1 GiB), because the seed replaces the target |
| moves | Proxmox: `qm disk move` per guest to `truenas-flash`; ISOs: send/recv with 101/108/114 stopped; k8s: per app (below) | objects done; each team's own gates |
| `remove_log` | `pool.remove` of tank's log vdev | **Refused** while `tank/proxmox_plugin` or `tank/k8s` still takes sync writes: more than 12 ZIL commits in a 120 s sample (kernel objset kstats; today about 14/s). Also refused at load1 >= 8 or during a scrub or resilver. The gate measures activity, not presence: the moved disks' tank copies (the plugin's unusedN zvols, still with extents) and the read-only `tank/k8s` stay until after `attach`, and they commit nothing |
| `attach` | `pool.attach` nvme0n1 to flash's disk, making the mirror (NVMe resilver, about 400G, minutes) | **Refused** unless the log is gone, flash has exactly one data vdev, and nvme0n1 (serial asserted) is unused |

**Copies during the moves:**
- Keep the `tank` source of every moved disk or directory until `attach` has resilvered and the first `flash-to-tank-replica` run has succeeded.
- Until then, `flash` is a single disk and the tank copy is the second medium.
- After that, the replica is the second medium.

**About the log removal:**
- A log-vdev removal moves no data. `zpool remove -n` gives 0 bytes of mapping for it, against 88.6 MB for mirror-2.
- Do it with no incident in progress and load low. The 2026-09-20 wedge was an L2ARC removal issued into an already overloaded box; the step refuses at load1 >= 8 for that reason.
- If the middleware job hangs, do not issue more `zpool` commands. Wait, and read `zpool status` once a minute.

#### Pool layout

- **Mirror of the two SN850X.** Each is 3.64 TiB, so about 3.6 TiB usable. Planned use is about 400G (VM data 309G, ISOs 59G, k8s 51G) plus growth. Quota on `flash/proxmox_plugin` 2.5 TiB: it bounds zvols; refquota would not.
- ashift 12, the TrueNAS default, the same as tank.
- lz4, atime off.
- **Autotrim on.** The SN850X handles inline TRIM well, and tank already runs with autotrim on.
- No SLOG: the pool is the fast medium. No L2ARC.
- No encryption, matching tank.
- `sync=standard` everywhere. `sync=disabled` is rejected: the UPS battery is suspect and the data is SQLite and TSDB.

#### Datasets (the same properties as today)

| Dataset | recordsize | acltype / aclmode | other |
|---|---|---|---|
| `flash/proxmox_plugin` | 128K (zvols get volblocksize 16K from the plugin) | POSIX / DISCARD (inherited) | quota 2.5 TiB |
| `flash/isos` | 16K | NFSV4 / PASSTHROUGH | NFS export as `/mnt/tank/isos` today: 3 networks, maproot root:wheel |
| `flash/k8s` | 16K | POSIX / DISCARD | NFS export 192.168.1.0/24, maproot media:media |

#### Snapshot tasks and replication

- Snapshot tasks mirror tank's:
  - `flash/proxmox_plugin` hourly, recursive, kept 1 week (2 days since 2026-12-29), allow_empty false;
  - `flash/k8s` daily at 00:00 (NAS local), kept 1 month.
- The tank tasks (3 and 2) stay until the tank copies are destroyed, then go in a later PR.
- **`flash-to-tank-replica`:** LOCAL transport, PUSH, recursive, `flash/proxmox_plugin` to `tank/replica/proxmox_plugin`.
  - Bound to the hourly task's snapshots, runs nightly at 03:30 NAS local (11:30Z in winter), clear of the 10:10Z vzdump.
  - Target retention CUSTOM, 1 week, the same as the source task (was 2 weeks until 2026-12-17; the objects step reconciles it on the existing task). readonly SET. hold_pending_snapshots true. allow_from_scratch false.
  - About 300G on tank: cheap, and on a different medium from flash.
  - It does not replace PBS: it is the fast local restore point, and PBS stays the backup.
- **Seeding k8s** is the `seed_k8s` step: a one-time LOCAL replication (`replication.run_onetime`), not a shell `zfs send`.
  - `objects` creates the empty `flash/k8s` and its export. The seed replaces that empty dataset (`allow_from_scratch`), keeping tank's properties but not its mountpoint.
  - The data is as of tank's latest daily snapshot (00:00 NAS time). Each app's final state comes from k8s-core's per-app `rsync -aH --delete` with the writer stopped, run by k8s-core as `truenas_admin`: NAS-local, tank to flash only, never deleting on tank.

#### Rollback

| After step | Rollback |
|---|---|
| `pool` / `objects` | Nothing on flash is used yet. Export or destroy flash (operator, `pool.export` with destroy). The tank side is untouched |
| moves | Per disk or app: point back at the untouched tank copy (each team's section) |
| `remove_log` | Re-add the log: `pool.update` tank with a log vdev on nvme0n1. Only possible before `attach` |
| `attach` | `pool.detach` nvme0n1 from flash (flash back to one disk), then re-add it as tank's log |

### Later: shrink tank after it is media-only (evaluation, no plan yet)

Goal: free the Inland SSDs by removing mirror-2 and mirror-3 with `zpool remove` (device evacuation).

**Feasible.**
- tank is all mirrors, with the same ashift 12 on every vdev, and `device_removal` is enabled. Removal is refused only for raidz or mixed ashift, neither of which applies.
- The dry run today (`zpool remove -n`) gives 88.6 MB of in-core mapping for mirror-2 and 114 MB for mirror-3. That is negligible against 62 GB of RAM, and it drops further once the VM zvols have left.

**Cost.**
- Each removal copies the vdev's allocated data onto the remaining mirrors: today 1.15T plus 1.14T, roughly 0.9T plus 0.9T once the VMs leave.
- At 150 to 250 MB/s, bounded by the Inland reads and the SA510 writes, that is about 1 to 2 hours per vdev. Run one at a time, with no scrub or other topology change, and media quiesced if possible.
- The removed vdev leaves an indirect vdev and a mapping, read on every access to the remapped blocks. On a 1M-recordsize media pool the overhead is small, and it decays as blocks are rewritten or freed.

**Resulting capacity.**
- mirror-0 plus mirror-1: 3.62T + 3.62T = **7.24T**.
- Media 4.66T plus replica about 0.3T plus files, .system and the qdevice VM about 0.1T: about 5.1T, so about **70% full**.
- Media growth would hit the 80% guidance soon. Budget for one larger mirror pair, or keep mirror-3 and remove only mirror-2.

**Correction to "free the four Inlands": there are five.**
- mirror-1 is bay 8 (WD) plus **bay 2 (Inland IB24AK0004S00013, VE1R9204)**, one of the drives that drop off the bus (#193).
- Removing mirror-2 and mirror-3 frees four Inlands, but leaves the worst lot in tank's last two mirrors.
- Replace bay 2 with a non-Inland disk (`zpool replace`, a resilver of about 1.3T) before or with the shrink.

**Order:** tank media-only and stable for a week, then a scrub, then remove mirror-2 (the slow pair) and wait for completion and a scrub, then remove mirror-3, then replace bay 2.

### On-site drive swap (Miami week, from 2026-12-21)

For the person standing at the NAS with a phone. Remote commands are run by the operator through expert-truenas, over SSH as `truenas_admin`, through the middleware API (`midclt`), with no GUI clicks. On-site steps are physical only.

#### Bay map (read 2026-12-16; bay N = kernel ataN = LED diskN, counting trays left to right)

| Bay | Device | Serial (on the label) | Firmware | vdev today | Action | Order |
|---|---|---|---|---|---|---|
| 1 | sda | IB24AJ0004S00183 | VE1R9004 | mirror-2 | removed remotely, then **pull**; new drive goes in here | 1 (pull), 5 (insert new) |
| 2 | sdb | IB24AK0004S00013 | VE1R9204 | mirror-1 (with bay 8) | **stays** until the new drive has resilvered, then **pull** | 7 |
| 3 | sdc | IB24AK0004S00064 | VE1R9204 | mirror-3 | removed remotely, then **pull** | 2 |
| 4 | sdd | IB24AJ0004S00059 | VE1R9004 | mirror-2 | removed remotely, then **pull** | 3 |
| 5 | sde | IB24AK0004S00004 | VE1R9204 | mirror-3 | removed remotely, then **pull** | 4 |
| 6 | sdf | 24230KD00111 (WD Blue SA510) | 530400WD | mirror-0 | **do not touch** | |
| 7 | sdg | 24230KD00129 (WD Blue SA510) | 530400WD | mirror-0 | **do not touch** | |
| 8 | sdh | 24230KD00005 (WD Blue SA510) | 530400WD | mirror-1 | **do not touch** (it is bay 2's only partner) | |

The NVMes (flash, boot) are internal, not in the bays. **Before pulling any tray, read the serial printed on the drive label and compare it with this table.** sd letters can change after a reboot; serial and bay do not. On 2026-09-16 a helper pulled the wrong bay twice. Always confirm afterwards in the kernel log which port went down.

#### 1. Prerequisites, done REMOTELY before the trip, in this order

| # | Step | Who | Done when |
|---|---|---|---|
| 1 | VM disks moved to `flash` (`truenas-flash`) and ISOs plus TPM state to `flash/isos` | expert-proxmox (window) | no iSCSI extent under `zvol/tank/proxmox_plugin`; PVE storage `NAS` on `/mnt/flash/isos` |
| 2 | tank log vdev removed (`remove_log` step) | operator via expert-truenas | `zpool status tank` shows no `logs` section. **Gated on k8s having left tank as well**; not needed for the drive swap. If k8s has not moved, skip it: it does not block anything below |
| 3 | mirror-2 removed (evacuation) | operator via expert-truenas | `zpool status tank` shows no mirror-2 and lists `indirect-2`; "remove: Removal of vdev 2 copied ... completed" |
| 4 | mirror-3 removed (evacuation) | operator via expert-truenas | as above for vdev 3 (`indirect-3`) |
| 5 | Scrub of tank, 0 errors | operator | `scan: scrub repaired 0B ... with 0 errors` |
| 6 | The four removed Inlands wiped | operator | `disk.wipe` jobs SUCCESS |

**Timing:** steps 1 to 6 need a window before 2026-12-21. Removals are about 1 to 2 hours each, the scrub about 2.5 hours, and the wipes about 6.5 hours (in parallel, overnight). Plan two evenings. If they are not finished by the trip, use plan B below.

Commands for steps 3 to 6 (operator, remote). Run each `-n` dry run first; the real call only after it prints a mapping size:

```
sudo zpool remove -n tank mirror-2          # expect: "Memory that will be used after removing mirror-2: <~90M>"
sudo midclt call pool.query '[["name","=","tank"]]' | jq '.[0].topology.data[] | {name, guid}'
sudo midclt call --job pool.remove 1 '{"label": "<guid of mirror-2>"}'
sudo zpool status tank | sed -n '/remove:/,/config/p'   # progress; wait for "completed"
# then the same for mirror-3, never both at once, never during a scrub
sudo midclt call --job pool.scrub 1 START       # tank is pool id 1; wait for 0 errors
sudo midclt call disk.details | jq '.unused[] | select(.serial|test("IB24A")) | {name, serial}'   # must list exactly the four removed serials
sudo midclt call --job disk.wipe sdX FULL      # one per removed disk, AFTER matching the serial above
```

Expected after steps 3 and 4: `tank` shows `mirror-0`, `mirror-1`, `indirect-2`, `indirect-3`, all ONLINE. Capacity is 7.24T at roughly 66% full (about 4.8T: media 4.66T plus replica, files and qdevice).

Why the wipe: the removed drives still hold old VM, ISO and k8s blocks. They are going back to a store, so they leave wiped.

#### 2. The fifth Inland (bay 2) and the drive to buy

Bay 2 (AK 00013, a bus-dropper from #193) is half of mirror-1 with the WD in bay 8. Buy **one 4TB 2.5 inch SATA TLC SSD with DRAM** before the visit; Micro Center Miami (the original store) is simplest. Proven choices for ZFS mirrors:

| Model | Why | Price (unverified, 2026 NAND prices are volatile) |
|---|---|---|
| Samsung 870 EVO 4TB (MZ-77E4T0) | TLC, DRAM, MKX controller; the most common SATA SSD in ZFS homelabs; 2400 TBW | Micro Center listing shows $449.99 (page data conflicts; check in store) |
| WD Red SA500 4TB (WDS400T2R0A) | TLC, DRAM, NAS-rated endurance (2500 TBW) | $310 to $900 across listings; stock is spotty and it may be end-of-life |

Do not buy another QLC or DRAM-less drive (Inland, WD Blue SA510, Crucial BX500): that is the problem being removed.

**On site (order 5 to 7):**
1. **User:** insert the new drive in **bay 1** (freed by mirror-2). It is a 7 mm 2.5 inch drive in the tray adapter, like the others.
2. **Operator:** confirm the link and the serial: `journalctl -k | grep -E "ata1: SATA link up"`, then `midclt call disk.details | jq '.unused[]|{name,serial,model}'`.
3. **Operator:** replace bay 2's member through the API: `midclt call --job pool.replace 1 '{"label": "<guid of 8045e2a1-...>", "disk": "<new sdX>"}'`. Do not use `zpool replace` from the shell: the middleware partitions the disk and records it.
4. **Resilver:** after the shrink, mirror-1 holds about half of tank, about 2.3T, not 1.3T. Sequential resilver from the WD at 300 to 450 MB/s takes **about 1.5 to 2.5 hours; budget 4**. Done when `zpool status tank` shows `resilvered ... with 0 errors` and mirror-1 has bay 8 plus the new drive, both ONLINE.
5. **Operator:** wipe the old bay 2 drive (now unused): `disk.wipe sdb FULL`, about 6.5 hours. If there is not time, carry it unwiped and say so at the counter. It is the drive with VM history.
6. **User:** pull **bay 2** after reading serial **IB24AK0004S00013** on the label. **Operator:** confirm `ata2: SATA link down` and mirror-1 still ONLINE.

**If the new drive does not arrive:** do not pull bay 2. Pulling it leaves mirror-1 degraded on the bay 8 WD alone, so a single read error or a drop of that drive loses tank (media, the replica and the etcd backups on `tank/files`). Acceptable only for the hours between pull and resilver with a replacement in hand, never for days. Leave bay 2 in place (it has run since 2026-09-16) and RMA the other four now.

#### 3. Physical procedure (user on site, operator on the phone)

1. **Operator:** `sudo touch /run/bay-leds.hold`, then light the trays: bays 1, 3, 4 and 5 **blue** (pull), bay 2 **red** (not yet), bays 6, 7 and 8 **green** (never). The user reads the colors back, left to right, before touching anything.
2. **User:** for each of bays 3, 4, 5 and 1, in that order: pull the tray, **read the label serial aloud**, and compare it with the table. **Operator:** after each pull, `journalctl -k --since -2min | grep -E "ata[0-9]: SATA link down"` must name that bay's port, and `zpool status tank` must stay ONLINE with no change.
3. Insert the new drive in bay 1 and continue with section 2, steps 2 to 6.
4. **Operator:** `sudo rm /run/bay-leds.hold`. Final check: `zpool status tank` shows mirror-0 and mirror-1 ONLINE, no errors, and the indirect vdevs.

#### 4. Rollback

| Situation | Rollback |
|---|---|
| A drive from a removed vdev (bays 1, 3, 4, 5) was pulled | Nothing to do: it holds no live data, and the pool does not reference it |
| The wrong tray was pulled (a mirror-0 or mirror-1 member) | Re-insert it at once in the same bay. Then `zpool status tank`; if the member shows REMOVED or FAULTED, the operator runs `midclt call pool.online 1 '{"label": "<guid>"}'` (the API form of `zpool online`). ZFS resilvers only the missed writes, seconds to minutes |
| The new drive is faulty during resilver | `midclt call pool.detach 1 '{"label": "<guid of the new member>"}'`. mirror-1 keeps bay 2 plus bay 8, unchanged; bay 2 stays |
| Bay 2 was pulled before the resilver finished | Re-insert it and run `pool.online` (as above), then let the resilver finish first |

#### 5. Plan B: prerequisites not finished before the trip

Pull nothing that is still a pool member. Bring the new drive anyway. If a bay is free by then, do only section 2 (replace bay 2). RMA only drives that are already out of the pool. The rest wait for a later visit or a second purchase.

#### 6. What to carry to Micro Center

- All five Inland drives, labels readable, in anti-static bags.
- The original receipt: Micro Center Miami, 2025-01-16, ref 185-PO-111768, Inland Platinum 4TB SKU 661249 x5.
- The September RMA pack: `~/rma-inland-ssd-2026-09-16.md` (the three AK / VE1R9204 drives, bus drops).
- The December addendum: `~/rma-inland-ssd-2026-12-addendum.md` (the two AJ / VE1R9004 drives, write stalls).
- Serials: IB24AK0004S00013, IB24AK0004S00064, IB24AK0004S00004, IB24AJ0004S00183, IB24AJ0004S00059.
- Ask for a refund or for non-Inland replacements. Like-for-like replacements of the same model would bring the same two failure modes back.

## 9. Kubernetes (k8s-core)

Measured read-only on 2026-12-16, around 16:30Z. Nothing changed.

### Recommendation: (a), move to `flash/k8s`, one app at a time

The deciding fact is the SLOG, not the export path. Once `flash` is a
mirror on both SN850X drives (`attach`), `tank` has no log device left.
`tank` keeps its SLOG on nvme0 through the moves, and `remove_log` waits until
`tank/k8s` has gone quiet (section 8). Almost every write the cluster makes to
`tank/k8s` is synchronous:

| Dataset | Since NAS boot (2.6 d) | 60 s sample |
|---|---|---|
| `tank/k8s` | 41.4 GB written, 40.7 GB through the SLOG (98%) | 130 KiB/s, 6.1 ZIL commits/s, all to the SLOG |
| `tank/media` | 87 KB written, 8 commits | 0 |
| VM zvols (moving to `flash` anyway) | the rest of the 352 GB of SLOG traffic | about 0.6 MiB/s |

Source: `/proc/spl/kstat/zfs/tank/objset-*`, which has per-dataset ZIL
counters on this OpenZFS.

The writers are the NFS clients' COMMITs and fsyncs:
- Prometheus WAL;
- Loki;
- Alertmanager;
- the SQLite databases (6 apps, listed below).

Without the SLOG those commits land on the SATA mirrors, including mirror-2,
whose device write tail is 67 ms to 4 s (`reports/tank-mirror2-latency.md`).

Option (c) would therefore not be a "do nothing". It is the one option that
makes things worse, unless `tank` keeps a log device.

`sync=disabled` on `tank/k8s` is rejected. A power cut could corrupt SQLite
and the TSDB, and the UPS battery is already suspect (truenas.md, finding 4).

| Option | Verdict |
|---|---|
| (a) `flash/k8s`, recreate each PVC | **Chosen.** Small (14 G live) and reversible per app. History shows this provisioner already re-binds recreated PVCs to their old directory (below). |
| (b) mount `flash/k8s` at `/mnt/tank/k8s` | **Rejected.** See below. |
| (c) leave on `tank` | Only acceptable if `tank` keeps a SLOG. If expert-truenas keeps one SN850X as the `tank` log device, (c) is fine and this section reduces to "no change". |

**Why (b) is rejected.**
- The middleware has no API for it. `pool.dataset.create` always derives
  `/mnt/<pool>/<name>` (`middlewared/plugins/pool_/dataset.py:469`) and refuses
  a path that already exists. NFS shares are validated against the pool's own
  `/mnt/<pool>` (`plugins/nfs.py:575`, `:977`). The only route is a shell
  `zfs set mountpoint`, which is unsupported.
- It is also dangerous. If `flash` is missing at boot or imports after `tank`,
  NFS serves the empty directory on `tank`. Hard-mounted clients write into it
  without any error: Prometheus would start an empty TSDB, and every *arr app
  would initialise a fresh database.

### What mounts NFS from the NAS today

| Export | Consumer | After tank-split |
|---|---|---|
| `/mnt/tank/k8s` | nfs-subdir provisioner (`k8s-argocd infrastructure/nfs`, static PV `pv-release-name-nfs-subdir-external-provisioner`), plus 16 Bound PVs with the path baked in | moves (this plan) |
| `/mnt/tank/media` | static PV `nfs-media` (PVC `media/jellyfin-media`): sonarr, radarr, bazarr, qbittorrent, nzbget. The Jellyfin VM mounts it outside the cluster | stays on `tank`, no change. No sync dependency (8 commits in 2.6 d) |
| `/mnt/tank/files/postgresql` | all 3 k8s nodes in fstab at `/mnt/etcd_backup` (soft, noauto, nofail). It holds the etcd snapshots from `etcd-snapshot.service` | stays, **if `tank/files` stays**. If it moves, the fstab line in the etcd_snapshot role must move with it |
| `/mnt/tank/isos` | not mounted by the cluster | Proxmox's concern |

There are no inline `nfs:` pod volumes. Every NFS use is a PV.

### How the move works

- The StorageClass `k8s-nfs` uses `pathPattern: ${.PVC.namespace}/${.PVC.name}`,
  so a PV's directory is `<base>/<ns>/<pvc>`. The base is only the provisioner's
  `NFS_PATH` plus its own static PV.
- The Released PVs prove the mechanism. 11 of the 12 point at the same directory
  as the Bound PV that replaced it, so a recreated PVC re-binds to its existing
  directory.

**Steps**
1. Change the provisioner to `/mnt/flash/k8s`:
   - `values.yaml`;
   - `deployment.yaml`;
   - `persistentvolume.yaml`, which is immutable, so it needs Replace=true;
   - README.

   PVs that are already Bound keep their `tank` path and keep working.
2. Then, one app at a time:
   1. stop the writer;
   2. final copy of its directory;
   3. delete the PVC and its old PV. Reclaim is `Retain`, so no data is
      touched;
   4. let Argo, or the StatefulSet, recreate the PVC. It lands on `flash`, in
      the already copied directory;
   5. start the app.

**Copying**
- Seed in advance with `zfs send -R tank/k8s@seed | zfs recv flash/k8s`. This
  keeps the 32 snapshots and the NFSv4 ACLs.
- Per app, the final copy is a local NAS-side `rsync -aH --delete` of one
  directory, with the writer stopped. New files inherit the ACLs from the seed.
- Never copy SQLite or the TSDB while the app runs.

**`flash/k8s` settings, to match today:**
- recordsize 16K;
- lz4;
- atime off;
- sync standard;
- export to 192.168.1.0/24 with maproot `media`;
- daily snapshot task, kept 1 month (replaces the `tank/k8s` task).

### App order

Rule for SQLite apps: scale to 0 through git, never `rollout restart`; copy;
then scale back to 1 through git. They go first, as asked. The first one is the
canary.

| # | App (ns/PVC) | Data | Stop method | Notes |
|---|---|---|---|---|
| 1 | dashboard/goatcounter-data | SQLite (WAL) | replicas 0 in git | canary, low value |
| 2 | media/prowlarr-config | SQLite (WAL) | replicas 0 in git | |
| 3 | media/bazarr-config | SQLite | replicas 0 in git | |
| 4 | media/jellyseerr-config | SQLite (WAL) | replicas 0 in git | |
| 5 | media/sonarr-config | SQLite (WAL), 151M | replicas 0 in git | |
| 6 | media/radarr-config | SQLite (WAL), 290M | replicas 0 in git | |
| 7 | media/qbittorrent-config | config files | replicas 0 in git | |
| 8 | media/release-name-nzbget-config | config files | replicas 0 in git | |
| 9 | automation/hobby-bot-data | small files | replicas 0 in git | |
| 10 | automation/outings-data | 410K | suspend CronJob, nginx to 0 | |
| 11 | automation/lab-scout-state | 5K | suspend CronJob | no pod between runs |
| 12 | science/hats-catalogs | 1.9M | lsdb scheduler and worker to 0 | |
| 13, 14 | monitoring/alertmanager-...-0 and -1 | nflog and silences | one replica at a time: delete PVC, then pod; the StatefulSet recreates both | the other replica keeps alerting up |
| 15 | monitoring/storage-loki-0 | 4.8G | nodeSelector hold in git (chart ignores replicas 0) | logs gap during the copy |
| 16 | monitoring/prometheus-...-0 | 7.0G TSDB | Prometheus CR replicas 0 in git | last; metrics gap during the copy |

**Not migrated (decide before the window):**
- 2.1G orphan `media/jellyfin-config` (from Aug 2025; Jellyfin is a VM now);
- `media/jellyseerr-config.pre-seerr-3`;
- `default/bazarr-config`;
- `trading/trading-data`;
- `web/dandadan-data`.

They come across with the `zfs send` anyway. Delete the 12 Released PVs before
the window; with `Retain` that touches no data.

### Gates per app
- Pod Ready.
- Mount source is `192.168.1.15:/mnt/flash/k8s/...` (`findmnt` on the node).
- For SQLite apps, `PRAGMA integrity_check` is ok, and the app UI shows its
  history.
- For Prometheus, data from before the copy can still be queried.
- No NFS errors in kubelet.
- The ArgoCD app is Healthy.

### Rollback
- Per app: stop it, then create a static PV with the old `tank` path and a
  claimRef to the recreated PVC. Alternatively, rsync back to `tank`.
- `tank/k8s` stays untouched and read-only until every app has run on `flash`
  for a week. Only then can it be destroyed.

### PRs and the flag

Merging must change nothing on a running system.
- **ansible-quasarlab:** `flash/k8s`, its export, its snapshot task and the
  seed replication sit behind `tank_split_enabled: false` (expert-truenas
  owns this).
- **k8s-argocd:** there is no flag. Argo applies `main`, so the provisioner
  path change is the window PR itself. It is opened as a draft, labelled "do
  not merge before the window", after `flash/k8s` exists. The per-app
  scale 0 and 1 commits are part of the window.

### Window plan, k8s part (re-read 2026-12-16 about 23:00Z)

**Facts that changed since the 16:30Z read**
- All three etcd disks are local: k8cluster1 on pve SSD1, k8cluster2 on pve2
  ssd_1, k8cluster3 on pve2 ssd_2. Only the 150G OS disks (scsi0) and the
  cloud-init drives sit on truenas-plugin (lun3, lun4, lun20).
- 16 app PVs are Bound on `tank/k8s`. 12 Released PVs remain, all Retain.
- 12 of the 16 PVCs are in git (Argo recreates them after a delete; selfHeal
  is on). The 4 monitoring ones come from StatefulSet claim templates
  (alertmanager-0, alertmanager-1, prometheus-0, loki-0). The StatefulSet
  recreates them when its pod starts without a PVC.
- sonarr.db is damaged: one index plus one page (k8s-argocd #330). It is
  repaired before the window, so it moves clean. If not, it moves as-is; the
  repair does not depend on where the file lives.
- MetalLB now has memberlist (k8s-argocd #331, #333), so a node that goes
  down no longer strands its L2 IPs.

**Why k8s goes right after the seed.** `tank` keeps its SLOG on nvme0 during
the moves, so nothing gets slower while they run. But `remove_log` (section 8,
step c) refuses while `tank/k8s` takes more than 12 ZIL commits in 120 s, and
`attach` comes after it. So the k8s moves are on the critical path to the
`flash` mirror. They start as soon as `flash/k8s` is exported and the seed has
landed. They can run while the PVE batches run, because the per-app copy is a
NAS-local rsync of at most 7G. Rsync rules (agreed with expert-truenas):
- NAS-local only, run by k8s-core as truenas_admin;
- `/mnt/tank/k8s/<ns>/<pvc>/` to `/mnt/flash/k8s/<ns>/<pvc>/`, with `--delete`
  only ever on the flash side;
- writer stopped, one app at a time, nothing ever written to `tank`.

The seed is as of tank's last 00:00 NAS-time snapshot, so each app's final
rsync is what makes it current.

**Order**

| Step | What | How | Est. |
|---|---|---|---|
| K0 | Delete the 12 Released PVs | `kubectl delete pv` (Retain: no data touched) | 2 min |
| K1 | Provisioner to flash | merge k8s-argocd #334 (draft today); gate: new provisioner pod Ready, `findmnt` shows `/mnt/flash/k8s` | 10 min |
| K2 | goatcounter, prowlarr, bazarr, jellyseerr, sonarr, radarr, qbittorrent, nzbget | one PR scales all 8 to 0; then **one app at a time**: final rsync, delete PVC + PV, Argo recreates the PVC on flash, check the mount source and `integrity_check`; then one PR scales all 8 to 1 | 45 min |
| K3 | hobby-bot, outings, lab-scout, hats-catalogs | same pattern: one stop PR (replicas 0, CronJobs suspended), per-app moves, one start PR | 30 min |
| K4 | alertmanager-0, then alertmanager-1 | no PR: for one replica, delete the PVC, then the pod; the StatefulSet recreates both on flash; wait Ready and gossip 2/2 before the other | 10 min |
| K5 | loki-0, then prometheus-0 | one stop PR (Prometheus CR replicas 0; Loki held Pending by a nodeSelector no node has, because chart loki 22.0.1 renders 1 single-binary replica on filesystem storage whatever replicas says, and an unscheduled pod does not hold its PVC); move loki, then prometheus; one start PR. Logs and metrics gap for the copy only | 25 min |

About 2 hours for the k8s part, mostly PR CI and the Argo poll. The data
copies are under 15G in total.

Grouping the stop and start into one PR per phase saves about 12 PR cycles.
The data moves stay strictly one app at a time, with a gate per app. The user
accepted brief downtime on 2026-12-16.

**PVE batches 6 to 8 (the k8s VMs' OS disks).** These are same-host online
`qm disk move` of scsi0 only. etcd is not on the plugin, so no drain is
needed. Rules:
- one node at a time;
- k8s-core gives "kN GO" after etcd is 3/3, and checks Ready, etcd 3/3 and
  the VIP after each move before the next.

**Rollback**
- One app: stop it through git, then either point a static PV with the old
  `tank` path at the recreated PVC (claimRef), or rsync back. Start it through
  git.
- All of k8s: revert #334, then do the per-app rollback above for each moved
  app. `tank/k8s` stays untouched until every app has run a week on flash.
- Nothing in K0 to K5 deletes data: PVs are Retain and `tank/k8s` is only
  read.
