"""Maintenance windows: moving guests off a Proxmox host before it reboots.

The pve2 window refused because k8cluster2 and k8cluster3 (two of three etcd
members) and command-center1 (which runs the window) all live on pve2. The
evacuation step moves every control-plane member beyond the first, and the
control node, to the other host, and back after the host passes its gates.

Two facts shape it, both in the fixture, read with pvesh on 2026-12-13:
  - pve is an Intel Xeon E5-2678 v3, pve2 an AMD Ryzen 9 5950X, and the VMs
    use cpu type host, so a live move between them is not safe.
  - command-center1's root disk and the k8cluster2/3 etcd disks are on storage
    local to pve2, so a move must carry them (--targetstorage).

No playbook is run. The planner is called directly on the fixture, and the
playbook's expressions go through Ansible's own templating.

Run from the repo root:
    uv run --with pytest --with pyyaml --with jinja2 --with "ansible-core==2.16.3" \\
        pytest -rs tests/test_maintenance_evacuation.py
"""

from __future__ import annotations

import copy
import importlib.util
import json
from pathlib import Path

import pytest
import yaml

REPO = Path(__file__).resolve().parents[1]
SCHEDULE = yaml.safe_load((REPO / "group_vars/all/maintenance_windows.yml").read_text())
PLAYBOOK = yaml.safe_load((REPO / "playbooks/maintenance-window.yml").read_text())
TASKS = REPO / "playbooks/tasks"
# Captured 2026-12-13, when guest disks were on truenas-iscsi. That storage
# was retired at the plugin swap's gate 8 (2026-12-15) and every such volume
# now lives on truenas-plugin, so the tests plan against the fixture with
# that one substitution: the capture as the lab is today.
FIXTURE_2026_12_13 = json.loads((REPO / "tests/fixtures/maintenance_evacuation_2026-12-13.json").read_text())


def _on_storage(fixture: dict, storage: str) -> dict:
    moved = copy.deepcopy(fixture)
    for conf in moved["configs"].values():
        for key, value in conf.items():
            if isinstance(value, str) and value.startswith("truenas-iscsi:"):
                conf[key] = storage + value[len("truenas-iscsi"):]
    return moved


FIXTURE = _on_storage(FIXTURE_2026_12_13, "truenas-plugin")

_spec = importlib.util.spec_from_file_location(
    "mw_evacuation", REPO / "playbooks/filter_plugins/mw_evacuation.py")
mw_evacuation = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(mw_evacuation)

SETTINGS = {k[len("maintenance_evacuate_"):]: v for k, v in SCHEDULE.items()
            if k.startswith("maintenance_evacuate_")}
INVENTORY = [r["name"] for r in FIXTURE["resources"] if r.get("type") == "qemu"]


def plan(host: str, fixture: dict | None = None, **overrides) -> dict:
    fixture = fixture or FIXTURE
    settings = {**SETTINGS, **overrides}
    return mw_evacuation.mw_evacuation_plan(
        fixture["resources"], fixture["configs"], fixture["node_models"], host, settings,
        SCHEDULE["maintenance_clusters"], SCHEDULE["maintenance_control_node"], INVENTORY,
        fixture["ha_resources"])


# The planner can still model a live cross-vendor move, which these tests use to
# exercise its memory, storage and delegation logic. The shipped settings
# forbid it (test_no_cpu_type_may_move_live_across_vendors): it is never safe.
HYPOTHETICAL_CROSS_VENDOR = {"cross_vendor_live": True, "cross_vendor_cpu_types": ["x86-64-v3"]}


def with_cpu(vmid: int, cpu: str) -> dict:
    fixture = copy.deepcopy(FIXTURE)
    fixture["configs"][str(vmid)]["cpu"] = cpu
    return fixture


def node(fixture: dict, name: str) -> dict:
    return next(r for r in fixture["resources"] if r.get("type") == "node" and r["node"] == name)


# --- the fixture is the cluster the brief describes ------------------------------

def test_the_fixture_has_the_facts_the_design_rests_on():
    assert "Intel" in FIXTURE["node_models"]["pve"]
    assert "AMD" in FIXTURE["node_models"]["pve2"]
    for vmid in ("105", "109", "111"):
        assert FIXTURE["configs"][vmid]["cpu"] == "host"
    assert FIXTURE["configs"]["105"]["scsi0"].startswith("nvme_1tb:")
    assert FIXTURE["configs"]["109"]["scsi1"].startswith("ssd_1:")
    assert FIXTURE["configs"]["111"]["scsi1"].startswith("ssd_2:")
    on_pve2 = {r["name"] for r in FIXTURE["resources"]
               if r.get("type") == "qemu" and r["node"] == "pve2" and r["status"] == "running"}
    assert {"command-center1", "k8cluster2", "k8cluster3"} <= on_pve2


