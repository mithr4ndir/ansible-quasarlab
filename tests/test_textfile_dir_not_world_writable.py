"""The node_exporter textfile directory is not world-writable (issue #164).

It was 1777 on every host, so any local process, service accounts included,
could drop a .prom file that node_exporter serves as real (a fake quota,
patching or kill switch series) or redeclare an existing metric, which fails
the whole textfile scrape and blanks the series alerts depend on.

Now the directory is owned by the one non-root writer on each host and is
1755. Surveyed live on 2026-12-13 across 18 hosts: the only non-root writers
are ladino on command-center1 and postgres on postgresql; everything else is
written by root. Four roles create the directory and they used to disagree
(1777, 01777, 1777, 0755), so they now share one owner and mode.
"""

from __future__ import annotations

from pathlib import Path

import pytest
import yaml

REPO = Path(__file__).resolve().parents[1]
GROUP_ALL = REPO / "group_vars" / "all" / "main.yml"
OWNER = "{{ node_exporter_textfile_dir_owner | default('root') }}"
MODE = "{{ node_exporter_textfile_dir_mode | default('1755') }}"
DIR_VARS = ("node_exporter_textfile_dir", "pbs_metrics_textfile_dir", "truenas_textfile_dir")


def load(path: Path):
    return yaml.safe_load(path.read_text())


def walk(tasks):
    for t in tasks or []:
        if not isinstance(t, dict):
            continue
        yield t
        for key in ("block", "rescue", "always"):
            yield from walk(t.get(key))


def textfile_dir_tasks():
    found = []
    for path in sorted((REPO / "roles").rglob("tasks/*.yml")):
        for t in walk(load(path)):
            f = t.get("ansible.builtin.file") or t.get("file")
            if not isinstance(f, dict) or f.get("state") != "directory":
                continue
            p = str(f.get("path", ""))
            if any(v in p for v in DIR_VARS) or "node_exporter/textfiles" in p:
                found.append((path.relative_to(REPO), t["name"], f))
    return found


def test_shared_defaults_are_not_world_writable():
    g = load(GROUP_ALL)
    assert g["node_exporter_textfile_dir_owner"] == "root"
    mode = int(g["node_exporter_textfile_dir_mode"], 8)
    assert mode == 0o1755
    assert mode & 0o002 == 0, "others must not write"
    assert mode & 0o020 == 0, "group root is not a writer either"


def test_every_role_that_creates_the_dir_is_found():
    """Guard the scan itself: these four roles are known to create it."""
    roles = {p.parts[1] for p, _, _ in textfile_dir_tasks()}
    assert {"monitoring", "pbs", "truenas", "wazuh_indexer_metrics"} <= roles


@pytest.mark.parametrize("path,name,f", textfile_dir_tasks(), ids=lambda x: str(x))
def test_every_dir_task_uses_the_shared_owner_and_mode(path, name, f):
    assert f.get("owner") == OWNER, (path, name)
    assert f.get("group") == "root", (path, name)
    assert f.get("mode") == MODE, (path, name)


def test_no_role_hardcodes_a_world_writable_textfile_dir():
    for path, name, f in textfile_dir_tasks():
        mode = str(f.get("mode", ""))
        if mode.isdigit():
            assert int(mode, 8) & 0o002 == 0, (path, name, mode)


def test_command_center_owner_is_the_account_its_writers_run_as():
    hv = load(REPO / "host_vars" / "command-center1" / "vars.yml")
    owner = hv["node_exporter_textfile_dir_owner"]
    assert owner == load(GROUP_ALL)["ansible_user"] == "ladino"
    # Writers on command-center1 that run as a named user, by their defaults.
    ne = load(REPO / "roles" / "monitoring" / "node_exporter" / "defaults" / "main.yml")
    assert ne["node_exporter_software_versions_pfsense_user"] == owner
    op = load(REPO / "roles" / "op_ratelimit_collector" / "defaults" / "main.yml")
    assert op["op_quota_user"] == owner
    unit = (REPO / "roles" / "k8s_maintenance" / "templates" / "etcd-defrag.service.j2").read_text()
    assert f"User={owner}" in unit


def test_postgresql_owner_is_the_backup_cron_user():
    hv = load(REPO / "host_vars" / "postgresql" / "vars.yml")
    crons = [
        t["ansible.builtin.cron"]
        for t in walk(load(REPO / "roles" / "postgresql" / "tasks" / "main.yml"))
        if "ansible.builtin.cron" in t and "pg_backup.sh" in t["ansible.builtin.cron"]["job"]
    ]
    assert [c["user"] for c in crons] == [hv["node_exporter_textfile_dir_owner"]] == ["postgres"]
