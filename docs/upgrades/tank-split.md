# tank-split: VM disks from tank to the flash NVMe mirror

Decision (user, 2026-12-16): a new pool `flash` (two WD SN850X 4 TB, mirrored)
takes the VM disks. `tank` keeps media only. This file has two owners:
- the Proxmox sections (1 to 7) are expert-proxmox's;
- the NAS sections (pool, datasets, target, snapshots, replication, the SLOG
  removal) are expert-truenas's, in section 8 and their own PRs.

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
3. NAS (c): remove `tank`'s log vdev only after the VMs have left (dry run: 0 bytes of mapping).
4. NAS (d): attach nvme0 to `flash`, which makes the mirror (resilver of about 300 GiB, minutes).

**Rule:** every move keeps its tank copy (`qm disk move --delete 0`, kept as
`unusedN`) until (d) has finished resilvering **and** the first replication
(`flash/proxmox_plugin` to `tank/replica/proxmox_plugin`) has completed. That
way there are two copies throughout, and no window where a tank VM runs without
the SLOG.

## 3. What is on truenas-plugin today (read 2026-12-16)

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
| pve2 | 105 command-center1, 120 pbs2 | cloud-init only | running |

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

Times are scaled from the plugin swap's measured gate 5 moves, which used the
same cap, with both sides on tank. 54G took 2.4 to 2.6 min, and 150G took 5.7
to 6.4 min. This time the write side is NVMe, so these estimates are on the
safe side. Two streams run at once, one per node (`tnp-stream.sh`). Rules:
- a Kubernetes node is always alone, and only one at a time cluster-wide;
- nginx1 and nginx2 never run concurrently, with the VIP check between them;
- cloud-init drives are replaced in place (`pve_truenas_plugin_move_cloudinit: true`).

| batch | pve stream | est. | pve2 stream | est. |
|---|---|---|---|---|
| 1 | 101, 108, 114 (stopped Windows, offline copy) | 8 min | 106 (stopped), 118 authentik | 6 min |
| 2 | 104, 107, 119, 103, 117 | 7 min | 115 jellyfin (HA), 116 wazuh | 7 min |
| 3 | 100 npm, 121 llm1 | 6 min | 113 nginx2, 105, 120 (cloud-init only) | 3 min |
| 4 | templates 102, 9000, 9001, 9002, by hand (below) | 6 min | VIP check, then nothing | |
| 5 | 112 nginx1, then the VIP check | 3 min | | |
| 6 | 110 k8cluster1 alone, Ready gate | 7 min | | |
| 7 | | | 109 k8cluster2 alone, Ready gate | 7 min |
| 8 | | | 111 k8cluster3 alone, Ready gate | 7 min |

About 50 minutes of moving, so under an hour with the per-batch checks. Batches
1 to 3 overlap across the streams (about 21 min wall), then 4 and 5 (9 min),
then the three Kubernetes nodes back to back (about 21 min).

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

Pool creation, datasets, the target and extents, the snapshot task, the
replication to `tank/replica/proxmox_plugin`, the `tank/isos` send/receive and
share move, and the SLOG removal and mirror attach: owned and written by
expert-truenas, in `roles/truenas_plugin_nas` behind the same flag.
