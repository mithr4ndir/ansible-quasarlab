# TrueNAS 24.10.2.4 to 25.10 to 27: upgrade runbook

**Window A is done**, the NAS runs 25.10.8 (read 2026-12-29). Window B (27) is not. Its blocker, the old Proxmox plugin, was replaced on 2026-12-15 ([truenas-plugin-swap.md](truenas-plugin-swap.md)).

Status: prepared 2026-12-13, not executed. The operator starts every step that
reboots the NAS. The NAS holds the iSCSI root disk of 21 of 25 guests and every
Kubernetes PVC, so each reboot below is a full-lab outage.

## TL;DR

| | |
|---|---|
| Path | 24.10.2.4 -> 25.04.2.6 -> 25.10.8 -> 27.0.x, by in-place update. No skipping (skipping needs a fresh install plus config restore) |
| Windows | **Window A**: 24.10 -> 25.04 -> 25.10 in one outage, two reboots. **Window B**: 25.10 -> 27, weeks later |
| Hard blocker for Window B | PVE's `freenas-proxmox` 2.4.0 calls the REST API (`/api/v2.0/iscsi/*`, `/api/v2.0/pool/dataset/id/`, v1.0 fallback). REST is removed in 27: "REST API endpoints do not function in 27 and later." No VM on `truenas-iscsi` can start on 27 until PVE uses the WebSocket plugin (ansible-quasarlab#250 Phase A) |
| Order versus PVE 9 | The replacement plugin (truenas/truenas-proxmox-plugin) requires TrueNAS 25.10 or later. So: Window A first, then the plugin migration and PVE 9, then Window B. This reverses "Proxmox before TrueNAS" for the 25.10 step |
| Hard blocker for both | Merge the truenas role PR that carries this runbook and let it apply once (see "Watchdog" below). Without it the first boot of each new version resets at ~161s, forever |
| One-way step | `zpool upgrade` (pool feature flags). Not part of this runbook. Only after 27 has run cleanly for at least 30 days |
| Rollback | Boot environments. 24.10.2.4 stays in the BE list; activating it and rebooting returns the old OS with the untouched pool, as long as the pool was not upgraded |

## Why the order is what it is

1. **Each major goes through its latest maintenance release.** The 25.10
   version-notes chart shows only 24.10.2.4 -> 25.04.2.6 -> 25.10.8, and 27's
   notes say to update "to the latest maintenance release of the current major
   version before upgrading to the next major version". 25.10.8 (2026-11-05) is
   the 27.0.0 update source.
2. **25.10 still serves REST, 27 does not.** 25.04 deprecated it; from 25.10.1
   every REST call raises a warning alert, which is expected noise from the PVE
   plugin and from `truenas-config-backup` until both move off REST.
3. **27.0.0 is five days old** (released 2026-12-08). Wait for 27.0.1 or later
   and for the PVE plugin migration, whichever is later.

## Watchdog: the reason the role PR must land first

The DXP8800 Plus BIOS arms a 180s IT8613 watchdog on every boot
(incident 2026-09-20). Two layers disarm it: `ugreen-wdt-disable.service` in
`/etc`, and POSTINIT entry 2 in the config DB, which ran
`/var/lib/ugreen-wdt/disable-wdt.py`.

Both `/etc` and `/var` are per-boot-environment datasets
(`boot-pool/ROOT/24.10.2.4/etc`, `.../var`, checked with `zfs list -r boot-pool`).
The current BE dates from 2025-08-11 and the watchdog fix from 2026-09-20, so no
version upgrade has ever been tested with it. On the first boot of 25.04 the
unit and the script are both missing, the POSTINIT entry fails, and the box
resets ~161s after power-on, every boot, with nothing able to repair it
remotely. That is three chances (one per hop) to repeat the 15-hour outage.

The role change makes the POSTINIT entry carry the register write inline, with
no file dependency. It converts entry 2 in place. Proof it is fast enough: on
the current boot `ix-postinit.service` started 35s after the kernel
(`systemctl show ix-postinit -p ExecMainStartTimestampMonotonic`).

Verify it before every window:

