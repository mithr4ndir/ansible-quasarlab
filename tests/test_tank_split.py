"""tank-split, NAS side: roles/truenas_tank_split and playbooks/tank-split.yml.

Run with the pinned runner:
    uv run --with pytest --with pyyaml --with jinja2 --with "ansible-core==2.16.3" \
        pytest -rs tests/test_tank_split.py

The fixtures are the real middleware answers read from the NAS on 2026-12-16
(pool.query, disk.details, iscsi.extent.query, sharing.nfs.query), trimmed to
the fields the role reads. Conditions and templates are evaluated with
Ansible's own Conditional and Templar, the way a play evaluates them.
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest
import yaml

pytest.importorskip("ansible")
from ansible.parsing.dataloader import DataLoader  # noqa: E402
from ansible.playbook.conditional import Conditional  # noqa: E402
from ansible.template import Templar  # noqa: E402

REPO = Path(__file__).resolve().parents[1]
ROLE = REPO / "roles" / "truenas_tank_split"
TASKS = ROLE / "tasks"
D = yaml.safe_load((ROLE / "defaults" / "main.yml").read_text())
PLAYBOOK = REPO / "playbooks" / "tank-split.yml"
GROUP_ALL = yaml.safe_load((REPO / "group_vars" / "all" / "tank_split.yml").read_text())
PLUGIN_NAS = yaml.safe_load((REPO / "roles" / "truenas_plugin_nas" / "defaults" / "main.yml").read_text())

# --- live fixtures, 2026-12-16 -------------------------------------------------
TANK = {
    "id": 1, "name": "tank", "scan": {"state": "FINISHED"},
    "topology": {
        "data": [{"type": "MIRROR", "name": f"mirror-{i}", "guid": str(g)} for i, g in enumerate(
            [7039718806390245459, 12059798963173590316, 34228871503708375, 17700141053881635883])],
        "log": [{"type": "DISK", "path": "/dev/disk/by-partuuid/a1bfbe13-bfc0-4e7c-92e4-c28c963225e6",
                 "guid": "5263729465854314271", "disk": "nvme0n1"}],
    },
}
UNUSED_TODAY = [{"name": "nvme1n1", "serial": "23524A803293"}]
EXTENTS_TODAY = [{"path": "zvol/tank/proxmox_plugin/vm-116-disk-0"},
                 {"path": "zvol/tank/proxmox_plugin/pve-weight-proxmox-plugin-bf2400f1"}]
SHARES_TODAY = [
    {"path": "/mnt/tank/media", "enabled": True},
    {"path": "/mnt/tank/isos", "enabled": True},
    {"path": "/mnt/tank/k8s", "enabled": True},
    {"path": "/mnt/tank/terraform", "enabled": True},
    {"path": "/mnt/tank/files", "enabled": True},
]
FLASH_ONE_DISK = {"id": 2, "name": "flash", "topology": {"data": [{"type": "DISK", "guid": "111"}], "log": []}}
FLASH_MIRROR = {"id": 2, "name": "flash", "topology": {"data": [{"type": "MIRROR", "guid": "222"}], "log": []}}


def load(path: Path) -> list[dict]:
    return yaml.safe_load(path.read_text()) or []


def flatten(tasks: list[dict]) -> list[dict]:
    out = []
    for t in tasks:
        out.append(t)
        for key in ("block", "rescue", "always"):
            out.extend(flatten(t.get(key, [])))
    return out


def all_tasks() -> list[tuple[str, dict]]:
    return [(p.name, t) for p in sorted(TASKS.glob("*.yml")) for t in flatten(load(p))]


def task(file: str, name: str) -> dict:
    matches = [t for t in flatten(load(TASKS / file)) if t.get("name") == name]
    assert len(matches) == 1, f"expected one task named {name!r} in {file}"
    return matches[0]


def templar(variables: dict) -> Templar:
    return Templar(loader=DataLoader(), variables=variables)


def evaluate(condition, variables: dict) -> bool:
    loader = DataLoader()
    c = Conditional(loader=loader)
    c.when = condition if isinstance(condition, list) else [condition]
    return c.evaluate_conditional(Templar(loader=loader, variables=variables), variables)


def base_vars(**over) -> dict:
    v = dict(D)
    v.update(ansible_check_mode=False, ts_flash={}, ts_source=TANK, ts_unused=UNUSED_TODAY,
             ts_load1=1.2, ts_log_vdev=TANK["topology"]["log"][0])
    v.update(over)
    return v


def midclt_method(t: dict) -> str | None:
    argv = (t.get("ansible.builtin.command") or {}).get("argv") or []
    if argv[:2] != ["midclt", "call"]:
        return None
    rest = [a for a in argv[2:] if a != "--job"]
    return rest[0] if rest else None


WRITE = re.compile(r"\.(create|update|delete|remove|attach|detach|run_onetime)$|^pool\.(create|remove|attach)$")


# --- merging changes nothing ---------------------------------------------------

def test_flag_is_on_for_the_window():
    # Flipped by the window PR; the playbook guard below still covers "off".
    assert GROUP_ALL["tank_split_enabled"] is True


def test_playbook_ends_before_anything_while_the_flag_is_off():
    play = load(PLAYBOOK)[0]
    first = play["tasks"][0]
    assert first["ansible.builtin.meta"] == "end_play"
    assert evaluate(first["when"], {"tank_split_enabled": False}) is True
    assert evaluate(first["when"], {}) is True
    assert evaluate(first["when"], {"tank_split_enabled": True}) is False
    assert play["hosts"] == "nas"


def test_no_other_playbook_runs_the_role():
    for p in (REPO / "playbooks").glob("*.yml"):
        if p.name == "tank-split.yml":
            continue
        assert "truenas_tank_split" not in p.read_text(), p.name


def test_default_step_only_reads():
    assert D["truenas_tank_split_step"] == "plan"
    run = task("main.yml", "Run the requested step")
    assert evaluate(run["when"], base_vars()) is False
    assert evaluate(run["when"], base_vars(truenas_tank_split_step="pool")) is True


def test_unknown_step_is_refused():
    t = task("main.yml", "Refuse an unknown step")
    assert evaluate(t["ansible.builtin.assert"]["that"], base_vars(truenas_tank_split_step="attach")) is True
    assert evaluate(t["ansible.builtin.assert"]["that"], base_vars(truenas_tank_split_step="destroy")) is False


def test_every_middleware_write_is_skipped_in_check_mode_and_reads_run():
    writes = reads = 0
    for file, t in all_tasks():
        m = midclt_method(t)
        if m is None:
            continue
        if WRITE.search(m):
            writes += 1
            when = t.get("when", [])
            when = when if isinstance(when, list) else [when]
            assert "not ansible_check_mode" in when, f"{file}: {t['name']}"
        else:
            reads += 1
            assert t.get("check_mode") is False and t.get("changed_when") is False, f"{file}: {t['name']}"
    assert writes >= 10 and reads >= 8


RETIRE_DELETES = {"sharing.nfs.delete", "pool.snapshottask.delete", "pool.dataset.delete"}


def test_nothing_destroys_or_deletes_outside_the_retire_step():
    seen = set()
    for file, t in all_tasks():
        m = midclt_method(t) or ""
        if file == "retire_tank_k8s.yml" and m in RETIRE_DELETES:
            seen.add(m)
            continue
        assert not re.search(r"delete|destroy|export|wipe|detach", m), f"{file}: {t['name']} calls {m}"
    assert seen == RETIRE_DELETES


# --- names agreed with expert-proxmox and k8s-core ----------------------------

def test_agreed_names():
    assert D["truenas_tank_split_pool"] == "flash"
    assert D["truenas_tank_split_target_name"] == "proxmox-flash"
    assert [d["name"] for d in D["truenas_tank_split_datasets"]] == ["flash/proxmox_plugin", "flash/isos", "flash/k8s"]
    assert D["truenas_tank_split_initiator_comment"] == PLUGIN_NAS["truenas_plugin_nas_initiator_comment"]
    assert D["truenas_tank_split_portal_ip"] == PLUGIN_NAS["truenas_plugin_nas_portal_ip"]


def test_datasets_keep_todays_tank_properties():
    by = {d["name"]: d["options"] for d in D["truenas_tank_split_datasets"]}
    # zfs get on tank/isos and tank/k8s, 2026-12-16
    assert by["flash/isos"] == {"recordsize": "16K", "acltype": "NFSV4", "aclmode": "PASSTHROUGH"}
    assert by["flash/k8s"] == {"recordsize": "16K", "acltype": "POSIX", "aclmode": "DISCARD"}
    assert "quota" in by["flash/proxmox_plugin"] and "refquota" not in by["flash/proxmox_plugin"]
    assert D["truenas_tank_split_root_properties"] == {"compression": "LZ4", "atime": "OFF"}


def test_snapshot_tasks_match_tanks_and_exports_match_todays():
    snaps = {s["dataset"]: (s["lifetime_value"], s["lifetime_unit"], s["schedule"]["hour"]) for s in D["truenas_tank_split_snapshot_tasks"]}
    assert snaps == {"flash/proxmox_plugin": (2, "DAY", "*"), "flash/k8s": (1, "MONTH", "0")}
    shares = {s["path"]: s for s in D["truenas_tank_split_nfs_shares"]}
    assert shares["/mnt/flash/k8s"]["networks"] == ["192.168.1.0/24"]
    assert (shares["/mnt/flash/k8s"]["maproot_user"], shares["/mnt/flash/k8s"]["maproot_group"]) == ("media", "media")
    assert (shares["/mnt/flash/isos"]["maproot_user"], shares["/mnt/flash/isos"]["maproot_group"]) == ("root", "wheel")


def test_replication_is_local_nightly_and_lands_on_tank():
    t = task("objects.yml", "Create the nightly replication of the VM zvols to tank")
    v = base_vars(ts_repl={"results": [{"stdout": "[]"}, {"stdout": '[{"id": 9}]'}]})
    payload = __import__("json").loads(templar(v).template(t["ansible.builtin.command"]["argv"][3]))
    assert payload["transport"] == "LOCAL" and payload["direction"] == "PUSH"
    assert payload["target_dataset"].startswith("tank/replica/")
    assert payload["periodic_snapshot_tasks"] == [9]
    assert payload["schedule"]["hour"] == "3" and payload["allow_from_scratch"] is False


# --- pool step: only the expected disk -----------------------------------------

def test_pool_is_created_only_on_the_expected_free_nvme():
    t = task("pool.yml", "Assert the first NVMe is the expected, unused disk")
    that = t["ansible.builtin.assert"]["that"]
    assert evaluate(that, base_vars()) is True
    assert evaluate(that, base_vars(ts_unused=[{"name": "nvme1n1", "serial": "OTHER"}])) is False
    assert evaluate(that, base_vars(ts_unused=[])) is False


def test_pool_is_a_single_stripe_on_the_first_disk():
    t = task("pool.yml", "Create the flash pool on the first NVMe")
    payload = __import__("json").loads(templar(base_vars()).template(t["ansible.builtin.command"]["argv"][4]))
    assert payload["topology"] == {"data": [{"type": "STRIPE", "disks": ["nvme1n1"]}]}
    assert "--job" in t["ansible.builtin.command"]["argv"]


# --- remove_log: gated on measured sync activity, not on presence ----------
# Two kstat samples 120 s apart. Rates from 2026-12-16: tank/k8s about 7
# commits/s, the VM zvols about 7/s in total, media about 0.

def kstat(rows: dict) -> list[str]:
    return [f"{k} {v}" for k, v in rows.items()]


BEFORE = {"tank": 0, "tank/media": 8, "tank/k8s": 1564541,
          "tank/proxmox_plugin/vm-116-disk-0": 975841, "tank/proxmox_plugin/vm-107-disk-0": 64624,
          "tank/qdevice-disk": 7419, "tank/k8s-old": 50}


def remove_log_state(after: dict, **over) -> dict:
    v = base_vars(ts_flash=FLASH_ONE_DISK, **over)
    v["ts_zil_before"] = {"stdout_lines": kstat(BEFORE)}
    v["ts_zil_after"] = {"stdout_lines": kstat(after)}
    facts = task("remove_log.yml", "Sum the sync commits on the consumers during the sample")["ansible.builtin.set_fact"]
    v["ts_sync_commits"] = templar(v).template(facts["ts_sync_commits"])
    return v


def refuse_ok(v) -> bool:
    return evaluate(task("remove_log.yml", "Refuse while tank still takes sync writes, or the box is busy")
                    ["ansible.builtin.assert"]["that"], v)


def bump(**deltas) -> dict:
    after = dict(BEFORE)
    for k, d in deltas.items():
        after[k.replace("__", "/").replace("_DASH_", "-")] += d
    return after


def test_remove_log_is_refused_at_todays_rates():
    v = remove_log_state(bump(tank__k8s=840, tank__proxmox_plugin__vm_DASH_116_DASH_disk_DASH_0=700))
    assert int(v["ts_sync_commits"]) == 1540
    assert refuse_ok(v) is False


def test_idle_tank_copies_do_not_block_but_live_k8s_does():
    # VMs moved: their tank copies (unusedN zvols with extents) commit nothing.
    v = remove_log_state(bump(tank__k8s=840))
    assert int(v["ts_sync_commits"]) == 840
    assert refuse_ok(v) is False


def test_remove_log_passes_when_the_consumers_are_idle():
    # media and the qdevice VM keep writing; they are not consumers.
    v = remove_log_state(bump(tank__media=3, tank__qdevice_DASH_disk=40))
    assert int(v["ts_sync_commits"]) == 0
    assert refuse_ok(v) is True


@pytest.mark.parametrize("commits,ok", [(5, True), (12, True), (13, False)])
def test_the_threshold_has_a_case_either_side(commits, ok):
    v = remove_log_state(bump(tank__k8s=commits))
    assert refuse_ok(v) is ok


def test_prefix_match_stops_at_the_dataset_boundary():
    # tank/k8s-old is not tank/k8s
    v = remove_log_state(bump(tank__k8s_DASH_old=500))
    assert int(v["ts_sync_commits"]) == 0


def test_a_dataset_that_appears_between_samples_counts_nothing():
    after = dict(BEFORE)
    after["tank/proxmox_plugin/vm-999-disk-0"] = 123456
    assert int(remove_log_state(after)["ts_sync_commits"]) == 0


@pytest.mark.parametrize("over", [{"ts_load1": 12.0}, {"ts_source": {**TANK, "scan": {"state": "SCANNING"}}},
                                  {"ts_flash": {}}])
def test_remove_log_is_refused_on_a_busy_or_unready_box(over):
    v = remove_log_state(dict(BEFORE))
    v.update(over)
    assert refuse_ok(v) is False


def test_the_sample_reads_run_in_check_mode_and_change_nothing():
    for name in ("Count ZIL commits per tank dataset (first sample)", "Count ZIL commits per tank dataset (second sample)"):
        t = task("remove_log.yml", name)
        assert t["check_mode"] is False and t["changed_when"] is False
        assert "zil_commit_count" in t["ansible.builtin.shell"]["cmd"]
    w = task("remove_log.yml", "Wait one sample interval")
    assert w["delegate_to"] == "localhost" and D["truenas_tank_split_sync_sample_s"] >= 60


def test_remove_log_targets_the_log_vdev_guid():
    t = task("remove_log.yml", "Remove the log vdev from tank")
    argv = [templar(base_vars()).template(a) for a in t["ansible.builtin.command"]["argv"]]
    assert argv[3:5] == ["pool.remove", "1"]
    assert __import__("json").loads(argv[5]) == {"label": "5263729465854314271"}


# --- attach ---------------------------------------------------------------------

def attach_vars(**over) -> dict:
    v = base_vars(ts_flash=FLASH_ONE_DISK, ts_log_vdev={},
                  ts_unused=[{"name": "nvme0n1", "serial": "24160W805392"}])
    v.update(over)
    v["ts_flash_data"] = v["ts_flash"].get("topology", {}).get("data", [])
    return v


def attach_ok(v) -> bool:
    return evaluate(task("attach.yml", "Refuse unless flash is one disk, tank's log is gone and the disk is free")
                    ["ansible.builtin.assert"]["that"], v)


def test_attach_passes_after_the_log_is_gone():
    assert attach_ok(attach_vars()) is True


@pytest.mark.parametrize("over", [
    {"ts_log_vdev": TANK["topology"]["log"][0]},          # SLOG still in tank
    {"ts_unused": [{"name": "nvme0n1", "serial": "X"}]},  # wrong disk
    {"ts_unused": UNUSED_TODAY},                            # nvme0n1 not free (today)
])
def test_attach_is_refused(over):
    assert attach_ok(attach_vars(**over)) is False


def test_attach_is_a_no_op_once_flash_is_a_mirror():
    t = task("attach.yml", "Attach the second NVMe to flash")
    assert evaluate(t["when"], attach_vars(ts_flash=FLASH_MIRROR)) is False
    assert evaluate(t["when"], attach_vars()) is True


# --- objects --check before the pool exists (seen on the live NAS, 2026-12-16) -

def test_objects_check_mode_does_not_fail_before_flash_exists():
    t = task("objects.yml", "Assert flash exists before anything is created on it")
    # the reproduction: check mode, flash absent. Before the fix the assert ran and failed.
    assert evaluate(t["when"], base_vars(ansible_check_mode=True)) is False
    # a real run still refuses without flash
    assert evaluate(t["when"], base_vars(ansible_check_mode=False)) is True
    assert evaluate(t["ansible.builtin.assert"]["that"], base_vars(ansible_check_mode=False)) is False


def test_objects_check_report_lists_what_a_real_run_creates():
    t = task("objects.yml", "Report what --check would create")
    assert evaluate(t["when"], base_vars(ansible_check_mode=True)) is True
    assert evaluate(t["when"], base_vars(ansible_check_mode=False)) is False
    v = base_vars(
        ansible_check_mode=True,
        ts_datasets={"stdout": "[]"},
        ts_target={"stdout": "[]"}, ts_portal_id=4, ts_initiator_id=5,
        ts_snaptasks={"stdout": "[]"}, ts_replica_parent={"stdout": "[]"},
        ts_repl={"results": [{"stdout": "[]"}, {"stdout": "[]"}]},
        ts_shares={"stdout": '[{"path": "/mnt/tank/isos"}, {"path": "/mnt/tank/k8s"}]'},
        ts_snaptask_updates=[],
        ts_repl_update={},
    )
    lines = [templar(v).template(m) for m in t["ansible.builtin.debug"]["msg"]]
    assert lines[0] == "flash pool: absent (the pool step creates it first)"
    assert "flash/proxmox_plugin" in lines[1] and "flash/k8s" in lines[1]
    assert lines[2] == "target proxmox-flash: to create on portal 4, initiator group 5"
    assert "/mnt/flash/isos" in lines[6] and "/mnt/flash/k8s" in lines[6]
    for line in lines:
        print(line)


# --- seed_k8s: one-time copy, only onto an empty flash/k8s -------------------

def seed_ok(**over) -> bool:
    v = base_vars(ts_seed_dataset={"id": "flash/k8s", "used": {"parsed": 98304}}, ts_seed_snapshots=0)
    v.update(over)
    return evaluate(task("seed_k8s.yml", "Refuse unless flash/k8s exists and is still empty")
                    ["ansible.builtin.assert"]["that"], v)


def test_seed_runs_on_the_empty_dataset_objects_created():
    assert seed_ok() is True


@pytest.mark.parametrize("over", [
    {"ts_seed_dataset": {}},                                                 # objects not run
    {"ts_seed_snapshots": 32},                                               # already seeded
    {"ts_seed_dataset": {"id": "flash/k8s", "used": {"parsed": 14 * 2**30}}},  # in use
])
def test_seed_refuses_to_replace_anything(over):
    assert seed_ok(**over) is False


def test_seed_threshold_has_a_case_either_side():
    lim = D["truenas_tank_split_seed_max_used"]
    assert seed_ok(ts_seed_dataset={"id": "flash/k8s", "used": {"parsed": lim - 1}}) is True
    assert seed_ok(ts_seed_dataset={"id": "flash/k8s", "used": {"parsed": lim}}) is False


def test_seed_payload_is_a_local_full_copy_with_tanks_snapshots():
    t = task("seed_k8s.yml", "Seed flash/k8s from tank/k8s")
    argv = t["ansible.builtin.command"]["argv"]
    assert argv[2:4] == ["--job", "replication.run_onetime"]
    p = __import__("json").loads(templar(base_vars()).template(argv[4]))
    assert (p["source_datasets"], p["target_dataset"]) == (["tank/k8s"], "flash/k8s")
    assert p["transport"] == "LOCAL" and p["properties"] is True and p["exclude_mountpoint_property"] is True
    assert p["also_include_naming_schema"] == ["auto-%Y-%m-%d_%H-%M"]
    assert p["readonly"] == "IGNORE" and p["retention_policy"] == "NONE"
    assert "not ansible_check_mode" in t["when"]


def test_seed_is_a_known_step_between_objects_and_remove_log():
    steps = D["truenas_tank_split_steps"]
    assert steps.index("objects") < steps.index("seed_k8s") < steps.index("remove_log")
    assert (TASKS / "seed_k8s.yml").exists()


# --- snapshot task 4 must snapshot unchanged templates (window STEP 6 gap) ----
# The PVE template disks (base-102, base-9000..9002) never change after the
# @__base__ snapshot. With allow_empty false the hourly task skips them, so no
# auto-* snapshot exists and the replication to tank never carries them
# (seen 2026-12-17: 38 of 45 zvols on tank/replica, 4 of the 7 missing were these).

LIVE_TASKS = (
    '[{"id": 4, "dataset": "flash/proxmox_plugin", "allow_empty": false, "lifetime_value": 2, "lifetime_unit": "DAY"},'
    ' {"id": 5, "dataset": "flash/k8s", "allow_empty": true, "lifetime_value": 1, "lifetime_unit": "MONTH"}]'
)


def test_vm_snapshot_task_takes_empty_snapshots():
    snaps = {s["dataset"]: s for s in D["truenas_tank_split_snapshot_tasks"]}
    assert snaps["flash/proxmox_plugin"]["allow_empty"] is True
    assert snaps["flash/k8s"]["allow_empty"] is True


def updates(stdout: str) -> list:
    t = task("objects.yml", "Work out which existing snapshot tasks need changing")
    return templar(base_vars(ts_snaptasks={"stdout": stdout})).template(t["ansible.builtin.set_fact"]["ts_snaptask_updates"])


def test_existing_task_with_the_wrong_allow_empty_is_updated():
    t = task("objects.yml", "Update the existing snapshot tasks that differ")
    assert t["loop"] == "{{ ts_snaptask_updates }}"
    v = base_vars()
    items = updates(LIVE_TASKS)
    # only task 4 differs today; task 5 already matches and is left alone
    assert [(i["id"], i["payload"]["allow_empty"]) for i in items] == [(4, True)]
    argv = t["ansible.builtin.command"]["argv"]
    assert argv[2] == "pool.snapshottask.update"
    assert templar({**v, "item": items[0]}).template(argv[3]) == "4"
    assert __import__("json").loads(templar({**v, "item": items[0]}).template(argv[4])) == {
        "allow_empty": True, "lifetime_value": 2, "lifetime_unit": "DAY"}
    assert "not ansible_check_mode" in t["when"]


def test_matching_tasks_are_not_updated():
    fixed = LIVE_TASKS.replace('"allow_empty": false', '"allow_empty": true')
    assert updates(fixed) == []
    assert updates("[]") == []
    # a task on a dataset the role does not own is never touched
    assert updates('[{"id": 3, "dataset": "tank/proxmox_plugin", "allow_empty": false}]') == []


def test_existing_task_with_the_old_week_is_shortened():
    live = LIVE_TASKS.replace('"allow_empty": false', '"allow_empty": true').replace(
        '"lifetime_value": 2, "lifetime_unit": "DAY"', '"lifetime_value": 1, "lifetime_unit": "WEEK"')
    assert [(i["id"], i["payload"]["lifetime_value"], i["payload"]["lifetime_unit"]) for i in updates(live)] == [
        (4, 2, "DAY")]


# --- replica retention outlasts the source (space review 2026-12-17) ----------

LIVE_REPL = '[{"id": 1, "retention_policy": "CUSTOM", "lifetime_value": 2, "lifetime_unit": "WEEK"}]'


def repl_update(stdout: str):
    t = task("objects.yml", "Work out whether the existing replication needs its retention changed")
    v = base_vars(ts_repl={"results": [{"stdout": stdout}, {"stdout": "[]"}]})
    return templar(v).template(t["ansible.builtin.set_fact"]["ts_repl_update"])


def test_replica_keeps_the_same_week_as_the_source():
    r = D["truenas_tank_split_replication"]
    src = {s["dataset"]: s for s in D["truenas_tank_split_snapshot_tasks"]}[r["source"]]
    assert (r["lifetime_value"], r["lifetime_unit"]) == (3, "DAY")
    # Longer than the source, so a missed night still leaves a common snapshot.
    assert src["lifetime_unit"] == "DAY" and r["lifetime_value"] > src["lifetime_value"]


def test_live_two_week_replication_is_updated_to_one_week():
    u = repl_update(LIVE_REPL)
    assert u == {"id": 1, "payload": {"retention_policy": "CUSTOM", "lifetime_value": 3, "lifetime_unit": "DAY"}}
    t = task("objects.yml", "Set the retention on the existing replication")
    argv = t["ansible.builtin.command"]["argv"]
    v = base_vars(ts_repl_update=u)
    assert argv[2] == "replication.update"
    assert templar(v).template(argv[3]) == "1"
    assert __import__("json").loads(templar(v).template(argv[4])) == u["payload"]
    assert evaluate(t["when"], {**v, "ansible_check_mode": False}) is True
    assert evaluate(t["when"], {**v, "ansible_check_mode": True}) is False


def test_matching_or_absent_replication_is_left_alone():
    assert repl_update(LIVE_REPL.replace('"lifetime_value": 2, "lifetime_unit": "WEEK"',
                                         '"lifetime_value": 3, "lifetime_unit": "DAY"')) == {}
    assert repl_update("[]") == {}
    t = task("objects.yml", "Set the retention on the existing replication")
    assert evaluate(t["when"], base_vars(ts_repl_update={}, ansible_check_mode=False)) is False


def test_a_unit_or_policy_difference_is_also_reconciled():
    assert repl_update(LIVE_REPL.replace('"lifetime_value": 2, "lifetime_unit": "WEEK"',
                                         '"lifetime_value": 1, "lifetime_unit": "MONTH"'))["id"] == 1
    assert repl_update(LIVE_REPL.replace('"CUSTOM"', '"SOURCE"').replace('"lifetime_value": 2, "lifetime_unit": "WEEK"',
                                         '"lifetime_value": 3, "lifetime_unit": "DAY"'))["id"] == 1


# --- retire_tank_k8s: destroys tank/k8s and nothing else ----------------------

def retire_vars(**over):
    v = base_vars(
        ts_retire_dataset={"id": "tank/k8s", "used": {"value": "51.9G", "parsed": 55779405824}},
        ts_retire_flash={"id": "flash/k8s", "used": {"value": "49.2G", "parsed": 52828000000}},
        ts_retire_shares=[{"id": 6, "path": "/mnt/tank/k8s"}],
        ts_retire_snaptasks=[{"id": 2, "dataset": "tank/k8s"}],
        ts_retire_replications=[], ts_retire_clone_list=[],
    )
    v.update(over)
    return v


def retire_ok(**over) -> bool:
    t = task("retire_tank_k8s.yml", "Refuse unless the replacement holds data and nothing depends on tank/k8s")
    return evaluate(t["ansible.builtin.assert"]["that"], retire_vars(**over))


def test_retire_targets_only_tank_k8s():
    r = D["truenas_tank_split_retire"]
    assert (r["dataset"], r["export"], r["replaced_by"]) == ("tank/k8s", "/mnt/tank/k8s", "flash/k8s")
    t = task("retire_tank_k8s.yml", "Destroy tank/k8s with all its snapshots")
    argv = t["ansible.builtin.command"]["argv"]
    assert argv[2:4] == ["pool.dataset.delete", "{{ truenas_tank_split_retire.dataset }}"]
    assert templar(base_vars()).template(argv[3]) == "tank/k8s"
    assert __import__("json").loads(argv[4]) == {"recursive": True}


def test_retire_reads_select_by_exact_path_and_dataset():
    t = task("retire_tank_k8s.yml", "Read tank/k8s, flash/k8s, and what points at tank/k8s")
    filters = templar(base_vars()).template([i["filter"] for i in t["loop"]])
    assert [["path", "=", "/mnt/tank/k8s"]] in filters
    assert [["dataset", "=", "tank/k8s"]] in filters
    # exact match only: /mnt/tank/k8s-other or tank/k8s-old must never be picked
    assert all(c[1] == "=" for f in filters for c in f)


def test_retire_runs_when_flash_holds_the_data_and_nothing_depends():
    assert retire_ok() is True


@pytest.mark.parametrize("over", [
    {"ts_retire_flash": {}},
    {"ts_retire_flash": {"id": "flash/k8s", "used": {"value": "96K", "parsed": 98304}}},
    {"ts_retire_replications": [{"id": 7}]},
    {"ts_retire_clone_list": ["tank/k8s-clone"]},
])
def test_retire_refuses(over):
    assert retire_ok(**over) is False


def test_retire_min_used_has_a_case_either_side():
    lim = D["truenas_tank_split_retire"]["replaced_by_min_used"]
    assert retire_ok(ts_retire_flash={"id": "flash/k8s", "used": {"value": "", "parsed": lim}}) is True
    assert retire_ok(ts_retire_flash={"id": "flash/k8s", "used": {"value": "", "parsed": lim - 1}}) is False


def test_retire_replication_filter_catches_source_and_target():
    t = task("retire_tank_k8s.yml", "Record what the retire step found")
    expr = t["ansible.builtin.set_fact"]["ts_retire_replications"]
    repls = [
        {"id": 1, "source_datasets": ["flash/proxmox_plugin"], "target_dataset": "tank/replica/proxmox_plugin"},
        {"id": 2, "source_datasets": ["tank/k8s"], "target_dataset": "x/y"},
        {"id": 3, "source_datasets": ["a"], "target_dataset": "tank/k8s"},
    ]
    stdout = __import__("json").dumps(repls)
    v = base_vars(ts_retire_reads={"results": [{"stdout": "[]"}] * 4 + [{"stdout": stdout}]})
    assert sorted(r["id"] for r in templar(v).template(expr)) == [2, 3]
    v = base_vars(ts_retire_reads={"results": [{"stdout": "[]"}] * 4 + [{"stdout": __import__("json").dumps(repls[:1])}]})
    assert templar(v).template(expr) == []


def test_retire_writes_are_skipped_in_check_mode():
    for name in ("Delete the NFS share on the tank/k8s mountpoint",
                 "Delete the tank/k8s periodic snapshot task",
                 "Destroy tank/k8s with all its snapshots"):
        when = task("retire_tank_k8s.yml", name)["when"]
        when = when if isinstance(when, list) else [when]
        assert "not ansible_check_mode" in when, name


def test_retire_is_the_last_step():
    assert D["truenas_tank_split_steps"][-1] == "retire_tank_k8s"