# --- today's cluster ------------------------------------------------------------

def test_pve2_today_refuses_on_the_control_node_and_changes_nothing():
    result = plan("pve2")
    assert result["moves"] == [] and result["shed"] == []
    assert result["refuse"].startswith("command-center1 runs this playbook and would have to move live")
    assert "cpu type is host" in result["refuse"]
    assert "cross_vendor_live is false" in result["refuse"]
    assert result["refuse"].endswith("Nothing was changed.")
    # Everything stays, so the existing gates see the host exactly as before.
    assert result["staying"] == ["command-center1", "k8cluster2", "k8cluster3", "nginx2", "wazuh",
                                 "authentik", "pbs2"]


def test_pve_today_moves_nothing():
    result = plan("pve")
    assert result["refuse"] == ""
    assert result["target"] == "pve2"
    assert result["moves"] == [] and result["shed"] == []
    assert "k8cluster1" in result["staying"]  # the first member stays and goes down alone


def test_pve2_without_the_control_node_moves_k8cluster3_offline_with_its_etcd_disk():
    result = plan("pve2", control_node=False)
    assert result["refuse"] == ""
    assert result["moves"] == [{
        "name": "k8cluster3", "vmid": 111, "cluster": "k8s_control_plane", "mode": "offline",
        "why": "cpu host across AMD Ryzen 9 5950X 16-Core Processor and Intel(R) Xeon(R) CPU E5-2678 v3 @ 2.50GHz",
        "maxmem_gib": 16.0, "targetstorage": "ssd_2:SSD1", "return_targetstorage": "SSD1:ssd_2",
        "local_disk_gib": {"SSD1": 20.0},
    }]
    assert result["storage"] == {"SSD1": {"need_gib": 20.0, "free_gib": 897.8}}
    assert "k8cluster2" in result["staying"] and "command-center1" in result["staying"]
    assert result["shed"] == []  # 16 GiB fits in pve's 35.9 GiB with 8 to spare


def test_pve2_once_the_control_node_is_portable_and_opted_in():
    result = plan("pve2", fixture=with_cpu(105, "x86-64-v3"), **HYPOTHETICAL_CROSS_VENDOR)
    assert result["refuse"] == ""
    assert [(m["name"], m["mode"], m["targetstorage"], m["return_targetstorage"]) for m in result["moves"]] == [
        ("k8cluster3", "offline", "ssd_2:SSD1", "SSD1:ssd_2"),
        ("command-center1", "live", "nvme_1tb:SSD2", "SSD2:nvme_1tb"),
    ]
    # 32 GiB into 35.9 GiB free would leave 3.9 < 8, so llm1 is shut down.
    assert (result["target_free_gib"], result["need_gib"], result["reserve_gib"]) == (35.9, 32.0, 8.0)
    assert result["shed"] == [{"name": "llm1", "vmid": 121, "mem_gib": 45.2}]
    assert result["staying"] == ["k8cluster2", "nginx2", "wazuh", "authentik", "pbs2"]
    # command-center1's 250G root disk counts at full size on SSD2, the
    # cloud-init drive on shared truenas-plugin not at all.
    assert result["storage"] == {"SSD1": {"need_gib": 20.0, "free_gib": 897.8},
                                 "SSD2": {"need_gib": 250.0, "free_gib": 431.1}}


def test_a_portable_type_alone_is_not_enough_without_the_opt_in():
    result = plan("pve2", fixture=with_cpu(105, "x86-64-v3"), cross_vendor_cpu_types=["x86-64-v3"])
    assert "cross_vendor_live is false" in result["refuse"]
    assert "not in cross_vendor_cpu_types" not in result["refuse"]


def test_same_vendor_hosts_move_live():
    fixture = copy.deepcopy(FIXTURE)
    fixture["node_models"]["pve"] = fixture["node_models"]["pve2"]
    result = plan("pve2", fixture=fixture)
    assert [(m["name"], m["mode"], m["why"]) for m in result["moves"]] == [
        ("k8cluster3", "live", "same CPU vendor"), ("command-center1", "live", "same CPU vendor")]


# --- memory ---------------------------------------------------------------------