```
ssh truenas_admin@192.168.1.15 "midclt call initshutdownscript.query" \
  | python3 -c 'import json,sys; [print(e["id"], e["when"], e["enabled"], e["command"][:40]) for e in json.load(sys.stdin)]'
# expect: 2 POSTINIT True python3 -c "import os,sys;f=os.open(
```

If it still shows `/var/lib/ugreen-wdt/disable-wdt.py`, stop: the role has not applied.

## Pre-flight (day before each window)

Run from command-center1 unless noted. All read-only.

| Check | Command | Pass |
|---|---|---|
| Pool health | `ssh truenas_admin@192.168.1.15 'sudo zpool status -x; sudo zpool list -o name,cap,frag,health'` | "all pools are healthy", tank under 80% |
| Scrub age | `sudo zpool status tank \| grep scan` | completed under 14 days ago with 0 errors. Last: 2026-11-15, so for Window A the 2026-12-20 scheduled scrub must finish first |
| Boot environments | `sudo zfs list -r -d 2 -o name,creation boot-pool/ROOT` | 24.10.2.4 present. Boot pool 9% used |
| Config backup off the NAS | `journalctl -u truenas-config-backup -n 3` and `git -C ~/code/truenas-config-backup log -1 origin/main` | success today, commit on GitHub. The archive includes the secret seed |
| Fresh backup right before the window | `sudo systemctl start truenas-config-backup.service`, then the two commands above | new commit or "holds the current config" |
| PBS | `PbsBackupJobStale` and `PbsReplicaLagging` not firing; latest snapshot for every running guest from today (10:00 UTC job) | yes |
| iSCSI inventory | `midclt call iscsi.extent.query \| python3 -c 'import json,sys;print(len(json.load(sys.stdin)))'` | record the count (62 on 2026-12-13) |
| VM list on iSCSI | `for h in 192.168.1.10 192.168.1.11; do ssh root@$h 'qm list'; done` | matches the tables below |
| Auxiliary parameters | `midclt call sharing.smb.query`, `ssh.config`, `nfs.config` | `auxsmbconf` and `options` empty (true 2026-12-13). Release notes ask for none before upgrading |
| QDevice VM display | `midclt call vm.query` | SPICE display has a password (true). NAS-136941 breaks VM migration in 25.04 otherwise |
| 2FA | `midclt call auth.twofactor.config` | disabled (true), so the 27 2FA interval change does not apply |
| Apps | `midclt call app.query` | `[]` (true), nothing to migrate |
| UPS | `upsc ups battery.charge` | 100. The 2026-11-26 blip showed a weak battery, so do not run this on battery |

## The guests

On `truenas-iscsi` (must be shut down before the NAS reboots):

| Host | Running | Stopped |
|---|---|---|
| pve | 100 npm, 104 timescaleDB, 107 musicbot, 110 k8cluster1, 112 nginx1, 113 nginx2, 115 jellyfin (HA `vm:115`), 119 postgresql, 121 llm1 | 101, 108, 114, templates 102, 9000-9002 |
| pve2 | 109 k8cluster2, 111 k8cluster3, 116 wazuh, 118 authentik | 106 |

**Changed 2026-12-29:** 105 command-center1 now has its root disk on `truenas-flash` and
runs on pve. It must be shut down before the NAS reboots, so it cannot run this upgrade.

