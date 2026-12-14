# Proxmox VE 8.4 to 9.3 upgrade runbook (pve, then pve2)

Prepared 2026-12-13. Every fact below was read live that day unless it says otherwise.
Re-run the preflight in section 2 before each window; this file goes stale.

Target: `proxmox-ve 9.3.0`, `pve-manager 9.3.1`, Debian 13 trixie, default kernel
`proxmox-kernel-7.0`, corosync `3.2.0-pve1`, `pve-qemu-kvm 11.1.3`, storage API
`APIVER 17`, `APIAGE 8` (read from download.proxmox.com and git.proxmox.com).

Execution policy: the operator starts every step marked OPERATOR. Nothing here
reboots or upgrades a host on its own. Each host is its own window, never both
on the same day, pve first.

## 1. What blocks the upgrade today

`pve8to9 --full`, read only, 2026-12-13:

| host | result | finding | fix | where |
|---|---|---|---|---|
| pve | FAIL | Hyper-converged Ceph 18 Reef too old | purge the unused Ceph monitor and manager (4.3) | runbook |
| pve | WARN | Ceph HEALTH_WARN, `noout` not set | same: 0 OSDs, 0 pools, nothing to keep | runbook |
| both | FAIL | custom role `AnsibleInventory` uses `VM.Monitor` | swap for `VM.GuestAgent.Audit` after the upgrade (6.4) | runbook |
| pve2 | FAIL | mixed suites: `microsoft.list` (bullseye), `pve-no-subscription.list` (bookworm) | Microsoft repo removed (4.4); duplicate file removed by `pve/common` | runbook + PR |
| pve2 | FAIL | `systemd-boot` meta-package installed | `apt remove systemd-boot` (4.5) | runbook |
| pve | WARN | UEFI boot but `grub-efi-amd64` not installed (only `grub-pc`, `grub-efi-amd64-bin`) | install `grub-efi-amd64` (4.5) | runbook |
| both | WARN | removable bootloader `/boot/efi/EFI/BOOT/BOOTX64.efi` not kept up to date | debconf `force_efi_extra_removable` + reinstall grub (4.5) | runbook |
| pve2 | WARN | dkms modules: `nvidia 620.70.10` | purge the NVIDIA driver and CUDA repo (4.6) | runbook |
| both | WARN | no CPU microcode package | `pve/common` installs intel/amd64-microcode from non-free-firmware | PR |
| both | NOTICE | LVM guest volumes with autoactivation | run `pve-lvm-disable-autoactivation` (6.5) | runbook |
| both | NOTICE | third-party suites: Cloudsmith `any-version`, Vector `stable`, Wazuh `stable`, CUDA `/` | Cloudsmith goes with the plugin (3); Vector and Wazuh ship suite-less, check after `apt update` | runbook |
| both | WARN | running guests | expected, handled per window (5) | runbook |

Not in that list, and the biggest risk of all: the storage plugin (section 3).

Facts the brief had wrong, so nobody plans around them:

- Ceph is not absent. pve runs `ceph-mon@pve` and `ceph-mgr@pve` (18.2.8, since
  2024-08) with 0 OSDs and 0 pools. Nothing in `storage.cfg` uses it.
- No VM has a GPU. No `hostpci` line in any VM config. jellyfin (115) lost
  passthrough on 2026-05-31; llm1 (121) runs on pve as a CPU box. pve's Quadro K620 is
  bound to vfio-pci and unused; pve2's RTX 2080 Ti is dead (hardware) and still
  bound to vfio-pci, while the NVIDIA host driver is installed next to it.