def test_no_sheddable_guest_means_refuse_with_the_numbers():
    result = plan("pve2", fixture=with_cpu(105, "x86-64-v3"), **HYPOTHETICAL_CROSS_VENDOR, sheddable=[])
    assert result["moves"] == [] and result["shed"] == []
    assert result["refuse"] == (
        "pve has 35.9 GiB free, the guests leaving pve2 need 32.0 GiB and 8 GiB must stay free. "
        "Shutting down no sheddable guest gives back 0.0 GiB, which is not enough. Nothing was changed.")


def test_only_as_many_guests_are_shed_as_needed():
    result = plan("pve2", fixture=with_cpu(105, "x86-64-v3"), **HYPOTHETICAL_CROSS_VENDOR,
                  sheddable=["llm1", "jellyfin"])
    assert [s["name"] for s in result["shed"]] == ["llm1"]


def test_shedding_that_still_falls_short_refuses():
    fixture = with_cpu(105, "x86-64-v3")
    llm = next(r for r in fixture["resources"] if r.get("name") == "llm1")
    llm["mem"] = 2 * 1024 ** 3
    result = plan("pve2", fixture=fixture, **HYPOTHETICAL_CROSS_VENDOR)
    assert result["moves"] == [] and result["shed"] == []
    assert "Shutting down llm1 gives back 2.0 GiB, which is not enough" in result["refuse"]


def test_enough_memory_sheds_nothing():
    fixture = with_cpu(105, "x86-64-v3")
    node(fixture, "pve")["mem"] = 40 * 1024 ** 3
    result = plan("pve2", fixture=fixture, **HYPOTHETICAL_CROSS_VENDOR)
    assert result["refuse"] == "" and result["shed"] == []


# --- refusals before anything changes -------------------------------------------

def storage_row(fixture: dict, node_name: str, store: str) -> dict:
    return next(r for r in fixture["resources"]
                if r.get("type") == "storage" and r["node"] == node_name and r["storage"] == store)


def test_too_little_room_on_the_target_storage_refuses_before_shedding():
    fixture = with_cpu(105, "x86-64-v3")
    row = storage_row(fixture, "pve", "SSD2")
    row["disk"] = row["maxdisk"] - 100 * 1024 ** 3
    result = plan("pve2", fixture=fixture, **HYPOTHETICAL_CROSS_VENDOR)
    assert result["refuse"] == ("SSD2 on pve has 100.0 GiB free and the disks moving onto it are 250.0 GiB. "
                                "Nothing was changed.")
    assert result["moves"] == [] and result["shed"] == []


def test_an_unavailable_target_storage_refuses():
    fixture = copy.deepcopy(FIXTURE)
    storage_row(fixture, "pve", "SSD1")["status"] = "unknown"
    result = plan("pve2", fixture=fixture, control_node=False)
    assert result["refuse"].startswith("Storage SSD1 is not available on pve")


def test_disk_sizes_parse_every_unit():
    assert mw_evacuation._size_gib("nvme_1tb:vm-105-disk-0,aio=io_uring,size=250G,ssd=1") == 250.0
    assert mw_evacuation._size_gib("x:y,size=54784M") == 53.5
    assert mw_evacuation._size_gib("x:y,size=4M") == 4 / 1024
    assert mw_evacuation._size_gib("x:y,size=1T") == 1024.0
    assert mw_evacuation._size_gib("x:y") == 0.0

def test_an_ha_resource_is_refused():
    fixture = copy.deepcopy(FIXTURE)
    fixture["ha_resources"].append({"sid": "vm:111"})
    result = plan("pve2", fixture=fixture, control_node=False)
    assert result["refuse"] == "k8cluster3 is an HA resource; move it with ha-manager, not this step. Nothing was changed."
    assert result["moves"] == []


def test_a_passed_through_device_is_refused():
    fixture = copy.deepcopy(FIXTURE)
    fixture["configs"]["111"]["hostpci0"] = "0000:0a:00,pcie=1"
    assert "passed-through PCI device" in plan("pve2", fixture=fixture, control_node=False)["refuse"]


def test_a_disk_on_an_unmapped_local_storage_is_refused():
    fixture = copy.deepcopy(FIXTURE)
    fixture["configs"]["111"]["scsi2"] = "local-lvm:vm-111-disk-9,size=8G"
    result = plan("pve2", fixture=fixture, control_node=False)
    assert "scsi2 is on local-lvm, which is neither shared nor in local_storage_map[pve2][pve]" in result["refuse"]


def test_two_local_storages_landing_on_one_are_refused():
    fixture = copy.deepcopy(FIXTURE)
    fixture["configs"]["111"]["scsi2"] = "ssd_1:vm-111-disk-9,size=8G"
    result = plan("pve2", fixture=fixture, control_node=False)
    assert "would both land on SSD1" in result["refuse"]


