"""pve/common: the operator-only teardown of the empty Ceph cluster on pve.

pve8to9 --full on 2026-12-15: "FAIL: Hyper-converged Ceph 18 Reef is to old
for upgrade!" pve runs ceph-mon@pve and ceph-mgr@pve from a cluster created in
2024 that never had an OSD: 0 OSDs, 0 pools, one monitor, and no rbd or cephfs
storage. Nothing uses it. The teardown is pveceph purge plus an apt purge of
the server packages, and it must only ever run when the operator asks.

Fixtures: real `ceph ... --format json` output and the storage.cfg section
headers from pve, 2026-12-15. No playbook runs.

Run from the repo root:
    uv run --with pytest --with pyyaml --with jinja2 --with "ansible-core==2.16.3" \\
        pytest -rs tests/test_pve_ceph_purge.py
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest
import yaml

ansible = pytest.importorskip("ansible")
from ansible.parsing.dataloader import DataLoader  # noqa: E402
from ansible.playbook.conditional import Conditional  # noqa: E402
from ansible.template import Templar  # noqa: E402

REPO = Path(__file__).resolve().parents[1]
FIX = REPO / "tests/fixtures/pve_ceph"
DEFAULTS = yaml.safe_load((REPO / "roles/pve/common/defaults/main.yml").read_text())
TASKS = yaml.safe_load((REPO / "roles/pve/common/tasks/main.yml").read_text())
OUTER = next(t for t in TASKS if t.get("name") == "Tear down the unused Ceph cluster on this node")
INNER = next(t for t in OUTER["block"] if t.get("name") == "Read the Ceph cluster before tearing it down")


def task(tasks, name):
    return next(t for t in tasks if t.get("name") == name)


def template(value, variables):
    return Templar(loader=DataLoader(), variables=variables).template(value)


def evaluate(conditions, variables) -> bool:
    loader = DataLoader()
    cond = Conditional(loader=loader)
    cond.when = conditions if isinstance(conditions, list) else [conditions]
    return cond.evaluate_conditional(Templar(loader=loader, variables=variables), variables)


def state(osds=None, pools=None, mons=None, storage=None, host="pve") -> dict:
    mon_dump = json.loads((FIX / "mon-dump-pve-20261215.json").read_text())
    if mons is not None:
        mon_dump["mons"] = [{"name": m} for m in mons]
    results = [
        {"pve_ceph_query": "osd ls",
         "stdout": (FIX / "osd-ls-pve-20261215.json").read_text() if osds is None else json.dumps(osds)},
        {"pve_ceph_query": "osd pool ls",
         "stdout": (FIX / "osd-pool-ls-pve-20261215.json").read_text() if pools is None else json.dumps(pools)},
        {"pve_ceph_query": "mon dump", "stdout": json.dumps(mon_dump)},
    ]
    cfg = (FIX / "storage-cfg-headers-pve-20261215.txt").read_text()
    return {**DEFAULTS, "inventory_hostname": host, "pve_ceph_state": {"results": results},
            "pve_ceph_storage_cfg": {"stdout": cfg + (storage or "")}}


def gate(variables) -> tuple[bool, str]:
    check = task(INNER["block"], "Refuse unless the Ceph cluster is empty and this node holds its only monitor")
    scope = {**variables}
    for k, v in check["vars"].items():
        scope[k] = template(v, scope)
    passed = evaluate(check["ansible.builtin.assert"]["that"], scope)
    msg = check["ansible.builtin.assert"]["success_msg" if passed else "fail_msg"]
    return passed, " ".join(template(msg, scope).split())


def test_pve_today_passes_the_gate():
    passed, msg = gate(state())
    assert passed, msg
    assert msg.startswith("pve: 0 OSDs, 0 pools, monitors ['pve'], no rbd or cephfs storage.")


@pytest.mark.parametrize("change,expect", [
    ({"osds": [0]}, "OSDs [0]"),
    ({"pools": ["rbd"]}, "pools ['rbd']"),
    ({"mons": ["pve", "pve2"]}, "monitors ['pve', 'pve2']"),
    ({"mons": ["pve2"]}, "monitors ['pve2']"),
    ({"storage": "rbd: ceph-vm\n"}, "rbd/cephfs storage ['rbd: ceph-vm']"),
    ({"storage": "cephfs: cephfs\n"}, "rbd/cephfs storage ['cephfs: cephfs']"),
])
def test_anything_in_use_refuses_with_the_numbers(change, expect):
    passed, msg = gate(state(**change))
    assert not passed
    assert msg.startswith("Not tearing down Ceph on pve:") and expect in msg, msg


def test_it_only_ever_runs_when_the_operator_asks():
    assert OUTER["tags"] == ["never", "pve_ceph_purge"]
    assert DEFAULTS["pve_ceph_purge_enabled"] is False
    assert not evaluate(OUTER["when"], {**DEFAULTS})
    assert evaluate(OUTER["when"], {**DEFAULTS, "pve_ceph_purge_enabled": True})


def test_a_node_without_a_monitor_does_nothing():
    assert evaluate(INNER["when"], {"pve_ceph_local_mon": {"matched": 1}})
    assert not evaluate(INNER["when"], {"pve_ceph_local_mon": {"matched": 0}})


def test_the_gate_comes_before_every_change_and_sudo_is_kept():
    names = [t["name"] for t in INNER["block"]]
    gate_at = names.index("Refuse unless the Ceph cluster is empty and this node holds its only monitor")
    for change in ("Purge the Ceph services and their data", "Mark sudo as manually installed before the purge",
                   "Purge the Ceph server packages"):
        assert names.index(change) > gate_at, change
    assert names.index("Mark sudo as manually installed before the purge") < names.index(
        "Purge the Ceph server packages")
    mark = task(INNER["block"], "Mark sudo as manually installed before the purge")
    assert evaluate(mark["when"], {"pve_ceph_sudo_auto": {"stdout": "sudo\n"}})
    assert not evaluate(mark["when"], {"pve_ceph_sudo_auto": {"stdout": ""}})


def test_reads_run_in_check_mode():
    for name in ("Read the OSDs, pools and monitors", "Read the storage definitions",
                 "Read whether sudo is only auto-installed", "Check that no Ceph daemon is left running"):
        t = task(INNER["block"], name)
        assert t["check_mode"] is False and t["changed_when"] is False, name


def test_the_purge_list_keeps_what_pve_manager_needs():
    # apt-cache depends --installed pve-manager pve-qemu-kvm proxmox-ve
    # libpve-storage-perl on pve, 2026-12-15.
    needed = {"ceph-common", "ceph-fuse", "librados2", "librados2-perl", "librbd1"}
    assert not needed & set(DEFAULTS["pve_ceph_purge_packages"])
    assert DEFAULTS["pve_ceph_purge_packages"] == [
        "ceph", "ceph-base", "ceph-mds", "ceph-mgr", "ceph-mgr-modules-core", "ceph-mon", "ceph-osd", "ceph-volume"]
    apt = task(INNER["block"], "Purge the Ceph server packages")["ansible.builtin.apt"]
    assert apt["state"] == "absent" and apt["purge"] is True


def test_no_daemon_left_check_fails_only_on_a_real_run():
    check = task(INNER["block"], "Check that no Ceph daemon is left running")
    left = {"pve_ceph_units_left": {"rc": 0, "stdout": "ceph-mon@pve.service loaded active running"}}
    assert evaluate(check["failed_when"], {**left, "ansible_check_mode": False})
    assert not evaluate(check["failed_when"], {**left, "ansible_check_mode": True})
    assert not evaluate(check["failed_when"], {"pve_ceph_units_left": {"rc": 0, "stdout": ""},
                                               "ansible_check_mode": False})
