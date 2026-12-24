"""Root on each Proxmox node knows every other node's host key.

On 2026-12-16 `ssh -o BatchMode=yes 192.168.1.11 true` from pve failed with
"Host key verification failed": nothing in /root/.ssh/known_hosts or the
cluster file named pve2 by IP, name or migration address. pve/common now adds
every other node under its inventory name, management IP and vmbr1 IPs.

No playbook is run. The task arguments are read from the role, rendered with
Ansible's own Templar against the real host_vars, and known_hosts is executed
as a real module against a temporary file, then checked with ssh-keygen -F.
"""

from __future__ import annotations

import base64
import json
import shutil
import subprocess
import sys
from pathlib import Path

import pytest
import yaml

pytest.importorskip("ansible")
from ansible.parsing.dataloader import DataLoader  # noqa: E402
from ansible.template import Templar  # noqa: E402

REPO = Path(__file__).resolve().parents[1]
COMMON = yaml.safe_load((REPO / "roles/pve/common/tasks/main.yml").read_text())
DEFAULTS = yaml.safe_load((REPO / "roles/pve/common/defaults/main.yml").read_text())
HOST_VARS = {
    host: yaml.safe_load((REPO / "host_vars" / host / "vars.yml").read_text())
    for host in ("pve", "pve2")
}

BLOCK = "Keep the other cluster nodes in root's known_hosts"
SLURP = "Read each cluster node's ed25519 host key"
ADD = "Add the other nodes to root's known_hosts"

# Throwaway keys in the real format; the nodes' own keys are never needed here.
KEYS = {
    "pve": "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIPveNodeOneTestKeyOnlyForUnitTestsXXXXXXXXX root@pve",
    "pve2": "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIPve2NodeTwoTestKeyOnlyForUnitTestsXXXXXXXX root@pve2",
}


def _real_key(tmp: Path, comment: str) -> str:
    """A valid ed25519 public key, so ssh-keygen -F can parse the line."""
    path = tmp / f"key-{comment}"
    subprocess.run(
        ["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-C", comment, "-f", str(path)],
        check=True, capture_output=True,
    )
    return path.with_suffix(".pub").read_text().strip()


def block_tasks() -> list[dict]:
    matches = [t for t in COMMON if t.get("name") == BLOCK]
    assert len(matches) == 1, f"expected exactly one block named {BLOCK!r}"
    return matches[0]["block"]


def task(name: str) -> dict:
    matches = [t for t in block_tasks() if t.get("name") == name]
    assert len(matches) == 1, f"expected exactly one task named {name!r}"
    return matches[0]


def slurp_result(node: str, pub: str | None = None, **extra) -> dict:
    result = {"pve_known_hosts_node": node, "changed": False, "failed": False}
    if pub is not None:
        result["content"] = base64.b64encode((pub + "\n").encode()).decode()
        result["encoding"] = "base64"
    result.update(extra)
    return result


def variables(host: str, results: list[dict]) -> dict:
    return {
        **DEFAULTS,
        **HOST_VARS[host],
        "inventory_hostname": host,
        "groups": {"proxmox": ["pve", "pve2"]},
        "hostvars": HOST_VARS,
        "pve_known_hosts_keys": {"results": results},
    }


def entries(host: str, results: list[dict]) -> list[dict]:
    add = task(ADD)
    vars_ = {**variables(host, results), **add["vars"]}
    rendered = Templar(loader=DataLoader(), variables=vars_).template(add["loop"])
    assert isinstance(rendered, list), f"loop rendered to {type(rendered).__name__}: {rendered!r}"
    return rendered


def module_args(host: str, item: dict) -> dict:
    args = task(ADD)["ansible.builtin.known_hosts"]
    vars_ = {**variables(host, []), "item": item}
    templar = Templar(loader=DataLoader(), variables=vars_)
    return {k: templar.template(v) for k, v in args.items()}


