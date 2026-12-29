# k8s/etcd_snapshot

Takes one etcd snapshot a day on each control-plane node, encrypts it and stores
it on the NAS. Applied by `playbooks/vm_baseline.yml`, which
`ansible-proxmox.timer` runs hourly.

**The role installs nothing until `k8s_etcd_snapshot_recipient_cert` is set.** It is set
in `group_vars/k8s.yml` since 2026-12-13.

## What a run does

1. `etcdctl snapshot save` against the local member, using the kubeadm
   healthcheck client certificate.
2. `etcdutl snapshot status`, which must report at least one key.
3. Encrypts the file to the recipient certificate (CMS, AES-256-GCM).
4. Copies it to `etcd/<node>/etcd_<UTC date>.db.cms` on the share that
   `roles/postgresql` uses, compares the copy, then gives it its final name.
5. Deletes this node's snapshots older than 14 days, only after all of the above.

The two etcd tools run from the etcd image the node already has, so nothing is
downloaded and the version always matches the server. The nodes run at 05:15,
06:15 and 07:15 UTC, in host name order.

## Why it is encrypted

A snapshot contains every Kubernetes Secret in clear text. File modes do not
protect it on an NFS share that other clients can mount, so there is no
unencrypted mode.

## Turning it on

Create the key pair on a trusted machine, not on a node:

```bash
openssl req -x509 -newkey rsa:4096 -nodes -days 36500 -subj "/CN=etcd-snapshot" \
  -keyout etcd-snapshot.key -out etcd-snapshot.crt
```

1. Store `etcd-snapshot.key` in 1Password, read it back, then delete the local
   file. Without it every snapshot is unreadable. Keep a copy somewhere that does
   not need the cluster.
2. Put the contents of `etcd-snapshot.crt` in `group_vars/k8s.yml` as
   `k8s_etcd_snapshot_recipient_cert: |`. It is public.
3. After the next hourly run, start `etcd-snapshot.service` on one node and check
   that a file appears and decrypts.

Replacing the certificate does not re-encrypt older files. Keep the old key until
they have expired.

## Metrics

Written at the end of every run, including failed ones:

| Metric | Meaning |
|---|---|
| `etcd_snapshot_last_success_timestamp_seconds` | End of the last fully successful run, 0 if never |
| `etcd_snapshot_last_run_timestamp_seconds` | End of the last run, successful or not |
| `etcd_snapshot_last_run_success` | 1 if every step succeeded |
| `etcd_snapshot_size_bytes` | Size before encryption, 0 if the run stopped before verifying it |
| `etcd_snapshot_files` | Snapshots from this node on the share, 0 if the run stopped before counting |

## What this does not cover

- The copies are on the same NAS as the node disks, on another pool (`tank`, the
  disks are on `flash`). They survive losing the nodes, a bad change in etcd or the
  `flash` pool, not losing the NAS.
- `/etc/kubernetes/pki` is not included. A cluster rebuilt without the original CA
  has to reissue every certificate.
- Restoring has not been rehearsed on this cluster.

## Restoring

Decrypt on a trusted machine with about four times the snapshot's size in free
memory. openssl exits non-zero if the file was damaged, so do not use the output
unless it succeeded:

```bash
openssl cms -decrypt -binary -inform DER -inkey etcd-snapshot.key \
  -in etcd_<date>.db.cms -out snapshot.db && etcdutl snapshot status snapshot.db -w table
```

Then follow the upstream procedure, restoring every member from the same file:
<https://kubernetes.io/docs/tasks/administer-cluster/configure-upgrade-etcd/#restoring-an-etcd-cluster>
