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

def test_flag_defaults_off():
    assert GROUP_ALL["tank_split_enabled"] is False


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
    assert D["tank_split_step"] == "plan"
    run = task("main.yml", "Run the requested step")
    assert evaluate(run["when"], base_vars()) is False
    assert evaluate(run["when"], base_vars(tank_split_step="pool")) is True


def test_unknown_step_is_refused():
    t = task("main.yml", "Refuse an unknown step")
    assert evaluate(t["ansible.builtin.assert"]["that"], base_vars(tank_split_step="attach")) is True
    assert evaluate(t["ansible.builtin.assert"]["that"], base_vars(tank_split_step="destroy")) is False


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


def test_nothing_destroys_or_deletes():
    for file, t in all_tasks():
        m = midclt_method(t) or ""
        assert not re.search(r"delete|destroy|export|wipe|detach", m), f"{file}: {t['name']} calls {m}"


# --- names agreed with expert-proxmox and k8s-core ----------------------------

def test_agreed_names():
    assert D["tank_split_pool"] == "flash"
    assert D["tank_split_target_name"] == "proxmox-flash"
    assert [d["name"] for d in D["tank_split_datasets"]] == ["flash/proxmox_plugin", "flash/isos", "flash/k8s"]
    assert D["tank_split_initiator_comment"] == PLUGIN_NAS["truenas_plugin_nas_initiator_comment"]
    assert D["tank_split_portal_ip"] == PLUGIN_NAS["truenas_plugin_nas_portal_ip"]


def test_datasets_keep_todays_tank_properties():
    by = {d["name"]: d["options"] for d in D["tank_split_datasets"]}
    # zfs get on tank/isos and tank/k8s, 2026-12-16
    assert by["flash/isos"] == {"recordsize": "16K", "acltype": "NFSV4", "aclmode": "PASSTHROUGH"}
    assert by["flash/k8s"] == {"recordsize": "16K", "acltype": "POSIX", "aclmode": "DISCARD"}
    assert "quota" in by["flash/proxmox_plugin"] and "refquota" not in by["flash/proxmox_plugin"]
    assert D["tank_split_root_properties"] == {"compression": "LZ4", "atime": "OFF"}


def test_snapshot_tasks_match_tanks_and_exports_match_todays():
    snaps = {s["dataset"]: (s["lifetime_value"], s["lifetime_unit"], s["schedule"]["hour"]) for s in D["tank_split_snapshot_tasks"]}
    assert snaps == {"flash/proxmox_plugin": (1, "WEEK", "*"), "flash/k8s": (1, "MONTH", "0")}
    shares = {s["path"]: s for s in D["tank_split_nfs_shares"]}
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


# --- remove_log: the refusal, replayed on today's state -----------------------

def remove_log_state(extents, shares, **over) -> dict:
    v = base_vars(ts_flash=FLASH_ONE_DISK, **over)
    v["ts_consumers"] = {"results": [{"stdout": __import__("json").dumps(extents)},
                                     {"stdout": __import__("json").dumps(shares)}]}
    facts = task("remove_log.yml", "Record what still uses tank for sync writes")["ansible.builtin.set_fact"]
    t = templar(v)
    for k, expr in facts.items():
        v[k] = t.template(expr)
    return v


def refuse_ok(v) -> bool:
    return evaluate(task("remove_log.yml", "Refuse while tank still serves VM disks or k8s, or the box is busy")
                    ["ansible.builtin.assert"]["that"], v)


def test_remove_log_is_refused_on_todays_nas():
    v = remove_log_state(EXTENTS_TODAY, SHARES_TODAY)
    assert len(v["ts_tank_extents"]) == 2 and v["ts_tank_shares"] == ["/mnt/tank/k8s"]
    assert refuse_ok(v) is False


def test_remove_log_is_refused_while_only_k8s_remains():
    v = remove_log_state([{"path": "zvol/flash/proxmox_plugin/vm-116-disk-0"}], SHARES_TODAY)
    assert v["ts_tank_extents"] == []
    assert refuse_ok(v) is False


def test_remove_log_passes_once_vms_and_k8s_have_left():
    shares = [s for s in SHARES_TODAY if s["path"] != "/mnt/tank/k8s"] + [{"path": "/mnt/flash/k8s", "enabled": True}]
    v = remove_log_state([{"path": "zvol/flash/proxmox_plugin/vm-116-disk-0"}], shares)
    assert refuse_ok(v) is True


@pytest.mark.parametrize("over", [{"ts_load1": 12.0}, {"ts_source": {**TANK, "scan": {"state": "SCANNING"}}},
                                  {"ts_flash": {}}])
def test_remove_log_is_refused_on_a_busy_or_unready_box(over):
    shares = [{"path": "/mnt/flash/k8s", "enabled": True}]
    v = remove_log_state([], shares)
    v.update(over)
    assert refuse_ok(v) is False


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
