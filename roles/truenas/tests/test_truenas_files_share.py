"""Backup share lockdown (tasks/files_share.yml).

The state expression and the payloads are rendered with Ansible's own Templar
from the real task file, against payloads shaped like the live middleware
answers of 2026-12-17 (share 8 open to everyone, everyone@ MODIFY, SMB share 1
enabled), and the ACL read-back observed on a scratch directory after
filesystem.setacl with these exact entries.
"""

import copy
import json
import pathlib

import pytest
import yaml
from ansible.parsing.dataloader import DataLoader
from ansible.playbook.conditional import Conditional
from ansible.template import Templar

ROLE = pathlib.Path(__file__).resolve().parents[1]
TASKS = yaml.safe_load((ROLE / "tasks" / "files_share.yml").read_text())
MAIN = yaml.safe_load((ROLE / "tasks" / "main.yml").read_text())
D = yaml.safe_load((ROLE / "defaults" / "main.yml").read_text())


def task(name):
    found = [t for t in TASKS if t.get("name") == name]
    assert len(found) == 1, name
    return found[0]


def render(expr, v):
    return Templar(loader=DataLoader(), variables=v).template(expr)


def evaluate(when, v):
    c = Conditional(loader=DataLoader())
    c.when = when if isinstance(when, list) else [when]
    return c.evaluate_conditional(Templar(loader=DataLoader(), variables=v), v)


# --- live shapes -------------------------------------------------------------

NFS_OPEN = {"id": 8, "path": "/mnt/tank/files", "networks": [], "hosts": [], "ro": False,
            "maproot_user": "", "maproot_group": "", "mapall_user": "", "mapall_group": "", "enabled": True}
SMB_ON = {"id": 1, "name": "files", "path": "/mnt/tank/files", "enabled": True}


def acl(entries, acltype="NFS4"):
    return {"acltype": acltype, "acl": [dict(e, who=None) for e in entries]}


ACL_OPEN = acl([
    {"tag": "owner@", "type": "ALLOW", "perms": {"BASIC": "FULL_CONTROL"}, "flags": {"BASIC": "INHERIT"}, "id": -1},
    {"tag": "group@", "type": "ALLOW", "perms": {"BASIC": "MODIFY"}, "flags": {"BASIC": "INHERIT"}, "id": -1},
    {"tag": "GROUP", "type": "ALLOW", "perms": {"BASIC": "MODIFY"}, "flags": {"BASIC": "INHERIT"}, "id": 545},
    {"tag": "GROUP", "type": "ALLOW", "perms": {"BASIC": "FULL_CONTROL"}, "flags": {"BASIC": "INHERIT"}, "id": 544},
    {"tag": "everyone@", "type": "ALLOW", "perms": {"BASIC": "MODIFY"}, "flags": {"BASIC": "INHERIT"}, "id": -1},
])
# Read back from a scratch dir on the NAS after setacl with the role's entries.
ACL_LOCKED = acl([
    {"tag": "owner@", "type": "ALLOW", "perms": {"BASIC": "FULL_CONTROL"}, "flags": {"BASIC": "INHERIT"}, "id": -1},
    {"tag": "GROUP", "type": "ALLOW", "perms": {"BASIC": "FULL_CONTROL"}, "flags": {"BASIC": "INHERIT"}, "id": 544},
    {"tag": "everyone@", "type": "ALLOW", "perms": {"BASIC": "TRAVERSE"}, "flags": {"BASIC": "NOINHERIT"}, "id": -1},
])
LOCKED_HOSTS = ["192.168.1.123", "192.168.1.90", "192.168.1.89", "192.168.1.91"]


def state(nfs=(NFS_OPEN,), smb=(SMB_ON,), root=ACL_OPEN, dump=ACL_OPEN):
    v = dict(D)
    v["truenas_files_share_raw"] = {"results": [
        {"stdout": json.dumps(list(nfs))}, {"stdout": json.dumps(list(smb))},
        {"stdout": json.dumps(root)}, {"stdout": json.dumps(dump)}]}
    expr = task("Work out what differs from the locked-down state")["ansible.builtin.set_fact"]["truenas_files_share_state"]
    return render(expr, v)


def locked_nfs(**over):
    return {**NFS_OPEN, "hosts": list(reversed(LOCKED_HOSTS)), **over}


# --- defaults ----------------------------------------------------------------

def test_only_the_writers_may_mount():
    assert D["truenas_files_share_lockdown_enabled"] is True
    assert sorted(D["truenas_files_share"]["nfs_hosts"]) == sorted(LOCKED_HOSTS)


def test_nothing_inherits_an_everyone_entry():
    tags = [e["tag"] for e in D["truenas_files_share_acl_inherited"]]
    assert "everyone@" not in tags and "group@" not in tags
    t = D["truenas_files_share_acl_traverse"]
    assert (t["tag"], t["perms"], t["flags"]) == ("everyone@", {"BASIC": "TRAVERSE"}, {"BASIC": "NOINHERIT"})


