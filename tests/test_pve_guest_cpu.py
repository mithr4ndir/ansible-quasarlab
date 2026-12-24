"""roles/pve/guest_cpu: every guest's CPU model is x86-64-v3 (2026-12-16).

Drives the role's own Jinja with the real cpu lines read from both hosts on
2026-12-16, through ansible-core's templar as production does.
"""
from __future__ import annotations

import json
from pathlib import Path

import pytest
import yaml
from ansible.parsing.dataloader import DataLoader
from ansible.template import Templar

REPO = Path(__file__).resolve().parents[1]
ROLE = REPO / "roles" / "pve" / "guest_cpu"
TASKS = yaml.safe_load((ROLE / "tasks" / "main.yml").read_text())
DEFAULTS = yaml.safe_load((ROLE / "defaults" / "main.yml").read_text())


def task(name: str) -> dict:
    hits = [t for t in TASKS if t["name"] == name]
    assert len(hits) == 1, name
    return hits[0]


# (vmid, node, name, cpu line as `pvesh get .../config` returns it; None = unset)
LIVE = [
    (100, "pve", "npm", "cputype=host"), (101, "pve", "windows-2022", None),
    (102, "pve", "debian-12-cloud-init-template", "host"), (104, "pve", "timescaleDB", "cputype=host"),
    (106, "pve2", "palworld", "x86-64-v2-AES"), (107, "pve", "musicbot", "x86-64-v2-AES"),
    (108, "pve", "ad", "kvm64"), (105, "pve2", "command-center1", "x86-64-v3"),
    (9000, "pve", "ubuntu-24-04-cloud-init-template", "cputype=host"),
]


def todo(live=LIVE, exceptions=None):
    results = []
    for vmid, node, name, cpu in live:
        cfg = {"name": name} | ({"cpu": cpu} if cpu is not None else {})
        results.append({"item": {"vmid": vmid, "node": node, "name": name}, "stdout": json.dumps(cfg)})
    variables = {**DEFAULTS, "pve_guest_cpu_configs": {"results": results},
                 "pve_guest_cpu_exceptions": exceptions if exceptions is not None else {}}
    expr = task("Work out which guests need the CPU model")["ansible.builtin.set_fact"]["pve_guest_cpu_todo"]
    return Templar(loader=DataLoader(), variables=variables).template(expr)


def test_the_model_is_x86_64_v3_and_enforced():
    assert DEFAULTS["pve_guest_cpu_type"] == "x86-64-v3"
    assert DEFAULTS["pve_guest_cpu_enforce"] is True
    assert DEFAULTS["pve_guest_cpu_exceptions"] == {}


def test_every_live_form_of_another_model_is_selected_and_v3_is_left_alone():
    got = {t["vmid"]: t["cpu"] for t in todo()}
    assert got == {100: "cputype=host", 101: "kvm64", 102: "host", 104: "cputype=host",
                   106: "x86-64-v2-AES", 107: "x86-64-v2-AES", 108: "kvm64", 9000: "cputype=host"}
    assert all(t["bare"] for t in todo())
    assert [t["node"] for t in todo() if t["vmid"] == 106] == ["pve2"]


def test_cputype_prefix_v3_counts_as_done():
    assert todo([(1, "pve", "a", "cputype=x86-64-v3")]) == []


def test_exceptions_are_left_alone_by_int_or_string_key():
    assert [t["vmid"] for t in todo(exceptions={108: "AD keeps kvm64"})].count(108) == 0
    assert [t["vmid"] for t in todo(exceptions={"108": "AD keeps kvm64"})].count(108) == 0


def test_a_cpu_line_with_flags_is_not_bare_and_the_assert_refuses_it():
    t = todo([(1, "pve", "a", "host,flags=+aes")])
    assert t == [{"vmid": 1, "node": "pve", "name": "a", "cpu": "host,flags=+aes", "bare": False}]
    that = task("Refuse to rewrite a CPU line that carries more than the model")["ansible.builtin.assert"]["that"]
    templar = Templar(loader=DataLoader(), variables={"pve_guest_cpu_todo": t})
    assert templar.template("{{ " + that + " }}") is False


def test_the_write_is_qm_set_on_the_guests_node_and_never_a_reboot():
    t = task("Set the CPU model (pending until each guest's next qm reboot)")
    assert t["ansible.builtin.command"]["argv"] == ["qm", "set", "{{ item.vmid }}", "--cpu", "{{ pve_guest_cpu_type }}"]
    assert t["delegate_to"] == "{{ item.node }}" and t["run_once"] is True
    # Commands only, not the comments and names that explain them.
    text = json.dumps([x.get("ansible.builtin.command") for x in TASKS])
    for forbidden in ("qm reboot", "qm stop", "qm shutdown", "qm start", "qm migrate"):
        assert forbidden not in text


@pytest.mark.parametrize("name", ["Read the cluster's guests", "Read each guest's configured CPU"])
def test_reads_run_in_check_mode_and_change_nothing(name):
    t = task(name)
    assert t["check_mode"] is False and t["changed_when"] is False


def test_the_hourly_proxmox_play_runs_the_role():
    play = yaml.safe_load((REPO / "playbooks" / "proxmox.yml").read_text())[0]
    assert play["hosts"] == "proxmox" and "pve/guest_cpu" in play["roles"]


def test_new_templates_are_built_with_the_same_model():
    script = (REPO / "scripts" / "build-cloud-template.sh").read_text()
    assert 'CPU="${CPU:-x86-64-v3}"' in script and '--cpu "$CPU"' in script and "--cpu host" not in script
