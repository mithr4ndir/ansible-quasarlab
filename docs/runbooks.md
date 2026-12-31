# Operational Runbooks

## Ansible Automation

### Automated Timers

Two system-scoped timers on cmd_center1 enforce config on a schedule. They run
at different cadences; check the unit rather than assuming.

Both use **fixed wall-clock slots with a 2 minute jitter, deliberately offset
from each other**, and neither has a boot trigger: after a reboot each simply
waits for its next slot. Do not change these back to `OnUnitActiveSec`. That
counts from the last activation, so the period becomes the interval plus the
run duration plus the jitter, the two timers drift at different rates, and they
periodically collide. Overlapping runs used to break each other (shared SSH mux
sockets, and a dpkg lock fight on pve that `dpkg_selections` cannot ride out).
Expected windows: security `:00-:05` and `:30-:35`, proxmox `:15-:24`.

| | `ansible-proxmox` | `ansible-security` |
|---|---|---|
| Cadence | `OnCalendar=*:15` | `OnCalendar=*:00,30` |
| Script | `scripts/run-proxmox.sh` | `scripts/run-security.sh` |
| Playbooks | `proxmox`, `vm_baseline`, `monitoring`, `jellyfin`, `authentik`, `lb_setup`, `deploy-ha`, `scanner`, `decoy` | `wazuh`, `crowdsec` |
| Logs | `/var/log/ansible-quasarlab/ansible-*.log` (last 50) | `.../security-*.log` |

