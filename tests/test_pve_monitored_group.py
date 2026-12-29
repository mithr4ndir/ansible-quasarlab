"""pve3 and pve4 get the monitoring agents and none of the other host roles."""

from __future__ import annotations

import configparser
import importlib.util
import re
from pathlib import Path

import yaml

REPO = Path(__file__).resolve().parents[1]
GROUP = "pve_monitored"
spec = importlib.util.spec_from_file_location("file_sd_targets", REPO / "scripts/lib/file_sd_targets.py")
file_sd_targets = importlib.util.module_from_spec(spec)
spec.loader.exec_module(file_sd_targets)


def inventory() -> configparser.ConfigParser:
    ini = configparser.ConfigParser(allow_no_value=True, delimiters=("\0",))
    ini.optionxform = str
    ini.read(REPO / "inventory.static.ini")
    return ini


def names(section: str) -> list[str]:
    return [line.split()[0] for line in inventory()[section]]


def test_group_is_separate_from_the_managed_groups() -> None:
    assert names(GROUP) == ["pve3", "pve4"]
    assert not set(names(GROUP)) & set(names("proxmox"))
    assert GROUP not in names("linux:children")
    # resolve-inventory.sh leaves proxmox_* groups out of the fallback cache.
    assert not GROUP.startswith("proxmox_")


def test_only_the_monitoring_play_targets_the_group() -> None:
    found = []
    for path in sorted((REPO / "playbooks").glob("*.yml")):
        for play in yaml.safe_load(path.read_text(encoding="utf-8")) or []:
            if re.search(rf"\b({GROUP}|pve3|pve4)\b", str(play.get("hosts", ""))):
                found.append((path.name, play))
    assert [name for name, _ in found] == ["monitoring.yml", "spare_access.yml"]
    # The one exception, run by hand: it creates a container and changes nothing else.
    creates = found[1][1]
    assert creates["hosts"] == "pve4" and "roles" not in creates
    assert [t["ansible.builtin.include_role"] for t in creates["tasks"]] == [
        {"name": "spare_access", "tasks_from": "container.yml"}]
    play = found[0][1]
    assert all(role.startswith("monitoring/") for role in play["roles"])
    assert [t["ansible.builtin.include_role"] for t in play["tasks"]] == [
        {"name": "pve/truenas_plugin", "tasks_from": "iscsi_boot.yml"}]


def test_plugin_targets_match_the_proxmox_group() -> None:
    ours = yaml.safe_load((REPO / f"group_vars/{GROUP}.yml").read_text(encoding="utf-8"))
    theirs = yaml.safe_load((REPO / "group_vars/proxmox/vars.yml").read_text(encoding="utf-8"))
    assert ours["pve_truenas_plugin_storages"] == [
        theirs["pve_truenas_plugin_storage_tank"], theirs["pve_truenas_plugin_storage_flash"]]
    assert ours["node_exporter_systemd_units"] == theirs["node_exporter_systemd_units"]


def test_prometheus_gets_targets_for_both_groups() -> None:
    data = {
        "linux": {"children": ["proxmox"]}, "proxmox": {"hosts": ["pve"]},
        GROUP: {"hosts": ["pve4"]}, "windows": {"hosts": ["ad"]},
        "_meta": {"hostvars": {h: {"ansible_host": f"192.0.2.{i}"} for i, h in enumerate(["pve", "pve4", "ad"])}},
    }
    targets, kept, missing = file_sd_targets.build(data, [], "9100")
    assert [t["labels"]["instance"] for t in targets] == ["pve", "pve4"]
    assert targets[1]["targets"] == ["192.0.2.1:9100"]
    assert (kept, missing) == ([], [])
