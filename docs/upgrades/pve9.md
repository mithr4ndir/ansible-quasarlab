# Proxmox VE 8.4 to 9.3 upgrade plan (pve, then pve2)

**Done.** pve and pve2 run 9.3.1 (read 2026-12-29). Section 0.0 still applies to every move between them.

Prepared 2026-12-14, replacing the 2026-12-13 version. Every fact below was read
live on 2026-12-14 with read-only commands, unless it says otherwise. Re-run the
preflight in section 2 before each window; this file goes stale.

Target, from `download.proxmox.com` trixie `pve-no-subscription` on 2026-12-14:
`proxmox-ve 9.3.0`, `pve-manager 9.3.1`, Debian 13 trixie, kernel
`proxmox-kernel-7.0` (via `proxmox-default-kernel 2.1.0`), `corosync 3.2.0-pve1`,
`pve-qemu-kvm 11.1.3-4`, `libpve-storage-perl 9.1.26`. Today both hosts run
`pve-manager 8.4.21`, kernel `6.8.12-43-pve`, `pve-qemu-kvm 9.2.0-8`,
`libpve-storage-perl 8.3.8`, corosync `3.1.10`.

Execution policy: the operator starts every step marked OPERATOR. Nothing here
reboots or upgrades a host on its own. Each host gets its own window, never both
on the same day.

## 0. Decisions, in one place

### 0.0 Never live-migrate between pve and pve2 (2026-12-16)