!!! note "Grafana is not managed here"
    Grafana runs in Kubernetes as a `kube-prometheus-stack` subchart. Its
    dashboards are ConfigMaps in
    [k8s-argocd](https://github.com/mithr4ndir/k8s-argocd/tree/main/infrastructure/monitoring/grafana-dashboards)
    loaded by the Grafana sidecar. The `grafana_config` role and playbook that
    used to deploy them were removed once Grafana left its VM.

### Where the timers run from, and why it matters

Timers execute from a **dedicated automation checkout**, not from anyone's
working tree:

```
/var/lib/ansible-quasarlab/repo           <- pinned to origin/main
/var/lib/ansible-quasarlab/observability  <- pinned to origin/master
```

At the start of every run each checkout is force-synced to its remote ref
(`scripts/lib/sync-repo.sh`), and the run **aborts** if that sync fails. A tree
the runner cannot verify is a tree it will not deploy from.

!!! danger "Only merged code is deployed. Reverting is not automatic."
    Because the runner pins to `origin/main`, unmerged work is never applied.
    Merge before you expect a change to stick.

    The reverse is weaker than it sounds. The next run re-applies whatever
    `main` **declares**, so a templated file that an unmerged branch changed
    does get reconciled back. Anything imperative or destructive does not:
    tasks absent from `main` have no inverse. From the 2026-08-24 accidental
    deploy, running `main` afterwards would have restored `encoding.xml`, but
    **not** reinstalled the purged NVIDIA packages, **not** recreated the
    deleted `/opt/jellyfin/config.migrated`, and obviously not un-restarted
    Jellyfin.

    After an accidental deploy, read the `changed:` lines in
    `/var/log/ansible-quasarlab/ansible-*.log` and remediate the irreversible
    parts by hand. Do not assume the next run cleaned up.

This replaced an older arrangement where the timers ran directly out of
`~/code/ansible-quasarlab` and tried to freshen it with
`git pull --ff-only origin main`. The return code was never checked and the
scripts do not use `set -e`, so when that tree sat on a feature branch the
fast-forward failed silently and the run applied **whatever was checked out**.
On 2026-08-24 that deployed an unmerged branch fleet-wide, Jellyfin restart
included. See ansible-quasarlab#144.

The practical upshot: you can leave any branch checked out under `~/code` on
cmd_center1 or a laptop without it reaching the fleet.

### Bootstrapping the automation checkout

The checkouts and the unit files are created by the `cmd_center` role, which is
**not** in either timer's playbook list, so this is a one-time manual step after
a rebuild or after changing the timer units:

```bash
ansible-playbook playbooks/cmd_center.yml --tags ansible_timers --diff
```

Verify:

```bash
git -C /var/lib/ansible-quasarlab/repo rev-parse --short HEAD   # == origin/main
systemctl cat ansible-proxmox.service | grep -E 'ExecStart|WorkingDirectory'
```

Both should point at `/var/lib/ansible-quasarlab/repo`. If `ExecStart` still
points into `~/code`, the bootstrap has not run and the fleet is being
configured from a mutable tree.

### Monitoring the timers

| Metric | Meaning |
|---|---|
| `ansible_run_success` / `ansible_playbook_success` | last run / per-playbook result |
| `ansible_run_timestamp_seconds` | drives `AnsibleRunStale` (>1h) |
| `ansible_run_repo_sync_success` | 0 when a run refused to start because it could not pin a checkout |
| `ansible_security_run_repo_sync_success` | same, for the security timer |
| `ansible_playbook_changed_tasks` | drives `AnsiblePlaybookMadeChanges` (info) |
| `ansible_playbook_last_run_info` | ARA report URL of the last run of each playbook |

`ansible_playbook_last_run_info` is what puts a clickable ARA link in the
Discord alert. Each wrapper run tags its playbooks with one ARA label,
`run:<wrapper>:<uuid>`, through the callback's `ARA_DEFAULT_LABELS`, then asks
the ARA API which playbook ids carry that label
(`scripts/lib/ara-run-links.sh`). Correlating on the label rather than "the
newest run of this playbook" is what keeps the link right when a manual run
overlaps a timer run. The lookup is time-bounded and fails open: if ARA is down
the series is simply absent that run, every other metric is written as usual,
and the alert carries no link rather than a generic one. The ARA address lives
in one place, `ARA_BASE_URL` in `scripts/lib/ara-run-links.sh`.

Maintenance windows are linked under the name the alert uses,
`maintenance-window.yml:<window>`, although ARA knows them all as
`maintenance-window.yml`.

Failed runs are linked too, and they are the ones worth opening: the lookup
runs after the playbook loop, which never exits early on a non-zero
`ansible-playbook`. The one gap is a run that dies before its first play
starts (a syntax or inventory error), because the ARA callback attaches labels
at play start; such a run has an ARA record but no label, so it gets no link.

`AnsibleRepoSyncFailed` is **critical**: while it fires, no configuration is
being enforced anywhere. See the k8s-argocd `ansible-automation` rule group.

Both service units set `TimeoutStartSec=3600`. Do not remove it. systemd will
not re-trigger a timer whose oneshot is still `activating`, so an unbounded run
that hangs silently ends **all** future enforcement.

```bash
# Check timer status
systemctl status ansible-proxmox.timer
systemctl list-timers 'ansible-*'

# View latest log
ls -t /var/log/ansible-quasarlab/ansible-*.log | head -1 | xargs cat

# If that is denied, you are not in the adm group. The directory is 0750 and the
# files 0640, group adm, because a task that prints a secret prints it here.
# Vector ships these files to Loki and is in adm for the same reason.

# Trigger a manual run
systemctl start ansible-proxmox.service

# Watch it run
journalctl -u ansible-proxmox.service -f

# What is the automation checkout actually on?
git -C /var/lib/ansible-quasarlab/repo log --oneline -1
```

### Dry Runs
Always dry-run before adding new playbooks or roles to the timer:
```bash
ansible-playbook playbooks/<playbook>.yml --check --diff
```

**Known check-mode behaviors:**
- `get_url` reports `changed` but doesn't actually download files in check mode
- The node_exporter role handles this by skipping download/extract/install when the binary already exists (`stat` check)

### Running Playbooks Manually

Manual runs use **your** working tree, so they apply whatever you have checked
out. That is the point of keeping it separate from the automation checkout, but
it does mean a manual run can deploy uncommitted work. Never edit
`/var/lib/ansible-quasarlab/repo` by hand: the next run discards it.

```bash
cd /home/ladino/code/ansible-quasarlab

# Full run
ansible-playbook playbooks/proxmox.yml --diff
ansible-playbook playbooks/monitoring.yml --diff

# Target specific hosts
ansible-playbook playbooks/monitoring.yml --diff --limit k8cluster2

# Target specific roles
ansible-playbook playbooks/monitoring.yml --diff --tags node_exporter
```

### Onboarding a new VM

**Tag the VM first. Nothing else here works until you do.** Group membership is
derived from Proxmox VM tags, so an untagged VM is in no managed group, no
playbook targets it, and no run reports a problem. That is not a hypothetical:
musicbot (vm107) was built, ran in production, and was never once touched by
Ansible, because it carried no tags. No baseline, no node_exporter, no Wazuh
agent, and nothing anywhere said so (issue #190). See "How groups are formed" in
the repo README for the mechanism.

!!! danger "A missing tag is silent, not loud"
    Ansible reports on the hosts it reached. It cannot report on a host it was
    never told about. Treat "the run was green" as evidence about the hosts in
    the recap and about nothing else.

1. **Tag it in Proxmox.** Every managed VM needs `linux`. Add a role tag
   alongside it so group_vars apply: `linux;k8s`, `linux;media`, `linux;services`.

   ```bash
   qm set <vmid> --tags 'linux;services'
   qm config <vmid> | grep tags
   ```

2. **Codify the tag in Terraform.** The tag is infrastructure, not a one-off. A
   tag set only by hand is lost the next time the VM is rebuilt from
   `terraform-quasarlab`, which puts the host straight back into the
   unmanaged state above.

3. **Confirm it actually landed in the group.** Do not skip this; it is the
   check that would have caught #190.

   ```bash
   ansible-inventory --graph linux | grep <hostname>
   ```

   If the hostname is absent, stop and fix the tag. Nothing downstream will
   tell you.

4. **Add `host_vars/<hostname>/vars.yml` if the host needs overrides**, such as
   `unattended_upgrades_blacklist` for a managed service, or
   `node_exporter_systemd_units`. The directory name must match the inventory
   hostname **exactly, including case**; a mismatch is silently inert.

5. **Dry run, then apply.**

   ```bash
   ansible-playbook playbooks/vm_baseline.yml --check --diff --limit <hostname>
   ansible-playbook playbooks/vm_baseline.yml --diff --limit <hostname>
   ```

6. **Verify the host is genuinely managed**, not merely reachable:

   - the play recap shows the host with `failed=0` and `unreachable=0`
   - `ssh <hostname> 'systemctl is-active node_exporter chrony'` returns active
   - the Wazuh manager lists the agent as active, in the expected group
   - Prometheus has a target for the host and it is `up`
   - the operator SSH keys are present: see "Verifying a host actually got the
     key" in `roles/common/README.md`

7. **Audit the fleet for others like it.** Onboarding one host is a good moment
   to check that no other VM is hiding:

   ```bash
   # Every VM Proxmox knows about, on every node
   ssh root@192.168.1.10 pvesh get /cluster/resources --type vm
   # Every host Ansible knows about
   ansible-inventory --graph linux
   ```

   Anything in the first list and not the second is unmanaged. Stopped
   templates are expected; running VMs are not.

Removing a VM is the mirror image of this, and has its own rules about
Prometheus targets, inventory entries and alert routes. Follow the
decommissioning checklist in the repo `CLAUDE.md` rather than just deleting the
VM.

---

## TrueNAS SCALE

### Important: Appliance Constraints
TrueNAS SCALE is an appliance, so some standard Linux operations don't work:
- `/usr` and `/opt` are **read-only** (ZFS boot pool)
- `apt` is **locked down** ("Package management tools are disabled on TrueNAS appliances")
- Ansible covers monitoring, remote syslog, SSD autotrim, the bay LEDs and the watchdog fix, see `roles/truenas/README.md`
- Networking, shares and pool layout are managed in the TrueNAS UI or API, not by the hourly Ansible runs

### ZFS Pool Health
```bash
ssh truenas_admin@192.168.1.15 'sudo zpool status -L'
```

| Status | Meaning |
|--------|---------|
| `ONLINE`, no errors | Healthy |
| `ONLINE` with CKSUM errors | Data corrected from mirror, investigate drive |
| `DEGRADED` | Drive failed, replace ASAP |
| `FAULTED` | Pool offline, data at risk |

### Clearing Stale Errors
Only do this after the underlying issue is resolved (e.g., drive reseated, cable replaced):
```bash
ssh truenas_admin@192.168.1.15 'sudo zpool clear tank'
```

### Pool layout

| Pool | Shape | Holds |
|---|---|---|
| `flash` | one mirror of two NVMe SSDs | VM disks (iSCSI) and the Kubernetes volumes (NFS) |
| `tank` | two mirrors of SATA SSDs | media, files, database dumps, a replica of the VM disks |
| `boot-pool` | single NVMe | TrueNAS itself |

Since the tank split (2026-12-16 and 17, `docs/upgrades/tank-split.md`) `tank` has
no separate log or cache device, and two of its four mirrors were removed. The
drives from the batch that kept dropping off the SATA bus are no longer in a pool.

**A clean SMART report does not prove a drive is fine.** Those drives failed by
dropping off the SATA bus under sustained writes, which SMART does not report.
That shows up in the kernel log, so look there as well:

```bash
# On the NAS. Bus dropouts and link resets, which SMART will never show you.
dmesg | grep -ciE 'COMRESET|hard resetting|failed command'    # count
dmesg | grep -iE 'COMRESET|hard resetting|failed command|ata[0-9]+: ' | tail -40
zpool status -L
```

The count was 0 on 2026-12-29.

**Why mirrors over RAIDZ:** iSCSI block storage and databases need random I/O, and
mirrors resilver faster and grow by adding pairs.

### Identifying a physical drive before you pull it

**Do not identify a drive by its `sd` letter.** Linux assigns them in discovery
order, so they move across reboots. In 2026-09 `sdb` sat on `ata1` and `sda` on
`ata2`. On 2026-12-29 it was the other way round.

On the DXP8800 chassis the bay LEDs map as `diskN` = kernel `ataN` = the **Nth
tray counting from the left** (confirmed visually 2026-09-16). That is the
mapping to trust, and it is not the `sd` ordering.

The authoritative chain, from a ZFS vdev member to a physical tray:

```bash
zpool status -L                               # sdX per vdev member (without -L: PARTUUID)
readlink -f /dev/disk/by-partuuid/<uuid>      # -> /dev/sdX
readlink -f /sys/block/sdX                    # -> .../ataN/...   N is the tray, from the left
ls -l /dev/disk/by-id/                        # serials, to cross-check
```

!!! danger "On 2026-09-16 the wrong tray was pulled twice, and mirror-3 briefly had zero working disks"
    Bay 5 was lit. A helper pulled **bay 3** instead, twice. Bay 3 held the
    only live drive in mirror-3, whose other member was already down, so that
    vdev went to **zero working disks**. One more mistake there would have been
    data loss, not an inconvenience.

    It was caught only by reading `ata3: SATA link down` in the kernel log. The
    person's own account of which tray they had pulled was wrong **both times**,
    so do not accept a verbal report as evidence, including your own.

    After any reseat or pull, confirm which port actually changed before
    concluding anything:

    ```bash
    journalctl -k | grep -E 'ata[0-9]+: SATA link (up|down)|detaching|Attached SCSI disk'
    ```

### TrueNAS Alerts via API
```bash
API_KEY=$(cat ~/.config/truenas/api-key)

# List alerts
curl -sk "https://192.168.1.15/api/v2.0/alert/list" \
  -H "Authorization: Bearer ${API_KEY}" | \
  python3 -c "import json,sys; [print(f'{a[\"id\"]}  {a[\"level\"]}  {a[\"formatted\"][:80]}') for a in json.load(sys.stdin)]"

# Dismiss an alert
curl -sk "https://192.168.1.15/api/v2.0/alert/dismiss" \
  -X POST -H "Authorization: Bearer ${API_KEY}" \
  -H "Content-Type: application/json" -d '"<alert-id>"'

# Disable SMART on a drive
curl -sk "https://192.168.1.15/api/v2.0/disk/id/%7Bserial%7D<SERIAL>" \
  -X PUT -H "Authorization: Bearer ${API_KEY}" \
  -H "Content-Type: application/json" -d '{"togglesmart": false}'
```

### Config Backup
Daily automated backup via systemd timer on cmd_center1:
- **Timer**: `truenas-config-backup.timer` (OnCalendar=daily, RandomizedDelaySec=30min)
- **Script**: `/home/ladino/code/truenas-config-backup/backup.sh`
- **Repo**: Private GitHub repo (contains encrypted config DB with secretseed)
- **API key**: `~/.config/truenas/api-key` (chmod 600)

---

## Node Exporter

### Deployment
Managed via `roles/monitoring/node_exporter`. Deployed to all hosts in the `[linux]` and `[pve_monitored]` groups.

### TrueNAS-Specific
- Installs to `/var/lib/node_exporter` instead of `/usr/local/bin` (read-only filesystem)
- Configured via `host_vars/truenas/vars.yml`: `node_exporter_install_dir: /var/lib/node_exporter`
- Vector is skipped on NAS hosts (`when: "'nas' not in group_names"`)

### Idempotency and upgrades
The role runs the installed binary's `--version` and reinstalls only when it differs from `node_exporter_version` (or the binary is missing or will not run). A new binary notifies the `Restart node_exporter` handler. Until 2026-10-15 the guard was only "binary exists", so version bumps silently upgraded nothing and the fleet sat on 1.7.0 (#225).

To upgrade:
1. In `roles/monitoring/node_exporter/defaults/main.yml`, set `node_exporter_version` and `node_exporter_tarball_sha256` (from the release's `sha256sums.txt`, cross-checked with `gh api repos/prometheus/node_exporter/releases/tags/v<version> --jq '.assets[].digest'`).
2. Before merging, run the new binary on one host on a spare port with the role's exact flags and diff `node_scrape_collector_success` against the running one.
3. Merge. `monitoring.yml` in the hourly `ansible-proxmox.timer` run rolls it out; confirm with `count by (version) (node_exporter_build_info)` in Prometheus.

---

## Proxmox Hosts

### GPU Passthrough (pve2)

!!! warning "Historical as of 2026-05-31. Nothing below is live configuration."
    No VM on any node has held a GPU since 2026-05-31. The RTX 2080 Ti was
    removed after it repeatedly fell off the bus under VFIO, Jellyfin moved to
    CPU transcoding, and the card was repurposed. `pve_gpu_vms` is empty, so the
    `pve/hookscripts` role now tears this machinery down rather than deploying
    it, and `a3abfe7` purged the NVIDIA stack from the k8s nodes and the PVE
    hosts.

    Confirm before assuming either way:

    ```bash
    grep -l hostpci /etc/pve/qemu-server/*.conf    # expect: no matches
    ```

    See `docs/decisions/2026-05-31-jellyfin-cpu-transcoding.md` and
    `roles/pve/hookscripts/README.md`. Kept here because it is the record of
    what the configuration was, and what to restore if passthrough is ever
    reinstated. Note the two recovery layers had latent bugs that made them
    ineffective; the hookscripts README lists them, and they must be fixed
    before anyone relies on this again.

The configuration as it stood:

- RTX 2080 Ti passed to k8cluster2 (VM 109) via vfio-pci
- PCI addresses: `0a:00.0` (VGA), `0a:00.1` (Audio), `0a:00.2` (USB), `0a:00.3` (Serial)
- GRUB: `amd_iommu=on iommu=pt`
- VFIO IDs: `10de:1e07,10de:10f7,10de:1ad6,10de:1ad7`
- nvidia is blacklisted on the host — GPU is exclusively for VM passthrough
- VM 109 config: `machine: q35`, `hostpci0: 0000:0a:00.0,pcie=1,x-vga=0`

**GPU stability fixes applied:**
- **Driver**: 570.211.01 inside k8cluster2 (upgraded from 535 to fix RmInitAdapter failures)
- **GSP disabled**: `options nvidia NVreg_EnableGpuFirmware=0` in VM's `/etc/modprobe.d/nvidia.conf`
- **Hookscript**: `/var/lib/vz/snippets/gpu-reset.sh` — PCI remove/rescan before VM start
  - Attached: `qm set 109 --hookscript local:snippets/gpu-reset.sh`
  - Only triggers on `qm stop`/`qm start`, NOT on `sudo reboot` from inside VM
  - Logs: `/var/log/gpu-reset.log` on pve2

**Root cause**: NVIDIA GPUs retain internal state after faults (Xid 45 errors from ffmpeg/CUDA). Without a PCI bus reset, the GPU enters a dirty state where `RmInitAdapter` fails on the next driver load. The hookscript ensures a clean PCI reset on every VM start cycle.

### VM Inventory

Read from `pvesh get /cluster/resources --type vm` on 2026-12-29. VMs move, so
check before planning maintenance.

**pve (192.168.1.10)**, 125G RAM, 48 threads:
| VMID | Name | Status | RAM | Role |
|------|------|--------|-----|------|
| 103 | pbs1 | running | 4G | Backup server |
| 105 | command-center1 | running | 16G | Ansible control node, kubectl access |
| 110 | k8cluster1 | running | 16G | K8s control-plane + etcd member |
| 121 | llm1 | running | 48G | CPU inference |
| 102, 108, 131, 9000, 9001, 9002 | templates / stopped | stopped | | AD, game server, cloud-init templates |

**pve2 (192.168.1.11)**, 125G RAM, 32 threads:
| VMID | Name | Status | RAM | Role |
|------|------|--------|-----|------|
| 100 | npm | running | 6G | Nginx Proxy Manager |
| 107 | musicbot | running | 4G | Discord music bot |
| 109 | k8cluster2 | running | 16G | K8s control-plane + etcd member |
| 111 | k8cluster3 | running | 16G | K8s control-plane + etcd member |
| 112 | nginx1 | running | 4G | HAProxy, K8s API |
| 113 | nginx2 | running | 4G | HAProxy, K8s API |
| 115 | jellyfin | running | 12G | Media server (HA-managed, `vm:115`) |
| 116 | wazuh | running | 16G | SIEM manager + indexer |
| 117 | uptime-kuma | running | 2G | Uptime monitoring |
| 118 | authentik | running | 4G | SSO |
| 119 | postgresql | running | 4G | PostgreSQL |
| 120 | pbs2 | running | 4G | Copy of the backups on pbs1 |
| 106, 130 | stopped | stopped | | Game servers |

**pve3 (192.168.1.12)**, itself a VM on the NAS:
| VMID | Name | Status | RAM | Role |
|------|------|--------|-----|------|
| 101 | scanner1 | running | 8G | Vulnerability scanner |

**pve4 (192.168.1.14)** runs no VMs.

No VM has a `hostpci` entry. See "GPU Passthrough (pve2)" above.

### Patching etcd

kubeadm picks the etcd image at each Kubernetes upgrade. Between upgrades,
`playbooks/k8s_etcd_image.yml` moves the members to the patch pinned in
`roles/k8s/etcd_image/defaults/main.yml` by editing the image in the static
pod manifest. It does not set `etcd.local.imageTag` in kubeadm-config, because
a pinned imageTag stops kubeadm from upgrading etcd at the next minor, and
kubeadm never downgrades etcd, so a later `kubeadm upgrade node` on the same
minor leaves the newer patch alone.

The cluster is on Kubernetes 1.37.4 and etcd 3.7.0 (read 2026-12-29), but the pin
is still 3.6.17-0 from the step before it. The playbook refuses a downgrade, so set
the pin to a 3.7 patch before using it.

For each member the role checks that all members are healthy, runs
`etcd-snapshot.service` (the encrypted snapshot, `roles/k8s/etcd_snapshot`)
and stops unless it succeeded, pulls the new image, copies the manifest to
`/root/k8s-upgrade-backup/etcd.yaml.<old tag>`, edits the image, and waits up
to 5 minutes for the member to report the new version and for every member to
be healthy. It refuses a downgrade and a manifest whose image it does not
recognise. No drain is needed: the API server keeps serving through the other
two members.

One member at a time, the etcd leader last, as ladino from
`/var/lib/ansible-quasarlab/repo` at `origin/main`:

```bash
# Who leads:
kubectl -n kube-system exec etcd-k8cluster1 -- etcdctl --cacert=/etc/kubernetes/pki/etcd/ca.crt \
  --cert=/etc/kubernetes/pki/etcd/server.crt --key=/etc/kubernetes/pki/etcd/server.key \
  endpoint status --cluster -w table
ansible-playbook playbooks/k8s_etcd_image.yml -i inventory-cache.ini --limit k8cluster1 --check --diff
ansible-playbook playbooks/k8s_etcd_image.yml -i inventory-cache.ini --limit k8cluster1
# then the next follower, then the leader; gates (nodes Ready, Argo CD healthy,
# VIP /readyz) between members.
```

Rollback of one member: copy the backup over
`/etc/kubernetes/manifests/etcd.yaml`. Patch releases within 3.6 share the
storage format.

### Rebooting the Kubernetes nodes

The nodes never reboot themselves. The weekly k8s maintenance window
(`docs/maintenance-windows.md`) patches them and runs
`playbooks/k8s_rolling_reboot.yml`. To do it sooner, run that playbook by hand from
command-center1, in a checkout that is at `origin/main`.

```bash
# 1. Which Proxmox host runs which node. Stops if one host runs two or more.
ansible-playbook playbooks/k8s_rolling_reboot.yml --check --tags placement

# 2. Every gate, live, changing nothing. The last option accepts today's
#    placement (two nodes on pve2), which is safe for rebooting guests only.
ansible-playbook playbooks/k8s_rolling_reboot.yml --check \
  -e k8s_rolling_reboot_ack_shared_host=pve2

# 3. For real. Add --limit k8cluster1 to start with a single node.
ansible-playbook playbooks/k8s_rolling_reboot.yml \
  -e k8s_rolling_reboot_ack_shared_host=pve2
```

Nodes without `/var/run/reboot-required` are gated and skipped. Kernel packages
are blacklisted from unattended upgrades, so install the kernel first.

Avoid the 10:00 UTC backup window.

The SQLite apps on NFS (`k8s_sqlite_apps` in `group_vars/k8s.yml`: sonarr,
radarr, prowlarr, bazarr, jellyseerr, qbittorrent, goatcounter) are never evicted. A drain
evicts a pod and its ReplicaSet starts the replacement while the old pod is
still terminating, so both write one SQLite file; on 2026-12-13 that gave
Sonarr SQLITE_PROTOCOL and a "malformed" read (issue #293). After the cordon,
each of those with a pod on the node is scaled to 0 and the run waits until
no pod of theirs is left anywhere and the node has unmounted their volumes, which
Linux refuses while a database file is open. Then the node is drained, and they are
scaled back (they start on another node, the node being cordoned) and their
health endpoints must answer OK, before the reboot. While they are at 0 a
deny sync window on the Argo CD project `default` pauses automated sync for
the `dev` app, because git says `replicas: 1` and self-heal would undo the
scale within seconds. The window lasts at most 60 minutes even if the run is
killed, and the run removes it as soon as the apps are healthy. To bring one
back by hand use `kubectl scale`, never `kubectl rollout restart`. For a NAS reboot
or a manual drain, follow `docs/runbooks/sqlite-app-shutdown.md` in k8s-argocd.

If the run stops, no further node is touched and the message says whether the
node is still cordoned. Any cordoned node fails the next run's first gate, so
once the node is healthy run `kubectl uncordon <node>` before starting again.

### Renewing the kubelet and Argo CD certificates

Each kubelet and Argo CD make their own certificate once, valid for a year, and
never renew it. The weekly OpenVAS scan reports one that has expired
("Certificate Expired" on port 10250, or on the Argo CD address).

The weekly k8s maintenance window renews everything with less than 30 days left,
one node at a time behind the reboot gates. By hand:

```bash
ansible-playbook playbooks/k8s_serving_certs.yml --check   # shows what is due
ansible-playbook playbooks/k8s_serving_certs.yml
```

Add `-e k8s_serving_cert_days=90` to renew earlier.

### Upgrading Calico

Calico comes from the upstream `manifests/calico.yaml`, applied by
`roles/k8s/cni` (in `playbooks/cmd_center.yml`, tag `calico`). There is no
operator and no Argo CD app. The version and the manifest sha256 are pinned in
`group_vars/all/main.yml`. No timer runs `cmd_center.yml`, so a merge changes
nothing until the run below.

The role replaces every object (a whole-object PUT) instead of patching or
server-side applying it. The first install in 2025-07 was a kubectl client-side
apply, and that field manager still owns the old list entries, so a patch or a
server-side apply keeps entries the new manifest dropped (in 3.32 the init
container `mount-bpffs` was renamed `ebpf-bootstrap`; a server-side apply keeps
both, the old one on the old image).

The replace is `kubectl replace`, not `kubernetes.core.k8s` with `force: true`.
The module PUTs each object without the live `resourceVersion`, and kinds that
refuse unconditional updates answer 422 (`metadata.resourceVersion: Invalid
value: 0`). The first 3.32.4 run on 2026-12-14 failed that way on the first
object in the manifest, the calico-kube-controllers PodDisruptionBudget, and
changed nothing; a dry-run showed every CRD fails the same way (23 of 37
objects). `kubectl replace` reads the live `resourceVersion` first.

What the role does, in order: download and verify the manifest; look up every
object; write the ones that exist to a `replace` list and the ones that do not
(a CRD the new version adds) to a `create` list; server dry-run both
(`kubectl replace --dry-run=server`, `kubectl create --dry-run=server`); stop
unless kubectl exits 0 and reports one `(server dry run)` success per object;
only then create, replace, and wait for both rollouts (15 min each). The
dry-run part also runs under `--check`, so a check run is the full gate and
changes nothing.

Order matters: 3.32 is tested on Kubernetes 1.34 to 1.36 and 3.33 on 1.35 to
1.37, and 3.33 accepts upgrades only from 3.31 or 3.32. So: 3.30 to 3.32 before
the cluster goes to 1.36, then 3.32 to 3.33 before 1.37.

Run it as ladino from `/var/lib/ansible-quasarlab/repo` at `origin/main`, with
`-i inventory-cache.ini` so the Proxmox dynamic inventory is not resolved.

```bash
# 1. Gates: 3 nodes Ready, etcd 3/3 healthy, all Argo CD apps Healthy.
kubectl get nodes
kubectl -n kube-system get ds/calico-node deploy/calico-kube-controllers -o wide

# 2. Check run: downloads and verifies the manifest, prints what it will
#    replace and create, and server dry-runs every object. It must end with
#    failed=0; the create and replace tasks show as skipped. For 3.30.2 to
#    3.32.4: replace 37, create clusternetworkpolicies.policy.networking.k8s.io.
ansible-playbook playbooks/cmd_center.yml -i inventory-cache.ini --tags calico --check

# 3. Take an etcd snapshot (same procedure as before a Kubernetes minor).

# 4. Apply. The same dry-run gate runs again first; then calico-node rolls one
#    node at a time and the play waits for it.
ansible-playbook playbooks/cmd_center.yml -i inventory-cache.ini --tags calico
```

If the gate fails, nothing was written: read the kubectl error in the failed
dry-run task. If the create or replace task itself fails after the gate (the
cluster changed in between), rerun step 4: objects already on the new version
replace again cleanly, and an object the first run created is now on the
replace list.

Verify:

- `kubectl -n kube-system get ds calico-node -o jsonpath='{.spec.template.spec.initContainers[*].name}'`
  lists exactly `upgrade-ipam cni-plugins install-cni ebpf-bootstrap` (3.33 added
  `cni-plugins`; 3.32 had the other three), and every image is the new tag. From
  3.33 most components share one image, `quay.io/calico/calico`, next to
  `quay.io/calico/node` and `quay.io/calico/third-party-cni-plugins` (3.32 used
  `quay.io/calico/cni`, `kube-controllers` and `node`; `docker.io` before that).
- From 3.33 Felix, not BIRD, programs the IPIP cluster routes (FelixConfiguration
  `programClusterRoutes`, default `EnabledIPIPOnly`; our pool is `ipipMode: Always`).
  On each node `ip route show dev tunl0` still lists a route to every other
  node's pod block, now without `proto bird`, and pods on different nodes reach
  each other. BIRD-programmed IPIP routes are deprecated and go in 3.35.
- calico-node 3/3 Ready and calico-kube-controllers 1/1 Ready, no restarts
  after the rollout.
- On each node `/etc/cni/net.d/10-calico.conflist` has `"cniVersion": "1.0.0"`
  (it was 0.3.1 in 3.30; containerd 2.2 supports CNI 1.0).
- A new pod on each node gets an address in 10.244.0.0/16 and reaches a pod on
  another node and a ClusterIP service.
- An existing deny NetworkPolicy still blocks (Calico enforces them).
- All Argo CD apps Healthy, MetalLB LoadBalancer IPs unchanged.

Rollback: set `calico_version` back to the previous tag and its manifest sha256
(v3.32.4 is `9c85665dd77049c4dcb43f02a71d3b96e6fbf4b2e1a24fe7d9ff81ac491b076b`,
v3.30.2 is `76f763d9d6ae4d3f13552a67cf805883831e5a6a40f1a0cbf3693798d90a0854`)
and rerun steps 2 and 4. The replace restores the old objects exactly. A CRD the new
version added stays behind, empty and harmless. Upstream does not document
downgrades, so prefer fixing forward once pods have been scheduled on the new
version for a while.

After 3.32, the `adminnetworkpolicies` and `baselineadminnetworkpolicies` CRDs
(`policy.networking.k8s.io`) are no longer in the manifest. The replace leaves
them in place. They held no objects on 2026-12-13; deleting them is optional.

### Switching the kube-proxy mode

Decision and background: `docs/decisions/2026-12-13-kube-proxy-nftables.md`.
Needs Calico 3.32 or later first ("Upgrading Calico" above). The playbook
refuses nftables otherwise. No timer runs it. Run it as ladino from
`/var/lib/ansible-quasarlab/repo` at `origin/main`. `-i inventory-cache.ini`
replaces both configured inventories, so the Proxmox dynamic inventory is not
resolved; the only 1Password read is the vault password, through
`scripts/vault-pass.sh` and `cached_op_read`.

```bash
# 1. Gates: 3 nodes Ready, etcd 3/3 healthy, all Argo CD apps Healthy, and
#    calico-node on v3.32 or later.
kubectl -n kube-system get ds calico-node -o wide

# 2. Dry run: checks the Calico version and the ConfigMap, shows the change.
ansible-playbook playbooks/k8s_kube_proxy_mode.yml -i inventory-cache.ini --check

# 3. For real: patches the mode line, rolls kube-proxy one node at a time, then
#    checks on every node that kube-ipvs0 is gone and nft has table ip kube-proxy.
ansible-playbook playbooks/k8s_kube_proxy_mode.yml -i inventory-cache.ini
```

Verify:

- The play's node checks passed on all three nodes, kube-proxy is 3/3 Ready,
  and its logs (`kubectl -n kube-system logs -l k8s-app=kube-proxy`) show no
  errors since the restart.
- Services answer: the API through the VIP, a ClusterIP and a MetalLB IP
  (for example Grafana and Argo CD), and DNS from a pod.
- k8s-argocd#204: from a pod with the lab-scout labels and policy, 30 or more
  attempts to `10.96.0.1:443` should all be blocked, while `api.github.com:443`
  stays open.
- calico-node logs show it moved to nftables mode (it restarts itself on the
  change), and all calico-node pods are Ready.

Rollback: `ansible-playbook playbooks/k8s_kube_proxy_mode.yml -i inventory-cache.ini -e k8s_kube_proxy_mode=ipvs`.

### Upgrading containerd

containerd and runc come from the upstream release artifacts, pinned by
version and sha256 in `roles/k8s/containerd/defaults/main.yml`, not from
Ubuntu (noble ships 2.2.1, and Kubernetes 1.35 and 1.36 list containerd 2.3.0+
as supported). Ubuntu's `containerd` and `runc` packages stay installed and
held, because `docker.io` depends on them; a systemd drop-in
(`/etc/systemd/system/containerd.service.d/10-upstream.conf`) makes the
packaged unit run `/usr/local/bin/containerd`, and `/usr/local/sbin/runc`
comes first on its PATH. Each version unpacks into `/opt/k8s-containerd/<version>`
and `/opt/k8s-runc/<version>`, with `/usr/local` symlinks into them.

The config file is not rewritten. containerd 2.3 migrates the `version = 2`
file in memory at every start and leaves it alone, so a rollback still reads
it. Checked against the live files on 2026-12-15: default runtime, cgroup
driver and sandbox image are the same as under 2.2.1.

No timer runs the playbook. One node at a time, the etcd leader last, as ladino
from `/var/lib/ansible-quasarlab/repo` at `origin/main`:

```bash
# 1. Gates as for a Kubernetes upgrade: 3 nodes Ready, etcd 3/3 healthy,
#    Argo CD all Healthy, no critical alerts.
# 2. Dry run. On a node that is still schedulable it reports that a real run
#    would refuse, and changes nothing.
ansible-playbook playbooks/k8s_containerd.yml -i inventory-cache.ini --limit k8cluster1 --check --diff
# 3. Drain without evicting the SQLite apps on NFS (see "Rebooting the Kubernetes nodes" above).
#    Their containers keep running across the restart: the unit has
#    KillMode=process, so the shims outlive containerd.
kubectl drain k8cluster1 --ignore-daemonsets --delete-emptydir-data --timeout=600s \
  --pod-selector='app.kubernetes.io/name notin (sonarr,radarr,prowlarr,bazarr,jellyseerr,qbittorrent)'
# 4. For real: unpacks, links, restarts containerd and kubelet, and checks the
#    daemon reports the pinned version.
ansible-playbook playbooks/k8s_containerd.yml -i inventory-cache.ini --limit k8cluster1
kubectl uncordon k8cluster1
# 5. Node Ready, every pod back, Argo CD healthy, before the next node.
```

Rollback on one node: run it again with the previous version and sha256 in
`-e`, or remove the drop-in and point `/usr/local/sbin/runc` back at
`/usr/sbin/runc`, then `systemctl daemon-reload` and restart containerd and
kubelet on a drained node.

### Rebooting a Proxmox node

A PVE host reboot is planned maintenance, never a quick fix for a
`RebootRequired` alert. Read this section before scheduling one.

#### The constraint that matters: etcd quorum

All three K8s nodes are control-plane members running etcd, and **two of the
three sit on pve2**:

| etcd member | host | etcd disk |
|---|---|---|
| k8cluster1 | pve  | `SSD1` (20G, local to pve) |
| k8cluster2 | pve2 | `ssd_1` (20G, local to pve2) |
| k8cluster3 | pve2 | `ssd_2` (20G, local to pve2) |

etcd needs 2 of 3 to stay quorate. Rebooting pve2 with both on it stops the K8s
control plane, and Prometheus, Alertmanager, ArgoCD and External Secrets with it.
Rebooting pve takes out only one member and the cluster survives.

#### Never live-migrate between pve and pve2

pve is Intel, pve2 is AMD. On 2026-12-16 five of six VMs moved live between them
crashed within 1 to 3 minutes, although every migration task reported success. Shut
the VM down, move it, start it. Do not use HA maintenance mode or
`ha-manager migrate` either, both move running VMs live. Details:
`docs/upgrades/pve9.md` 0.0.

Root disks are on `truenas-flash`, which both hosts reach, so moving a stopped VM
copies only its config. The etcd disks and both backup servers are on local disks.

#### Proxmox quorum

Four nodes, one vote each, 3 needed. pve3 runs on the NAS, so a NAS reboot takes
its vote away. Never reboot a Proxmox host while the NAS is down.

#### Before rebooting either host: pending cloud-init changes

Run this on the host you are about to reboot. It only reads:

```bash
for id in $(qm list | awk 'NR>1 {print $1}'); do
  out=$(qm cloudinit pending "$id" | grep -E '^(new|del) ') && printf 'VM %s:\n%s\n' "$id" "$out"
done
```

No output means nothing is pending. Any VM it lists gets a regenerated
cloud-init drive, and with it a new instance-id, the next time it starts.
cloud-init then treats that start as a first boot and runs its once-per-instance
modules again, including a full package upgrade where `ciupgrade: 1` is set.

`pending` only knows about config edits recorded by Proxmox. To check a running
VM directly, compare the instance-id Proxmox would generate with the one the
guest last booted with. They should be equal:

```bash
qm cloudinit dump 105 meta                                      # on the PVE host
ssh ladino@192.168.1.88 sudo cat /var/lib/cloud/data/instance-id
```

If something is pending, decide before the reboot whether you want it applied,
and do that VM on its own first rather than finding out during `startall`.

Why: on 2026-12-12 pve2 was rebooted and command-center1 (105) and k8cluster2
(109) came back with new instance-ids. cloud-init replaced their SSH host keys,
so the operator's laptop and the Ansible timers both failed host key
verification, and it ran a package upgrade on each during boot (72 and 53
seconds). `vm_baseline` now sets `ssh_deletekeys: false` on cloud-init VMs, which
keeps the host keys. It does not stop the other once-per-instance modules, so
this check still matters.

#### Procedure

Use the maintenance window. It moves k8cluster3 off pve2 offline, stops the
HA-managed VM, patches, reboots, checks everything and moves it back:

```bash
# Dry run first, from command-center1 (docs/maintenance-windows.md).
ansible-playbook playbooks/maintenance-window.yml -e maintenance_window=pve2 --check
# For real.
sudo systemctl start ansible-maintenance@pve2.service
```

The window for pve refuses to start while command-center1 runs there. Move it
first, from a laptop, as in "command-center1 and the pve window" in
`docs/maintenance-windows.md`.

By hand, only if the window cannot be used:

```bash
# 1. Every guest checked for pending cloud-init changes (section above).
# 2. "Quorate: Yes" and 4 votes.
pvecm status
# 3. Only one etcd member may go down with the host. For pve2: drain k8cluster3
#    (mind the SQLite apps, see "Rebooting the Kubernetes nodes"), then move it
#    offline with its etcd disk.
qm shutdown 111
qm migrate 111 pve --with-local-disks --targetstorage ssd_2:SSD1 --bwlimit 512000
ssh root@192.168.1.10 qm start 111
# 4. All 3 etcd members healthy before going on.
kubectl get nodes
kubectl -n kube-system get pods -l component=etcd
# 5. Stop the HA-managed VM, so HA does not move it.
ha-manager set vm:115 --state stopped
# 6. Reboot. Afterwards check quorum and the kernel, start vm:115 again
#    (ha-manager set vm:115 --state started) and move k8cluster3 back.
```

#### Post-reboot checklist

Per the decommissioning and maintenance rules, confirm after any node reboot:

- `pvecm status` shows Quorate with all four nodes contributing a vote
- all 3 etcd members are healthy, not just all 3 nodes `Ready`
- Prometheus targets for the node and its VMs are `up`
- no `NodeDown` or `ServiceInactive` alerts left firing in AlertManager
- `vector.service` is active on every K8s node (it does not always survive a
  Loki outage during boot; it exhausts its systemd restart budget and gives
  up, needing `systemctl reset-failed vector && systemctl start vector`)

## Router (OPNsense pair)

core1 (192.168.1.3) and core2 (192.168.1.4) share 192.168.1.1 by CARP. WAN and DHCP
run only on the router in charge. What the pair does and what is still missing in
code: `roles/opnsense/README.md`.

- Change settings on core1 only. `pair-sync` copies them to core2 every hour, and
  `RouterSettingsSyncStale` or `RouterSettingsDrift` fires when that stops working.
- Run `scripts/run-opnsense.sh --check` before `scripts/run-opnsense.sh`. It refuses to
  run unless core1 is in charge, and it deletes port forwards that are not in the code.
- Reboot one router at a time. Pulling the power of the one in charge cost 18 s, and
  going back 14 s (2026-12-29).
- There is no pfSense left to go back to: core2 is the box it ran on.

### Router syslog

The router sends syslog with syslog-ng over **TCP** to the Vector aggregator at
192.168.1.232:5514 (`roles/opnsense/tasks/syslog.yml`). It reconnects by itself, and
Monit on the router restarts syslog-ng if it dies (`tasks/monit.yml`). Loki raises
`LogSourceSilent` after about an hour without a line from `host="core.home.arpa"`. The
alert still carries the old label `log_source="pfsense"`.

If it fires:

1. Check that `vector-aggregator` in the `monitoring` namespace has a ready pod.
2. On the router, restart the logging service (System, Diagnostics, Services).
3. Check for new lines in Grafana Explore: `{host="core.home.arpa"}`.

The pfSense workarounds (Service Watchdog and `pfsense-syslog-heal`) are retired. The
role removes the old timer where `cmd_center_pfsense_syslog_heal_enabled` is false,
which is everywhere.