def test_a_second_node_offline_refuses():
    fixture = copy.deepcopy(FIXTURE)
    node(fixture, "pve")["status"] = "offline"
    assert "needs exactly one other online Proxmox node" in plan("pve2", fixture=fixture)["refuse"]


def test_disabled_means_nothing_moves_and_the_old_gates_decide():
    result = plan("pve2", enabled=False)
    assert result["refuse"] == "" and result["moves"] == []
    assert len(result["staying"]) == 7


def test_the_shipped_settings_are_the_ones_these_tests_assume():
    assert SETTINGS["enabled"] is True
    assert SETTINGS["clusters"] == ["k8s_control_plane"]
    assert SETTINGS["cross_vendor_live"] is False
    assert SETTINGS["sheddable"] == ["llm1"]
    assert SETTINGS["soak_seconds"] == 300
    assert SETTINGS["bwlimit_kib"] == 512000
    assert "host" not in SETTINGS["cross_vendor_cpu_types"]


def test_no_cpu_type_may_move_live_across_vendors():
    # 2026-12-16: every guest on x86-64-v3, five of six moved live from pve2
    # (AMD) to pve (Intel) panicked within 1 to 3 minutes (kvm_kick_cpu, the
    # boot-time VMMCALL/VMCALL patch). A common cpu model makes the migration
    # start, not survive, in both directions. Turning either setting back on
    # brings that back.
    assert SETTINGS["cross_vendor_cpu_types"] == []
    assert SETTINGS["cross_vendor_live"] is False


def test_with_the_shipped_settings_a_cross_vendor_move_is_never_live():
    result = plan("pve2", fixture=with_cpu(105, "x86-64-v3"))
    assert result["moves"] == [] or all(m["mode"] != "live" for m in result["moves"])
    assert "offline by hand" in result["refuse"]


# --- the playbook ---------------------------------------------------------------

ansible = pytest.importorskip("ansible")
from ansible.parsing.dataloader import DataLoader  # noqa: E402
from ansible.playbook.conditional import Conditional  # noqa: E402
from ansible.plugins.loader import filter_loader  # noqa: E402
from ansible.template import Templar  # noqa: E402

filter_loader.add_directory(str(REPO / "playbooks/filter_plugins"))


def template(expression, variables: dict):
    return Templar(loader=DataLoader(), variables=variables).template(expression)


def evaluate(condition: str, variables: dict) -> bool:
    loader = DataLoader()
    conditional = Conditional(loader=loader)
    conditional.when = [condition]
    return conditional.evaluate_conditional(Templar(loader=loader, variables=variables), variables)


def load(name: str) -> list[dict]:
    return yaml.safe_load((TASKS / name).read_text())


def task(tasks: list[dict], name: str) -> dict:
    return next(t for t in tasks if t["name"] == name)


def test_the_playbook_computes_the_plan_the_tests_check():
    # The set_fact in maintenance_evacuate_plan.yml, fed the registered results
    # the read tasks would give, through Ansible's templating and the real filter.
    fact = task(load("maintenance_evacuate_plan.yml"), "Plan the evacuation")
    running = [r for r in FIXTURE["resources"]
               if r.get("type") == "qemu" and r["node"] == "pve2" and r["status"] == "running"]
    variables = {
        **{f"maintenance_evacuate_{k}": v for k, v in SETTINGS.items()},
        "maintenance_clusters": SCHEDULE["maintenance_clusters"],
        "maintenance_control_node": SCHEDULE["maintenance_control_node"],
        "mw_hosts": ["pve2"], "groups": {"all": INVENTORY},
        "mw_evac_resources": {"stdout": json.dumps(FIXTURE["resources"])},
        "mw_evac_ha": {"stdout": json.dumps(FIXTURE["ha_resources"])},
        "mw_evac_node_status": {"results": [
            {"mw_evac_node": n, "stdout": json.dumps({"cpuinfo": {"model": m}})}
            for n, m in FIXTURE["node_models"].items()]},
        "mw_evac_configs": {"results": [
            {"mw_evac_vmid": r["vmid"], "stdout": json.dumps(FIXTURE["configs"][str(r["vmid"])])}
            for r in running]},
    }
    variables.update({k: template(v, variables) for k, v in fact.get("vars", {}).items()
                      if isinstance(v, str)})
    variables["settings"] = template(fact["vars"]["settings"], variables)
    result = template(fact["ansible.builtin.set_fact"]["mw_evac"], variables)
    assert result == plan("pve2")
    assert result["refuse"].startswith("command-center1 runs this playbook")


