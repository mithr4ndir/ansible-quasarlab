"""The Proxmox hosts run UTC, like every VM.

Measured 2026-10-15 and again 2026-12-13: pve was America/Los_Angeles and pve2
America/New_York. A wall-clock schedule on the two nodes therefore ran at two
instants three hours apart (feedback in tests/test_pbs_backup_schedule.py), and
the hypervisor logs disagreed with every guest's.
"""

from __future__ import annotations

from pathlib import Path

import yaml

REPO = Path(__file__).resolve().parents[1]
COMMON = REPO / "roles" / "pve" / "common"
TASKS = yaml.safe_load((COMMON / "tasks/main.yml").read_text())
HANDLERS = yaml.safe_load((COMMON / "handlers/main.yml").read_text())
DEFAULTS = yaml.safe_load((COMMON / "defaults/main.yml").read_text())
VM_BASELINE = yaml.safe_load((REPO / "roles/common/vm_baseline/tasks/main.yml").read_text())
PLAYBOOK = yaml.safe_load((REPO / "playbooks/proxmox.yml").read_text())


def named(items: list[dict], name: str) -> dict:
    matches = [t for t in items if t.get("name") == name]
    assert len(matches) == 1, name
    return matches[0]


def test_pve_hosts_get_the_same_timezone_as_the_vms() -> None:
    task = named(TASKS, "Set timezone to UTC")
    assert task["community.general.timezone"] == {"name": "{{ pve_timezone }}"}
    assert DEFAULTS["pve_timezone"] == "UTC"
    vm = named(VM_BASELINE, "Set timezone to UTC")["community.general.timezone"]["name"]
    assert DEFAULTS["pve_timezone"] == vm


def test_role_reaches_both_nodes() -> None:
    play = next(p for p in PLAYBOOK if "pve/common" in p.get("roles", []))
    assert play["hosts"] == "proxmox"


def test_daemons_that_cache_the_zone_are_restarted_on_change() -> None:
    task = named(TASKS, "Set timezone to UTC")
    handler = named(HANDLERS, task["notify"])
    assert handler["ansible.builtin.systemd"]["state"] == "restarted"
    assert set(handler["loop"]) == {"cron", "rsyslog", "pvescheduler"}


def test_no_host_var_puts_a_node_back_on_local_time() -> None:
    for path in (REPO / "host_vars").glob("pve*/**/*.yml"):
        data = yaml.safe_load(path.read_text()) or {}
        assert "pve_timezone" not in data, path
    for path in (REPO / "group_vars" / "proxmox").glob("*.yml"):
        data = yaml.safe_load(path.read_text()) or {}
        assert "pve_timezone" not in data, path