Root disk on local storage, keep running: 103 pbs1,
117 uptime-kuma, 120 pbs2. Their cloud-init drives are on `truenas-iscsi`; a
running VM survives that medium disappearing (observed 2026-09-20). **Do not
restart them during the window** (ansible-quasarlab#199).

The QDevice is a VM on the NAS, so quorum is 2 of 3 while the NAS is down.
Keep both PVE hosts up and do not reboot either during the window.

Coordinate the shutdown with the PVE 9 runbook owner (expert-proxmox). The
order below follows dependencies: consumers first, databases last.

```
# 0. Silence (Alertmanager http://192.168.1.233:9093): instance=~"truenas|k8cluster.*|nginx.*|npm|postgresql|timescaleDB|wazuh|authentik|jellyfin|llm1|musicbot", plus NfsStaleMount, ZfsVdevLatencyOutlier, Pbs*, KubeAPIDown, 3h, comment "truenas upgrade window A"
# 1. HA: stop jellyfin through HA so it is not restarted
ssh root@192.168.1.10 'ha-manager set vm:115 --state stopped'
# 2. Kubernetes: all three nodes go down together (they boot from the NAS anyway)
ssh root@192.168.1.10 'qm shutdown 110 --timeout 300' &
ssh root@192.168.1.11 'qm shutdown 109 --timeout 300; qm shutdown 111 --timeout 300' &
wait
# 3. The rest
ssh root@192.168.1.10 'for v in 121 107 112 113 100 104 119; do qm shutdown $v --timeout 300; done'
ssh root@192.168.1.11 'for v in 116 118; do qm shutdown $v --timeout 300; done'
# 4. Confirm nothing on truenas-iscsi is running, and no initiator is logged in
for h in 192.168.1.10 192.168.1.11; do ssh root@$h 'qm list | grep running'; done
ssh truenas_admin@192.168.1.15 'midclt call iscsi.global.sessions | python3 -c "import json,sys;print(len(json.load(sys.stdin)))"'   # expect 0 (30 with the lab up, 2026-12-13)
```

The PVE hosts also hard-mount the `NAS` NFS storage (isos). `pvestatd` will
stall on it during the reboot and recover by itself.

## Window A: 24.10.2.4 -> 25.04.2.6 -> 25.10.8

1. Pre-flight above, all green. Watchdog check shows the inline command.
2. Guests down (previous section).
3. Web UI, System > Update: train **TrueNAS-SCALE-Fangtooth**, apply 25.04.2.6,
   reboot. Stand where you can see the console or IPMI-less power LED; a
   reset at ~3 minutes means the watchdog layer failed (see Rollback).
4. After boot, hop checks (abbreviated verification, below): pool ONLINE,
   watchdog cleared, QDevice VM on the Virtual Machines screen and running,
   `iscsi.extent.query` count unchanged.
5. **Plugin canary on 25.04** before going on: start one stopped, unimportant
   guest that uses `truenas-iscsi`: `ssh root@192.168.1.11 'qm start 106'`,
   check it boots, `qm shutdown 106`. If the plugin fails here, roll back
   (it would also fail on 25.10).

   Found in Window A on 2026-12-14: stock freenas-proxmox 2.4.0 cannot talk to
   25.x. Its probe uses `/api/v1.0`, which 25.04 removed (404), and its version
   parse does not match `TrueNAS-25.04.2.6` (no `-SCALE`, no `-U`), so it stays
   on its v1.0 endpoints. `roles/pve/freenas_iscsi` now applies
   `files/FreeNAS.pm-truenas-25.patch` (both edits) after installing the
   module, and no longer overwrites the module every hour. The canary passes
   with it on 25.04.2.6 and 25.10.8 (`Using TrueNAS API version v2.0`). If the
   canary fails with `Unable to connect to the FreeNAS API service`, the patch
   is missing: run the hourly playbook, or check
   `md5sum /usr/share/perl5/PVE/Storage/LunCmd/FreeNAS.pm` against
   afdf5bcdfd8352df18f6a6d8bfce1fec.
6. System > Update: train **TrueNAS-SCALE-Goldeye**, apply the latest 25.10
   (25.10.8 on 2026-12-13), reboot.
7. Full verification checklist below, including the canary again.
8. Start guests in reverse order: 119 postgresql, 104, 118 authentik, 112/113
   nginx, 100 npm, then 110/109/111 together, 116, `ha-manager set vm:115 --state started`, 121, 107.
9. Let the hourly `ansible-proxmox.timer` run once (or `sudo systemctl start ansible-proxmox.service`
   on command-center1). It restores node_exporter, the ZFS/SMART exporter,
   the bay LEDs and the watchdog unit, all of which lived in the old BE.
10. Expire the silences. Record the outcome in reports/upgrades.md.

### Window A notes (run 2026-12-14, 24.10.2.4 to 25.04.2.6 to 25.10.8)

Done remotely by the operator (user decision), watchdog held on both new boot
environments (uptime 324 s and 323 s, ix-postinit success, entry 2 inline).
Two findings:

- **freenas-proxmox 2.4.0 needed two patches for 25.x** (owned by
  expert-proxmox, to be codified in the pve role). `FreeNAS.pm` probes
  `/api/v1.0/system/version/`, which 25.04 removed (404), and its version
  regexes expect `TrueNAS-SCALE-...`, while 25.x reports `TrueNAS-25.04.2.6`.
  So it stayed on the v1.0 resources and the step 5 canary failed. Hot patch on
  pve and pve2: the API ping goes to `/api/v2.0/system/version`, plus a new
  branch for `TrueNAS-N.N.N(.N)`. Backup at
  `/root/FreeNAS.pm.pre-25.04-20261214`. After the patch the canary logged
  `Using API version v2.0` and 106 booted. A package reinstall or upgrade
  reverts the hot patch until the pve role carries it.
- **The hot patch missed pvescheduler, and two nights of backups failed.**
  After the patch (02:30Z) pvedaemon, pveproxy and pvestatd were restarted
  (02:59Z), but pvescheduler, up since 02:17Z, was not. Every scheduled vzdump
  runs in a pvescheduler fork, so the 12-14 and 12-15 10:00Z jobs ran the
  pre-patch plugin: NAS nginx logged `GET /api/v1.0/system/version/ 404 14`,
  and every `truenas-iscsi` guest failed with `Could not find lu_name`. pvesm
  and GUI runs load the file fresh, so they looked healthy. Fixed by
  restarting pvescheduler on both nodes at 2026-12-15 16:22Z.
  **Rule for every window: after any change to a storage plugin
  (FreeNAS.pm, a package install, a hot patch), restart pvedaemon, pvestatd,
  pvescheduler and pveproxy, then pve-ha-lrm, then pve-ha-crm, on each node.**
  Then confirm with `systemctl show -p ActiveEnterTimestamp pvescheduler`
  that it is later than the plugin file's mtime. The `freenas_iscsi` handler
  restarts this whole list; a hand patch has to do it by hand.
- **POSTINIT entry 1 (node_exporter) failed on both new boot environments.**
  The hand-made entry ran groupadd/useradd and `systemctl restart
  node_exporter`. The `sss_cache ... Unable to open config database` lines in
  the middleware log are harmless stderr from useradd. The failure was the
  missing unit (it lives in the old BE's `/etc`), and middlewared rewrote
  `/etc/passwd` 3 s after postinit anyway, so a useradd account never lasts on
  25.x. Fixed in Ansible: the account is created with `user.create` (config
  DB, survives reboots and BEs), and entry 1 is converged to restart the unit
  only if it exists. On the first boot of a new BE, node_exporter (`:9100`),
  the ZFS/SMART exporter and the bay LEDs stay down until step 9 runs.

Expect after Window A: a TrueNAS alert about deprecated REST use (the PVE
plugin and the config backup). That is the countdown to Window B, not a fault.
The patched plugin still uses REST v2.0, which TrueNAS plans to remove in
26.x. Window B (27.0) must not happen while any disk is on `truenas-iscsi`.

## Between the windows

- PVE plugin migration to the WebSocket plugin (ansible-quasarlab#250 Phase A),
  which needs a dedicated TrueNAS API key, and PVE 9 if planned. The plugin
  README lists "Minimum TrueNAS version: 25.10".
- `truenas-config-backup` must stop using `/api/v2.0/config/save`: mithr4ndir/truenas-config-backup#3 moves it to SSH.
- 25.04 revokes user-linked API keys that are used over plain HTTP. Both API
  consumers use HTTPS. After Window A, confirm the nightly config backup still
  succeeds; if its key was revoked, the job fails and k8s-argocd#267 alerts.

## Window B: 25.10.8 -> 27.0.x

Preconditions, all required:

- [ ] `grep -c freenas /etc/pve/storage.cfg` on pve is 0, or the storage uses the WebSocket plugin; no PVE component calls `/api/v2.0`.
- [ ] `truenas-config-backup` no longer calls REST.
- [ ] 27.0.1 or later released, or 27.0.0 has 30 days in the field.
- [ ] Watchdog check passes.

Then: pre-flight, guests down, System > Update: train for 27, reboot,
full verification, guests up, timer run. Do **not** click "Upgrade Pool".

## Verification checklist (after each reboot)

| Item | Command | Pass |
|---|---|---|
| Version | `midclt call system.info \| python3 -c 'import json,sys;print(json.load(sys.stdin)["version"])'` | target version |
| Uptime past the watchdog | `uptime` 5 minutes after boot | no reset; uptime over 300s |
| Watchdog register | `sudo midclt call initshutdownscript.query` plus `sudo journalctl -b -u ix-postinit` | entry enabled, ix-postinit succeeded |
| Pool | `sudo zpool status -x` | healthy. Ignore the "some supported features are not enabled" note; do not upgrade |
| iSCSI portal | from pve: `iscsiadm -m discovery -t st -p 10.10.12.2` | target `iqn.2005-10.org.freenas.ctl:proxmox-cluster` listed |
| Extents | `midclt call iscsi.extent.query` count | unchanged (62) |
| PVE storage | `pvesm status` on both hosts | `truenas-iscsi` active, `NAS` active |
| Canary | `qm start 106` on pve2, then shutdown | boots |
| Every VM boots | `qm list` on both hosts after the start sequence | all previously running guests running |
| QDevice | `pvecm status` on pve | 3 of 3 votes, Qdevice connected |
| NFS in k8s | `kubectl get pods -A \| grep -v Running \| grep -v Completed`; `kubectl -n monitoring get pvc` | no pods stuck in ContainerCreating; PVCs Bound |
| NFS elsewhere | jellyfin library visible; on vm119 `mountpoint /mnt/pg_backup` | mounted |
| node_exporter | Prometheus `up{instance="truenas"}` | 1 (after the timer run; until then 0 is expected) |
| ZFS/SMART metrics | `zfs_smart_textfile_last_run_timestamp_seconds{instance="truenas"}` | fresh |
| Syslog | Loki: `{host="truenas"}` last 15 minutes, and `midclt call system.advanced.config` | lines arriving; `syslogservers` holds 192.168.1.232:5514 TCP |
| SNMP | `midclt call service.query` | SNMP was STOPPED before the upgrade and no Prometheus job scrapes the NAS over SNMP (only `vm-node-exporter`), so nothing to restore. Do not enable it as part of the upgrade |
| UPS | `upsc ups ups.status`; on pve `journalctl -t nut-monitor -n 5` | OL; PVE secondaries reconnected (`pvemon` extra user kept) |
| Config backup | next nightly run, or start it by hand | success |
| Alerts | TrueNAS `alert.list`; Alertmanager | only the expected REST deprecation warning |

## Rollback

Allowed at any point until `zpool upgrade` is run.

1. If the box resets ~3 minutes after boot (watchdog), there is no remote fix
   on the new BE. At the GRUB menu on the console, choose the previous boot
   environment (24.10.2.4 or 25.04.2.6). It boots with its own `/etc` and
   `/var`, so the old layers work. Without console access, this needs
   someone at the box.
2. Otherwise, System > Boot > activate the previous BE, reboot. On 24.10 the
   API method is `bootenv.activate`; on 25.x use the UI (the method name was
   not checked against a 25.x middleware).
3. The pool, datasets, zvols and extents are untouched by the OS update. The
   config DB is per BE, so a rollback also returns the old config. Changes
   made on the new version are lost; that is intended.
4. Last resort: fresh install of 24.10.2.4 from ISO and restore the config
   archive from the truenas-config-backup repo. It includes `pwenc_secret`, so
   stored credentials decrypt.

## Not covered here

- `zpool upgrade` and new OpenZFS 2.4 features (one-way; the dynamic gang
  header flag is not read-only compatible).
- Moving the QDevice off the NAS (ansible-quasarlab#199).
- Sources: TrueNAS 27 version notes and deprecations page, 25.10 and 25.04
  version notes (truenas.com/docs/scale/...), api.truenas.com v25.10 and v27.0,
  github.com/truenas/truenas-proxmox-plugin README. Read 2026-12-13.
