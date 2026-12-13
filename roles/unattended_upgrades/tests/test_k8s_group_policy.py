"""All three control-plane nodes must not patch themselves into an outage.

On 2026-12-10 every k8s node rebooted at 03:00 and the API lost quorum for about
two minutes. group_vars/k8s.yml said reboots were manual, but never set
unattended_upgrades_auto_reboot, so the role default (true, 03:00) applied. The
same file blacklisted containerd.io while the nodes run Ubuntu's containerd, so
unattended-upgrades upgraded the runtime on all three nodes on the same morning.

These tests merge the real role defaults, group_vars and host_vars in Ansible's
precedence order, render the real template, and assert on the rendered file.
"""

from __future__ import annotations

import re
from pathlib import Path

import jinja2
import pytest
import yaml

REPO = Path(__file__).resolve().parents[3]
ROLE = REPO / "roles" / "unattended_upgrades"
NODES = ["k8cluster1", "k8cluster2", "k8cluster3"]

# From `dpkg -l` on all three nodes, 2026-12-12.
MUST_BE_HELD = ["kubelet", "kubeadm", "kubectl", "kubernetes-cni", "cri-tools", "containerd"]


def load(path: Path) -> dict:
    return (yaml.safe_load(path.read_text()) or {}) if path.exists() else {}


def render(group: str | None = None, host: str | None = None) -> str:
    variables = load(ROLE / "defaults" / "main.yml")
    if group:
        variables |= load(REPO / "group_vars" / f"{group}.yml")
    if host:
        variables |= load(REPO / "host_vars" / host / "vars.yml")
    # Depends on gathered facts, and is irrelevant here.
    variables["unattended_upgrades_origins_pattern"] = ["origin=Ubuntu"]
    env = jinja2.Environment(undefined=jinja2.StrictUndefined, trim_blocks=True)
    return env.from_string((ROLE / "templates" / "50unattended-upgrades.j2").read_text()).render(variables)


def blacklist(conf: str) -> list[str]:
    block = re.search(r"Package-Blacklist \{\n(.*?)\};", conf, flags=re.DOTALL)
    assert block, "no Package-Blacklist block rendered"
    return re.findall(r'"([^"]+)"', block.group(1))


def is_held(package: str, entries: list[str]) -> bool:
    # unattended-upgrades matches each entry with re.match, not as a glob.
    return any(re.match(entry, package) for entry in entries)


@pytest.mark.parametrize("node", NODES)
def test_k8s_node_never_reboots_itself(node: str) -> None:
    conf = render("k8s", node)
    assert 'Unattended-Upgrade::Automatic-Reboot "false";' in conf
    assert "Automatic-Reboot-Time" not in conf


@pytest.mark.parametrize("node", NODES)
@pytest.mark.parametrize("package", MUST_BE_HELD)
def test_cluster_packages_are_not_upgraded_unattended(node: str, package: str) -> None:
    assert is_held(package, blacklist(render("k8s", node)))


def test_ordinary_security_updates_still_install() -> None:
    entries = blacklist(render("k8s", "k8cluster1"))
    assert not any(is_held(p, entries) for p in ["libc6", "openssl", "dbus"])


@pytest.mark.parametrize("host", ["nginx1", "nginx2"])
def test_load_balancers_no_longer_reboot_themselves(host: str) -> None:
    # They used to reboot at 03:00 and 04:00. Their reboots now happen in their
    # own maintenance windows, on different slots (group_vars/all/
    # maintenance_windows.yml, tests/test_maintenance_windows.py).
    conf = render("lb", host)
    assert 'Unattended-Upgrade::Automatic-Reboot "false";' in conf
    assert "Automatic-Reboot-Time" not in conf
