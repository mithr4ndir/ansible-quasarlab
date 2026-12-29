# postgresql

PostgreSQL 16 on vm119 (192.168.1.123), applied by `playbooks/postgresql.yml`.
No timer runs that playbook, so a merge to `main` changes nothing on the host
until an operator applies it.

## Backups: what exists

- `/usr/local/bin/pg_backup.sh` runs from the `postgres` user's crontab at 02:00
  host time (UTC) and logs to `/var/log/pg_backup.log`.
- It asks the server for every non-template database and writes one compressed
  `pg_dump -Fc` file each, plus the roles as `globals_<date>.sql`, to
  `192.168.1.15:/mnt/tank/files/postgresql/<hostname>/`.
- A dump gets its final name only after `pg_restore --list` can read it.
- Files older than 14 days are pruned, but only after a fully successful run.

Separately, PBS images the whole VM daily (see `roles/pbs`).

## Backups: what does not exist

- No pgBackRest, WAL archiving or point-in-time recovery. A dump restores the
  state at 02:00 and nothing later.
- No restore drill for PostgreSQL has been recorded. The documented PBS drill
  restored a different VM.
- No copy of the dumps off the `tank` pool. This VM's disk is on `flash`, another pool
  of the same NAS.

Until the fix that added this file, the dump had produced no files: the script
was `root:root 0750` while cron ran it as `postgres`, and `postgres` could not
create the log file either. Cron discarded the error because the host has no MTA.

## Metrics

Written to the node_exporter textfile directory at the end of every run,
including failed ones:

| Metric | Meaning |
|---|---|
| `postgresql_backup_last_success_timestamp_seconds` | End of the last fully successful run, 0 if never |
| `postgresql_backup_last_run_timestamp_seconds` | End of the last run, successful or not |
| `postgresql_backup_last_run_success` | 1 if every database, the globals and the prune succeeded |
| `postgresql_backup_databases_dumped` | Databases dumped and verified in the last run |
| `postgresql_backup_files` | `.dump` files on the target after the last run, 0 if the run stopped before counting |
| `postgresql_backup_dump_size_bytes{database}` | Size of each dump from the last run |

If cron cannot start the script at all, nothing is written. An alert therefore
needs both a staleness check on the last success and an `absent()` check.

## Server metrics

`prometheus-postgres-exporter` (the Ubuntu package) listens on port 9187. It
runs as the system user `prometheus` and logs in to the `postgres` database over
the local socket with peer authentication, so there is no password. The database
role has only `pg_monitor` and CONNECT on `postgres`.

`--tags postgresql_exporter` applies `pg_hba.conf` and the exporter. It skips the
tasks that need database passwords and reloads PostgreSQL but does not restart it.

## Deploying only the backup

`--tags postgresql_backup` applies the mount, script, log file, cron job and log
rotation. It skips the tasks that need database passwords and cannot restart
PostgreSQL.

Run the script by hand only as `postgres`. A run as root leaves a root-owned
metrics file that the cron job cannot replace.

## Restoring one database

Not yet rehearsed on this host. Restore into a scratch database first:

```bash
sudo -u postgres createdb -T template0 restore_check
sudo -u postgres pg_restore --exit-on-error -d restore_check \
  /mnt/pg_backup/postgresql/<database>_<date>.dump
```

On a rebuilt server, load the globals file first so the owning roles exist.
