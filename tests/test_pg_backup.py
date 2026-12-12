"""The nightly PostgreSQL dump must be able to run, and must say when it did not.

Observed 2026-12-12 on vm119: the NFS target was mounted and empty although cron
had fired every night. Cron ran the script as postgres, but the role installed it
root:root 0750, and postgres could not create /var/log/pg_backup.log either.
The script also dumped a fixed list that missed the nq_ibb database.

These tests render the real template and run it against stub PostgreSQL clients.
"""

from __future__ import annotations

import os
import re
import subprocess
import time
from pathlib import Path

import jinja2
import pytest
import yaml

REPO = Path(__file__).resolve().parents[1]
ROLE = REPO / "roles" / "postgresql"
TEMPLATE = ROLE / "templates" / "pg_backup.sh.j2"

STUBS = {
    "mountpoint": "exit ${STUB_NOT_MOUNTED:-0}",
    "hostname": "echo testhost",
    "psql": '[ -z "${STUB_PSQL_FAIL:-}" ] || exit 2\nprintf "%b" "${STUB_DATABASES}"',
    # Last argument is the database, --file= names the output.
    "pg_dump": (
        'for a in "$@"; do case "$a" in --file=*) out="${a#--file=}";; esac; db="$a"; done\n'
        'echo "dump of $db" > "$out"\n'
        '[ "$db" != "${STUB_FAIL_DB:-}" ]'
    ),
    # An unreadable archive: pg_dump exits 0 but the file cannot be listed.
    "pg_restore": '! grep -qx "dump of ${STUB_CORRUPT_DB:-none}" "$2"',
    "pg_dumpall": (
        'for a in "$@"; do case "$a" in --file=*) out="${a#--file=}";; esac; done\n'
        'echo "-- globals" > "$out"\n'
        "exit ${STUB_GLOBALS_RC:-0}"
    ),
}


def _tasks() -> dict[str, dict]:
    found = {}
    for task in yaml.safe_load((ROLE / "tasks" / "main.yml").read_text()):
        for item in [task, *task.get("block", [])]:
            found[item["name"]] = item
    return found


class Backup:
    def __init__(self, root: Path):
        self.target = root / "target"
        self.target.mkdir()
        self.dumps = self.target / "testhost"
        (root / "textfiles").mkdir()
        self.prom = root / "textfiles" / "postgresql_backup.prom"
        self.bin = root / "bin"
        self.bin.mkdir()
        for name, body in STUBS.items():
            stub = self.bin / name
            stub.write_text(f"#!/usr/bin/env bash\n{body}\n")
            stub.chmod(0o755)
        self.script = root / "pg_backup.sh"
        env = jinja2.Environment(undefined=jinja2.StrictUndefined)
        self.script.write_text(
            env.from_string(TEMPLATE.read_text()).render(
                postgresql_backup_mount_point=str(self.target),
                postgresql_backup_retention_days=14,
                postgresql_backup_metrics_file=str(self.prom),
                # Only the pre-fix template reads this. Kept so the tests below
                # fail on its behaviour and not on an undefined variable.
                postgresql_databases=[{"name": "grafana"}],
            )
        )

    def run(
        self,
        databases: str = "grafana\\nnq_ibb\\npostgres\\n",
        prefix: list[str] | None = None,
        **env: str,
    ):
        return subprocess.run(
            [*(prefix or []), "bash", str(self.script)],
            env={"PATH": f"{self.bin}:{os.environ['PATH']}", "STUB_DATABASES": databases, **env},
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
        )

    def metric(self, name: str) -> int:
        match = re.search(rf"^{re.escape(name)} (\d+)$", self.prom.read_text(), re.M)
        assert match, f"{name} missing from:\n{self.prom.read_text()}"
        return int(match.group(1))

    def dumped(self) -> list[str]:
        return sorted(re.sub(r"_\d{8}_\d{6}", "", p.name) for p in self.dumps.iterdir())

    def old_file(self, name: str, days: int) -> Path:
        self.dumps.mkdir(exist_ok=True)
        path = self.dumps / name
        path.write_text("old")
        stamp = time.time() - days * 86400
        os.utime(path, (stamp, stamp))
        return path


@pytest.fixture
def backup(tmp_path: Path) -> Backup:
    return Backup(tmp_path)


def test_cron_user_can_execute_the_script():
    tasks = _tasks()
    user = tasks["Create backup cron job"]["ansible.builtin.cron"]["user"]
    script = tasks["Deploy backup script"]["ansible.builtin.template"]
    mode = int(script["mode"], 8)
    if script["owner"] == user:
        allowed = mode & 0o100
    elif script["group"] == user:
        allowed = mode & 0o010
    else:
        allowed = mode & 0o001
    assert allowed, f"cron runs as {user}, who cannot execute {script}"
    assert script["owner"] == "root" and not mode & 0o022, "the cron user must not be able to rewrite it"


def test_cron_user_owns_an_existing_log_file():
    tasks = _tasks()
    cron = tasks["Create backup cron job"]["ansible.builtin.cron"]
    log_path = re.search(r">>\s*(\S+)", cron["job"]).group(1)
    logs = [
        t["ansible.builtin.file"]
        for t in tasks.values()
        if t.get("ansible.builtin.file", {}).get("path") == log_path
    ]
    assert len(logs) == 1, f"nothing creates {log_path}, and {cron['user']} cannot"
    assert logs[0]["state"] == "touch"
    assert logs[0]["owner"] == cron["user"]
    assert int(logs[0]["mode"], 8) & 0o200
    # Without these, touch reports changed on every run.
    assert logs[0]["access_time"] == logs[0]["modification_time"] == "preserve"