**x86-64-v3 makes a live migration between the two vendors start, not survive.**
On 2026-12-16, in the pve2 window, every guest ran `cpu: x86-64-v3` (user decision
the same day, terraform-quasarlab #59, ansible-quasarlab #364). Six guests moved live
from pve2 (AMD) to pve (Intel). Each migration task finished cleanly, with about 50 ms
of downtime.

- Five of them then hung or kernel-panicked within 1 to 3 minutes: command-center1,
  authentik, wazuh, jellyfin and k8cluster3. The panic was `RIP kvm_kick_cpu+0x61`,
  "Fatal exception in interrupt".
- The sixth, an authentik round trip earlier that day, survived by luck.
- pve also logged a TSC frequency mismatch: VM 3393624 kHz against host 2494223 kHz,
  with no TSC scaling.

Cause (operator RCA):
- A guest patches every KVM hypercall at boot to VMMCALL (AMD) or VMCALL (Intel).
- On the other vendor, KVM has to rewrite that instruction in read-only kernel text,
  which faults.
- `kvm_kick_cpu`, the PV spinlock kick enabled by PVE's default `+kvm_pv_unhalt`, is
  the hypercall in use. It fails in both directions.

Rules from now on, both windows and any other move:
- **Offline only**: `qm shutdown`, `qm migrate` (disks on `truenas-plugin` are shared,
  so it moves only the config), `qm start` on the other host.
- **HA guests** (jellyfin): `ha-manager crm-command relocate vm:<id> <node>`, which
  stops and starts. Never HA node maintenance mode, which live-migrates.
- **Live plus an immediate reboot is not acceptable**: the panic can come first.
- A green migration task and a ping test prove nothing; the guest died minutes later.
- The way back for a hung guest is `qm reset`. `qm reboot` and `qm shutdown` time out
  because the guest agent is dead.

`maintenance_evacuate_cross_vendor_cpu_types` is empty and `_live` is false, and a
test guards both (`tests/test_maintenance_evacuation.py`). Decision 0.1 (1)(a), 4.2
and the live moves in 7.2 below are superseded by this section.

### 0.1 Open, for the user (2026-12-15)

1. **command-center1 (VM 105) across CPU vendors.** SUPERSEDED by 0.0: there is no live
   option, only (b) or (c). Original text: tf #47 is merged
   (2026-12-14) but not applied: `qm config 105` still says `cpu: host` with
   nothing pending. pve2 is AMD and pve is Intel, so with `host` it cannot move
   live. Pick one:
   - (a) apply tf #47, cold boot 105 (2 to 3 minutes down), run the 4.2 canary,
     then merge `maintenance_evacuate_cross_vendor_live: true`. It moves live in
     the window and future windows plan it automatically. **Recommended.**
   - (b) skip tf #47 for now: move 105 offline by hand from a laptop before the
     window, then back after. It is about 10 minutes down each way.
   - (c) leave 105 on pve2, down for the whole window (about an hour). The
     window is then run from a laptop, and the timers and this session are
     down with it.
2. **Order.** Section 4 says pve first. pve2 first is now just as safe: both
   hosts run 8.4, every evacuee moves 8 to 8, and no guest disk needs copying
   except the local ones in 7.2. Confirm pve2 first, or keep pve first.
3. **pve2's other services.** jellyfin (HA), authentik (SSO) and wazuh can move
   to pve offline. Their disks are shared, so each is down 1 to 2 minutes each
   way. The alternative is about an hour down. Recommended: move jellyfin and
   authentik; move wazuh only if the memory check in 7.2 passes.

| question | answer | section |
|---|---|---|
| Can freenas-proxmox 2.4.0 survive the upgrade? | No. On PVE 9 its trigger picks `8.patch`, which fails against PVE 9's `ZFSPlugin.pm`, under `set -e`. Our role refuses it on trixie anyway (#286). | 3.1 |
| Does our FreeNAS.pm patch (#313) still apply? | Yes, but that does not help: FreeNAS.pm is the plugin's own file, and the blocker is the ZFSPlugin.pm patch. | 3.1 |
| truenas-proxmox 3.x/4.x? | No. It cannot be installed next to v2 (`Breaks: freenas-proxmox (<< 3.0.0)`), so getting there takes two disk moves, and it keeps the NAS and a third-party plugin in every VM's boot path. | 3.2 |
| NFS bridge (the 12-13 plan)? | Superseded. It removes the plugin but leaves every VM running from the NAS. | 3.2 |
| Storage route | **Done another way, 2026-12-15**: every guest disk is on `truenas-plugin` (official TrueNAS plugin, served by both nodes); freenas-proxmox, `truenas-iscsi` and the old dataset are gone (`truenas-plugin-swap.md`). Section 3 is history. | 3 |
| Host order | **pve first**, then pve2 at least a day later. Not pve2 first: see 4. | 4 |
| command-center1 | No live move across vendors, whatever the cpu type (0.0). Shut it down and move it offline by hand from a laptop, or leave it down for the window. | 0.0 |

## 1. pve8to9 --full, 2026-12-14 (read only)

Full output in Appendix A. Summary: pve has 70 checks, 2 FAIL, 5 WARN. pve2 has 63
checks, 3 FAIL, 3 WARN.

| host | result | finding | fix |
|---|---|---|---|
| pve | FAIL | Hyper-converged Ceph 18 Reef too old | purge the unused Ceph monitor and manager (5.3) |
| pve | WARN | Ceph `HEALTH_WARN`, `noout` not set | same: 0 OSDs, 0 pools, nothing to keep |
| both | FAIL | custom role `AnsibleInventory` uses `VM.Monitor` | swap for `VM.GuestAgent.Audit` after the second host (8.4) |
| pve2 | FAIL | mixed suites: `sources.list` bookworm, `microsoft.list` bullseye | remove the Microsoft repo (5.4); the suite switch is the upgrade itself |
| pve2 | FAIL | `systemd-boot` meta-package installed | `apt remove systemd-boot` (5.5) |
| pve | WARN | UEFI boot but `grub-efi-amd64` not installed | install `grub-efi-amd64` (5.5) |
| both | WARN | removable bootloader `BOOTX64.efi` not kept up to date | debconf `force_efi_extra_removable` (5.5) |
| pve2 | WARN | dkms modules (nvidia 620.70) | purge the NVIDIA driver and CUDA repo (5.6) |
| both | WARN | running guests (pve 9, pve2 8) | handled per window (7) |
| both | NOTICE | LVM guest volumes with autoactivation (SSD1, SSD2; nvme_1tb, ssd_1, ssd_2) | `pve-lvm-disable-autoactivation` after the upgrade (8.5) |
| both | NOTICE | unusual suites: CUDA `/` (pve2), Vector `stable`, Cloudsmith `any-version`, Wazuh `stable` | Cloudsmith goes with the plugin (3.3), CUDA with NVIDIA (5.6); Vector and Wazuh are suite-less, check `apt update` |

What changed since 2026-12-13: the microcode WARN is gone, because #286 is
deployed. Everything else is the same.

Other prerequisites, read on 2026-12-14:

- **TrueNAS**: 25.10.8 (Window A done). freenas-proxmox 2.4.0-1 works only through
  the #313 patch. It is installed on both nodes, with md5 afdf5bcd. REST v2.0 is
  deprecated in 25.x and planned for removal in 26.x, so the plugin is on borrowed
  time even on PVE 8.
- **Kubernetes**: k8cluster1, 2 and 3, all `Ready`, control-plane, v1.35.12,
  containerd 2.2.1. Calico v3.32.4 from the manifest (#315), calico-node 3/3,
  calico-kube-controllers on k8cluster2 with a PDB. No pod outside Running or
  Succeeded. Placement: k8cluster1 on pve, k8cluster2 and k8cluster3 on pve2, so
  2 of 3 etcd members are on pve2.
- **Memory**: pve 45.7 of 125.6 GiB used, pve2 75.4 of 125.7 GiB.
- **Placement**:
  - pve runs npm 100, pbs1 103, timescaleDB 104, musicbot 107, k8cluster1 110, nginx1 112, uptime-kuma 117, postgresql 119 and llm1 121.
  - pve2 runs command-center1 105, k8cluster2 109, k8cluster3 111, nginx2 113, jellyfin 115 (HA moved it on 2026-12-14; tf #48), wazuh 116, authentik 118 and pbs2 120.
- **command-center1**: `cpu: host`, with nothing pending (`qm pending 105`). tf #47
  is merged but **not applied**.
- **Boot**: both hosts UEFI. pve's root VG has 0 free (no snapshot rollback). pve2's
  has 16G free, and its root has 28G free of 94G.
- **Backups**: PBS, 12 daily snapshots per VM, all verified. pbs2 pulls from pbs1
  every hour (details in `local-lvm-disks.md` 2.3).

### 1.1 Re-run, 2026-12-15 (read only)

`pve8to9 --full` on both hosts as root, 2026-12-15. Same counts as 2026-12-14:
pve 70 checks, 2 FAIL, 5 WARN; pve2 63 checks, 3 FAIL, 3 WARN. FAIL and WARN
lines are in Appendix B. What is left, and what closes it:

| host | result | finding | closed by |
|---|---|---|---|
| pve | FAIL | Hyper-converged Ceph 18 Reef too old | #339, operator-run teardown (5.3) |
| pve | WARN | Ceph `HEALTH_WARN`, `noout` not set | #339, same teardown |
| both | FAIL | `AnsibleInventory` uses `VM.Monitor` | #337: pve/common swaps it to `VM.GuestAgent.Audit` by itself once every node runs 9 (8.4); stays FAIL until then by design |
| pve2 | FAIL | mixed suites, `microsoft.list` bullseye | #338: bookworm on both nodes, removed on trixie (5.4) |
| pve2 | FAIL | `systemd-boot` meta-package installed | 5.5, by hand, unchanged |
| pve | WARN | UEFI but `grub-efi-amd64` not installed | 5.5, unchanged |
| both | WARN | removable bootloader not kept up to date | 5.5, unchanged |
| pve2 | WARN | dkms modules (NVIDIA) | 5.6, unchanged |
| both | WARN | running guests (pve 11, pve2 8) | per window (7) |

Facts behind those three PRs, read 2026-12-15:

- The role is held by `ansible@pve` (`acl:1:/:ansible@pve:AnsibleInventory:`), whose
  token `ansible@pve!inventory` the dynamic inventory uses. It was made by hand. 8.4
  (libpve-access-control 8.2.3) has no `VM.GuestAgent.*`, and `pveum` rejects an unknown
  privilege, so the swap can only happen once both nodes run 9 (upstream 9.0.2 drops
  `VM.Monitor` with no migration).
- PowerShell (pve 7.5.0, pve2 7.7.1) is the only package from Microsoft's repo. Its
  trixie suite is signed with key `EE4D7792F748182B`, which the installed keyring
  does not hold, so on trixie #338 removes the repo until that key is added.
- The Ceph on pve is a live, empty cluster: `ceph-mon@pve` and `ceph-mgr@pve` active,
  `HEALTH_WARN OSD count 0 < osd_pool_default_size 3`, 0 OSDs, 0 pools, no `rbd` or
  `cephfs` storage. pve2 has the client libraries only. pve-manager depends on
  `ceph-common`, `ceph-fuse`, `librados2` and `librbd1`; those stay.

## 2. Preflight, every window

Read only, on the host about to be upgraded:

```
pveversion -v | head -3
pve8to9 --full                       # expect 0 FAIL after section 5
pvecm status | sed -n '/Votequorum/,$p'   # Quorate, Qdevice vote present
pvesm status                         # no truenas-iscsi (section 3.3)
grep -h -E '^(scsi|virtio|sata|ide|efidisk|tpmstate)[0-9]+:' /etc/pve/nodes/*/qemu-server/*.conf \
  | grep -c 'truenas-iscsi:'         # must be 0
dpkg -l freenas-proxmox truenas-proxmox 2>/dev/null | grep ^ii   # must be empty
apt-mark showhold                    # must be empty
df -h / /boot/efi
```

From command-center1:

```
kubectl get nodes                    # 3 Ready
kubectl get pods -A --field-selector=status.phase!=Running,status.phase!=Succeeded
ansible-playbook playbooks/maintenance-window.yml -e maintenance_window=<host> --check
                                     # OPERATOR: prints the evacuation plan, changes nothing
```

## 3. Storage: get off the v2 plugin before either window

**History.** This was done another way on 2026-12-15: the TrueNAS plugin swap
(`truenas-plugin-swap.md`) moved every disk to the shared `truenas-plugin` storage
and removed freenas-proxmox. The local LVM-thin route below was not taken.

### 3.1 Why freenas-proxmox 2.4.0 cannot come along

What `freenas-proxmox 2.4.0-1` installs (`dpkg -L`, on pve):

- `FreeNAS.pm`
- patches for `ZFSPlugin` and `pvemanagerlib` in versions `7`, `8` and `8.4`, and none for 9
- a dpkg trigger on `ZFSPlugin.pm`, `pvemanagerlib.js` and `apidoc.js`

Its postinst runs under `set -e`. `find_patch` tries `<pve-manager major.minor>.patch`
first, then walks down `<major>.patch`, `<major-1>.patch`, and so on.

On PVE 9 that is `9.3.patch` (absent), then `9.patch` (absent), then `8.patch`.
Dry run against `ZFSPlugin.pm` from `libpve-storage-perl 9.1.26`, extracted from
the trixie package on 2026-12-14:

| patch | against PVE 9 ZFSPlugin.pm |
|---|---|
| `8.patch` (the one the trigger picks on PVE 9) | **FAILS** |
| `7.patch` | fails |
| `8.4.patch` (only picked when pve-manager is exactly 8.4) | applies |

The dist-upgrade replaces `ZFSPlugin.pm` and fires the trigger, which calls
`apply_patch` on `8.patch` and fails, aborting trigger processing in the middle
of the upgrade. The postinst also prints "v2.x is not supported on Proxmox VE 9"
and then carries on.

Forcing `8.4.patch` by hand would apply as text. But PVE 9 moved QEMU to
`-blockdev`, and nothing tests the v2 LunCmd against it. Not an option for VMs that
matter.

Our own guard agrees: `roles/pve/freenas_iscsi` asserts `pve_freenas_v2_plugin` is
false on anything but bookworm (#286). The #313 FreeNAS.pm patch would still apply
on PVE 9, because FreeNAS.pm is the plugin's file and PVE does not ship it. That is
irrelevant, since the provider hook in ZFSPlugin.pm is gone.

### 3.2 The options

| | local LVM-thin (#311) | truenas-proxmox v3 now, v4 after | NFS bridge (12-13 plan) |
|---|---|---|---|
| Plugin purged before PVE 9 | yes | replaced by another third-party plugin | yes |
| NAS reboot stops VMs | **no** | yes | yes |
| Coexists with v2 during the move | n/a (native storage) | **no**: `truenas-proxmox 3.0.0-1` has `Breaks: freenas-proxmox (<< 3.0.0)` and `Replaces: freenas-proxmox` (v3 apt `Packages`, gh-pages) | n/a |
| Disk moves to finish | 1 | 2 (off v2 to somewhere else, then onto v3) | 1 |
| PVE 8 support | n/a | only 3.0.0 (v3.1+ and v4 need PVE 9), REST only, which 25.x deprecates | n/a |
| Credentials | none | a new TrueNAS API key in 1Password | none |
| Live migration and HA | disk copy; jellyfin HA removed | kept | kept |
| Snapshots and redundancy | PBS only, single SSD | ZFS mirror plus hourly snapshots | same |

The June break is the v3 coexistence problem in real life. On 2026-06-14 an
unattended `dist-upgrade` on pve took `freenas-proxmox 2.2.0` to the 3.0.0
transitional stub and pulled in `truenas-proxmox 3.0.0`. The v2 patches went away
with the old package. On 2026-06-16, `apt-get install --allow-downgrades
freenas-proxmox=2.4.0-1 truenas-proxmox-` restored it, and it was held (dpkg and apt
history on pve). The upstream guide says v2 and v3 storages "can coexist while you
migrate". On one node they cannot, because installing v3 removes v2's provider.
Without that provider, PVE cannot even open the source of a Move Disk.

**Decision: local LVM-thin.** It is the only route that takes the NAS and every
third-party plugin out of the boot path. PBS already covers the backup side. The
costs are listed in `local-lvm-disks.md` 9, and condition 2 there is the one to
decide: the recovery point for databases.

### 3.3 Capacity and steps (both nodes still on PVE 8.4)

Running VMs with roots on `truenas-iscsi` today: 13. "used" is the zvol's
referenced bytes.

| host | VMs | provisioned | used | target pools (free today) |
|---|---|---|---|---|
| pve | 100 npm, 104 timescaleDB, 107 musicbot, 110 k8cluster1, 112 nginx1, 119 postgresql, 121 llm1 | 460.0G | 56.9G | SSD1 (897.8G), optional SSD3 from the empty sdc (870G) |
| pve2 | 109 k8cluster2, 111 k8cluster3, 113 nginx2, 115 jellyfin, 116 wazuh, 118 authentik | 564.0G | 156.1G | ssd_1 (905.7G), ssd_2 (909.2G) |
| total | 13 | 1024.0G | 213.0G | |

Fits at full provisioned size on every target. pve's SSD2 (431G free) stays the
pbs1 datastore and llm1 data disk and takes no roots.

Per pool on pve2, worst case:
- ssd_1: k8cluster2 150G, nginx2 53.5G, jellyfin 53.5G and authentik 53.5G, so 310.5G of 905.7G
- ssd_2: k8cluster3 150G and wazuh 103.5G, so 253.5G of 909.2G

Steps, in order, all OPERATOR, days before window 1:

1. `local-lvm-disks.md` section 3 gates:
   - restore test
   - database recovery point decision
   - jellyfin out of HA
   - optional SSD3
2. `local-lvm-disks.md` section 5, one VM at a time. At the 200 MiB/s cap, about
   85 minutes of copying in all, online. The stopped VMs, templates (to `NAS`) and
   cloud-init drives too.
3. `local-lvm-disks.md` section 8: unused disks, `pvesm remove truenas-iscsi`, a PR
   with `pve_freenas_v2_plugin: false` merged and deployed, then purge the plugin and
   the Cloudsmith repo, and reinstall the pristine PVE files:
   ```
   apt-mark unhold freenas-proxmox
   apt purge freenas-proxmox truenas-proxmox
   apt install --reinstall libpve-storage-perl pve-manager pve-docs
   grep -c freenas /usr/share/perl5/PVE/Storage/ZFSPlugin.pm     # 0
   rm -f /etc/apt/sources.list.d/ksatechnologies-repo.list
   ```
4. Re-run `pve8to9 --full`: the Cloudsmith suite notice is gone.

The TrueNAS boot gate (`pve-guests` waits for `/api/v2.0/system/info`) can go in
the same PR as step 3, since no VM boots from the NAS any more. Keep it if the
`NAS` NFS storage (ISOs, templates) should be up before guests start. It does
not matter for boot.

## 4. Host order: pve first

The question was whether pve2 should go first, since it has the root snapshot and
holds command-center1. Recommendation: **pve first**.

1. **The pve window moves nothing.** pve holds one etcd member (k8cluster1, the
   first member, which stays and goes down), so pve2's two keep quorum. The
   evacuation planner (#309) plans no moves for pve. The first boot of PVE 9 then
   tests only the upgrade itself, not the cross-vendor migration on top.
2. **command-center1 is not ready.** pve2 first means command-center1 has to
   live-migrate AMD to Intel (4.2), which needs tf #47 applied, a cold boot and a
   canary first. None of that is done. pve first gives a day or more to do it on
   PVE 8.
3. **The migration direction is supported either way.** Live migration from
   PVE 8 to PVE 9 is supported. From 9 to 8 it is not: QEMU 11 machine versions do
   not exist on 9.2. With pve first, the pve2 window moves its evacuees from
   pve2 (8) to pve (9), the supported direction, and back once both run 9.
4. **pve's missing snapshot is smaller than it looks after 3.3.** Every guest disk
   is on SSD1/SSD2/SSD3, not on the boot NVMe. A failed pve upgrade means
   reinstalling PVE 8.4 on the NVMe, rejoining the cluster and re-adding the LVM-thin
   storages: the guest volumes are still there (8). pve2's snapshot remains the
   cheaper rollback, which is fine for the host with the bigger blast radius
   (command-center1, two etcd members).

What would flip it to pve2 first: command-center1 already migrated by hand and
the canary passed. Even then, pve first is no worse.

### 4.1 Before window 1 (pve)

- Section 3 done on both nodes.
- Section 5 host fixes on pve (Ceph purge, grub). Section 5 on pve2 can wait until
  before window 2.
- tf #48 merged (jellyfin on pve2; done 2026-12-14).

### 4.2 Before window 2 (pve2): command-center1 must be live-movable

**SUPERSEDED 2026-12-16 by 0.0.** Steps 1 and 2 were done (every guest is on
x86-64-v3). The canary of step 3 "passed" for authentik and then failed for five
guests: never set `maintenance_evacuate_cross_vendor_live: true` (step 4).
Original text:

1. OPERATOR: `terraform apply` in `proxmox/command-center` (tf #47). The plan is
   1 in-place change: `cpu type "host" -> "x86-64-v3"` plus the desc/description
   rename. With `automatic_reboot = false` the provider does not reboot, and PVE
   keeps `cpu` pending. Check that `qm pending 105` shows `new cpu: x86-64-v3`.
2. OPERATOR: a cold boot of command-center1 (`qm shutdown 105 && qm start 105`;
   a guest reboot is not enough). Run it from a laptop, since the session runs on
   it. Check `qm config 105 --current | grep ^cpu` gives `x86-64-v3`, and inside
   the guest `grep -c avx2 /proc/cpuinfo` is above 0.
3. OPERATOR: canary, both hosts still on PVE 8. Live-migrate a throwaway VM with
   `cpu: x86-64-v3` and a local disk from pve2 to pve and back
   (`qm migrate <id> pve --online --with-local-disks --targetstorage SSD1`).
   Then migrate command-center1 itself the same way, with a laptop session open
   to both hosts. Proxmox makes no guarantee for Intel to AMD live migration; this
   test is the evidence. Time it: with its 250G disk now local, expect about
   9 minutes at the 500 MiB/s cap.
4. PR: `maintenance_evacuate_cross_vendor_live: true` in
   `group_vars/all/maintenance_windows.yml`. Merge only after step 3 passed both
   ways.
5. OPERATOR: `maintenance-window.yml -e maintenance_window=pve2 --check` must print
   a plan with no `refuse`:
   - command-center1 live to pve, disk nvme_1tb to SSD2
   - k8cluster3 offline to pve, disks ssd_2 to SSD1
   - k8cluster2 stays and goes down
   - llm1 shed only if memory is short. At today's numbers no shed is needed: pve
     has about 80 GiB free, the moves need 32 GiB, plus the 8 GiB reserve.
6. After #311, k8cluster3's offline move copies its 150G root as well as its 20G
   etcd disk. That is about 6 minutes each way at the cap (`local-lvm-disks.md` 6.5).

## 5. Host fixes on PVE 8, any day before the window (OPERATOR)

Re-run `pve8to9 --full` after each.

### 5.1 Merged already

#286 (roles prepared for PVE 9), #309 and #310 (evacuation), #313 (the plugin
patch), #311 (disk runbook), tf #46 to #48.

### 5.2 Backups

- Every VM on the host has a PBS backup newer than 24h:
  `pvesh get /nodes/<node>/storage/pbs-lab/content --content backup`.
- One restore test per host, to a scratch VMID with no network, booted. A green
  vzdump is not evidence (a `backup=0` disk produced a 1 KB archive).
- Host config off the host:
  ```
  tar czf /root/pve-config-$(hostname)-$(date -u +%Y%m%dT%H%MZ).tgz /etc/pve /etc/network /etc/hosts \
    /etc/apt /etc/modprobe.d /etc/modules /etc/default/grub /etc/kernel /etc/corosync /var/lib/pve-cluster \
    /etc/lvm
  ```
  Then copy it to command-center1 and to the NAS. After #311 `/etc/lvm` matters:
  it is how the LVM-thin storages come back after a reinstall.
- pve2 only, right before the upgrade: `lvcreate -s -L 15G -n root-pre-pve9 pve/root`
  (16G free in the VG).

### 5.3 Ceph on pve

0 OSDs, 0 pools, `HEALTH_WARN` for two years. Done by the tagged pve/common task from
#339, which refuses unless the cluster is empty and pve is its only monitor, then runs
`pveceph purge --crash --logs` and purges the 8 server packages, keeping the client
packages pve-manager depends on. It marks `sudo` manual first: on pve only `ceph-osd`
holds it, and the window's autoremove would take it.

```
ansible-playbook playbooks/proxmox.yml -i inventory.static.ini --limit pve \
  --tags pve_ceph_purge -e pve_ceph_purge_enabled=true --check --diff
ansible-playbook playbooks/proxmox.yml -i inventory.static.ini --limit pve \
  --tags pve_ceph_purge -e pve_ceph_purge_enabled=true --diff
test ! -e /etc/pve/ceph.conf && echo gone; pve8to9 --full | grep -i ceph
```

Check `pvesm status` on pve2 afterwards, because `/etc/pve/ceph.conf` is cluster-wide.

### 5.4 Third-party repos

- Microsoft (PowerShell only): #338 makes pve/common write the bookworm suite on both
  nodes (pve2 was bullseye, pve had it commented out), and remove it on trixie until
  Microsoft's 2025 key is managed.
- Both: Cloudsmith goes in 3.3. Vector and Wazuh are suite-less: check that
  `apt update` is clean after the switch.

### 5.5 Boot loader

Read only, 2026-12-15 22:40Z: `pve8to9 --full`, `efibootmgr -v`,
`proxmox-boot-tool status`, `apt-get -s`, and the dpkg maintainer scripts.

| | pve | pve2 |
|---|---|---|
| firmware | UEFI | UEFI |
| boots from | `Boot0001 proxmox \EFI\proxmox\grubx64.efi` (GRUB, no shim) | `Boot0002 proxmox \EFI\proxmox\shimx64.efi` (shim, GRUB) |
| ESP | `/dev/nvme0n1p2` on `/boot/efi` | `/dev/sdb2` on `/boot/efi` |
| proxmox-boot-tool | not in use (no `/etc/kernel/proxmox-boot-uuids`) | not in use |
| systemd-boot on the ESP | no `/boot/efi/loader` | no `/boot/efi/loader` |
| GRUB packages | `grub-pc` (the BIOS one) and `grub-efi-amd64-bin` | `grub-efi-amd64`, `-signed`, `shim-signed` |
| pve8to9 | WARN: UEFI but no `grub-efi-amd64`; WARN: removable `BOOTX64.efi` not kept up to date | **FAIL: `systemd-boot` meta-package installed**; WARN: removable `BOOTX64.efi` |

**pve2's FAIL is a package, nothing more.** pve2 boots through shim and GRUB,
never through systemd-boot. The `systemd-boot` package is installed but was never
written to the ESP or to NVRAM. The fix is to remove the package. No
`proxmox-boot-tool refresh` is needed: the tool is not in use on either host.
- `apt-get -s remove systemd-boot` removes exactly that one package. It is the
  meta-package, and `systemd-boot-efi` stays.
- Its prerm and postrm do not call `bootctl`, and it owns no file under `/boot`.
- So removing it changes no file on the ESP and no NVRAM entry.

pve2, the one command:
```
apt remove systemd-boot
```

**Rollback: nothing to undo on the boot path.** Do **not** "roll back" with
`apt install systemd-boot`. On a fresh install its postinst runs
`bootctl install`, which would put systemd-boot on the ESP and add an NVRAM
entry. That is exactly the state pve8to9 warns about.

The two WARNs, on both hosts:
1. Removable path. `\EFI\BOOT\BOOTX64.efi` is an older copy of the loader (the
   pve2 hash differs from `\EFI\proxmox\shimx64.efi`). It is the firmware's
   fallback if the NVRAM entry is lost. Fix:
   `echo 'grub-efi-amd64 grub2/force_efi_extra_removable boolean true' | debconf-set-selections -v -u`
   then `apt install --reinstall grub-efi-amd64`.
2. pve only: `apt install grub-efi-amd64`. `apt-get -s` shows it removes `grub-pc`
   and installs `grub-efi-amd64`, nothing else. Without it, GRUB updates in the
   dist-upgrade never reach `/boot/efi` on a host that boots from it.

These two **do** rewrite the ESP (`grub-install`), so take a rollback point first,
on each host:
```
tar -C /boot/efi -czf /root/esp-pre-pve9.tgz . && efibootmgr -v > /root/efibootmgr-pre-pve9.txt
```
Rollback for them: restore that tarball and the boot order:
- `tar -C /boot/efi -xzf /root/esp-pre-pve9.tgz`
- `efibootmgr -o <order from the txt>`; pve2's is 0002,0003,0001,0004,0005, pve's is 0001,0002,0000.
- On pve, also `apt install grub-pc`, which removes `grub-efi-amd64` again.

Then reboot each host once on PVE 8, so a boot loader problem shows up on a
known-good OS. For pve2 that reboot is step 3 of its window (7.2).

### 5.6 NVIDIA on pve2

The dkms modules are on **pve2**, not pve. Read only, 2026-12-15:
- **pve2:** RTX 2080 Ti at `0a:00.0`, bound to `vfio-pci` (`vfio-pci ids=10de:1e07,...`),
  with `nvidia`, `nvidiafb` and `i2c_nvidia_gpu` blacklisted. The card is dead: it
  fails under load on Linux and Windows, bare metal too.
- Installed: driver 620.70.10 from the NVIDIA CUDA repo (`cuda-debian12-x86_64.list`)
  on 2026-05-31: `apt-get install -y --no-install-recommends nvidia-kernel-dkms nvidia-driver-cuda`,
  the bare-metal test. dkms builds it for `6.8.12-20-pve` and `6.8.12-43-pve`.
- No `nvidia` module is loaded (`lsmod`), and no guest has a `hostpci` entry or a PCI
  mapping on either node.
- **llm1 (121, on pve) has no GPU**: `cpu: host`, 48 GiB, CPU inference.
- **pve:** a Quadro K620 with no driver installed and no dkms. pve8to9 reports
  "could not get dkms status" there, which is not a finding.

A trixie build exists: the CUDA `debian13` repo carries
`nvidia-kernel-open-dkms` 620.70.10, the same version. Whether it builds against
the PVE 9 kernel is untested, and it does not matter: nothing uses the driver.

**Plan: purge before the upgrade, do not reinstall.** On pve2:
```
apt purge 'nvidia-*' 'libnvidia-*' cuda-keyring firmware-nvidia-gsp
rm -f /etc/apt/sources.list.d/cuda-debian12-x86_64.list
dkms status                                 # empty
```
`apt-get -s` shows that this removes 23 NVIDIA/CUDA packages (plus the firmware)
and nothing else. Keep `dkms` itself, `vfio-pci ids=` and the `/etc/modprobe.d`
blacklists: the card stays bound to vfio-pci for a future passthrough.

Rollback: add the repo back and run the 2026-05-31 command again.

## 6. Alertmanager silences and the SQLite apps

The maintenance window playbook does both, and these windows reuse its pieces.

- **Silences**: one silence per label (`instance`, `node`, and the guest `name`
  that PveGuestDown uses), because Alertmanager ANDs the matchers inside one
  silence. They cover the host and every guest that moves or goes down, for the
  window's length. OPERATOR, from command-center1, before step 1 of the window,
  with the comment "PVE 9 upgrade <host> <date>". Expire them after section 8.
  AnsiblePlaybookFailed is never silenced. lab_health owns the standing silences:
  do not touch them.
- **SQLite apps on NFS**: never evicted mid-write. Any k8s node that drains or goes
  down goes through `tasks/k8s_sqlite_apps_stop.yml` before the drain and
  `tasks/k8s_sqlite_apps_start.yml` after the node is back. That is
  `k8s_sqlite_apps` in `group_vars/k8s.yml`, namespace `media`, scaled to 0 and
  back through git, never `rollout restart` (memory: corrupts SQLite on NFS).
  The evacuation in #309 and #310 already does this for k8cluster3. For the node
  that stays and goes down with its host (k8cluster1 in window 1, k8cluster2 in
  window 2) do it by hand: cordon, SQLite stop, drain, then after the upgrade
  uncordon, SQLite start.

## 7. The windows

At least a day apart. Never at 10:00 UTC (vzdump), and not on a Sunday the
scheduled `pve`/`pve2` maintenance window timer fires (11:30 UTC, first and third
week). Allow 3 hours each. Check with expert-k8s-core that no kubeadm upgrade is
running.

Before each, OPERATOR:

1. Silences (section 6).
2. Stop the timers on command-center1:
   `sudo systemctl stop ansible-proxmox.timer ansible-security.timer 'ansible-maintenance-*.timer'`.
3. Preflight (section 2): 0 FAIL, plan with no refuse.

### 7.1 Window 1: pve

1. Cordon, SQLite stop, drain k8cluster1. Check `etcdctl endpoint health`: 2 of 3 healthy.
2. Shut down the guests (they stay down for the window, about 45 minutes):
   - npm 100: external access is down for the window; or migrate it to pve2 first, offline, about 5 minutes for 53.5G
   - postgresql 119: Grafana is down; or migrate it the same way
   - timescaleDB 104, musicbot 107
   - nginx1 112: keepalived moves the VIP to nginx2
   - uptime-kuma 117, llm1 121, k8cluster1 110
   - pbs1 103 last: backups pause, pbs2 keeps the copies
3. Upgrade:
   ```
   sed -i 's/bookworm/trixie/g' /etc/apt/sources.list /etc/apt/sources.list.d/*.list
   apt update                       # no errors, no bookworm left: grep -r bookworm /etc/apt
   apt dist-upgrade                 # keep the local lvm.conf; default N on other config prompts
   ```
   `pve/common` writes the same suites once the host reports trixie (#286). The
   `sed` is only to get there.
4. Reboot. Then section 8, on pve.
5. Start the guests: pbs1 first, then postgresql and timescaleDB, then the rest.
   Then uncordon k8cluster1, SQLite start, and wait until etcd shows 3 healthy.

### 7.2 Window 2: pve2

Rewritten 2026-12-15 after the plugin swap, from live state. Decisions 0.1 apply.

**What is on pve2** (`qm config`, 2026-12-15 22:45Z):

| VMID | guest | disks | plan |
|---|---|---|---|
| 105 | command-center1 | `nvme_1tb` 250G (local) | decision 0.1 (1): live, offline by hand, or down |
| 111 | k8cluster3 | `truenas-plugin` 150G + `ssd_2` 20G etcd | offline to pve, etcd disk to `SSD1` (about 1 minute of copy), Ready and etcd gates |
| 109 | k8cluster2 | `truenas-plugin` 150G + `ssd_1` 20G etcd | stays, cordoned and drained, down for the window |
| 115 | jellyfin (HA) | `truenas-plugin` | `ha-manager relocate vm:115 pve`; group `gpu-vms` allows pve |
| 118 | authentik | `truenas-plugin` | offline to pve, nothing to copy |
| 116 | wazuh | `truenas-plugin` | offline to pve if memory allows, else down |
| 113 | nginx2 | `truenas-plugin` | stays and goes down; the VIP stays on nginx1 (pve) |
| 120 | pbs2 | `ssd_1` 32G + `nvme_1tb` 600G | stays and goes down; pbs1 keeps backing up |
| 106 | palworld | `truenas-plugin` | already stopped |

Every move here is **offline** (0.0): shut down, `qm migrate`, start. That holds
for every cpu type, x86-64-v3 included. Park local disks on `truenas-plugin` first
with an online `qm disk move <id> <disk> truenas-plugin --delete 1 --bwlimit 204800`
on pve2. The migrate then moves only the config, and pve's local SSDs see no
writes. Never target pve's SSD1: k8cluster1's etcd disk is on it, and the zero-fill
of a migration target stalled k8cluster1 for 16 minutes on 2026-12-16.

**Memory on pve:** 76 GiB available. The moves need 105 16 + 111 16 + 115 12 +
118 4 = 48 GiB, and wazuh adds 16. With the 8 GiB reserve that is 56, or 72 with
wazuh: it fits, but tight. If pve has less free on the day, leave wazuh down,
or shut down llm1 (48 GiB, sheddable).

**Expected downtime**

| what | down for |
|---|---|
| the pve2 host | 45 to 60 minutes: fixes, a reboot on 8, the upgrade, a reboot on 9, checks. Allow 3 hours |
| k8cluster2 | the whole window; etcd runs on 2 of 3 (k8cluster1 on pve, k8cluster3 moved) |
| k8cluster3 | about 5 minutes each way, one etcd member down during it |
| jellyfin, authentik, wazuh | 1 to 2 minutes each way if moved; else the window |
| command-center1 | (a) none, with a live move of about 6 to 9 minutes; (b) about 10 minutes each way; (c) the window |
| nginx2, pbs2 | the window, with no user impact (VIP on nginx1; pbs1 takes the backups) |
| npm, external access, Grafana | none (on pve) |

**Before the window (OPERATOR, read only unless stated)**

1. Section 2 preflight. Section 6 silences. Stop the timers (section 7).
2. Every pve2 guest has a PBS backup newer than 24 hours (5.2). The 17 fresh ones
   are from 2026-12-15 21:44Z, so take new ones if the window is later.
3. `maintenance-window.yml -e maintenance_window=pve2 --check`. With
   decision (a) done, the plan has no `refuse`: command-center1 live, k8cluster3
   offline. Under (b) or (c), it refuses on command-center1 until 105 is off pve2.

**The window**

1. Evacuate:
   - k8cluster3 offline: cordon, SQLite stop, drain, then
     `qm shutdown 111 && qm migrate 111 pve --with-local-disks --targetstorage SSD1 --bwlimit 512000 && qm start 111`
     (run on pve2). Then uncordon, SQLite start, 5 minutes of `/readyz` through the VIP,
     and `etcdctl endpoint health` 3 of 3 before going on.
   - jellyfin: `ha-manager crm-command relocate vm:115 pve` (stop, move, start; never
     node maintenance mode, which live-migrates).
   - authentik and, if memory allows, wazuh:
     `qm shutdown <id> && qm migrate <id> pve && ssh pve qm start <id>`.
   - command-center1: from a laptop, since the session runs on it,
     `qm shutdown 105 && qm migrate 105 pve && ssh pve qm start 105`, with its disk
     parked on `truenas-plugin` first. Never live (0.0).
2. Cordon, SQLite stop, drain k8cluster2. Shut down 109, 113 and 120.
3. Rollback points, then the fixes on PVE 8:
   ```
   tar czf /root/pve-config-pve2-$(date -u +%Y%m%dT%H%MZ).tgz /etc/pve /etc/network /etc/hosts /etc/apt \
     /etc/modprobe.d /etc/modules /etc/default/grub /etc/kernel /etc/corosync /var/lib/pve-cluster /etc/lvm
   tar -C /boot/efi -czf /root/esp-pre-pve9.tgz . && efibootmgr -v > /root/efibootmgr-pre-pve9.txt
   ```
   Copy both off the host. Then `apt remove systemd-boot`, the removable-path fix
   (5.5) and the NVIDIA purge (5.6). Then `pve8to9 --full`: 0 FAIL, and
   none of the 5.5 or 5.6 WARNs. **Reboot once on PVE 8**: it must come back
   through `Boot0002`, with `pve8to9` unchanged.
4. Root snapshot, right before the upgrade: `lvcreate -s -L 15G -n root-pre-pve9 pve/root`
   (16 GiB free in VG `pve`). Then 7.1 step 3 (sources, `apt dist-upgrade`).
   Reboot. Section 8 on pve2.
5. Start 120, 113 and 109; uncordon k8cluster2, SQLite start, etcd 3 of 3.
6. Moves back, offline only (0.0): `qm shutdown`, `qm migrate <id> pve2`,
   `qm start` on pve2. For jellyfin, `ha-manager crm-command relocate vm:115 pve2`.
   With the disks parked on `truenas-plugin`, this moves only the config. Moving
   the disks back to `ssd_2` and `nvme_1tb` is a later, separate online
   `qm disk move` on pve2. Record any placement that stays changed in terraform-quasarlab by PR,
   so no apply moves it.

**Rollback**

- A step 3 fix goes wrong, still on PVE 8: restore the ESP tarball and the boot
  order (5.5). For NVIDIA, see 5.6.
- After the upgrade, before deleting the snapshot:
  `lvconvert --merge pve/root-pre-pve9`, reboot (the merge completes on
  activation), then restore the ESP tarball if GRUB was updated. Root is back to
  the state just before the upgrade.
  - Keep the snapshot for a good week; it is lost if it fills, so watch
    `lvs pve/root-pre-pve9` Data%.
  - There is no ZFS boot environment: root is on LVM, so this snapshot is the
    equivalent.
- Guest disks are on `truenas-plugin` or on pve2's local SSDs, never on the root
  disk, so a root rollback does not touch them. Anything lost restores from PBS
  (pbs1 on pve; pbs2 holds the replicated copies).
- No live migration between pve and pve2 at all (0.0), and PVE 9 to 8 is not
  supported either: guests move back cold.

## 8. Verification, each host

```
pveversion                          # pve-manager/9.3.x, running kernel 7.0.x-pve
pvecm status | sed -n '/Votequorum/,$p'   # 3 votes, Quorate, Qdevice
systemctl --failed                  # none
pvesm status                        # SSD1/SSD2(/SSD3) or nvme_1tb/ssd_1/ssd_2, NAS, pbs-lab active
grep -r bookworm /etc/apt            # nothing
qm list                             # every guest back; then check the agent answers: qm agent <id> ping
```

From command-center1: `kubectl get nodes` (3 Ready), the non-running pods list
empty, `etcdctl endpoint health` on all three, then calico-node 3/3.

8.1 Restart the timers and watch the next `ansible-proxmox` run in ARA.
`pve/common` must report the trixie suites `ok`, `pve/freenas_iscsi` must skip
the plugin, and `deploy-ha` must pass.

8.2 Backups: run one vzdump of a small VM to `pbs-lab`, restore it to a scratch
VMID, and boot it. That also settles PBS 3.4 against PVE 9 (9).

8.3 Expire the window's silences. Check Alertmanager has no firing alert beyond
the pre-window baseline.

8.4 After the second host only, because privileges are cluster-wide: with #337,
the next hourly `ansible-proxmox` run does it (tag `pve_inventory_role`), and its
debug line says `PVE majors [9]`. By hand, only if that run is not possible:
```
pveum role modify AnsibleInventory --privs Datastore.Audit,Sys.Audit,VM.Audit,VM.GuestAgent.Audit
```
Then check that the inventory still sees guest IPs (host count of the next timer
run in ARA).

8.5 `/usr/share/pve-manager/migrations/pve-lvm-disable-autoactivation` on both
hosts. It matters more now that every root is on LVM-thin.

8.6 HA: if jellyfin is still in HA, the CRM migrates group `gpu-vms` to a rule
once both nodes run 9 (`journalctl -u pve-ha-crm | grep 'groups migration'`);
`pve/ha` accepts that. After #311 it is out of HA, and this is moot.

8.7 Terraform: `terraform plan` per stack with the rc04 pin. Expect only the
known desc/description rename, and no disk changes (`scripts/check-plan.py`).

## 9. Rollback

- Section 3 (storage) is reversible per VM until the old zvols are deleted
  (`local-lvm-disks.md` 10). Keep them until both hosts have run PVE 9 for a week.
- During a window, before the reboot: a failed `apt dist-upgrade` is fixed forward
  (`apt -f install`, `dpkg --configure -a`). Proxmox does not support downgrading
  9 to 8 in place.
- pve2: `lvconvert --merge pve/root-pre-pve9`, then reboot, restores root as it was
  before the upgrade. Remove the snapshot after a good week; it is invalidated if
  it fills.
- pve (no snapshot), or pve2 without one:
  1. Reinstall PVE 8.4 on the boot disk only. The guest SSDs are separate disks:
     do not select them in the installer.
  2. Restore `/etc/network`, `/etc/hosts` and `/etc/lvm` from the tarball.
     `vgscan` finds the guest VGs.
  3. Rejoin the cluster from the surviving node (`pvecm add`).
  4. Re-add the LVM-thin storages with their old names.
  5. Copy the guest configs back.

  The guest disks are untouched. Anything lost restores from PBS: pbs2 holds every
  backup if pbs1's host is the one that failed.
- Live migration from 9 back to 8 is not supported. A guest that ran on the
  upgraded host comes back to an 8 host only with a cold migration.

## 10. Follow-up PRs

- ~~`maintenance_evacuate_cross_vendor_live: true`, after the 4.2 canary.~~ Never (0.0).
- Done 2026-12-15: `pve_freenas_v2_plugin: false` (#349), freenas-proxmox purged (gate 8), the boot gate probes the WebSocket API and the iSCSI portal instead of REST (#355).
- Optional: a `maintenance-window.yml` mode that stops after the evacuation and
  waits for the operator to signal the host is back. It would let both windows
  run steps 1 to 4 and 6 to 8 of the playbook unchanged around a manual
  dist-upgrade. Until then, section 7 by hand.
- PBS 3.4.9 to 4.x: not part of these windows. Only if 8.2 fails does it become a
  prerequisite.

## Appendix A. pve8to9 --full, 2026-12-14, raw

### pve

```
= CHECKING VERSION INFORMATION FOR PVE PACKAGES =

Checking for package updates..
PASS: all packages up-to-date

Checking proxmox-ve package version..
PASS: proxmox-ve package has version >= 8.4-0

Checking running kernel version..
PASS: running kernel '6.8.12-43-pve' is considered suitable for upgrade.

= CHECKING CLUSTER HEALTH/SETTINGS =

PASS: systemd unit 'pve-cluster.service' is in state 'active'
PASS: systemd unit 'corosync.service' is in state 'active'
PASS: Cluster Filesystem is quorate.

Analzying quorum settings and state..
INFO: configured votes - nodes: 2
INFO: configured votes - qdevice: 1
INFO: current expected votes: 3
INFO: current total votes: 3

Checking nodelist entries..
PASS: nodelist settings OK

Checking totem settings..
PASS: totem settings OK

INFO: run 'pvecm status' to get detailed cluster status..

= CHECKING HYPER-CONVERGED CEPH STATUS =

INFO: hyper-converged ceph setup detected!
INFO: getting Ceph status/health information..
WARN: Ceph health reported as 'HEALTH_WARN'.
      Use the PVE dashboard or 'ceph -s' to determine the specific issues and try to resolve them.
INFO: checking local Ceph version..
FAIL: Hyper-converged Ceph 18 Reef is to old for upgrade!
      Upgrade Ceph first to Squid following our how-to:
      <https://pve.proxmox.com/wiki/Category:Ceph_Upgrade>
INFO: getting Ceph daemon versions..
PASS: single running version detected for daemon type monitor.
PASS: single running version detected for daemon type manager.
SKIP: unable to determine versions of running Ceph MDS instances.
SKIP: unable to determine versions of running Ceph OSD instances.
PASS: single running overall version detected for all Ceph daemon types.
WARN: 'noout' flag not set - recommended to prevent rebalancing during upgrades.
INFO: checking Ceph config..

= CHECKING CONFIGURED STORAGES =

PASS: storage 'NAS' enabled and active.
PASS: storage 'SSD1' enabled and active.
PASS: storage 'SSD2' enabled and active.
PASS: storage 'isos' enabled and active.
PASS: storage 'local' enabled and active.
SKIP: storage 'nvme_1tb' disabled.
PASS: storage 'pbs-lab' enabled and active.
PASS: storage 'pve-storage' enabled and active.
SKIP: storage 'ssd_1' disabled.
SKIP: storage 'ssd_2' disabled.
PASS: storage 'truenas-iscsi' enabled and active.
INFO: Checking storage content type configuration..
PASS: no storage content problems found
PASS: no storage re-uses a directory for multiple content types.
INFO: Check for usage of native GlusterFS storage plugin...
PASS: No GlusterFS storage found.
INFO: Checking whether all external RBD storages have the 'keyring' option configured
SKIP: No RBD storage configured.

= VIRTUAL GUEST CHECKS =

INFO: Checking for running guests..
WARN: 9 running guest(s) detected - consider migrating or stopping them.
INFO: Checking if LXCFS is running with FUSE3 library, if already upgraded..
SKIP: not yet upgraded, no need to check the FUSE library version LXCFS uses
INFO: Checking for VirtIO devices that would change their MTU...
PASS: All guest config descriptions fit in the new limit of 8 KiB
INFO: Checking container configs for deprecated lxc.cgroup entries
PASS: No legacy 'lxc.cgroup' keys found.
INFO: Checking VM configurations for outdated machine versions
PASS: All VM machine versions are recent enough

= MISCELLANEOUS CHECKS =

INFO: Checking common daemon services..
PASS: systemd unit 'pveproxy.service' is in state 'active'
PASS: systemd unit 'pvedaemon.service' is in state 'active'
PASS: systemd unit 'pvescheduler.service' is in state 'active'
PASS: systemd unit 'pvestatd.service' is in state 'active'
INFO: Checking for supported & active NTP service..
PASS: Detected active time synchronisation unit 'chrony.service'
INFO: Checking if the local node's hostname 'pve' is resolvable..
INFO: Checking if resolved IP is configured on local node..
PASS: Resolved node IP '192.168.1.10' configured and active on single interface.
INFO: Check node certificate's RSA key size
PASS: Certificate 'pve-root-ca.pem' passed Debian Busters (and newer) security level for TLS connections (4096 >= 2048 RSA)
PASS: Certificate 'pve-ssl.pem' passed Debian Busters (and newer) security level for TLS connections (2048 >= 2048 RSA)
INFO: Checking backup retention settings..
PASS: no backup retention problems found.
INFO: checking CIFS credential location..
PASS: no CIFS credentials at outdated location found.
INFO: Checking permission system changes..
INFO: Checking custom role IDs
NOTICE: Proxmox VE 9 replaced the ambiguously named 'VM.Monitor' privilege with 'Sys.Audit' for QEMU HMP monitor access and new dedicated 'VM.GuestAgent.*' privileges for access to a VM's guest agent.
	The guest agent sub-privileges are 'Audit' for all informational commands, 'FileRead' and 'FileWrite' for file-read and file-write, 'FileSystemMgmt' for filesystem freeze, thaw and trim, and 'Unrestricted' for everything, including command execution. Operations that affect the VM runstate require 'VM.PowerMgmt' or 'VM.GuestAgent.Unrestricted'
FAIL: 1 custom role(s) use the to-be-dropped 'VM.Monitor' privilege and need to be adapted after the upgrade
INFO: Checking node and guest description/note length..
PASS: All node config descriptions fit in the new limit of 64 KiB
INFO: Checking if the suite for the Debian security repository is correct..
NOTICE: found unusual suites that are neither old 'bookworm' nor new 'trixie':
    found suite any-version at in /etc/apt/sources.list.d/ksatechnologies-repo.list:5
    found suite stable at in /etc/apt/sources.list.d/wazuh.list:1
    found suite stable at in /etc/apt/sources.list.d/vector.list:1
  Please ensure these repositories are shipping compatible packages for the upgrade!
NOTICE: found no suite mismatches, but found at least one strange suite
INFO: Checking for existence of NVIDIA vGPU Manager..
PASS: No NVIDIA vGPU Service found.
INFO: Checking bootloader configuration...
WARN: System booted in uefi mode but grub-efi-amd64 meta-package not installed, new grub versions will not be installed to /boot/efi! Install grub-efi-amd64.
WARN: Removable bootloader found at '/boot/efi/EFI/BOOT/BOOTX64.efi', but GRUB packages not set up to update it!
Run the following command:
echo 'grub-efi-amd64 grub2/force_efi_extra_removable boolean true' | debconf-set-selections -v -u
Then reinstall GRUB with 'apt install --reinstall grub-efi-amd64'
INFO: Check for dkms modules...
SKIP: could not get dkms status
INFO: Check for legacy 'filter' or 'group' sections in /etc/pve/notifications.cfg...
PASS: No legacy 'filter' or 'group' sections found!
INFO: Check for legacy 'notification-policy' or 'notification-target' options in /etc/pve/jobs.cfg...
PASS: No legacy 'notification-policy' or 'notification-target' options found!
INFO: Check for LVM autoactivation settings on LVM and LVM-thin storages...
NOTICE: storage 'SSD1' has guest volumes with autoactivation enabled
NOTICE: storage 'SSD2' has guest volumes with autoactivation enabled
SKIP: storage 'nvme_1tb' (lvmthin) is disabled or inactive
SKIP: storage 'ssd_1' (lvmthin) is disabled or inactive
SKIP: storage 'ssd_2' (lvmthin) is disabled or inactive
NOTICE: Starting with PVE 9, autoactivation will be disabled for new LVM/LVM-thin guest volumes. This system has some volumes that still have autoactivation enabled. All volumes with autoactivations reside on local storage, where this normally does not cause any issues.
You can run the following command to disable autoactivation for existing LVM/LVM-thin guest volumes:

	/usr/share/pve-manager/migrations/pve-lvm-disable-autoactivation

INFO: Checking lvm config for thin_check_options...
PASS: Check for correct thin_check_options passed
INFO: Check space requirements for RRD migration...
PASS: Enough free disk space for increased RRD metric granularity requirements, which is roughly 48.63 MiB.
INFO: Checking for IPAM DB files that have not yet been migrated.
PASS: No legacy IPAM DB found.
PASS: No legacy MAC DB found.
INFO: Checking if the legacy sysctl file '/etc/sysctl.conf' needs to be migrated to new '/etc/sysctl.d/' path.
PASS: Legacy file '/etc/sysctl.conf' exists but does not contain any settings.
INFO: Checking if matching CPU microcode package is installed.
PASS: Found matching CPU microcode package 'intel-microcode' installed.
SKIP: No containers on node detected.

= SUMMARY =

TOTAL:    70
PASSED:   45
SKIPPED:  12
WARNINGS: 5
FAILURES: 2

ATTENTION: Please check the output for detailed information!
Try to solve the problems one at a time and then run this checklist tool again.
```

### pve2

```
= CHECKING VERSION INFORMATION FOR PVE PACKAGES =

Checking for package updates..
PASS: all packages up-to-date

Checking proxmox-ve package version..
PASS: proxmox-ve package has version >= 8.4-0

Checking running kernel version..
PASS: running kernel '6.8.12-43-pve' is considered suitable for upgrade.

= CHECKING CLUSTER HEALTH/SETTINGS =

PASS: systemd unit 'pve-cluster.service' is in state 'active'
PASS: systemd unit 'corosync.service' is in state 'active'
PASS: Cluster Filesystem is quorate.

Analzying quorum settings and state..
INFO: configured votes - nodes: 2
INFO: configured votes - qdevice: 1
INFO: current expected votes: 3
INFO: current total votes: 3

Checking nodelist entries..
PASS: nodelist settings OK

Checking totem settings..
PASS: totem settings OK

INFO: run 'pvecm status' to get detailed cluster status..

= CHECKING HYPER-CONVERGED CEPH STATUS =

SKIP: no hyper-converged ceph setup detected!

= CHECKING CONFIGURED STORAGES =

PASS: storage 'NAS' enabled and active.
SKIP: storage 'SSD1' disabled.
SKIP: storage 'SSD2' disabled.
SKIP: storage 'isos' disabled.
PASS: storage 'local' enabled and active.
PASS: storage 'nvme_1tb' enabled and active.
PASS: storage 'pbs-lab' enabled and active.
PASS: storage 'pve-storage' enabled and active.
PASS: storage 'ssd_1' enabled and active.
PASS: storage 'ssd_2' enabled and active.
PASS: storage 'truenas-iscsi' enabled and active.
INFO: Checking storage content type configuration..
PASS: no storage content problems found
PASS: no storage re-uses a directory for multiple content types.
INFO: Check for usage of native GlusterFS storage plugin...
PASS: No GlusterFS storage found.
INFO: Checking whether all external RBD storages have the 'keyring' option configured
SKIP: No RBD storage configured.

= VIRTUAL GUEST CHECKS =

INFO: Checking for running guests..
WARN: 8 running guest(s) detected - consider migrating or stopping them.
INFO: Checking if LXCFS is running with FUSE3 library, if already upgraded..
SKIP: not yet upgraded, no need to check the FUSE library version LXCFS uses
INFO: Checking for VirtIO devices that would change their MTU...
PASS: All guest config descriptions fit in the new limit of 8 KiB
INFO: Checking container configs for deprecated lxc.cgroup entries
PASS: No legacy 'lxc.cgroup' keys found.
INFO: Checking VM configurations for outdated machine versions
PASS: All VM machine versions are recent enough

= MISCELLANEOUS CHECKS =

INFO: Checking common daemon services..
PASS: systemd unit 'pveproxy.service' is in state 'active'
PASS: systemd unit 'pvedaemon.service' is in state 'active'
PASS: systemd unit 'pvescheduler.service' is in state 'active'
PASS: systemd unit 'pvestatd.service' is in state 'active'
INFO: Checking for supported & active NTP service..
PASS: Detected active time synchronisation unit 'chrony.service'
INFO: Checking if the local node's hostname 'pve2' is resolvable..
INFO: Checking if resolved IP is configured on local node..
PASS: Resolved node IP '192.168.1.11' configured and active on single interface.
INFO: Check node certificate's RSA key size
PASS: Certificate 'pve-root-ca.pem' passed Debian Busters (and newer) security level for TLS connections (4096 >= 2048 RSA)
PASS: Certificate 'pve-ssl.pem' passed Debian Busters (and newer) security level for TLS connections (2048 >= 2048 RSA)
INFO: Checking backup retention settings..
PASS: no backup retention problems found.
INFO: checking CIFS credential location..
PASS: no CIFS credentials at outdated location found.
INFO: Checking permission system changes..
INFO: Checking custom role IDs
NOTICE: Proxmox VE 9 replaced the ambiguously named 'VM.Monitor' privilege with 'Sys.Audit' for QEMU HMP monitor access and new dedicated 'VM.GuestAgent.*' privileges for access to a VM's guest agent.
	The guest agent sub-privileges are 'Audit' for all informational commands, 'FileRead' and 'FileWrite' for file-read and file-write, 'FileSystemMgmt' for filesystem freeze, thaw and trim, and 'Unrestricted' for everything, including command execution. Operations that affect the VM runstate require 'VM.PowerMgmt' or 'VM.GuestAgent.Unrestricted'
FAIL: 1 custom role(s) use the to-be-dropped 'VM.Monitor' privilege and need to be adapted after the upgrade
INFO: Checking node and guest description/note length..
PASS: All node config descriptions fit in the new limit of 64 KiB
INFO: Checking if the suite for the Debian security repository is correct..
NOTICE: found unusual suites that are neither old 'bookworm' nor new 'trixie':
    found suite / at in /etc/apt/sources.list.d/cuda-debian12-x86_64.list:1
    found suite stable at in /etc/apt/sources.list.d/vector.list:1
    found suite any-version at in /etc/apt/sources.list.d/ksatechnologies-repo.list:5
    found suite stable at in /etc/apt/sources.list.d/wazuh.list:1
  Please ensure these repositories are shipping compatible packages for the upgrade!
FAIL: Found mixed old and new package repository suites, fix before upgrading! Mismatches:
    found suite bookworm at in /etc/apt/sources.list:1
    found suite bullseye at in /etc/apt/sources.list.d/microsoft.list:1
  Configure the same base-suite for all Proxmox and Debian provided repos and ask original vendor for any third-party repos.
  E.g., for the upgrade to Proxmox VE 9 use the 'trixie' suite.
INFO: Checking for existence of NVIDIA vGPU Manager..
PASS: No NVIDIA vGPU Service found.
INFO: Checking bootloader configuration...
WARN: Removable bootloader found at '/boot/efi/EFI/BOOT/BOOTX64.efi', but GRUB packages not set up to update it!
Run the following command:
echo 'grub-efi-amd64 grub2/force_efi_extra_removable boolean true' | debconf-set-selections -v -u
Then reinstall GRUB with 'apt install --reinstall grub-efi-amd64'
FAIL: systemd-boot meta-package installed. This will cause problems on upgrades of other boot-related packages. Remove 'systemd-boot' See https://pve.proxmox.com/wiki/Upgrade_from_8_to_9#sd-boot-warning for more information.
INFO: Check for dkms modules...
WARN: dkms modules found, this might cause issues during upgrade.
INFO: Check for legacy 'filter' or 'group' sections in /etc/pve/notifications.cfg...
PASS: No legacy 'filter' or 'group' sections found!
INFO: Check for legacy 'notification-policy' or 'notification-target' options in /etc/pve/jobs.cfg...
PASS: No legacy 'notification-policy' or 'notification-target' options found!
INFO: Check for LVM autoactivation settings on LVM and LVM-thin storages...
SKIP: storage 'SSD1' (lvmthin) is disabled or inactive
SKIP: storage 'SSD2' (lvmthin) is disabled or inactive
NOTICE: storage 'nvme_1tb' has guest volumes with autoactivation enabled
NOTICE: storage 'ssd_1' has guest volumes with autoactivation enabled
NOTICE: storage 'ssd_2' has guest volumes with autoactivation enabled
NOTICE: Starting with PVE 9, autoactivation will be disabled for new LVM/LVM-thin guest volumes. This system has some volumes that still have autoactivation enabled. All volumes with autoactivations reside on local storage, where this normally does not cause any issues.
You can run the following command to disable autoactivation for existing LVM/LVM-thin guest volumes:

	/usr/share/pve-manager/migrations/pve-lvm-disable-autoactivation

INFO: Checking lvm config for thin_check_options...
PASS: Check for correct thin_check_options passed
INFO: Check space requirements for RRD migration...
PASS: Enough free disk space for increased RRD metric granularity requirements, which is roughly 48.31 MiB.
INFO: Checking for IPAM DB files that have not yet been migrated.
PASS: No legacy IPAM DB found.
PASS: No legacy MAC DB found.
INFO: Checking if the legacy sysctl file '/etc/sysctl.conf' needs to be migrated to new '/etc/sysctl.d/' path.
PASS: Legacy file '/etc/sysctl.conf' exists but does not contain any settings.
INFO: Checking if matching CPU microcode package is installed.
PASS: Found matching CPU microcode package 'amd64-microcode' installed.
SKIP: No containers on node detected.

= SUMMARY =

TOTAL:    63
PASSED:   42
SKIPPED:  9
WARNINGS: 3
FAILURES: 3

ATTENTION: Please check the output for detailed information!
Try to solve the problems one at a time and then run this checklist tool again.
```

## Appendix B. pve8to9 --full, 2026-12-15, FAIL and WARN only

### pve
```
WARN: Ceph health reported as 'HEALTH_WARN'.
      Use the PVE dashboard or 'ceph -s' to determine the specific issues and try to resolve them.
FAIL: Hyper-converged Ceph 18 Reef is to old for upgrade!
      Upgrade Ceph first to Squid following our how-to:
      <https://pve.proxmox.com/wiki/Category:Ceph_Upgrade>
WARN: 'noout' flag not set - recommended to prevent rebalancing during upgrades.
WARN: 11 running guest(s) detected - consider migrating or stopping them.
FAIL: 1 custom role(s) use the to-be-dropped 'VM.Monitor' privilege and need to be adapted after the upgrade
WARN: System booted in uefi mode but grub-efi-amd64 meta-package not installed, new grub versions will not be installed to /boot/efi! Install grub-efi-amd64.
WARN: Removable bootloader found at '/boot/efi/EFI/BOOT/BOOTX64.efi', but GRUB packages not set up to update it!
TOTAL:    70
PASSED:   45
SKIPPED:  12
WARNINGS: 5
FAILURES: 2
```

### pve2
```
WARN: 8 running guest(s) detected - consider migrating or stopping them.
FAIL: 1 custom role(s) use the to-be-dropped 'VM.Monitor' privilege and need to be adapted after the upgrade
FAIL: Found mixed old and new package repository suites, fix before upgrading! Mismatches:
    found suite bookworm at in /etc/apt/sources.list:1
    found suite bullseye at in /etc/apt/sources.list.d/microsoft.list:1
  Configure the same base-suite for all Proxmox and Debian provided repos and ask original vendor for any third-party repos.
  E.g., for the upgrade to Proxmox VE 9 use the 'trixie' suite.
WARN: Removable bootloader found at '/boot/efi/EFI/BOOT/BOOTX64.efi', but GRUB packages not set up to update it!
FAIL: systemd-boot meta-package installed. This will cause problems on upgrades of other boot-related packages. Remove 'systemd-boot' See https://pve.proxmox.com/wiki/Upgrade_from_8_to_9#sd-boot-warning for more information.
WARN: dkms modules found, this might cause issues during upgrade.
TOTAL:    63
PASSED:   42
SKIPPED:  9
WARNINGS: 3
FAILURES: 3
```
