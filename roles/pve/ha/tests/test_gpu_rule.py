"""The PVE 9 node-affinity rule that replaced HA group gpu-vms.

When both nodes reached PVE 9 on 2026-12-16 the HA CRM migrated group gpu-vms
to rule ha-group-gpu-vms (node-affinity, nodes pve,pve2, vm:115) and deleted
groups.cfg. Terraform cannot hold the rule (the Telmate provider has no rule
resource), so this role owns it. The decision is rendered with Ansible's own
Templar against the real `ha-manager rules config --output-format json` shape.

Run from the repo root:
    uv run --with pytest --with pyyaml --with jinja2 --with "ansible-core==2.16.3" pytest roles/pve/ha/tests
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest
import yaml

pytest.importorskip("ansible")
from ansible.parsing.dataloader import DataLoader  # noqa: E402
from ansible.template import Templar  # noqa: E402

ROLE = Path(__file__).resolve().parents[1]
TASKS = yaml.safe_load((ROLE / "tasks" / "main.yml").read_text())
DEFAULTS = yaml.safe_load((ROLE / "defaults" / "main.yml").read_text())

# Live output on pve, 2026-12-16 22:0xZ (digest trimmed).
LIVE = [{
    "affinity": "positive", "comment": "Generated from HA group 'gpu-vms'.",
    "enabled": 1, "nodes": "pve,pve2", "order": 1, "resources": "vm:115",
    "rule": "ha-group-gpu-vms", "state": "in use", "type": "node-affinity",
}]


def task(name: str) -> dict:
    matches = [t for t in TASKS if t.get("name") == name]
    assert len(matches) == 1, f"expected exactly one task named {name!r}"
    return matches[0]


def decide(rules: list[dict]) -> str:
    expr = task("Decide what the GPU node-affinity rule needs")["ansible.builtin.set_fact"]["ha_gpu_rule_action"]
    vars_ = dict(DEFAULTS, ha_rules={"stdout": json.dumps(rules)})
    return str(Templar(loader=DataLoader(), variables=vars_).template(expr)).strip()


def render(text: str) -> str:
    return str(Templar(loader=DataLoader(), variables=DEFAULTS).template(text)).split()


def test_the_live_migrated_rule_needs_nothing() -> None:
    assert decide(LIVE) == "ok"


def test_node_order_and_priorities_are_not_drift() -> None:
    assert decide([dict(LIVE[0], nodes="pve2:2,pve:1")]) == "ok"


def test_a_missing_rule_is_created() -> None:
    assert decide([]) == "add"
    assert decide([dict(LIVE[0], rule="something-else")]) == "add"


@pytest.mark.parametrize("change", [
    {"nodes": "pve2"},
    {"resources": "vm:115,vm:116"},
    {"enabled": 0},
    {"affinity": "negative"},
])
def test_drift_is_set_back(change: dict) -> None:
    assert decide([dict(LIVE[0], **change)]) == "set"


def test_a_rule_of_another_type_is_refused_not_rewritten() -> None:
    assert decide([dict(LIVE[0], type="resource-affinity")]) == "wrong-type"
    refuse = task("Refuse a rule of another type under the GPU rule's name")
    assert "ansible.builtin.fail" in refuse
    assert "ha_gpu_rule_action == 'wrong-type'" in refuse["when"]


def test_the_commands_carry_the_declared_rule() -> None:
    add = render(task("Create the GPU node-affinity rule")["ansible.builtin.command"]["cmd"])
    assert add[:5] == ["ha-manager", "rules", "add", "node-affinity", "ha-group-gpu-vms"]
    assert add[add.index("--resources") + 1] == "vm:115"
    assert sorted(add[add.index("--nodes") + 1].split(",")) == ["pve", "pve2"]
    fix = render(task("Bring the GPU node-affinity rule back to its declared state")["ansible.builtin.command"]["cmd"])
    assert fix[:5] == ["ha-manager", "rules", "set", "node-affinity", "ha-group-gpu-vms"]
    assert "--disable" in fix and fix[fix.index("--disable") + 1] == "0"


def test_the_rule_tasks_run_once_and_only_on_pve_9() -> None:
    read = task("Read the HA rules")
    assert "inventory_hostname == 'pve'" in read["when"]
    assert "'migrated to rules' in ha_groups.stderr" in read["when"]
    assert read.get("check_mode") is False and read.get("changed_when") is False
    for name in ("Create the GPU node-affinity rule",
                 "Bring the GPU node-affinity rule back to its declared state"):
        assert "ha_rules is not skipped" in task(name)["when"]