def run_known_hosts(args: dict) -> dict:
    result = subprocess.run(
        [sys.executable, "-m", "ansible.modules.known_hosts"],
        input=json.dumps({"ANSIBLE_MODULE_ARGS": args}),
        capture_output=True, text=True, timeout=60, check=False,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    return json.loads(result.stdout)


BOTH = [slurp_result("pve", KEYS["pve"]), slurp_result("pve2", KEYS["pve2"])]


# --- which names are added ---------------------------------------------------

@pytest.mark.parametrize(
    ("host", "peer", "expected"),
    [
        ("pve", "pve2", ["pve2", "192.168.1.11", "10.10.11.1", "10.10.12.1"]),
        ("pve2", "pve", ["pve", "192.168.1.10", "10.10.10.1", "10.10.12.3"]),
    ],
)
def test_names_are_exactly_the_peers_name_mgmt_and_vmbr1_ips(host: str, peer: str, expected: list[str]) -> None:
    got = entries(host, BOTH)
    assert [e["name"] for e in got] == expected
    assert {e["node"] for e in got} == {peer}
    assert {e["key"] for e in got} == {" ".join(KEYS[peer].split()[:2])}


@pytest.mark.parametrize("host", ["pve", "pve2"])
def test_a_node_never_lists_itself(host: str) -> None:
    own = {host, HOST_VARS[host]["pve_mgmt_address"].split("/")[0]}
    own |= {a.split("/")[0] for a in HOST_VARS[host]["pve_vmbr1_addresses"]}
    names = {e["name"] for e in entries(host, BOTH)}
    assert names and not names & own


def test_migration_network_addresses_are_covered_both_ways() -> None:
    assert "10.10.12.1" in {e["name"] for e in entries("pve", BOTH)}
    assert "10.10.12.3" in {e["name"] for e in entries("pve2", BOTH)}


@pytest.mark.parametrize(
    "peer_result",
    [
        slurp_result("pve2", unreachable=True, msg="Failed to connect"),
        slurp_result("pve2", failed=True, msg="file not found"),
        slurp_result("pve2", "not-a-key"),
        slurp_result("pve2", "ssh-rsa AAAAB3NzaC1yc2E root@pve2"),
    ],
    ids=["unreachable", "missing-file", "garbage", "not-ed25519"],
)
def test_an_unusable_peer_is_skipped_not_failed(peer_result: dict) -> None:
    assert entries("pve", [slurp_result("pve", KEYS["pve"]), peer_result]) == []


def test_key_read_is_from_the_node_itself_and_tolerant() -> None:
    slurp = task(SLURP)
    assert slurp["ansible.builtin.slurp"]["src"] == "/etc/ssh/ssh_host_ed25519_key.pub"
    assert slurp["delegate_to"] == "{{ pve_known_hosts_node }}"
    assert slurp["loop_control"]["loop_var"] == "pve_known_hosts_node"
    assert slurp["run_once"] is True
    assert slurp["ignore_unreachable"] is True
    assert slurp["failed_when"] is False
    assert "groups[pve_cluster_known_hosts_group]" in slurp["loop"]
    assert DEFAULTS["pve_cluster_known_hosts_group"] == "proxmox"


# --- where and how they are written -------------------------------------------

def test_path_is_roots_own_file_never_the_pve_managed_ones() -> None:
    args = module_args("pve", {"name": "pve2", "key": KEYS["pve2"], "node": "pve2"})
    assert args["path"] == "/root/.ssh/known_hosts"
    assert args["state"] == "present"
    for task_ in block_tasks():
        text = json.dumps(task_)
        assert "/etc/ssh/ssh_known_hosts" not in text
        assert "/etc/pve" not in text


@pytest.mark.skipif(shutil.which("ssh-keygen") is None, reason="needs ssh-keygen")
def test_module_writes_entries_ssh_keygen_finds_and_is_idempotent(tmp_path: Path) -> None:
    pub = _real_key(tmp_path, "root@pve2")
    known = tmp_path / "known_hosts"
    known.write_text("")
    known.chmod(0o600)
    items = entries("pve", [slurp_result("pve", KEYS["pve"]), slurp_result("pve2", pub)])
    assert [i["name"] for i in items] == ["pve2", "192.168.1.11", "10.10.11.1", "10.10.12.1"]

    for item in items:
        args = {**module_args("pve", item), "path": str(known)}
        assert run_known_hosts(args)["changed"] is True
    first = known.read_text()
    # An unchanged run omits "changed"; Ansible reads that as False.
    for item in items:
        args = {**module_args("pve", item), "path": str(known)}
        assert run_known_hosts(args).get("changed", False) is False, f"second run changed {item['name']}"
    assert known.read_text() == first

    for name in ("192.168.1.11", "pve2", "10.10.12.1"):
        found = subprocess.run(
            ["ssh-keygen", "-F", name, "-f", str(known)], capture_output=True, text=True, check=False,
        )
        assert found.returncode == 0, f"ssh-keygen -F {name} found nothing:\n{known.read_text()}"
        assert pub.split()[1] in found.stdout
    assert subprocess.run(
        ["ssh-keygen", "-F", "192.168.1.10", "-f", str(known)], capture_output=True, check=False,
    ).returncode == 1
    assert len(known.read_text().splitlines()) == 4
    assert oct(known.stat().st_mode & 0o777) == "0o600"
