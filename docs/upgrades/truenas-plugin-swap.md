# Storage plugin swap: freenas-proxmox 2.4.0 to the official TrueNAS plugin

Decided by the user on 2026-12-14: keep ZFS over iSCSI on the NAS and replace the
plugin, rather than moving the disks to NFS or local SSD. Closes #250 when done.

| | Today | After |
|---|---|---|
| Plugin | `freenas-proxmox 2.4.0-1` (held, patched by #313) | `truenas-proxmox-plugin 2.1.24` (pinned, held) |
| Transport | REST `/api/v2.0`, removed in TrueNAS 27 | WebSocket JSON-RPC `/api/current` |
| Storage | `truenas-iscsi` (type `zfs`, iscsiprovider `freenas`) | `truenas-plugin` (type `truenasplugin`) |
| NAS dataset | `tank/proxmox_zfs_vms` | `tank/proxmox_plugin` (sibling, not child) |
| iSCSI target | `proxmox-cluster` (any initiator on 10.10.12.0/24) | `proxmox-plugin` (pve and pve2 IQNs only) |
| Credential in `storage.cfg` | TrueNAS **root password**, plaintext | least-privilege API key (`proxmox_plugin` user) |
| iSCSI client | QEMU userspace (`iscsi://`), no host sessions | kernel open-iscsi on the host, block device to QEMU |

Why not truenas-proxmox 3.x: every 3.x is REST only, v3.1+ does not load on PVE 8.4,
and 3.0.0 `Breaks:` 2.4.0. The evidence is in
`discoveries/lab_expert_council/reports/proxmox_plugin_swap_phase1.md`.

## What merging this PR does

Nothing to any host. `pve_truenas_plugin_enabled` is false everywhere, so the hourly
`proxmox.yml` run skips the new role. The NAS role and the install only run from
`scripts/run-truenas-plugin-swap.sh`, which an operator starts at each gate.

| Piece | Path |
|---|---|
| NAS side | `roles/truenas_plugin_nas` (dataset, snapshot task, initiator group, target, privilege, user, key, 1Password) |
| Host side | `roles/pve/truenas_plugin` (`main.yml` hourly-safe; `install.yml`, `storage.yml`, `move.yml` operator-only) |
| Playbook | `playbooks/truenas-plugin-swap.yml`, tags `nas`, `hosts`, `storage`, `move` (`move` only when asked) |
| Wrapper | `scripts/run-truenas-plugin-swap.sh`: static inventory, `cached_op_read` for the key |
| Tests | `tests/test_truenas_plugin_swap.py` |

Every gate below is a wrapper run plus checks. It is never a hand edit. Every run starts
with `--check --diff`, and the real run follows only if that output is clean.

## Inventory, read 2026-12-14

60 drive references on `truenas-iscsi` across 25 guests (16 on pve, 9 on pve2). #250
counted 61 on 2026-11-03.

| Kind | Count | What happens |
|---|---|---|
| Data disks (`scsi0`, `ide0` on 101) on guests | 17 | `qm disk move` online, gates 3 and 5 |
| `efidisk0` (101, 108, 114) | 3 | `qm disk move` with the guest's batch (all three are stopped) |
| Template base disks (102, 9000, 9001, 9002) | 4 | rebuilt on the new storage, gate 6 |
| Cloud-init drives (`ide2`, `ide0` on 107) | 21 | recreated on the new storage, gate 7 |
| `unusedN` leftovers from old moves | 15 | not moved; deleted in gate 8 (the two 105 disks wait for #201) |

**Capacity.** The disks that move are 1424 GiB provisioned, but only about **250 GiB
is referenced**. Both storages are sparse (`sparse 1` today, `tn_sparse 1` new), with
a 16K blocksize on both. The new dataset gets a 4 TiB `quota`, which bounds child zvols
where a refquota does not. `tank` has 9.0 TiB free. During the moves the old zvols stay
behind as `unusedN` (`--delete 0`), so the peak extra use is about 250 GiB. Hourly
snapshots kept for a week (the same task the old dataset has) hold freed blocks for
seven days after gate 8.

**Time.** Copying 250 GiB at the 200 MiB/s cap (`--bwlimit 204800`, the same pool
reads and writes every byte) takes about 22 minutes. Allow 45 minutes for the mirror's
block-status scan over the full 1424 GiB provisioned. Most disks are under 10 GiB
referenced. The largest are 109 at 59 GiB, 111 at 57 GiB, 110 at 33 GiB and 116 at
30 GiB, which is 5 to 8 minutes each. The calendar is set by the gates, not the copy:

| Gate | Elapsed |
|---|---|
| 0 to 3 | day 1 |
| 4 soak | 24 h |
| 5 batches | days 2 to 4, one or two batches a day |
| 6 to 8 | day 5, about a week end to end |

## Before gate 0

- [ ] TrueNAS on 25.10 or later (25.10.8 now). The plugin needs 25.10 for WebSocket and
  SCRAM keys.
- [ ] k8s 1.36 upgrade DONE line in `reports/upgrades.md`. pve2 holds 2 of 3 etcd
  members.
- [ ] `ha-manager status` clean, `pvecm status` 3 votes.
- [ ] The PBS backup of every guest in the next batch is younger than 24 h and verified.
- [ ] Tell lab_health before each gate that silences hosts. lab_health owns standing
  silences; the swap play makes only its own 30-minute, host-scoped ones and expires
  them.

## Gate 0: NAS side

```
scripts/run-truenas-plugin-swap.sh --tags nas --check --diff
scripts/run-truenas-plugin-swap.sh --tags nas
```

Creates the following, each only if missing:
- the `tank/proxmox_plugin` dataset (quota 4 TiB) and its hourly snapshot task;
- an initiator group holding the two node IQNs, read from
  `/etc/iscsi/initiatorname.iscsi`;
- target `proxmox-plugin` on the existing 10.10.12.2:3260 portal (auth network
  10.10.12.0/24);
- group, privilege `proxmox-plugin-minimal` and user `proxmox_plugin`, using the iSCSI
  role set from upstream `wiki/API-Permissions.md` (no ADMIN role, no NVMe role,
  `web_shell` false);
- API key `truenas-proxmox-plugin`.

The key goes into 1Password Infrastructure as item `truenas-proxmox-plugin API key`. It
is written on stdin with the write token from `~/.op_service_account_token`, read back
once and compared by SHA-256. If storing fails, the play deletes the NAS key again.

It uses `midclt` over SSH (the path `roles/truenas` already uses), not the REST API with
the `quasarlab-automation` key as the brief suggested. It is the same middleware API,
needs no 1Password read, raises no `RESTAPIUsage` alert, and still works on TrueNAS 27.

Verify:
- the second run reports `changed=0`;
- `midclt call iscsi.target.query` shows `proxmox-cluster` unchanged next to
  `proxmox-plugin`;
- the 1Password item exists, with no value printed anywhere.

Rollback: delete the key, user, privilege, group, target, initiator group and the empty
dataset with `midclt call <x>.delete <id>`. Nothing on PVE refers to them yet.

## Gate 1: plugin on pve2

pve2 goes first:
- it has the fewer iSCSI guests (9 against 16);
- command-center1, the control node, is on its local `nvme_1tb` disk there and only its
  cloud-init drive is on iSCSI, so a storage problem on pve2 does not take away the
  machine running the playbook;
- pve has no etcd member and runs the other 16 iSCSI guests, which keep serving if pve2
  has trouble.

vm:115 (jellyfin) is HA in group `gpu-vms` (pve, pve2, nofailback) and runs on pve2. It
is why the install restarts HA under checks rather than letting the postinst do it.

1. A PR sets `pve_truenas_plugin_enabled: true` in `host_vars/pve2/vars.yml`. Once
   merged, the hourly run lays down the repo, pin, `multipath.conf` and `lvmlocal.conf`
   on pve2, but does not install anything.
2. Run:
   ```
   scripts/run-truenas-plugin-swap.sh --tags hosts,storage --limit pve2 --check --diff
   scripts/run-truenas-plugin-swap.sh --tags hosts,storage --limit pve2
   ```
   The play does the following, in order:
   - silences pve2 (instance, node, IP:port) for 30 minutes;
   - checks quorum (3 votes) and HA (no error, fence, recovery, migrate or freeze; LRM
     active or idle);
   - installs 2.1.24 with `TRUENAS_PLUGIN_NO_RESTART=1` and holds it;
   - restarts pvedaemon, pvestatd, pvescheduler and pveproxy, then pve-ha-lrm, then
     pve-ha-crm;
   - waits for the LRM, checks quorum and HA again, asserts the broker is active and
     that PVE loads `truenasplugin`;
   - expires the silences;
   - adds storage `truenas-plugin` with `nodes pve2` and asserts it is `active` on pve2.

Verify:
- `pvesm status` on pve2 shows `truenas-plugin truenasplugin active`;
- `truenas-iscsi` is still active on both nodes;
- `md5sum /usr/share/perl5/PVE/Storage/LunCmd/FreeNAS.pm` is still `afdf5bcd...` (#313);
- `iscsiadm -m session` shows a session to `proxmox-plugin` only.

Rollback:
1. Remove the entry with `pvesm remove truenas-plugin`. This is config only; nothing
   is on the storage yet.
2. Run `apt purge truenas-proxmox-plugin` on pve2. Its prerm stops the broker.
3. Restart the five daemons, using the same ordered tasks with
   `pve_truenas_plugin_enabled: false`.
4. Revert the host_vars PR.

freenas-proxmox is never touched.

## Gate 2: throwaway VM on the new storage (pve2)

Create VM 9100 from Terraform, so it is in code. A one-off stack in
`terraform-quasarlab` with `storage_pool = "truenas-plugin"` and `target_node = "pve2"`,
cloned from 9001 (full clone, because the template is still on the old storage).
Prove each of these and write the result in `reports/upgrades.md`:

| Test | Pass when |
|---|---|
| Boot | Guest agent answers, `lsblk` shows the disk, `fstrim -v /` frees space on the zvol |
| Snapshot | `qm snapshot 9100 t1`, write a file, `qm rollback 9100 t1`, the file is gone |
| Resize | `qm disk resize 9100 scsi0 +2G`, guest sees it after `growpart` |
| Clone | `qm clone 9100 9101 --full`, 9101 boots |
| PBS backup | Back up 9100 to `pbs-lab`, then restore to 9102 on `truenas-plugin`; `/etc` md5 and package list match |
| Host LVM | `pvs` on pve2 shows no guest PVs; no "duplicate VG" warnings |
| multipath | `multipath -ll` is empty |

Live migration needs the storage on both nodes, so it waits for gate 4.

Rollback: `qm destroy` 9100 to 9102 with `--purge`, then remove the Terraform stack.

## Gate 3: one low-value guest (pve2)

106 palworld, which is stopped. If it has to be a running guest, use 116 wazuh, whose
outage is visible but not structural.

```
scripts/run-truenas-plugin-swap.sh --tags move -e '{"pve_truenas_plugin_move_batch": [106]}' --check
scripts/run-truenas-plugin-swap.sh --tags move -e '{"pve_truenas_plugin_move_batch": [106]}'
```

Start it, check the boot and the data, and check a PBS backup of it. Then the daemon
restart test, under a pve2 silence: restart pvedaemon, pvestatd, pve-ha-lrm and
pve-ha-crm one at a time, with `ha-manager status` clean before and after. Confirm the
guest keeps running, keeps its disk, and the storage stays active.

Rollback: `qm disk move 106 scsi0 truenas-iscsi --delete 1` copies it back and
deletes the new zvol. The original old zvol stays as `unused0` and goes in gate 8.

## Gate 4: 24 h soak, then widen

- Leave it 24 h. Every hourly `ansible-proxmox` run must show `changed=0` for
  `pve/truenas_plugin` on pve2 (ARA). The install-version assert must hold, and so must
  the FreeNAS.pm md5. `truenas-plugin` must stay active through the 10:00 UTC backup
  window.
- Widen:
  1. One PR sets `pve_truenas_plugin_enabled: true` for pve and changes
     `pve_truenas_plugin_storage_nodes` to `[pve, pve2]`.
  2. Then run `--tags hosts,storage --limit pve` under the same checks.
  3. Then `--tags storage` reconciles `nodes`.
- Live migration test: VM 9100 pve2 to pve and back, with `qm migrate --online`. pve is
  Intel and pve2 AMD, so 9100 uses `cpu: x86-64-v2-AES`. HA test: add 9100 to HA,
  `ha-manager migrate` it, then remove it.

Rollback: revert the PR, and gate 1's rollback on pve.

## Gate 5: batches by risk

One batch per run. Every batch runs with `--check` first. The play refuses a batch that
breaks a rule:
- a template in the batch;
- a guest on a node the storage does not serve;
- more than one Kubernetes node;
- a Kubernetes node with anything else;
- nginx1 and nginx2 together.

Before each batch, check its PBS backups. After each batch, verify every guest in it:
it boots, or stays running with its agent answering, and its service checks are green.

| Batch | Guests | Notes |
|---|---|---|
| 5a | 101, 108, 114 (stopped Windows, with efidisks) | No service impact. |
| 5b | 107 musicbot, 121 llm1, 104 timescaleDB | Low-traffic services. |
| 5c | 116 wazuh, 118 authentik, 119 postgresql | One at a time if the copy is slow. postgresql holds the Grafana DB: move it outside the 10:00 UTC backup window. |
| 5d | 115 jellyfin | HA resource. Check `ha-manager status` before and after. |
| 5e | 100 npm | External access. Pick a quiet hour. |
| 5f | 113 nginx2 | Then confirm the API VIP still answers. |
| 5g | 112 nginx1 | A separate day from 5f, never with it. |
| 5h | 110 k8cluster1 | The play checks every k8s node is Ready first. |
| 5i | 109 k8cluster2 | Next day. etcd member on pve2. |
| 5j | 111 k8cluster3 | Next day. Last. |

**The arr rules.** The moves are online, so they never restart, drain or evict a pod,
and SQLite on NFS is not at risk from them. The play contains no reboot, stop, migrate
or drain, and a test enforces that. If a Kubernetes node has to reboot for any reason
during this work, use `playbooks/k8s_rolling_reboot.yml`, which scales the SQLite apps
to 0 through git first (#293). Never `rollout restart` an arr app.

**Terraform.** One PR per batch in `terraform-quasarlab`, changing `storage_pool` from
`truenas-iscsi` to `truenas-plugin` for the stacks in that batch:

| Stack | Guests |
|---|---|
| `proxmox/kubernetes/locals.tf` (x3) and `variables.tf` | k8s nodes |
| `proxmox/nginx/locals.tf` (x2) and `variables.tf` | nginx1, nginx2 |
| `proxmox/jellyfin/variables.tf` | jellyfin |
| `proxmox/wazuh/variables.tf` | wazuh |
| `proxmox/authentik/variables.tf` | authentik |
| `proxmox/llm/locals.tf` (`storage_pool`, `data_disk_pool`) and `variables.tf` | llm1 |
| `proxmox/pbs/variables.tf` | pbs |
| `proxmox/command-center/variables.tf` | command-center1 |
| `proxmox/fleetdm/variables.tf` | fleetdm |
| README table | all |

Disks are in `ignore_changes` in `modules/proxmox/vm`. The offline plans for #311
showed a storage_pool change produces only `desc`/`description` updates, with no
replace. Each PR shows its own offline plan (`-refresh=false -lock=false`, mock API)
with no `replace_paths`. Merge it after the batch has moved, so code and reality agree.

## Gate 6: templates

9000, 9001 and 9002 are rebuilt with `scripts/build-cloud-template.sh` onto
`truenas-plugin`, keeping their VMIDs (Terraform's `template_id`). 102 is the old
Debian 12 template: delete it if nothing clones it, or rebuild it the same way. After
that, take the old templates' base zvols out of `truenas-iscsi`.

## Gate 7: cloud-init drives

17 drives on guests; the 4 on templates go with gate 6. On a stopped guest the move play recreates them at once if run with
`-e pve_truenas_plugin_move_cloudinit=true`. On a running guest the same run only
stages the change as pending. It applies at that guest's next `qm reboot`, done one
guest at a time, under the same batch rules:
- k8s nodes through `k8s_rolling_reboot.yml`;
- nginx1 and nginx2 never together;
- 105 (command-center1) last, from another shell.

Proxmox regenerates the same content, so the instance-id does not change and cloud-init
does not re-run (see `local-lvm-disks.md` 6.1).

The guests whose only iSCSI drive is cloud-init are 103, 105, 117 and 120. 103 and 120
are pbs1 and pbs2: reboot them outside the 10:00 UTC backup window and the :30 pull.

## Gate 8: end state

In this order, each step by PR or wrapper run:

1. `grep -l truenas-iscsi /etc/pve/nodes/*/qemu-server/*.conf` lists only the
   `unusedN` lines. Delete those volumes with `qm disk unlink`, previewing each with
   `zfs destroy -nv` on the NAS. Never use `-R`. The 105 disks wait for #201.
2. `grep -l truenas-iscsi /etc/pve/nodes/*/qemu-server/*.conf | wc -l` returns 0.
3. Restore test: pick one guest that has moved, restore it from pbs1 onto
   `truenas-plugin`, and confirm it boots.
4. A PR sets `pve_freenas_v2_plugin: false` on both nodes. The role then stops
   reinstalling and patching freenas-proxmox, which retires the #313 patch task.
5. Remove the old storage entry with `pvesm remove truenas-iscsi`. That takes the root
   password out of `storage.cfg`. Then `apt purge freenas-proxmox` on both nodes, and
   restart the daemons through the install play's ordered restart.
6. Rotate the TrueNAS root password. It sat in `storage.cfg` in plaintext.
7. On the NAS, delete target `proxmox-cluster`, its 62 extents and its initiator group 4.
   Destroy `tank/proxmox_zfs_vms` once it is empty and its snapshots have aged out.
   This needs a NAS-role PR with explicit `absent` tasks.
8. Fix the boot gate: `wait-truenas-api.sh` polls `/api/v2.0/system/info` (REST), which
   TrueNAS 27 removes. Point it at the WebSocket port, or the iSCSI portal, before
   Window B.
9. Close #250. Tell expert-truenas that the Window B gate is clear:
   `grep -c truenas-iscsi /etc/pve/storage.cfg` returns 0, and freenas-proxmox is
   purged.

## Rollback summary

Until gate 8 step 5, freenas-proxmox 2.4.0 and `truenas-iscsi` are untouched and keep
serving every disk not yet moved. A moved disk goes back with
`qm disk move <vmid> <disk> truenas-iscsi`. The old zvol stays as `unusedN` until gate
8, so a failed move can also be undone by pointing the config back at it. Removing the
new storage entry and purging the plugin returns a node to today's state. Gate 8 step 5
is the one-way door: after it, going back means reinstalling 2.4.0 through the role and
moving every disk back.

## Known limits and follow-ups

- **The key is in `storage.cfg` in plaintext.** Plugin 2.1.24 has no
  sensitive-properties support on PVE 8, so the key sits in `storage.cfg`, readable by
  root on both nodes. That is the same place as today's root password, but it belongs
  to a least-privilege user. Newer betas move it out on PVE 9.2.29+. Revisit after PVE 9.
- **TLS verification is off.** `tn_api_insecure 1`, because the NAS serves its default
  self-signed `CN=localhost` certificate and the plugin has no CA option. The traffic
  stays on the direct storage VLAN. Follow-up: a certificate for 10.10.12.2, then set
  `pve_truenas_plugin_api_insecure: false` (a fixed parameter, so it is a remove and
  re-add).
- **Key rotation.** `tn_api_key` is a fixed parameter, so rotation is a remove and
  re-add of the entry, with a new 1Password value and `op-secret-refresh.sh
  truenas_plugin_api_key`.
- **Kernel iSCSI is new on these hosts.** Watch `journalctl -k` for iSCSI errors during
  the soak. #223 (the `GET_LBA_STATUS` flood) came from QEMU's userspace client, so it
  may change.
- **The 1Password write is unproven.** The `op item create` from a JSON template on
  stdin has not been run here; gate 0's SHA-256 read-back is what proves it.