def test_main_includes_the_lockdown_behind_its_flag():
    inc = [t for t in MAIN if t.get("ansible.builtin.include_tasks") == "files_share.yml"]
    assert len(inc) == 1 and inc[0]["when"] == "truenas_files_share_lockdown_enabled | bool"


# --- state -------------------------------------------------------------------

def test_todays_open_share_needs_every_fix():
    s = state()
    assert s == {"nfs_count": 1, "nfs_id": 8, "nfs_ok": False, "smb_to_disable": [1], "acl_ok": False}


def test_locked_share_is_left_alone():
    s = state(nfs=[locked_nfs()], smb=[dict(SMB_ON, enabled=False)], root=ACL_LOCKED, dump=ACL_LOCKED)
    assert s == {"nfs_count": 1, "nfs_id": 8, "nfs_ok": True, "smb_to_disable": [], "acl_ok": True}


@pytest.mark.parametrize("over", [
    {"networks": ["192.168.1.0/24"]},
    {"ro": True},
    {"maproot_user": "root"},
    {"mapall_user": "nobody"},
    {"hosts": LOCKED_HOSTS[:3]},
    {"hosts": LOCKED_HOSTS + ["192.168.1.88"]},
])
def test_any_drift_on_the_export_is_corrected(over):
    assert state(nfs=[locked_nfs(**over)], root=ACL_LOCKED, dump=ACL_LOCKED)["nfs_ok"] is False


def test_one_directory_still_open_is_enough_to_reapply():
    assert state(root=ACL_LOCKED, dump=ACL_OPEN)["acl_ok"] is False
    assert state(root=ACL_OPEN, dump=ACL_LOCKED)["acl_ok"] is False
    posix = copy.deepcopy(ACL_LOCKED)
    posix["acltype"] = "POSIX1E"
    assert state(root=posix, dump=ACL_LOCKED)["acl_ok"] is False


def test_refuses_without_exactly_one_export():
    t = task("Refuse unless exactly one NFS export serves the backup share")
    for n, ok in ((0, False), (1, True), (2, False)):
        s = state(nfs=[NFS_OPEN] * n)
        assert render("{{ " + t["ansible.builtin.assert"]["that"] + " }}",
                      dict(truenas_files_share_state=s)) is ok


# --- writes ------------------------------------------------------------------

WRITES = [
    "Restrict the backup share's NFS export to its writers",
    "Disable SMB on the backup share",
    "Replace the ACL on the whole backup tree",
    "Let the root-squashed mounts traverse to their directories",
]


@pytest.mark.parametrize("name", WRITES)
def test_every_write_is_skipped_in_check_mode(name):
    t = task(name)
    v = dict(D, truenas_files_share_state=state(), ansible_check_mode=True, item=1)
    assert evaluate(t["when"], v) is False
    v["ansible_check_mode"] = False
    assert evaluate(t["when"], v) is True


@pytest.mark.parametrize("name", WRITES)
def test_no_write_when_already_locked(name):
    s = state(nfs=[locked_nfs()], smb=[dict(SMB_ON, enabled=False)], root=ACL_LOCKED, dump=ACL_LOCKED)
    t = task(name)
    v = dict(D, truenas_files_share_state=s, ansible_check_mode=False)
    if name == "Disable SMB on the backup share":
        assert render(t["loop"], v) == []
    else:
        assert evaluate(t["when"], v) is False


def test_nfs_payload_keeps_squash_and_drops_networks():
    t = task("Restrict the backup share's NFS export to its writers")
    v = dict(D, truenas_files_share_state=state())
    argv = t["ansible.builtin.command"]["argv"]
    assert argv[2] == "sharing.nfs.update" and render(argv[3], v) == "8"
    p = json.loads(render(argv[4], v))
    assert sorted(p["hosts"]) == sorted(LOCKED_HOSTS) and p["networks"] == [] and p["ro"] is False
    assert p["maproot_user"] == p["mapall_user"] == p["maproot_group"] == p["mapall_group"] == ""


def test_recursive_acl_has_no_everyone_and_dirs_get_traverse_back():
    v = dict(D, truenas_files_share_state=state())
    rec = task("Replace the ACL on the whole backup tree")["ansible.builtin.command"]["argv"]
    assert rec[2:4] == ["--job", "filesystem.setacl"]
    p = json.loads(render(rec[4], v))
    assert p["path"] == "/mnt/tank/files" and p["options"]["recursive"] is True
    assert all(e["tag"] != "everyone@" for e in p["dacl"])

    t = task("Let the root-squashed mounts traverse to their directories")
    paths = [render(i, v) for i in t["loop"]]
    assert paths == ["/mnt/tank/files", "/mnt/tank/files/postgresql"]
    p = json.loads(render(t["ansible.builtin.command"]["argv"][4], dict(v, item=paths[1])))
    assert p["options"]["recursive"] is False and p["path"] == "/mnt/tank/files/postgresql"
    # exactly what the state check compares against, so the next run is a no-op
    assert [{k: e[k] for k in ("tag", "id", "type", "perms", "flags")} for e in ACL_LOCKED["acl"]] == p["dacl"]
