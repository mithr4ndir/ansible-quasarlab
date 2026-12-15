"""pve/common: the privileges of the inventory token's role, AnsibleInventory.

pve8to9 --full on 2026-12-15 failed on both nodes: "1 custom role(s) use the
to-be-dropped 'VM.Monitor' privilege". The role was made by hand and held by
ansible@pve (ACL on /), whose token the dynamic inventory uses to read each
guest's agent interfaces. libpve-access-control 9.0.2 dropped VM.Monitor for
VM.GuestAgent.Audit with no migration, and 8.4 (8.2.3) rejects the new name, so
the privilege must follow the lowest PVE major in the cluster.

The fixtures are the real pvesh and pveum output from pve on 2026-12-15. No
playbook runs: the tasks go through Ansible's own templating and conditionals.

Run from the repo root:
    uv run --with pytest --with pyyaml --with jinja2 --with "ansible-core==2.16.3" \\
        pytest -rs tests/test_pve_inventory_role.py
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
FIX = REPO / "tests/fixtures/pve_inventory_role"
DEFAULTS = yaml.safe_load((REPO / "roles/pve/common/defaults/main.yml").read_text())
TASKS = yaml.safe_load((REPO / "roles/pve/common/tasks/main.yml").read_text())
BLOCK = next(t for t in TASKS if t.get("name") == "Keep the inventory role's privileges right for the cluster's PVE version")


def task(name: str) -> dict:
    return next(t for t in BLOCK["block"] if t["name"] == name)


def template(value, variables):
    return Templar(loader=DataLoader(), variables=variables).template(value)


def evaluate(conditions, variables) -> bool:
    loader = DataLoader()
    cond = Conditional(loader=loader)
    cond.when = conditions if isinstance(conditions, list) else [conditions]
    return cond.evaluate_conditional(Templar(loader=loader, variables=variables), variables)


def read(name: str) -> str:
    return (FIX / name).read_text().strip()


def version(release: str) -> str:
    return json.dumps({"release": release, "repoid": "x", "version": release + ".0"})


def run(versions: dict, roles: str | None = None) -> dict:
    """Template the set_fact and the modify task as the play would, given the
    registered results of the read tasks."""
    variables = {k: v for k, v in DEFAULTS.items() if k.startswith("pve_inventory_role_")}
    variables.update({
        "pve_inventory_role_nodes": {"stdout": read("nodes-20261215.json")},
        "pve_inventory_role_versions": {"results": [
            {"pve_inventory_role_node": n, "rc": 0 if v else 2, "stdout": v or ""} for n, v in versions.items()]},
        "pve_inventory_role_list": {"stdout": roles if roles is not None else read("roles-20261215.json")},
    })
    fact_task = task("Work out the privileges the role should hold")
    scope = {**variables, **{k: template(v, {**variables}) for k, v in fact_task["vars"].items()}}
    facts = {k: template(v, scope) for k, v in fact_task["ansible.builtin.set_fact"].items()}
    variables.update(facts)
    modify = task("Set the inventory role's privileges")
    facts["runs"] = evaluate(modify["when"], variables)
    facts["argv"] = template(modify["ansible.builtin.command"]["argv"], variables)
    facts["message"] = " ".join(template(task("Say what the inventory role holds and should hold")
                                         ["ansible.builtin.debug"]["msg"], variables).split())
    return facts


TODAY = {"pve": read("version-pve-20261215.json"), "pve2": read("version-pve2-20261215.json")}


def test_today_both_nodes_on_84_change_nothing():
    facts = run(TODAY)
    assert facts["pve_inventory_role_majors"] == [8, 8]
    assert facts["pve_inventory_role_current"] == ["Datastore.Audit", "Sys.Audit", "VM.Audit", "VM.Monitor"]
    assert facts["pve_inventory_role_wanted"] == facts["pve_inventory_role_current"]
    assert facts["pve_inventory_role_known"] is True
    assert facts["runs"] is False


def test_mid_upgrade_one_node_on_9_keeps_vm_monitor():
    facts = run({"pve": version("9.3"), "pve2": TODAY["pve2"]})
    assert "VM.Monitor" in facts["pve_inventory_role_wanted"]
    assert facts["runs"] is False


def test_both_nodes_on_9_swap_vm_monitor_for_guest_agent_audit():
    facts = run({"pve": version("9.3"), "pve2": version("9.3")})
    assert facts["pve_inventory_role_wanted"] == ["Datastore.Audit", "Sys.Audit", "VM.Audit", "VM.GuestAgent.Audit"]
    assert facts["runs"] is True
    assert facts["argv"] == ["pveum", "role", "modify", "AnsibleInventory", "--privs",
                             "Datastore.Audit,Sys.Audit,VM.Audit,VM.GuestAgent.Audit"]


def test_an_unreadable_node_leaves_the_role_alone():
    facts = run({"pve": version("9.3"), "pve2": None})
    assert facts["pve_inventory_role_known"] is False
    assert facts["runs"] is False
    assert "NOT CHANGED" in facts["message"]


def test_an_unknown_major_leaves_the_role_alone():
    facts = run({"pve": version("10.0"), "pve2": version("10.0")})
    assert facts["pve_inventory_role_known"] is False and facts["runs"] is False


def test_a_missing_role_is_added():
    roles = json.dumps([r for r in json.loads(read("roles-20261215.json")) if r["roleid"] != "AnsibleInventory"])
    facts = run(TODAY, roles)
    assert facts["pve_inventory_role_current"] == []
    assert facts["runs"] is True
    assert facts["argv"][:4] == ["pveum", "role", "add", "AnsibleInventory"]
    assert "nothing (missing)" in facts["message"]


def test_extra_privileges_on_the_role_are_removed():
    roles = read("roles-20261215.json").replace("VM.Audit,VM.Monitor", "VM.Audit,VM.Monitor,VM.PowerMgmt")
    facts = run(TODAY, roles)
    assert facts["runs"] is True and "VM.PowerMgmt" not in facts["argv"][-1]


def test_reads_run_in_check_mode_and_the_write_does_not():
    for name in ("List the cluster's nodes", "Read each node's PVE version", "Read the roles"):
        t = task(name)
        assert t["check_mode"] is False and t["changed_when"] is False, name
    assert "check_mode" not in task("Set the inventory role's privileges")
    assert BLOCK["run_once"] is True
    assert BLOCK["tags"] == ["pve_inventory_role"]
