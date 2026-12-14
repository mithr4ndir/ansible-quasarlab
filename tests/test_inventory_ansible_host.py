"""ansible_host comes out right for every running Linux VM, and no target is lost silently.

On 2026-12-13 k8cluster3's guest agent listed a Calico veth (cali3ea804811c9,
IPv6 link-local only) ahead of eth0. inventory.proxmox.yml took the first
interface that was not lo, found no IPv4 address on it, and gave k8cluster3 no
ansible_host. scripts/sync-prometheus-targets.sh then left it out of
prometheus-file-sd-targets without a word, and PveGuestNotScraped fired from
22:26Z.

The fixture is every running VM tagged linux, read from the Proxmox API
(agent/network-get-interfaces, read-only) on 2026-12-14 and shaped the way
community.proxmox shapes proxmox_agent_interfaces ("ip/prefix" strings).
"""

from __future__ import annotations

import importlib.util
import json
import subprocess
import sys
from pathlib import Path

import pytest
import yaml
from ansible.parsing.dataloader import DataLoader
from ansible.template import Templar

REPO = Path(__file__).resolve().parents[1]
COMPOSE = yaml.safe_load((REPO / "inventory.proxmox.yml").read_text())["compose"]["ansible_host"]
LIVE = json.loads((REPO / "tests/fixtures/proxmox_agent_interfaces/linux-vms-2026-12-14.json").read_text())
SCRIPT = REPO / "scripts/lib/file_sd_targets.py"

# What each VM's address is, from the lab snapshot and `count by (instance) (up)`.
EXPECTED = {
    "authentik": "192.168.1.50", "command-center1": "192.168.1.88", "jellyfin": "192.168.1.170",
    "k8cluster1": "192.168.1.90", "k8cluster2": "192.168.1.89", "k8cluster3": "192.168.1.91",
    "llm1": "192.168.1.180", "musicbot": "192.168.1.157", "nginx1": "192.168.1.92",
    "nginx2": "192.168.1.93", "npm": "192.168.1.150", "pbs1": "192.168.1.61",
    "pbs2": "192.168.1.62", "postgresql": "192.168.1.123", "timescaleDB": "192.168.1.122",
    "wazuh": "192.168.1.171",
}

spec = importlib.util.spec_from_file_location("file_sd_targets", SCRIPT)
file_sd_targets = importlib.util.module_from_spec(spec)
spec.loader.exec_module(file_sd_targets)


def ansible_host(interfaces: list) -> str:
    return Templar(loader=DataLoader(), variables={"proxmox_agent_interfaces": interfaces}).template(
        "{{ " + COMPOSE + " }}")


def test_fixture_covers_every_running_linux_vm():
    assert set(LIVE) == set(EXPECTED)
    names = [i["name"] for i in LIVE["k8cluster3"]]
    assert names.index("cali3ea804811c9") < names.index("eth0"), "the order that broke it"


@pytest.mark.parametrize("vm", sorted(EXPECTED))
def test_every_live_vm_gets_its_lan_address(vm):
    assert ansible_host(LIVE[vm]) == EXPECTED[vm]


def test_no_ipv4_anywhere_stays_undefined():
    """compose skips an undefined result, so the host has no ansible_host, as before."""
    from ansible.errors import AnsibleUndefinedVariable
    with pytest.raises(AnsibleUndefinedVariable):
        ansible_host([{"name": "lo", "ip-addresses": ["127.0.0.1/8"]},
                      {"name": "eth0", "ip-addresses": ["fe80::1/64"]}])


def inventory(**hosts) -> dict:
    """`ansible-inventory --list` shape: hosts in linux, vars in _meta."""
    return {"_meta": {"hostvars": hosts}, "all": {"children": ["linux"]},
            "linux": {"hosts": sorted(hosts)}}


PREVIOUS = [
    {"targets": ["192.168.1.90:9100"], "labels": {"instance": "k8cluster1"}},
    {"targets": ["192.168.1.91:9100"], "labels": {"instance": "k8cluster3"}},
    {"targets": ["192.168.1.40:9100"], "labels": {"instance": "retired"}},
]


def test_host_with_an_address_gets_a_target():
    targets, kept, missing = file_sd_targets.build(
        inventory(k8cluster1={"ansible_host": "192.168.1.90", "proxmox_status": "running"}), [], "9100")
    assert targets == [{"targets": ["192.168.1.90:9100"], "labels": {"instance": "k8cluster1"}}]
    assert kept == missing == []


def test_running_host_without_an_address_keeps_its_previous_target():
    targets, kept, missing = file_sd_targets.build(inventory(
        k8cluster1={"ansible_host": "192.168.1.90", "proxmox_status": "running"},
        k8cluster3={"proxmox_status": "running"},
    ), PREVIOUS, "9100")
    assert [t["labels"]["instance"] for t in targets] == ["k8cluster1", "k8cluster3"]
    assert targets[1]["targets"] == ["192.168.1.91:9100"]
    assert kept == ["k8cluster3"] and missing == []


def test_running_host_never_seen_before_is_reported():
    targets, kept, missing = file_sd_targets.build(
        inventory(newvm={"proxmox_status": "running"}), PREVIOUS, "9100")
    assert targets == [] and kept == [] and missing == ["newvm"]


def test_stopped_host_and_retired_host_are_dropped():
    targets, kept, missing = file_sd_targets.build(
        inventory(k8cluster3={"proxmox_status": "stopped"}), PREVIOUS, "9100")
    assert targets == [] and kept == [] and missing == []  # "retired" left the inventory


def test_static_inventory_host_has_no_proxmox_status_but_an_address():
    targets, _, _ = file_sd_targets.build(inventory(truenas={"ansible_host": "192.168.1.100"}), [], "9100")
    assert targets[0]["targets"] == ["192.168.1.100:9100"]


def test_cli_warns_on_stderr_and_prints_targets(tmp_path):
    inv = tmp_path / "inv.json"
    prev = tmp_path / "prev.json"
    inv.write_text(json.dumps(inventory(k8cluster3={"proxmox_status": "running"})))
    prev.write_text(json.dumps(PREVIOUS))
    proc = subprocess.run([sys.executable, str(SCRIPT), str(inv), str(prev), "9100"],
                          capture_output=True, text=True, check=False)
    assert proc.returncode == 0, proc.stderr
    assert json.loads(proc.stdout)[0]["labels"]["instance"] == "k8cluster3"
    assert "k8cluster3 is running but has no address" in proc.stderr


def test_cli_accepts_an_empty_previous_file(tmp_path):
    """kubectl get fails before the ConfigMap exists; the script writes an empty file."""
    inv = tmp_path / "inv.json"
    prev = tmp_path / "prev.json"
    inv.write_text(json.dumps(inventory(k8cluster1={"ansible_host": "192.168.1.90"})))
    prev.write_text("")
    proc = subprocess.run([sys.executable, str(SCRIPT), str(inv), str(prev), "9100"],
                          capture_output=True, text=True, check=False)
    assert proc.returncode == 0, proc.stderr
    assert len(json.loads(proc.stdout)) == 1


def test_sync_script_uses_the_module_and_the_live_configmap():
    text = (REPO / "scripts/sync-prometheus-targets.sh").read_text()
    assert 'lib/file_sd_targets.py' in text
    assert "jsonpath='{.data.vm-targets\\.json}'" in text