def test_the_plan_runs_before_the_existing_refuse_gates_and_the_silences():
    names = [t["name"] for t in PLAYBOOK[0]["tasks"]]
    assert names.index("Plan which guests leave the Proxmox host") < names.index(
        "Refuse while the host runs two members of one cluster") < names.index("Create the silences")
    assert task(PLAYBOOK[0]["tasks"], "Plan which guests leave the Proxmox host")["when"] == "mw.class == 'proxmox'"


def test_the_existing_gates_judge_only_the_guests_that_stay():
    narrow = task(load("maintenance_evacuate_plan.yml"), "Leave only the guests that stay on the host in mw_guests")
    stays = template(narrow["ansible.builtin.set_fact"]["mw_guests"], {
        "mw_guests": ["command-center1", "k8cluster2", "k8cluster3", "nginx2"],
        "mw_evac": {"moves": [{"name": "k8cluster3"}, {"name": "command-center1"}]}})
    assert stays == ["k8cluster2", "nginx2"]
    two = task(PLAYBOOK[0]["tasks"], "Refuse while the host runs two members of one cluster")
    control = task(PLAYBOOK[0]["tasks"], "Refuse while the Proxmox host runs the control node")
    members = SCHEDULE["maintenance_clusters"]["k8s_control_plane"]
    item = {"key": "k8s_control_plane", "value": members}
    assert evaluate(two["ansible.builtin.assert"]["that"], {"item": item, "mw_guests": stays})
    assert evaluate(control["ansible.builtin.assert"]["that"],
                    {"maintenance_control_node": "command-center1", "mw_guests": stays})
    # Without the move, the same gates still refuse, word for word as before.
    assert not evaluate(two["ansible.builtin.assert"]["that"],
                        {"item": item, "mw_guests": ["k8cluster2", "k8cluster3"]})


def test_moved_and_shed_guests_are_silenced_and_gated():
    record = task(PLAYBOOK[0]["tasks"], "Record what the window touches")
    affected = template(record["ansible.builtin.set_fact"]["mw_affected"], {
        "mw_hosts": ["pve2"], "mw_guests": ["k8cluster2"], "mw_evac_moved": ["k8cluster3", "command-center1"],
        "mw_evac_shed": ["llm1"]})
    assert affected == ["pve2", "k8cluster2", "k8cluster3", "command-center1", "llm1"]
    gates = task(PLAYBOOK[0]["tasks"], "Put each guest of the Proxmox host in the group for its gates")
    assert gates["loop"] == "{{ mw_guests + mw_evac_moved + mw_evac_shed }}"


def test_the_plays_run_in_the_order_the_design_needs():
    names = [p.get("name") for p in PLAYBOOK]
    order = [
        "Open the maintenance window",
        "Make room on the target, then move the control node",
        "Move the control-plane members off the Proxmox host, one at a time",
        "Patch and reboot a Proxmox host",
        "Bring the control-plane members back, one at a time",
        "Bring the control node back and start the guests shut down for room",
        "Gate the Kubernetes nodes that ran on the Proxmox host",
        "Close the maintenance window",
    ]
    assert [n for n in names if n in order] == order


def test_control_plane_moves_are_one_at_a_time():
    for name in ("Move the control-plane members off the Proxmox host, one at a time",
                 "Bring the control-plane members back, one at a time"):
        play = next(p for p in PLAYBOOK if p.get("name") == name)
        assert play["hosts"] == "mw_evacuate_k8s"
        assert play["serial"] == 1 and play["any_errors_fatal"] is True


def test_the_way_back_uses_the_return_storage_map():
    back = next(p for p in PLAYBOOK if p.get("name") == "Bring the control-plane members back, one at a time")
    v = back["tasks"][0]["vars"]
    assert v["mw_move_from"] == "{{ mw_evac.target }}" and v["mw_move_to"] == "{{ mw_evac.host }}"
    assert v["mw_move_storage"] == "{{ mw_move.return_targetstorage }}"
    ctl = next(p for p in PLAYBOOK if p.get("name") == "Bring the control node back and start the guests shut down for room")
    assert task(ctl["tasks"], "Move the control node back to its host")["vars"]["mw_mig_storage"] == (
        "{{ mw_control_move.return_targetstorage }}")
    # Shed guests start last, after the moved guests freed the memory.
    assert [t["name"] for t in ctl["tasks"]][-1] == "Start the guests that were shut down for room"