def test_mount_point_permissions_are_left_to_the_nas():
    """root is squashed on the share, so a chown there fails the whole play."""
    mount_point = _tasks()["Create backup mount point"]["ansible.builtin.file"]
    assert not {"owner", "group", "mode"} & set(mount_point)


def test_every_database_the_server_reports_is_dumped(backup: Backup):
    result = backup.run()
    assert result.returncode == 0, result.stderr
    assert backup.dumped() == ["globals.sql", "grafana.dump", "nq_ibb.dump", "postgres.dump"]
    assert backup.metric("postgresql_backup_last_run_success") == 1
    assert backup.metric("postgresql_backup_databases_dumped") == 3
    assert backup.metric("postgresql_backup_files") == 3
    assert abs(backup.metric("postgresql_backup_last_success_timestamp_seconds") - time.time()) < 60
    size = len("dump of nq_ibb\n")
    assert backup.metric('postgresql_backup_dump_size_bytes{database="nq_ibb"}') == size


def test_dumps_are_private_and_metrics_are_readable(backup: Backup):
    backup.run()
    assert {p.stat().st_mode & 0o777 for p in backup.dumps.iterdir()} == {0o600}
    assert backup.prom.stat().st_mode & 0o777 == 0o644
    assert [p.name for p in backup.prom.parent.iterdir()] == ["postgresql_backup.prom"]


@pytest.mark.parametrize("failure", ["STUB_FAIL_DB", "STUB_CORRUPT_DB"])
def test_one_bad_database_fails_the_run_but_not_the_others(backup: Backup, failure: str):
    result = backup.run(**{failure: "grafana"})
    assert result.returncode == 1
    assert backup.dumped() == ["globals.sql", "nq_ibb.dump", "postgres.dump"]
    assert backup.metric("postgresql_backup_last_run_success") == 0
    assert backup.metric("postgresql_backup_databases_dumped") == 2
    assert backup.metric("postgresql_backup_last_success_timestamp_seconds") == 0


@pytest.mark.parametrize(
    "env", [{"STUB_NOT_MOUNTED": "1"}, {"STUB_PSQL_FAIL": "1"}, {"STUB_GLOBALS_RC": "1"}, {"databases": ""}]
)
def test_failed_run_keeps_the_last_success_time(backup: Backup, env: dict[str, str]):
    backup.prom.write_text("postgresql_backup_last_success_timestamp_seconds 1700000000\n")
    result = backup.run(**env)
    assert result.returncode == 1
    assert backup.metric("postgresql_backup_last_run_success") == 0
    assert backup.metric("postgresql_backup_last_success_timestamp_seconds") == 1700000000
    assert abs(backup.metric("postgresql_backup_last_run_timestamp_seconds") - time.time()) < 60


def test_nothing_is_written_when_the_share_is_not_mounted(backup: Backup):
    backup.run(STUB_NOT_MOUNTED="1")
    assert list(backup.target.iterdir()) == []


def test_success_prunes_only_files_past_retention(backup: Backup):
    expired = backup.old_file("grafana_20200101_020000.dump", 16)
    leftover = backup.old_file("grafana_20200101_020000.dump.partial", 16)
    recent = backup.old_file("grafana_20200103_020000.dump", 13)
    unrelated = backup.old_file("notes.txt", 400)
    assert backup.run().returncode == 0
    assert not expired.exists() and not leftover.exists()
    assert recent.exists() and unrelated.exists()
    assert backup.metric("postgresql_backup_files") == 4


def test_failure_never_prunes_the_last_good_copy(backup: Backup):
    expired = backup.old_file("grafana_20200101_020000.dump", 16)
    assert backup.run(STUB_FAIL_DB="grafana").returncode == 1
    assert expired.exists()


@pytest.mark.skipif(os.geteuid() == 0, reason="root can read any directory")
def test_run_from_a_directory_the_user_cannot_read(backup: Backup, tmp_path: Path):
    """`sudo -u postgres pg_backup.sh` from a private home directory.

    find changes back to its starting directory when it finishes and exits 1 if
    it cannot, which failed the prune after every dump had succeeded (vm119).
    """
    expired = backup.old_file("grafana_20200101_020000.dump", 16)
    private = tmp_path / "private"
    private.mkdir()
    try:
        # Enter first, then drop access: the shell keeps a cwd it cannot reopen.
        result = backup.run(prefix=["bash", "-c", 'cd "$0" && chmod 000 . && exec "$@"', str(private)])
    finally:
        private.chmod(0o700)
    assert result.returncode == 0, result.stderr
    assert result.stderr == ""
    assert not expired.exists()
    assert backup.metric("postgresql_backup_last_run_success") == 1
    assert backup.metric("postgresql_backup_files") == 3


@pytest.mark.parametrize("name", ["../escape", "-Fp", 'a"b', "a b"])
def test_unsafe_database_names_are_refused(backup: Backup, name: str):
    result = backup.run(databases=f"{name}\\ngrafana\\n")
    assert result.returncode == 1
    assert backup.dumped() == ["globals.sql", "grafana.dump"]
