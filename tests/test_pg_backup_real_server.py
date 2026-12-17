"""The nightly dump covers every database a real PostgreSQL server holds.

tests/test_pg_backup.py stubs psql, so it trusts whatever list the stub prints
and never checks the query that builds that list. This file runs the rendered
script with the real psql, pg_dump, pg_restore and pg_dumpall against a
throwaway server, so a query that skips a database fails here.

Checked 2026-12-17 on vm119 after a report that only `postgres` was dumped:
the server holds claude_bridge, grafana, nq_ibb and postgres, and all four are
dumped. Keep it that way.

Needs the PostgreSQL server binaries (initdb). The GitHub Ubuntu runner ships
them; on a machine without them the test skips locally and fails under CI, so
a CI run can never pass by skipping.
"""

from __future__ import annotations

import glob
import os
import re
import shutil
import socket
import subprocess
import time
from pathlib import Path

import jinja2
import pytest

REPO = Path(__file__).resolve().parents[1]
TEMPLATE = REPO / "roles" / "postgresql" / "templates" / "pg_backup.sh.j2"

# The last two must not be dumped: a template is skipped by design, like
# template0 and template1, and nobody may connect to a locked database.
CREATED = {
    "grafana": "",
    # Created by hand outside Ansible on vm119; a fixed list missed it once.
    "nq_ibb": "",
    "claude_bridge": "",
    "Mixed_Case-db": "",
    "app_template": "IS_TEMPLATE true",
    "locked": "ALLOW_CONNECTIONS false",
}
EXPECTED = ["Mixed_Case-db", "claude_bridge", "grafana", "nq_ibb", "postgres"]


def _server_bindir() -> Path | None:
    found = shutil.which("initdb")
    if found:
        return Path(found).parent
    for candidate in sorted(glob.glob("/usr/lib/postgresql/*/bin/initdb"), reverse=True):
        return Path(candidate).parent
    return None


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


@pytest.fixture(scope="module")
def server(tmp_path_factory: pytest.TempPathFactory):
    bindir = _server_bindir()
    if bindir is None:
        message = "PostgreSQL server binaries (initdb) not found"
        if os.environ.get("CI"):
            pytest.fail(f"{message}; CI must run this test, not skip it")
        pytest.skip(message)

    root = tmp_path_factory.mktemp("pg")
    data, sock = root / "data", root / "sock"
    sock.mkdir()
    subprocess.run(
        [bindir / "initdb", "-D", data, "-U", "postgres", "--auth=trust", "--no-sync"],
        check=True,
        capture_output=True,
    )
    port = str(_free_port())
    subprocess.run(
        [
            bindir / "pg_ctl", "-D", data, "-l", root / "server.log", "-w", "start",
            "-o", f"-c listen_addresses='' -k {sock} -p {port} -c fsync=off",
        ],
        check=True,
        capture_output=True,
    )
    env = {"PGHOST": str(sock), "PGPORT": port, "PGUSER": "postgres", "PGDATABASE": "postgres"}
    try:
        psql = [str(bindir / "psql"), "-XAtq", "-v", "ON_ERROR_STOP=1"]
        for name, options in CREATED.items():
            subprocess.run(
                [*psql, "-c", f'CREATE DATABASE "{name}" {options}'],
                env={**os.environ, **env},
                check=True,
                capture_output=True,
            )
            if name not in ("app_template", "locked"):
                # Something to dump, so a dump of the wrong database shows.
                subprocess.run(
                    [*psql, "-d", name, "-c", f"CREATE TABLE marker AS SELECT '{name}'::text AS db"],
                    env={**os.environ, **env},
                    check=True,
                    capture_output=True,
                )
        yield bindir, env
    finally:
        subprocess.run([bindir / "pg_ctl", "-D", data, "-m", "immediate", "stop"], capture_output=True)


def test_every_connectable_non_template_database_is_dumped(server, tmp_path: Path):
    bindir, pg_env = server
    target = tmp_path / "target"
    target.mkdir()
    prom = tmp_path / "postgresql_backup.prom"
    stubs = tmp_path / "stubs"
    stubs.mkdir()
    # Only what is not PostgreSQL is stubbed: the NFS check and the host name.
    for name, body in {"mountpoint": "exit 0", "hostname": "echo testhost"}.items():
        (stubs / name).write_text(f"#!/usr/bin/env bash\n{body}\n")
        (stubs / name).chmod(0o755)
    script = tmp_path / "pg_backup.sh"
    script.write_text(
        jinja2.Environment(undefined=jinja2.StrictUndefined)
        .from_string(TEMPLATE.read_text())
        .render(
            postgresql_backup_mount_point=str(target),
            postgresql_backup_retention_days=14,
            postgresql_backup_metrics_file=str(prom),
        )
    )

    result = subprocess.run(
        ["bash", str(script)],
        env={**os.environ, **pg_env, "PATH": f"{stubs}:{bindir}:{os.environ['PATH']}"},
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )
    assert result.returncode == 0, result.stdout + result.stderr

    dumps = sorted(p.name for p in (target / "testhost").glob("*.dump"))
    assert [re.sub(r"_\d{8}_\d{6}\.dump$", "", d) for d in dumps] == EXPECTED
    assert len(list((target / "testhost").glob("globals_*.sql"))) == 1

    # Each archive holds its own database, read back by the real pg_restore.
    for dump in dumps:
        db = re.sub(r"_\d{8}_\d{6}\.dump$", "", dump)
        listing = subprocess.run(
            [bindir / "pg_restore", "--list", target / "testhost" / dump],
            capture_output=True,
            text=True,
            check=True,
        ).stdout
        assert ("TABLE public marker" in listing) == (db != "postgres"), listing

    metrics = prom.read_text()
    assert re.search(r"^postgresql_backup_databases_dumped 5$", metrics, re.M), metrics
    assert re.search(r"^postgresql_backup_last_run_success 1$", metrics, re.M), metrics
    # The Prometheus alert PostgresqlBackupIncomplete (k8s-argocd) joins these
    # labels to postgres_exporter's datname, one series per dumped database.
    labelled = re.findall(r'^postgresql_backup_dump_size_bytes\{database="([^"]+)"\} \d+$', metrics, re.M)
    assert sorted(labelled) == EXPECTED