@pytest.mark.parametrize("mode,storage,bwlimit,expected", [
    ("live", "nvme_1tb:SSD2", 512000,
     ["qm", "migrate", "105", "pve", "--online", "--with-local-disks", "--targetstorage", "nvme_1tb:SSD2",
      "--bwlimit", "512000"]),
    ("offline", "ssd_2:SSD1", 512000,
     ["qm", "migrate", "111", "pve", "--with-local-disks", "--targetstorage", "ssd_2:SSD1", "--bwlimit", "512000"]),
    ("live", "", 0, ["qm", "migrate", "105", "pve", "--online"]),
])
def test_the_migrate_command(mode, storage, bwlimit, expected):
    migrate = task(load("maintenance_migrate.yml"), "Migrate to the other host: {{ mw_mig_name }}")
    vmid = 105 if expected[2] == "105" else 111
    argv = template(migrate["ansible.builtin.command"]["argv"],
                    {"mw_mig_vmid": vmid, "mw_mig_to": "pve", "mw_mig_mode": mode, "mw_mig_storage": storage,
                     "maintenance_evacuate_bwlimit_kib": bwlimit})
    assert argv == expected


def test_a_failed_location_read_retries_instead_of_crashing():
    check = task(load("maintenance_migrate.yml"), "Check that it runs on the other host: {{ mw_mig_name }}")
    variables = {"mw_mig_vmid": 111, "mw_mig_to": "pve", "mw_mig_where": {"rc": 255, "stdout": ""}}
    variables["here"] = template(check["vars"]["here"], variables)
    assert variables["here"] == {}
    assert not all(evaluate(c, variables) for c in check["until"])
    variables["mw_mig_where"] = {"rc": 0, "stdout": json.dumps([{"vmid": 111, "node": "pve", "status": "running"}])}
    variables["here"] = template(check["vars"]["here"], variables)
    assert all(evaluate(c, variables) for c in check["until"])


def test_the_migration_survives_the_control_node_losing_its_session():
    tasks = load("maintenance_migrate.yml")
    migrate = task(tasks, "Migrate to the other host: {{ mw_mig_name }}")
    assert migrate["async"] >= 3600 and migrate["poll"] == 0
    assert migrate["delegate_to"] == "{{ mw_mig_from }}"
    wait = task(tasks, "Wait for the migration: {{ mw_mig_name }}")
    assert "ansible.builtin.async_status" in wait and wait["delegate_to"] == "{{ mw_mig_from }}"
    assert wait["retries"] * wait["delay"] >= 3600


def test_the_soak_probes_every_ten_seconds_for_five_minutes_and_fails_on_one_miss():
    block = load("maintenance_move_k8s.yml")[0]["block"]
    soak = task(block, "Soak the Kubernetes API through the VIP")
    probes = template(soak["loop"], {"maintenance_evacuate_soak_seconds": 300})
    assert probes == list(range(30))
    assert soak["loop_control"]["pause"] == 10
    assert "--server=https://{{ vip_address }}:6443" in soak["ansible.builtin.command"]["argv"]
    assert "until" not in soak
    assert evaluate(soak["failed_when"], {"mw_move_soak": {"rc": 0, "stdout": "not ok"}})
    assert not evaluate(soak["failed_when"], {"mw_move_soak": {"rc": 0, "stdout": "ok"}})


def test_an_offline_move_drains_like_a_rolling_reboot():
    block = load("maintenance_move_k8s.yml")[0]["block"]
    names = [t["name"] for t in block]
    assert names.index("Cordon the node before an offline move") < names.index(
        "Stop the SQLite apps on this node") < names.index("Drain the node before an offline move") < names.index(
        "Move the VM") < names.index("Gate the cluster after the move") < names.index(
        "Uncordon the node after an offline move") < names.index("Soak the Kubernetes API through the VIP")
    for name in ("Cordon the node before an offline move", "Drain the node before an offline move",
                 "Uncordon the node after an offline move"):
        assert task(block, name)["when"] == "mw_move.mode == 'offline'"


def test_a_failed_move_says_where_the_vm_is_and_moves_nothing_back():
    rescue = load("maintenance_move_k8s.yml")[0]["rescue"]
    assert [t["name"] for t in rescue][-2:] == ["Read where the node's VM is after a failure",
                                                "Stop the run and say what state the node is in"]
    msg = template(rescue[-1]["ansible.builtin.fail"]["msg"], {
        "ansible_failed_task": {"name": "Wait for the migration of k8cluster3"}, "inventory_hostname": "k8cluster3",
        "mw_move": {"vmid": 111, "mode": "offline"}, "mw_move_from": "pve2", "mw_move_to": "pve",
        "mw_move_where": {"stdout": json.dumps([{"vmid": 111, "node": "pve2", "status": "stopped"}])},
        "mw_move_cordon": {"changed": True, "failed": False}})
    assert "Its VM is now stopped on pve2" in msg
    assert "The VM was not moved back" in msg
    assert "k8cluster3 IS LEFT CORDONED" in msg
    assert "SQLite" not in msg  # none were stopped