- The QDevice is not on command-center1. corosync points at `192.168.1.16`, a
  Debian 13 VM named `qdevice` with `corosync-qnetd 3.0.3`, on the NAS (#199).
  qnetd 3.0.3 already serves corosync 3; corosync 3.2.0 on PVE 9 keeps the same
  qdevice protocol, so nothing changes there.
- The PVE 9 kernel is 7.0, not 6.14.
- pbs1 (103) is a VM on pve, on local SSD1 and SSD2. The pve window takes the
  backup target down.

## 2. Preflight, every window

Read only, run on the host about to be upgraded:

```
pveversion -v | head -3
pve8to9 --full                       # expect 0 FAIL after section 4
pvecm status | sed -n '/Votequorum/,$p'   # Quorate, Qdevice vote present
pvesm status                         # truenas-iscsi gone or disabled (section 3)
grep -h -E '^(scsi|virtio|sata|ide|efidisk|tpmstate)[0-9]+:' /etc/pve/nodes/*/qemu-server/*.conf \
  | grep -c 'truenas-iscsi:'         # must be 0
apt-mark showhold                    # must be empty
df -h / /boot/efi                    # pve2 root is 70% used: 28G free is enough
```

And from command-center1:

```
curl -s http://192.168.1.233:9093/api/v2/alerts | jq length   # note the baseline
```

## 3. Storage: get every disk off the v2 plugin first

### 3.1 Why this is the blocker

Update 2026-12-14: TrueNAS is now on 25.10.8. The v2 plugin works there only
through the two-edit patch in `roles/pve/freenas_iscsi/files/FreeNAS.pm-truenas-25.patch`
(REST v2.0 probe, 25.x version parse). Upstream has no 2.x release for 25.x:
`release/2.x` ends at 2.4.0, v3.0.0 is a rewrite (API key, new storage.cfg
keys) and v3.1+ and v4 require PVE 9. REST v2.0 itself is deprecated in 25.x
and planned for removal in 26.x, so the plugin is now on borrowed time on
both sides. That strengthens the case for getting off it before PVE 9
(this section, or `docs/upgrades/local-lvm-disks.md` if that lands).

30 of the 38 attached VM disks, every cloud-init drive and every template use
`truenas-iscsi`, a `zfs:` storage with `iscsiprovider freenas`. That provider
exists only because `freenas-proxmox 2.4.0-1` (held, Cloudsmith) patches
`ZFSPlugin.pm`, `pvemanagerlib.js` and `apidoc.js`. Measured on TrueNAS
24.10.2.4: 45 zvols attached, 236 GiB referenced, 1552 GiB provisioned.

What goes wrong if the OS is upgraded with it in place:

1. The package bundles patches for 7, 8 and 8.4 only. Its dpkg trigger on
   `ZFSPlugin.pm` picks `8.patch` for PVE 9, and the `triggered` branch of its
   postinst calls `apply_patch` without `||`, under `set -e`, so a failed patch
   fails trigger processing in the middle of the dist-upgrade.
2. Even if it did not, PVE 9's `ZFSPlugin.pm` has no `freenas` provider, so
   every disk on that storage becomes unstartable. The data stays on TrueNAS;
   the VMs do not start.

Why the plugin's own v2 to v3 guide does not work here: it says both versions
can run side by side while disks are moved. They cannot on one node.
`truenas-proxmox` 3.x declares `Breaks: freenas-proxmox (<< 3.0.0)` and
`Replaces: freenas-proxmox`, and `freenas-proxmox` 3.x is a transitional stub
for it. That is exactly what happened on pve on 2026-06-14: an unattended
`apt-get dist-upgrade` took `freenas-proxmox` 2.2.0 to the 3.0.0 stub, pulled in
`truenas-proxmox 3.0.0`, the v2 patches went away, and on 2026-06-16 someone
ran `apt-get install --allow-downgrades freenas-proxmox=2.4.0-1 truenas-proxmox-`
and held it (dpkg and apt history on pve).

Plugin facts as of 2026-12-13 (TheGrandWazoo/freenas-proxmox, read from tags):
v3.2.6 and v4.0.3 are current, both `api() = 15`. PVE 9.3 accepts 9 to 17, so
v4 loads on PVE 9. PVE 8.4 (`APIVER 11`) loads only v3.0.0, which has no
snapshot support. v4 talks REST to SCALE below 25.04, so it works with 24.10.
The official iXsystems plugin is still beta (v2.1.25-beta12) and needs 25.10.
Native PVE ZFS-over-iSCSI providers (comstar, istgt, iet, LIO) need SSH to a
target running one of those daemons; TrueNAS SCALE uses SCST, so none applies.

### 3.2 The plan: an NFS bridge on the same TrueNAS pool

Move every disk, live, to a new NFS storage that PVE 8 and PVE 9 both support
natively. Upgrade. Then decide whether to stay on NFS or move back to iSCSI
through the v4 plugin (3.5). No disk is ever deleted by this plan: every move
keeps the source zvol as `unusedN`, and the zvols stay on TrueNAS until the
operator removes them after the second host has run a full week.

Why NFS and not local LVM: the disks stay on the NAS (where PBS and the hourly
TrueNAS snapshots already cover them), stay shared between nodes (cold
migration keeps working, HA for jellyfin keeps meaning something), and the
copy never leaves the 10G storage link. qcow2 on NFS 4.2 keeps thin
provisioning: QEMU's discard punches holes over NFS 4.2.

Capacity: 236 GiB referenced today; `tank` has 9.06 TiB free. The existing
`isos` share is the wrong place (200G refquota, 141G free).

### 3.3 Pre-upgrade storage steps (both nodes still on PVE 8.4)

All OPERATOR. Do them days before the first window; Move Disk is live.

1. TrueNAS (coordinate with expert-truenas, and do it in the TrueNAS IaC if
   that exists by then): dataset `tank/proxmox_vm_nfs`, compression lz4,
   recordsize 64K, sync standard, refquota 800G (3x today's footprint). NFS
   share of `/mnt/tank/proxmox_vm_nfs`, networks `10.10.12.0/24` only, maproot
   root. Check from both nodes:
   `showmount -e 10.10.12.2 | grep proxmox_vm_nfs`.
2. PVE, once, from either node:
   ```
   pvesm add nfs truenas-nfs --server 10.10.12.2 --export /mnt/tank/proxmox_vm_nfs \
     --path /mnt/pve/truenas-nfs --content images --options vers=4.2
   pvesm status | grep truenas-nfs      # active on both nodes
   ```
3. Move disks, one at a time, stopped and low-value VMs first, the control
   plane one node at a time and never two in the same hour:
   ```
   qm disk move <vmid> <disk> truenas-nfs --format qcow2      # keeps the source as unusedN
   ```
   Order: the stopped VMs 101, 106, 108, 114; then 107, 104, 119, 100, 118, 116;
   then 112 and 113 (the HAProxy pair, not together); then 115 and 121; then
   the control plane 109, 110, 111, a day apart, each after `etcdctl endpoint health` is green on all
   three. The etcd disks (`scsi1` on 109, 110, 111) are local and stay put.
   `efidisk0` moves the same way. `tpmstate0` is already on the `NAS` NFS storage.
4. Cloud-init drives. If `qm disk move` refuses `ide2`, recreate it:
   `qm set <vmid> --delete ide2 && qm set <vmid> --ide2 truenas-nfs:cloudinit`.
   The instance-id comes from the rendered user and network data, not the
   storage, so cloud-init does not re-run and host keys stay (see
   `roles/common/vm_baseline`, ssh_deletekeys).
5. Templates 102, 9000, 9001, 9002 cannot have disks moved. Either clone each to
   a new VMID on `truenas-nfs` and convert that to a template, or leave them and
   rebuild templates after the upgrade. Nothing is a linked clone of them
   (every zvol has `origin -`, checked 2026-09-21), so nothing breaks either way.
6. Verify, both nodes:
   ```
   grep -h -E '^(scsi|virtio|sata|ide|efidisk|tpmstate)[0-9]+:' /etc/pve/nodes/*/qemu-server/*.conf \
     | grep -c 'truenas-iscsi:'        # 0
   ```
   Reboot one VM of each kind (a k8s node, nginx, a database) from its new disk.
7. Take the plugin out of Ansible: merge a one-line PR setting
   `pve_freenas_v2_plugin: false` in `group_vars/proxmox/vars.yml`, and wait
   for one `ansible-proxmox` run (it must not reinstall the package).
8. Disable the old storage, then remove the plugin, both nodes:
   ```
   pvesm set truenas-iscsi --disable 1
   apt-mark unhold freenas-proxmox
   apt purge freenas-proxmox truenas-proxmox
   apt install --reinstall libpve-storage-perl pve-manager pve-docs   # pristine, unpatched files
   grep -c freenas /usr/share/perl5/PVE/Storage/ZFSPlugin.pm          # 0
   rm -f /etc/apt/sources.list.d/ksatechnologies-repo.list
   ```
   The `truenas-iscsi` entry stays in `storage.cfg`, disabled, and the zvols
   stay on TrueNAS: that is the rollback until 7.

Rollback of 3.3 at any point before step 8: `qm disk move <vmid> <disk> truenas-iscsi`
(or point the config back at the `unusedN` zvol). After step 8: reinstall
`freenas-proxmox=2.4.0-1`, hold it, `pvesm set truenas-iscsi --disable 0`,
set `pve_freenas_v2_plugin: true`.

### 3.4 What the TrueNAS boot gate does now

`pve-guests` keeps waiting for `https://10.10.12.2/api/v2.0/system/info`
(`roles/pve/freenas_iscsi`, unconditional). It still matters: the NFS disks
are on the same box. On TrueNAS 26 the REST API goes away and that probe needs
a different URL; that is a TrueNAS-upgrade task.

### 3.5 After both nodes run PVE 9: stay on NFS, or go back to iSCSI

Operator decision, no deadline. Staying on NFS removes the only third-party
code in the storage path. Going back means `truenas-proxmox` from the
GitHub Pages `v4` track (in-place updates from then on, REST on 24.10, websocket
on 25.04+), a TrueNAS API key in 1Password (not the root password that sits in
`storage.cfg` today), a new `truenas:` storage, and Move Disk back. That would
be a new role replacing `pve/freenas_iscsi`, in its own PR.

## 4. Pre-upgrade host fixes

All OPERATOR, on PVE 8, any day before the window. Re-run `pve8to9 --full` after.

### 4.1 Merge first

- ansible-quasarlab PR "pve: prepare the roles for PVE 9": release-driven apt
  suites, non-free-firmware, microcode, deb822 enterprise repos disabled,
  duplicate repo file removed, v2 plugin guard, HA group migration.
- ansible-quasarlab PR "pve: run both Proxmox hosts on UTC".
- terraform-quasarlab PR "pin Telmate provider 3.0.2-rc04": rc01 refuses to
  plan against PVE 9 because it insists on `VM.Monitor`.

### 4.2 Backups

- Every VM on the host has a PBS backup newer than 24h:
  `pvesh get /nodes/<node>/storage/pbs-lab/content --content backup`.
- Restore-test one VM per host to a scratch VMID with no network and boot it.
  A green vzdump is not evidence (2026-10 finding: a `backup=0` disk produced a
  1 KB archive).
- Host config off the host, to command-center1:
  ```
  tar czf /root/pve-config-$(hostname)-$(date -u +%Y%m%dT%H%MZ).tgz /etc/pve /etc/network /etc/hosts \
    /etc/apt /etc/modprobe.d /etc/modules /etc/default/grub /etc/kernel /etc/corosync /var/lib/pve-cluster
  scp it to command-center1 and to the NAS.
  ```
- pve2 only: the root VG has 16G free, so take an LVM snapshot of root right
  before the upgrade: `lvcreate -s -L 15G -n root-pre-pve9 pve/root`. pve's VG
  has 0 free, so pve has no snapshot rollback (section 7).

### 4.3 Ceph on pve (not on pve2)

0 OSDs, 0 pools, HEALTH_WARN for two years. Remove the daemons, keep the
client packages PVE depends on:

```
ceph -s                                     # confirm: osd 0, pools 0
pveceph mgr destroy pve
pveceph stop && pveceph purge --crash --logs   # last monitor: purge handles it
apt purge ceph-mon ceph-mgr ceph-osd ceph-mds ceph-volume ceph
test ! -e /etc/pve/ceph.conf && echo gone
```

`/etc/pve/ceph.conf` is cluster-wide, so check pve2 still has a clean
`pvesm status` after. Check `pveceph help purge` on the host first; the
subcommand names above are from PVE 8.4. `pve/common` keeps a Ceph repo for
the client packages (`ceph-squid` on trixie), because `pve-qemu-kvm` depends on
`ceph-common` (`apt-cache rdepends --installed ceph-common`, checked on pve).
Set `pve_apt_ceph_repo: ""` only if that ever stops being true.

### 4.4 Third-party repos

- pve2: `rm /etc/apt/sources.list.d/microsoft.list` (bullseye; only
  `powershell 7.7.1` came from it). Reinstall PowerShell from the Debian 13
  repo later only if someone needs it on a hypervisor.
- Both: Cloudsmith goes with the plugin (3.3 step 8).
- Vector (`apt.vector.dev stable`) and Wazuh (`packages.wazuh.com 4.x stable`)
  publish suite-less repos; check `apt update` shows no error after the switch.

### 4.5 Boot loader

pve (UEFI, grub-pc installed, systemd-boot not in use):
```
apt install grub-efi-amd64                 # replaces grub-pc
echo 'grub-efi-amd64 grub2/force_efi_extra_removable boolean true' | debconf-set-selections -v -u
apt install --reinstall grub-efi-amd64
efibootmgr -v | head                       # proxmox entry still first
```
pve2 (UEFI, grub-efi-amd64 present, systemd-boot meta-package installed but
not used by proxmox-boot-tool, which is not set up on either host):
```
apt remove systemd-boot
echo 'grub-efi-amd64 grub2/force_efi_extra_removable boolean true' | debconf-set-selections -v -u
apt install --reinstall grub-efi-amd64
```
Reboot each host once on PVE 8 after this, before the window, so a boot loader
problem shows up on a known-good OS.

### 4.6 NVIDIA on pve2

The 2080 Ti is dead and bound to vfio-pci on the kernel command line; the host
driver is not used, and dkms would have to build 620.70 against kernel 7.0.
```
apt purge 'nvidia-*' 'libnvidia-*' cuda-keyring
rm -f /etc/apt/sources.list.d/cuda-debian12-x86_64.list
dkms status                                # empty
```
Keep the `vfio-pci.ids=` command line and `/etc/modprobe.d` blacklists.

## 5. The windows

Two windows, a full day apart at least. Avoid 10:00 UTC (daily vzdump to pbs1).
Do not reboot two members of the same cluster within the same hour, and check
with expert-k8s-core that no kubeadm node upgrade is running.

### 5.1 Before each window (OPERATOR)

1. Alertmanager silence for the host and its guests (matchers on `instance` and
   `node` as the rules use them), comment naming the step. Expire it after.
2. Stop the hourly Ansible run so it cannot race apt: on command-center1
   `sudo systemctl stop ansible-proxmox.timer ansible-security.timer`. Start
   them again after the post-checks.
3. Preflight (section 2): 0 FAIL from `pve8to9 --full`.

### 5.2 Window 1: pve

Guests on pve today: npm 100, pbs1 103, timescaleDB 104, musicbot 107,
k8cluster1 110, nginx1 112, jellyfin 115 (HA), uptime-kuma 117, postgresql 119,
llm1 121; stopped 101, 108, 114 and templates.

- Move what can run elsewhere: with disks on `truenas-nfs` these are cold
  migrations (Intel to AMD, no live migration): npm (external access),
  postgresql (Grafana), then `ha-manager crm-command node-maintenance enable pve`
  moves jellyfin. `qm shutdown <id> && qm migrate <id> pve2 && qm start <id>`
  on pve2.
- Stays down for the window: pbs1 (local disks, backups pause), uptime-kuma
  (local disk), timescaleDB, musicbot, llm1, k8cluster1 (etcd keeps 2 of 3 on
  pve2), nginx1 (keepalived moves the VIP to nginx2).
- Upgrade:
  ```
  sed -i 's/bookworm/trixie/g' /etc/apt/sources.list /etc/apt/sources.list.d/ceph.list
  apt update && apt dist-upgrade      # keep local lvm.conf and issue prompts default: N
  ```
  Ansible would write the same suites once the host reports trixie; this
  `sed` is only to get there.
- Reboot, then 6.

### 5.3 Window 2: pve2, after pve has run a full day

Guests on pve2: command-center1 105, k8cluster2 109, k8cluster3 111,
nginx2 113, wazuh 116, authentik 118, pbs2 120.

- etcd: two of three members (109, 111) are here. Losing pve2 loses quorum
  and the Kubernetes API. Before the window, with expert-k8s-core: move
  k8cluster3 to pve (`qm shutdown 111`, `qm migrate 111 pve --with-local-disks
  --targetstorage SSD1`, start, wait for `etcdctl endpoint health` on all three).
  Then pve2 takes only one member down.
- authentik (SSO) cold-migrates to pve the same way as npm.
- command-center1 goes down with pve2 (local `nvme_1tb`): the Ansible timers,
  ARA and these agent sessions stop. Run the
  window from a laptop with SSH keys to both hosts; the QDevice is on the NAS
  and is not affected.
- pbs2, wazuh, nginx2 stay down for the window.
- Upgrade as 5.2, then 6. Afterwards move k8cluster3 back (or leave it, and
  update `terraform-quasarlab` `proxmox/kubernetes` target_node in a PR so the
  next apply does not migrate it).

## 6. Post-upgrade checks, each host

```
pveversion                          # pve-manager/9.3.x, kernel 7.0.x-pve
uname -r
pvecm status | sed -n '/Votequorum/,$p'   # 3 votes, Quorate, Qdevice
systemctl --failed
pvesm status                         # truenas-nfs, NAS, pbs-lab, local storages active
ha-manager status                    # jellyfin started
qm start <each stopped guest>; check the guest agent answers
```

6.1 Start migrated guests back on their home node when wanted, then
`ha-manager crm-command node-maintenance disable <node>`.

6.2 Restart the Ansible timers on command-center1 and watch the next
`ansible-proxmox` run in ARA: `pve/common` must report the trixie suites as
`ok`, `pve/freenas_iscsi` must skip the plugin, `deploy-ha` must pass.

6.3 Backups: run one vzdump of a small VM to `pbs-lab` and restore it to a
scratch VMID. That also answers the PBS question (section 8).

6.4 After the second host only (privileges are cluster-wide):
```
pveum role modify AnsibleInventory --privs Datastore.Audit,Sys.Audit,VM.Audit,VM.GuestAgent.Audit
```
Then check the inventory still sees guest IPs with a read-only
`ansible-inventory --list` from command-center1 when 1Password quota allows,
or watch the next timer run's host count in ARA.

6.5 `/usr/share/pve-manager/migrations/pve-lvm-disable-autoactivation` on both.

6.6 HA: once both nodes run 9, the CRM migrates group `gpu-vms` to a
node-affinity rule and `failback 0` on vm:115 and deletes `groups.cfg`
(`journalctl -u pve-ha-crm | grep 'groups migration'`). `pve/ha` now accepts that.

6.7 Terraform: `terraform init -upgrade` and `terraform plan` per stack with
the rc04 pin; expect no changes.

## 7. Rollback

- Before 3.3 step 8: nothing to roll back, the OS is untouched.
- During a window, before reboot: a failed `apt dist-upgrade` is fixed forward
  (`apt -f install`, `dpkg --configure -a`), not rolled back. Proxmox does not
  support downgrading 9 to 8 in place.
- pve2: `lvconvert --merge pve/root-pre-pve9` and reboot returns root to the
  pre-upgrade state. Remove the snapshot after a good week
  (`lvremove pve/root-pre-pve9`); a full COW snapshot is invalidated.
- pve (no snapshot), or pve2 if the snapshot is gone: reinstall PVE 8.4 from
  ISO, restore `/etc/network`, rejoin the cluster from the surviving node
  (`pvecm add`), copy guest configs back from the tarball. Guest disks are on
  TrueNAS and untouched; local-disk guests (pbs1, uptime-kuma, command-center1,
  pbs2) restore from PBS, which is why 4.2's restore test is mandatory.
- Storage: the old zvols stay on TrueNAS (as `unusedN` and in the disabled
  `truenas-iscsi`) until both hosts have run PVE 9 for a week.

## 8. PBS 3.4.9 to 4.x

Not part of these windows. PVE 9 talks to PBS 3.4 over the same backup
protocol; the check is 6.3 on real data. If that passes, PBS waits, and is
upgraded later pbs1 then pbs2, each in its own window, after PVE 9 is settled.
If it fails, PBS 4 becomes a prerequisite and gets its own runbook.

## 9. Timezone

`pve/common` sets both hosts to UTC (its own PR). The backup job is already
pinned to `10:00 UTC`. Host-local timers move: `apt-daily-upgrade` (06:00) and
`pve-daily-update` (01:00) then fire at the same instant on both nodes instead
of three hours apart. unattended-upgrades on these hosts never reboots and
never touches `pve-*`, `proxmox-*` or kernels (`group_vars/proxmox`).