RESCUE = load("maintenance_move_k8s.yml")[0]["rescue"]


def rescue_message(**sqlite) -> str:
    return template(task(RESCUE, "Stop the run and say what state the node is in")["ansible.builtin.fail"]["msg"], {
        "ansible_failed_task": {"name": "Drain the node before an offline move"}, "inventory_hostname": "k8cluster3",
        "mw_move": {"vmid": 111, "mode": "offline"}, "mw_move_from": "pve2", "mw_move_to": "pve",
        "mw_move_where": {"stdout": "[]"}, "mw_move_cordon": {"changed": True, "failed": False},
        "k8s_sqlite_apps_namespace": "media", "k8s_sqlite_apps_argocd_project": "default",
        "k8s_sqlite_apps_pause_minutes": 60, **sqlite})


def test_rescue_scales_the_sqlite_apps_back_only_once_their_pods_were_gone():
    scale = task(RESCUE, "Bring the SQLite apps back after a failure")
    assert scale["when"] == "k8s_sqlite_quiesced | default(false) | bool"
    assert template(scale["loop"], {"k8s_sqlite_stopped": {"sonarr": 1, "radarr": 1}}) == [
        {"key": "radarr", "value": 1}, {"key": "sonarr", "value": 1}]
    window = task(RESCUE, "Remove the deny sync window after a failure")
    assert window["when"] == "k8s_sqlite_project.rc | default(1) == 0"


def test_rescue_message_when_the_apps_were_brought_back():
    # The drain failed after the SQLite stop confirmed the pods gone: the
    # message cm-automation found silent in the first version.
    msg = rescue_message(k8s_sqlite_stopped={"sonarr": 1}, k8s_sqlite_quiesced=True,
                         k8s_sqlite_rescue_window={"rc": 0})
    assert "SQLite apps sonarr were scaled to 0 for the drain" in msg
    assert "They were scaled back and the Argo CD window was removed" in msg


def test_rescue_message_when_bringing_them_back_failed():
    msg = rescue_message(k8s_sqlite_stopped={"sonarr": 1}, k8s_sqlite_quiesced=True,
                         k8s_sqlite_rescue_window={"rc": 1})
    assert "removing the Argo CD deny window on project default failed" in msg
    assert "expires by itself within 60 minutes" in msg


def test_rescue_message_when_the_pods_were_not_confirmed_gone():
    msg = rescue_message(k8s_sqlite_stopped={"sonarr": 1}, k8s_sqlite_quiesced=False)
    assert "LEFT AT 0" in msg and "never rollout restart" in msg
    assert "expires by itself within 60 minutes" in msg


def test_the_plan_only_reads_and_runs_in_check_mode():
    reads = [t for t in load("maintenance_evacuate_plan.yml") if "ansible.builtin.command" in t]
    assert len(reads) == 4
    for t in reads:
        assert t["ansible.builtin.command"].startswith("pvesh get "), t["name"]
        assert t["check_mode"] is False and t["changed_when"] is False, t["name"]


def test_the_plan_reads_the_running_config_not_the_pending_one():
    # A pending cpu change (applied without a reboot) must not count until the
    # VM has been cold booted onto it.
    read = task(load("maintenance_evacuate_plan.yml"), "Read the configs of the guests running on the host")
    assert "--current 1" in read["ansible.builtin.command"]


# --- windows that are not a Proxmox host (2026-12-15) ---------------------------
#
# The standalone window failed at "Shut down for an offline move: command-center1"
# with "Empty hostname produced from delegate_to". ansible-core templates
# delegate_to before it evaluates when (TaskExecutor._calculate_delegate_to runs
# ahead of the conditional), so a task that its when skips still fails when its
# delegate_to comes out empty. Outside a Proxmox window mw_evac is the empty plan,
# whose host and target are "". The localhost evacuation plays must end before
# any such task.

EVAC_PLAYS = ("Make room on the target, then move the control node",
              "Bring the control node back and start the guests shut down for room")


def empty_plan_vars() -> dict:
    start = task(PLAYBOOK[0]["tasks"], "Start with an empty evacuation plan")["ansible.builtin.set_fact"]
    return {**start, "maintenance_control_node": SCHEDULE["maintenance_control_node"], "ansible_check_mode": False}


def delegated_tasks(tasks: list[dict], inherited: dict | None = None):
    """(task, vars) for every task with delegate_to, following import_tasks with
    the vars set on the import, as Ansible passes them down."""
    for t in tasks:
        own = {**(inherited or {}), **t.get("vars", {})}
        if "delegate_to" in t:
            yield t, own
        imported = t.get("ansible.builtin.import_tasks")
        if imported:
            yield from delegated_tasks(yaml.safe_load((REPO / "playbooks" / imported).read_text()), own)


def resolve(value, variables: dict):
    """Template a value whose vars refer to each other, as Ansible's lazy vars do."""
    for _ in range(5):
        value = template(value, variables)
    return value


@pytest.mark.parametrize("name", EVAC_PLAYS)
def test_without_a_plan_a_skipped_task_would_still_fail_on_delegate_to(name):
    # The defect itself: with the empty plan, these delegate_to come out empty.
    play = next(p for p in PLAYBOOK if p.get("name") == name)
    base = empty_plan_vars()
    empty = []
    for t, own in delegated_tasks(play["tasks"]):
        if resolve(t["delegate_to"], {**base, **own}) == "":
            empty.append(t["name"])
    assert empty, "the guard below would be vacuous"


@pytest.mark.parametrize("name", EVAC_PLAYS)
def test_without_a_plan_the_play_ends_before_any_delegated_task(name):
    play = next(p for p in PLAYBOOK if p.get("name") == name)
    first = play["tasks"][0]
    assert first.get("ansible.builtin.meta") == "end_play", first["name"]
    assert "delegate_to" not in first and "loop" not in first

    def ends(variables: dict) -> bool:
        return all(evaluate(c, variables) for c in first["when"])

    base = empty_plan_vars()
    cc1 = SCHEDULE["maintenance_control_node"]
    assert ends(base)
    # A plan that only moves a control-plane member leaves the control node and
    # the shed list alone, so these plays have nothing to do either.
    assert ends({**base, "mw_evac_moved": ["k8cluster3"]})
    assert not ends({**base, "mw_evac_moved": ["k8cluster3", cc1]})
    assert not ends({**base, "mw_evac": {**base["mw_evac"], "shed": [{"name": "llm1", "vmid": 121}]}})


def test_with_the_control_node_moving_every_delegate_to_has_a_host():
    # The other side: when the play does not end, the plan always names both
    # hosts, so delegate_to is never empty on a real move.
    moving = plan("pve2", fixture=with_cpu(105, "x86-64-v3"), **HYPOTHETICAL_CROSS_VENDOR)
    assert moving["refuse"] == "" and moving["host"] == "pve2" and moving["target"] == "pve"
    for name in EVAC_PLAYS:
        play = next(p for p in PLAYBOOK if p.get("name") == name)
        for t, own in delegated_tasks(play["tasks"][1:]):
            scope = {**empty_plan_vars(), "mw_evac": moving,
                     "mw_evac_moved": [m["name"] for m in moving["moves"]], **own}
            assert resolve(t["delegate_to"], scope) in ("pve", "pve2"), t["name"]


# --- shared storage after the TrueNAS plugin swap (2026-12-15) ------------------

def test_the_fixture_has_no_disk_left_on_the_retired_storage():
    # Guards the substitution above: every truenas-iscsi volume moved.
    assert any(str(v).startswith("truenas-plugin:") for c in FIXTURE["configs"].values() for v in c.values())
    assert not any(str(v).startswith("truenas-iscsi:") for c in FIXTURE["configs"].values() for v in c.values())


def test_the_retired_storage_is_no_longer_listed_as_shared():
    # truenas-iscsi was removed from storage.cfg at gate 8 (2026-12-15). Listed,
    # a disk somehow still naming it would be planned as shared and left
    # behind on a host going down, instead of being copied or refused.
    assert "truenas-iscsi" not in SETTINGS["shared_storages"]
    assert SETTINGS["shared_storages"] == ["truenas-plugin", "truenas-flash", "NAS"]


@pytest.mark.parametrize("host", ["pve", "pve2"])
def test_disks_on_the_plugin_storage_count_as_shared(host):
    # The guests plan as they did on truenas-iscsi before the swap: nothing to
    # copy, no local storage needed.
    before = plan(host, fixture=FIXTURE_2026_12_13, shared_storages=["truenas-iscsi", "NAS"])
    assert plan(host) == before


def test_an_unlisted_storage_would_be_copied():
    # Guards the test above: without the entry the plan does change.
    shared = [s for s in SETTINGS["shared_storages"] if s != "truenas-plugin"]
    assert plan("pve2", shared_storages=shared) != plan("pve2")
