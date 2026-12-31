"""TrueNAS storage plugin swap: roles/pve/truenas_plugin, roles/truenas_plugin_nas,
playbooks/truenas-plugin-swap.yml and its wrapper.

Run with the pinned runner:
    uv run --with pytest --with pyyaml --with jinja2 --with "ansible-core==2.16.3" \
        pytest -rs tests/test_truenas_plugin_swap.py

The HA and quorum fixtures are the real `ha-manager status` and `pvecm status`
output from pve2 on 2026-12-14. The conditions are evaluated with Ansible's own
Conditional and Templar, the way a play evaluates them.
"""

from __future__ import annotations

import re
import shutil
import subprocess
from pathlib import Path

import jinja2
import pytest
import yaml

pytest.importorskip("ansible")
from ansible.parsing.dataloader import DataLoader  # noqa: E402
from ansible.playbook.conditional import Conditional  # noqa: E402
from ansible.template import Templar  # noqa: E402

REPO = Path(__file__).resolve().parents[1]
PVE_ROLE = REPO / "roles" / "pve" / "truenas_plugin"
NAS_ROLE = REPO / "roles" / "truenas_plugin_nas"
PVE = yaml.safe_load((PVE_ROLE / "defaults" / "main.yml").read_text())
NAS = yaml.safe_load((NAS_ROLE / "defaults" / "main.yml").read_text())
# The storage the plugin swap created, first in pve_truenas_plugin_storages.
TNP = PVE["pve_truenas_plugin_storages"][0]
# tank-split's second storage (docs/upgrades/tank-split.md), as its own PR
# declares it. Names agreed with expert-truenas on 2026-12-16.
FLASH = {"id": "truenas-flash", "dataset": "flash/proxmox_plugin",
         "target_iqn": "iqn.2005-10.org.freenas.ctl:proxmox-flash"}
BOTH = [TNP, FLASH]
# The plugin swap's moves went from the old storage to the plugin storage.
SWAP_MOVE = {"pve_truenas_plugin_move_source": "truenas-iscsi",
             "pve_truenas_plugin_move_target": "truenas-plugin"}
PLAYBOOK = REPO / "playbooks" / "truenas-plugin-swap.yml"
WRAPPER = REPO / "scripts" / "run-truenas-plugin-swap.sh"


def load(path: Path) -> list[dict]:
    return yaml.safe_load(path.read_text()) or []


def flatten(tasks: list[dict]) -> list[dict]:
    out = []
    for t in tasks:
        out.append(t)
        for key in ("block", "rescue", "always"):
            out.extend(flatten(t.get(key, [])))
    return out


def tasks_of(path: Path) -> list[dict]:
    return flatten(load(path))


def task(path: Path, name: str) -> dict:
    matches = [t for t in tasks_of(path) if t.get("name") == name]
    assert len(matches) == 1, f"expected one task named {name!r} in {path.name}"
    return matches[0]


def evaluate(condition, variables: dict) -> bool:
    loader = DataLoader()
    conditional = Conditional(loader=loader)
    conditional.when = condition if isinstance(condition, list) else [condition]
    return conditional.evaluate_conditional(Templar(loader=loader, variables=variables), variables)


def template(expr: str, variables: dict):
    return Templar(loader=DataLoader(), variables=variables).template(expr)


# --- Nothing installs on merge ----------------------------------------------

def test_disabled_and_not_installing_by_default():
    assert PVE["pve_truenas_plugin_enabled"] is False
    assert PVE["pve_truenas_plugin_install"] is False


# Gate 1 enabled pve2; gate 4 enables pve and widens the storage to both.
@pytest.mark.parametrize("host", ["pve", "pve2"])
def test_both_nodes_enable_the_plugin_after_gate_4(host: str):
    host_vars = yaml.safe_load((REPO / "host_vars" / host / "vars.yml").read_text()) or {}
    assert host_vars.get("pve_truenas_plugin_enabled", False) is True
    assert "pve_truenas_plugin_install" not in host_vars
    assert "pve_truenas_plugin_storage_nodes" not in host_vars


def test_storage_serves_both_nodes_with_pve2_first():
    group = yaml.safe_load((REPO / "group_vars" / "proxmox" / "vars.yml").read_text())
    assert group["pve_truenas_plugin_storage_nodes"] == ["pve2", "pve"]


def test_hourly_proxmox_run_includes_the_role_but_never_installs():
    plays = load(REPO / "playbooks" / "proxmox.yml")
    first = plays[0]
    assert "pve/truenas_plugin" in first["roles"]
    assert first["roles"].index("pve/freenas_iscsi") < first["roles"].index("pve/truenas_plugin")
    assert "pve_truenas_plugin_install" not in (first.get("vars") or {})


def test_only_the_swap_playbook_sets_install():
    hits = [p.name for p in (REPO / "playbooks").glob("*.yml")
            if "pve_truenas_plugin_install: true" in p.read_text()]
    assert hits == ["truenas-plugin-swap.yml"]


def test_install_is_gated_on_the_install_flag():
    include = task(PVE_ROLE / "tasks" / "main.yml", "Install the plugin (operator-run swap playbook only)")
    assert not evaluate(include["when"], {"pve_truenas_plugin_install": False})
    assert evaluate(include["when"], {"pve_truenas_plugin_install": True})


# --- The pin -------------------------------------------------------------------

def test_version_is_the_reviewed_stable_release():
    assert PVE["pve_truenas_plugin_version"] == "2.1.24"
    assert not re.search(r"alpha|beta|rc", PVE["pve_truenas_plugin_version"])


@pytest.mark.skipif(shutil.which("gpg") is None, reason="gpg is not installed")
def test_vendored_signing_key_has_the_pinned_fingerprint(tmp_path: Path):
    out = subprocess.run(
        ["gpg", "--homedir", str(tmp_path), "--show-keys", "--with-colons",
         str(PVE_ROLE / "files" / "truenas-proxmox-plugin.gpg")],
        capture_output=True, text=True, check=True, timeout=30,
    ).stdout
    fprs = [line.split(":")[9] for line in out.splitlines() if line.startswith("fpr:")]
    assert fprs[0] == PVE["pve_truenas_plugin_key_fingerprint"]


def test_installed_version_drift_fails_instead_of_reinstalling():
    t = task(PVE_ROLE / "tasks" / "main.yml", "Assert the installed plugin is the pinned version")
    good = {"ansible_facts": {"packages": {"truenas-proxmox-plugin": [{"version": "2.1.24"}]}},
            "pve_truenas_plugin_package": "truenas-proxmox-plugin",
            "pve_truenas_plugin_version": "2.1.24"}
    assert evaluate(t["ansible.builtin.assert"]["that"], good)
    moved = {**good, "ansible_facts": {"packages": {"truenas-proxmox-plugin": [{"version": "2.1.25"}]}}}
    assert not evaluate(t["ansible.builtin.assert"]["that"], moved)


# --- Install: daemon restarts under our control ----------------------------------

def test_postinst_restarts_are_suppressed_and_done_in_order():
    tasks = load(PVE_ROLE / "tasks" / "install.yml")
    names = [t["name"] for t in tasks]
    apt = task(PVE_ROLE / "tasks" / "install.yml", "Install the pinned plugin without the postinst daemon restarts")
    assert apt["environment"]["TRUENAS_PLUGIN_NO_RESTART"] == "1"
    before = names.index("Check cluster and HA before installing")
    lrm = names.index("Restart the local HA resource manager")
    crm = names.index("Restart the HA cluster resource manager")
    after = names.index("Check cluster and HA after the restarts")
    assert before < names.index(apt["name"]) < lrm < crm < after


# Real output, pve2, 2026-12-14.
HA_OK = """quorum OK
master pve (active, Mon Dec 14 17:22:03 2026)
lrm pve (idle, Mon Dec 14 17:22:08 2026)
lrm pve2 (active, Mon Dec 14 17:22:02 2026)
service vm:115 (pve2, started)
"""
QUORUM_OK = """Quorate:          Yes
Total votes:      3
Flags:            Quorate Qdevice
"""


def ha_vars(ha: str, quorum: str, host: str = "pve2") -> dict:
    return {"pve_truenas_plugin_ha": {"stdout": ha},
            "pve_truenas_plugin_quorum": {"stdout": quorum},
            "inventory_hostname": host}


HA_ASSERT = task(PVE_ROLE / "tasks" / "ha_check.yml",
                 "Assert quorum and a clean HA state ({{ ha_check_when }})")["ansible.builtin.assert"]["that"]


@pytest.mark.parametrize("host", ["pve", "pve2"])
def test_ha_check_passes_on_the_real_healthy_cluster(host: str):
    assert evaluate(HA_ASSERT, ha_vars(HA_OK, QUORUM_OK, host))


@pytest.mark.parametrize(("ha", "quorum"), [
    (HA_OK.replace("vm:115 (pve2, started)", "vm:115 (pve2, fence)"), QUORUM_OK),
    (HA_OK.replace("started", "error"), QUORUM_OK),
    (HA_OK.replace("started", "migrate"), QUORUM_OK),
    (HA_OK.replace("lrm pve2 (active", "lrm pve2 (old timestamp - dead?"), QUORUM_OK),
    (HA_OK.replace("quorum OK", "quorum NOT OK"), QUORUM_OK),
    (HA_OK, QUORUM_OK.replace("Total votes:      3", "Total votes:      2")),  # QDevice gone
    (HA_OK, QUORUM_OK.replace("Yes", "No")),
])
def test_ha_check_stops_on_an_unhealthy_cluster(ha: str, quorum: str):
    assert not evaluate(HA_ASSERT, ha_vars(ha, quorum))


# --- Storage entry -------------------------------------------------------------

def test_dataset_is_a_sibling_of_the_old_pool_not_a_child():
    old = "tank/proxmox_zfs_vms"
    new = TNP["dataset"]
    assert new != old and not new.startswith(old + "/")
    assert NAS["truenas_plugin_nas_dataset"] == new


def test_target_iqn_is_what_the_nas_role_creates():
    # Global basename read from the NAS (iscsi.global.config) on 2026-12-14.
    assert TNP["target_iqn"] == "iqn.2005-10.org.freenas.ctl:" + NAS["truenas_plugin_nas_target_name"]
    assert TNP["id"] == "truenas-plugin"


def test_role_default_is_still_the_staging_node_only():
    # The widening lives in group_vars/proxmox, so a new cluster starts narrow.
    assert PVE["pve_truenas_plugin_storage_nodes"] == ["pve2"]


NEEDS_SET = task(PVE_ROLE / "tasks" / "storage_entry.yml",
                 "Decide whether the mutable parameters drifted")["ansible.builtin.set_fact"]["pve_truenas_plugin_needs_set"]
LIVE_OK = {"nodes": "pve2", "content": "images", "shared": 1, "tn_api_username": "proxmox_plugin",
           "tn_use_multipath": 0, "tn_sparse": 1}


def needs_set(live: dict, nodes: list[str]) -> bool:
    out = template(NEEDS_SET, {**PVE, "pve_truenas_plugin_live": live, "pve_truenas_plugin_storage_nodes": nodes})
    return str(out).strip() == "True"


def test_storage_matching_the_intent_is_left_alone():
    assert not needs_set(LIVE_OK, ["pve2"])
    assert not needs_set({**LIVE_OK, "nodes": "pve2,pve"}, ["pve", "pve2"])


@pytest.mark.parametrize(("live", "nodes"), [
    (LIVE_OK, ["pve", "pve2"]),                      # the widen step
    ({**LIVE_OK, "tn_use_multipath": 1}, ["pve2"]),  # plugin default is multipath on
    ({**LIVE_OK, "shared": 0}, ["pve2"]),            # shared 0 breaks live migration
    ({**LIVE_OK, "content": "images,rootdir"}, ["pve2"]),
])
def test_storage_drift_is_reconciled(live: dict, nodes: list[str]):
    assert needs_set(live, nodes)


def test_the_key_never_reaches_the_recorded_live_entry():
    t = task(PVE_ROLE / "tasks" / "storage_entry.yml", "Record the live storage entry, without the key")
    raw = '{"storage": "truenas-plugin", "tn_api_key": "SECRETVALUE", "nodes": "pve2"}'
    out = template(t["ansible.builtin.set_fact"]["pve_truenas_plugin_live"],
                   {"pve_truenas_plugin_live_raw": {"stdout": raw}})
    assert "tn_api_key" not in out and "SECRETVALUE" not in str(out)


# --- Secrets -----------------------------------------------------------------

# Facts outlive a loop item. In a check run on a storage that does not exist yet
# the read fails, the record task is skipped, and pve_truenas_plugin_live still
# holds the PREVIOUS storage's entry (#381, truenas-flash on 2026-12-17).
@pytest.mark.parametrize("name", [
    "Record the live storage entry, without the key",
    "Assert the fixed parameters match the intent",
    "Decide whether the mutable parameters drifted",
    "Reconcile nodes, content and the other mutable parameters",
])
def test_a_storage_that_was_not_read_never_uses_the_previous_ones_entry(name: str):
    when = task(PVE_ROLE / "tasks" / "storage_entry.yml", name)["when"]
    conditions = when if isinstance(when, list) else [when]
    stale = {"pve_truenas_plugin_live": LIVE_OK, "pve_truenas_plugin_needs_set": True}

    def runs(rc: int) -> bool:
        return all(evaluate(c, {**stale, "pve_truenas_plugin_live_raw": {"rc": rc}}) for c in conditions)

    assert not runs(2)
    assert runs(0)


def all_role_tasks() -> list[tuple[str, dict]]:
    out = []
    for path in sorted(list((PVE_ROLE / "tasks").glob("*.yml")) + list((NAS_ROLE / "tasks").glob("*.yml"))):
        out.extend((path.name, t) for t in tasks_of(path))
    return out


SECRET_MARKERS = ("pve_truenas_plugin_api_key }}", "truenas_plugin_api_key_new", "tnp_key_created",
                  "tnp_key_readback", "op_write_token_file")


def test_every_task_that_touches_the_key_is_no_log():
    touched = [(f, t) for f, t in all_role_tasks()
               if "block" not in t and any(m in yaml.safe_dump(t) for m in SECRET_MARKERS)]
    assert len(touched) >= 6
    for f, t in touched:
        if t["name"].startswith("Delete the unstored key") or t["name"] == "Stop after a failed key store":
            continue  # carry only the key's id, never the key
        assert t.get("no_log") is True, f"{f}: {t['name']}"


def test_the_key_goes_to_1password_on_stdin_not_argv():
    t = task(NAS_ROLE / "tasks" / "main.yml", "Store the key in 1Password with the write token")
    argv = " ".join(t["ansible.builtin.command"]["argv"])
    assert "api_key_new" not in argv
    assert "truenas_plugin_api_key_new" in t["ansible.builtin.command"]["stdin"]
    assert t["delegate_to"] == "localhost" and t["become"] is False


def test_1password_holds_exactly_the_created_key_by_hash():
    t = task(NAS_ROLE / "tasks" / "main.yml", "Assert 1Password holds exactly the created key")
    that = t["ansible.builtin.assert"]["that"]
    assert evaluate(that, {"tnp_key_readback": {"stdout": "4-abc\n"},
                           "hostvars": {"localhost": {"truenas_plugin_api_key_new": "4-abc"}}})
    assert not evaluate(that, {"tnp_key_readback": {"stdout": "4-abd"},
                               "hostvars": {"localhost": {"truenas_plugin_api_key_new": "4-abc"}}})


def test_a_failed_store_deletes_the_new_key():
    block = next(t for t in load(NAS_ROLE / "tasks" / "main.yml")
                 if t.get("name") == "Create, store and verify the plugin API key")
    assert any("api_key.delete" in yaml.safe_dump(t) for t in block["rescue"])
    assert evaluate(block["when"], {"tnp_key": {"stdout": "[]"}, "ansible_check_mode": False})
    assert not evaluate(block["when"], {"tnp_key": {"stdout": '[{"id": 5}]'}, "ansible_check_mode": False})
    assert not evaluate(block["when"], {"tnp_key": {"stdout": "[]"}, "ansible_check_mode": True})


def test_no_secret_values_in_the_new_files():
    files = [*PVE_ROLE.rglob("*.yml"), *PVE_ROLE.rglob("*.j2"), *NAS_ROLE.rglob("*.yml"), PLAYBOOK, WRAPPER]
    for f in files:
        text = f.read_text()
        assert not re.search(r"\b\d+-[A-Za-z0-9]{40,}\b", text), f  # TrueNAS key shape
        assert "op read" not in text, f


# --- NAS role: least privilege, reads vs writes ----------------------------------

def test_role_set_is_upstreams_iscsi_minimum():
    assert sorted(NAS["truenas_plugin_nas_roles"]) == sorted([
        "POOL_READ", "DATASET_WRITE", "DATASET_DELETE", "SNAPSHOT_WRITE", "SNAPSHOT_DELETE",
        "SERVICE_READ", "SHARING_ISCSI_GLOBAL_READ", "SHARING_ISCSI_TARGET_READ",
        "SHARING_ISCSI_EXTENT_WRITE", "SHARING_ISCSI_TARGETEXTENT_WRITE",
    ])
    assert not any("ADMIN" in r for r in NAS["truenas_plugin_nas_roles"])


WRITE_METHODS = (".create", ".update", ".delete")


def midclt_method(t: dict) -> str | None:
    cmd = t.get("ansible.builtin.command")
    if not cmd:
        return None
    argv = cmd["argv"] if isinstance(cmd, dict) and "argv" in cmd else str(cmd).split()
    return argv[2] if len(argv) > 2 and argv[0] == "midclt" else None


def test_nas_reads_run_in_check_mode_and_writes_do_not():
    seen_write = False
    for t in tasks_of(NAS_ROLE / "tasks" / "main.yml"):
        method = midclt_method(t)
        if method is None:
            continue
        if method.endswith(WRITE_METHODS):
            seen_write = True
            assert t.get("check_mode") is not False, t["name"]
            assert t.get("changed_when") is True, t["name"]
        else:
            assert t.get("check_mode") is False and t.get("changed_when") is False, t["name"]
    assert seen_write


def test_the_old_shared_target_is_never_written():
    lines = (NAS_ROLE / "tasks" / "main.yml").read_text().splitlines()
    text = "\n".join(line for line in lines if not line.lstrip().startswith("#"))
    assert "proxmox-cluster" not in text
    assert "iscsi.target.delete" not in text and "iscsi.extent" not in text


def test_portal_is_picked_by_listen_address():
    t = task(NAS_ROLE / "tasks" / "main.yml", "Pick the storage VLAN portal")
    # Real iscsi.portal.query output, 2026-12-14.
    portals = '[{"id": 4, "listen": [{"ip": "10.10.12.2", "port": 3260}], "tag": 1, "comment": ""}]'
    out = template(t["ansible.builtin.set_fact"]["tnp_portal_id"],
                   {**NAS, "tnp_portals": {"stdout": portals}})
    assert str(out).strip() == "4"


# --- Host config ---------------------------------------------------------------

# In check mode the create task is skipped by the command module, which still
# registers stdout as "" (not undefined), so a plain default('{}') never fires
# and from_json fails. Found by the gate 0 check run on 2026-12-15.
@pytest.mark.parametrize(
    "existing, created, expected",
    [
        ({"id": 4, "initiators": []}, {"skipped": True}, 4),
        ({}, {"changed": False, "skipped": True, "stdout": "", "msg": "Command would have run if not in check mode"}, 0),
        ({}, {"skipped": True}, 0),
        ({}, {"changed": True, "stdout": '{"id": 7, "initiators": []}'}, 7),
    ],
)
def test_initiator_id_survives_check_mode(existing, created, expected):
    t = task(NAS_ROLE / "tasks" / "main.yml", "Record the initiator group id")
    expr = t["ansible.builtin.set_fact"]["tnp_initiator_id"]
    got = template(expr, {"tnp_initiator": existing, "tnp_initiator_created": created})
    assert int(got) == expected


def lvm_filter(storages: list[dict]) -> list[str]:
    return template(PVE["pve_truenas_plugin_lvm_global_filter"], {**PVE, "pve_truenas_plugin_storages": storages})


def render(name: str, storages: list[dict] | None = None) -> str:
    env = jinja2.Environment(loader=jinja2.FileSystemLoader(PVE_ROLE / "templates"), undefined=jinja2.StrictUndefined)
    return env.get_template(name).render(**{**PVE, "pve_truenas_plugin_lvm_global_filter": lvm_filter(storages or [TNP])})


def test_the_generated_lvm_filter_is_byte_for_byte_the_old_one():
    # Before tank-split the filter was a literal list. The generated one must
    # render the same lvmlocal.conf, or the hourly run rewrites it on both hosts.
    assert lvm_filter([TNP]) == [
        "r|/dev/zd.*|", "r|/dev/rbd.*|",
        "r|/dev/disk/by-path/ip-10\\.10\\.12\\.2:3260-iscsi-iqn\\.2005-10\\.org\\.freenas\\.ctl:proxmox-plugin-lun-.*|"]


def test_a_second_storage_gets_its_own_lvm_reject():
    f = lvm_filter(BOTH)
    assert len(f) == 4 and f[:3] == lvm_filter([TNP])
    rx = re.compile(f[3][2:-1])
    assert rx.search("/dev/disk/by-path/ip-10.10.12.2:3260-iscsi-iqn.2005-10.org.freenas.ctl:proxmox-flash-lun-0")
    assert not rx.search("/dev/disk/by-path/ip-10.10.12.2:3260-iscsi-iqn.2005-10.org.freenas.ctl:proxmox-plugin-lun-0")
    assert '"r|/dev/disk/by-path/ip-10\\.10\\.12\\.2:3260-iscsi-iqn\\.2005-10\\.org\\.freenas\\.ctl:proxmox-flash-lun-.*|"' in render("lvmlocal.conf.j2", BOTH)


def test_lvm_filter_keeps_pves_rejects_and_adds_the_plugin_luns():
    out = render("lvmlocal.conf.j2")
    assert '"r|/dev/zd.*|"' in out and '"r|/dev/rbd.*|"' in out
    pattern = lvm_filter([TNP])[2][2:-1]
    rx = re.compile(pattern)
    assert rx.search("/dev/disk/by-path/ip-10.10.12.2:3260-iscsi-iqn.2005-10.org.freenas.ctl:proxmox-plugin-lun-3")
    # Local disks and the old target's name must stay visible to LVM.
    assert not rx.search("/dev/disk/by-path/pci-0000:00:17.0-ata-1")
    assert not rx.search("/dev/disk/by-path/ip-10.10.12.2:3260-iscsi-iqn.2005-10.org.freenas.ctl:proxmox-cluster-lun-0")


def test_multipath_leaves_single_path_truenas_luns_alone():
    out = render("multipath.conf.j2")
    assert "find_multipaths strict" in out
    assert 'vendor "TrueNAS"' in out
    assert PVE["pve_truenas_plugin_use_multipath"] is False


# --- Playbook and wrapper -------------------------------------------------------

def test_install_play_is_serial_and_silenced():
    plays = load(PLAYBOOK)
    install = next(p for p in plays if "hosts" in p.get("tags", []))
    assert install["serial"] == 1
    assert install["vars"]["pve_truenas_plugin_install"] is True
    names = [t["name"] for t in install["pre_tasks"]]
    assert names[0] == "Skip nodes where the plugin is not enabled yet"
    assert "Silence this node for the daemon restarts" in names
    assert install["post_tasks"][0]["name"] == "Expire this node's silences"
    silence = next(t for t in install["pre_tasks"] if t["name"] == "Silence this node for the daemon restarts")
    assert "alertmanager_url" in silence["ansible.builtin.uri"]["url"]


@pytest.mark.parametrize("flag", ["-i", "--inventory=x", "-ifoo", "--inventory-file"])
def test_wrapper_refuses_another_inventory(flag: str, tmp_path: Path):
    result = subprocess.run(
        ["bash", str(WRAPPER), flag, "x"], capture_output=True, text=True, timeout=10,
        env={"PATH": "/usr/bin:/bin", "HOME": str(tmp_path), "ANSIBLE_AUTOMATION_REPO_DIR": str(tmp_path)},
    )
    assert result.returncode == 2
    assert "not allowed" in result.stderr


def test_wrapper_uses_the_static_inventory_and_one_cached_secret():
    text = WRAPPER.read_text()
    assert 'INVENTORY="inventory.static.ini"' in text
    assert 'PLAYBOOK="truenas-plugin-swap.yml"' in text
    block = text.split("load_cached_secrets <<'SECRETS'")[1].split("SECRETS")[0].strip().splitlines()
    assert block == ["TRUENAS_PLUGIN_API_KEY    truenas_plugin_api_key    "
                     "op://Infrastructure/truenas-proxmox-plugin API key/credential"]
    assert PVE["pve_truenas_plugin_api_key_env"] == "TRUENAS_PLUGIN_API_KEY"


def test_wrapper_parses_and_is_executable_in_git():
    subprocess.run(["bash", "-n", str(WRAPPER)], check=True)
    mode = subprocess.run(["git", "-C", str(REPO), "ls-files", "-s", str(WRAPPER)],
                          capture_output=True, text=True, check=True).stdout.split()[:1]
    assert mode in (["100755"], []), mode  # [] before the file is committed


# --- Disk moves ------------------------------------------------------------------

MOVE = PVE_ROLE / "tasks" / "move.yml"
GUEST = PVE_ROLE / "tasks" / "move_guest.yml"
BATCH_RULES = task(MOVE, "Assert the batch obeys the move rules")["ansible.builtin.assert"]["that"]
# Shape of `pvesh get /cluster/resources --type vm`, placement as of 2026-12-14.
RESOURCES = [
    {"vmid": 106, "name": "palworld", "node": "pve2", "status": "stopped", "template": 0},
    {"vmid": 113, "name": "nginx2", "node": "pve2", "status": "running", "template": 0},
    {"vmid": 112, "name": "nginx1", "node": "pve", "status": "running", "template": 0},
    {"vmid": 109, "name": "k8cluster2", "node": "pve2", "status": "running", "template": 0},
    {"vmid": 111, "name": "k8cluster3", "node": "pve2", "status": "running", "template": 0},
    {"vmid": 116, "name": "wazuh", "node": "pve2", "status": "running", "template": 0},
    {"vmid": 102, "name": "debian-12-cloud-init-template", "node": "pve", "status": "stopped", "template": 1},
]


def batch_ok(batch: list[int], nodes: list[str], storages: list[dict] = BOTH, moves: dict | None = None) -> bool:
    moves = moves or {}
    index = template(task(MOVE, "Index the batch")["ansible.builtin.set_fact"]["tnp_batch"],
                     {"tnp_resources": {"stdout": __import__("json").dumps(RESOURCES)},
                      "pve_truenas_plugin_move_batch": batch})
    return evaluate(BATCH_RULES, {**PVE, "tnp_batch": index, "pve_truenas_plugin_move_batch": batch,
                                  "pve_truenas_plugin_storage_nodes": nodes,
                                  "pve_truenas_plugin_storages": storages, **moves})


@pytest.mark.parametrize(("batch", "nodes"), [
    ([106], ["pve2"]),                 # the first real guest
    ([106, 116], ["pve2"]),
    ([113], ["pve2"]),
    ([109], ["pve2"]),                 # a k8s node, alone
    ([112, 116], ["pve", "pve2"]),     # after widening
])
def test_batches_that_obey_the_rules(batch, nodes):
    assert batch_ok(batch, nodes)


@pytest.mark.parametrize(("batch", "nodes"), [
    ([], ["pve2"]),
    ([112, 113], ["pve", "pve2"]),     # both nginx: the API VIP has nowhere to go
    ([109, 111], ["pve2"]),            # two etcd members at once
    ([109, 106], ["pve2"]),            # a k8s node must be alone
    ([102], ["pve", "pve2"]),          # templates are rebuilt, not moved
    ([112], ["pve2"]),                 # guest on a node the storage does not serve yet
    ([999], ["pve2"]),                 # no such guest
])
def test_batches_that_break_a_rule(batch, nodes):
    assert not batch_ok(batch, nodes)


def drives(config: dict, moves: dict = SWAP_MOVE) -> tuple[list[str], list[str]]:
    sf = task(GUEST, "Work out which drives move ({{ tnp_guest.vmid }})")["ansible.builtin.set_fact"]
    v = {**PVE, **moves, "tnp_cfg": {"stdout": __import__("json").dumps(config)}}
    return template(sf["tnp_data_disks"], v), template(sf["tnp_cloudinit"], v)


# Real drive lines from `pvesh get .../config`, 2026-12-14 (MAC removed).
CFG_101 = {"efidisk0": "truenas-iscsi:vm-101-disk-0,efitype=4m,size=1M",
           "ide0": "truenas-iscsi:vm-101-disk-1,backup=1,cache=writeback,discard=on,size=100G,ssd=1",
           "ide2": "NAS:iso/SW_DVD9_Win_Server_STD_CORE_2022.ISO,media=cdrom,size=5235912K",
           "tpmstate0": "NAS:101/vm-101-disk-0.raw,size=4M,version=v2.0", "name": "windows-2022"}
CFG_107 = {"ide0": "truenas-iscsi:vm-107-cloudinit,media=cdrom", "ide2": "none,media=cdrom",
           "scsi0": "truenas-iscsi:vm-107-disk-3,backup=1,cache=writeback,discard=on,iothread=1,size=32G,ssd=1",
           "unused0": "truenas-iscsi:vm-107-disk-2", "name": "musicbot"}


def test_drive_selection_on_real_configs():
    data, ci = drives(CFG_101)
    assert sorted(data) == ["efidisk0", "ide0"] and ci == []   # tpmstate is on NFS, ISO stays
    data, ci = drives(CFG_107)
    assert data == ["scsi0"] and ci == ["ide0"]                # unused0 is not moved


def test_moves_keep_the_source_and_never_reboot():
    move = task(GUEST, "Move the data disks online, keeping the source ({{ tnp_guest.vmid }})")
    argv = move["ansible.builtin.command"]["argv"]
    assert argv[argv.index("--delete") + 1] == "0"
    text = (MOVE.read_text() + GUEST.read_text())
    for forbidden in ("qm reboot", "qm stop", "qm shutdown", "qm migrate", "drain", "rollout"):
        assert forbidden not in text.replace("Never reboots, drains", ""), forbidden


def test_cloudinit_is_opt_in():
    assert PVE["pve_truenas_plugin_move_cloudinit"] is False
    t = task(GUEST, "Replace the cloud-init drive on the new storage ({{ tnp_guest.vmid }})")
    assert not evaluate(t["when"], {"pve_truenas_plugin_move_cloudinit": False})
    assert evaluate(t["when"], {"pve_truenas_plugin_move_cloudinit": True})


def test_move_play_only_runs_when_asked():
    play = next(p for p in load(PLAYBOOK) if "move" in p.get("tags", []))
    assert "never" in play["tags"]
    assert PVE["pve_truenas_plugin_move_batch"] == []


# --- Follow-ups from the #326 review --------------------------------------------

# Every task whose registered result can hold a storage credential. `pvesh get
# /storage` returns every entry's options, freenas_password of the old entry
# included (seen live on pve2, 2026-12-15), and tn_api_key of the new one once
# it exists. A later set_fact that drops the key does not clean the result the
# callbacks (ARA, -v) already received.
CREDENTIAL_READS = re.compile(r"pvesh\s+get\s+/storage|/etc/pve/storage\.cfg|pvesm\s+(add|set)\b|tn_api_key")


def playbook_tasks() -> list[tuple[str, dict]]:
    out = []
    for play in load(PLAYBOOK):
        for section in ("pre_tasks", "tasks", "post_tasks"):
            out.extend((PLAYBOOK.name, t) for t in flatten(play.get(section, []) or []))
    return out


def test_every_task_whose_result_can_carry_a_credential_is_no_log():
    hits = [(f, t) for f, t in all_role_tasks() + playbook_tasks()
            if "block" not in t
            and CREDENTIAL_READS.search(yaml.safe_dump({k: v for k, v in t.items() if k != "name"}))]
    names = {t["name"] for _, t in hits}
    # The two reads Codex and the live field list pointed at, by name, so the
    # test cannot pass by matching nothing.
    assert {"Read the configured storages", "Read the live storage entry"} <= names
    for f, t in hits:
        assert t.get("no_log") is True, f"{f}: {t['name']} can carry a credential"


def storage_and_move_plays(tmp_path: Path):
    from ansible.inventory.manager import InventoryManager
    from ansible.playbook import Playbook
    from ansible.plugins.loader import init_plugin_loader
    from ansible.vars.manager import VariableManager

    init_plugin_loader()
    # A copy of the playbook beside a link to the real roles, so the repo's
    # vault-encrypted group_vars are out of reach and nothing needs a secret.
    (tmp_path / "playbooks").mkdir()
    (tmp_path / "playbooks" / "roles").symlink_to(REPO / "roles")
    copy = tmp_path / "playbooks" / PLAYBOOK.name
    shutil.copy(PLAYBOOK, copy)
    inv = tmp_path / "hosts.ini"
    inv.write_text("[proxmox]\npve\npve2\n")
    loader = DataLoader()
    inventory = InventoryManager(loader=loader, sources=[str(inv)])
    vm = VariableManager(loader=loader, inventory=inventory)
    pb = Playbook.load(str(copy), variable_manager=vm, loader=loader)
    # Play-adjacent group_vars are looked up from the loader's basedir, which
    # ansible-playbook sets to the playbook's directory; do the same here.
    loader.set_basedir(str(copy.parent))
    plays = {}
    for play in pb.get_plays():
        tags = set(play.tags or [])
        if "storage" in tags:
            plays["storage"] = play
        elif "move" in tags:
            plays["move"] = play
    assert set(plays) == {"storage", "move"}
    return plays, vm, inventory


# A separate play does not inherit the role defaults an earlier play loaded,
# and a dynamic include_role loads them only after its own `when` is evaluated.
# This resolves the variables the way the play does: from the play's own scope.
@pytest.mark.parametrize("which", ["storage", "move"])
def test_storage_and_move_plays_see_the_role_defaults(which: str, tmp_path: Path):
    plays, vm, inventory = storage_and_move_plays(tmp_path)
    variables = vm.get_vars(play=plays[which], host=inventory.get_host("pve2"))
    assert variables["pve_truenas_plugin_storage_nodes"] == ["pve2"]
    assert variables["pve_truenas_plugin_move_batch"] == []
    assert evaluate("inventory_hostname == pve_truenas_plugin_storage_nodes | first",
                    {**variables, "inventory_hostname": "pve2"})
    assert not evaluate("inventory_hostname == pve_truenas_plugin_storage_nodes | first",
                        {**variables, "inventory_hostname": "pve"})


def test_host_vars_still_win_over_the_imported_defaults(tmp_path: Path):
    plays, vm, inventory = storage_and_move_plays(tmp_path)
    host = inventory.get_host("pve2")
    host.set_variable("pve_truenas_plugin_storage_nodes", ["pve2", "pve"])
    variables = vm.get_vars(play=plays["storage"], host=host)
    assert variables["pve_truenas_plugin_storage_nodes"] == ["pve2", "pve"]


# --- Gate 1 check run, 2026-12-15 -----------------------------------------------

# On a host's first check run the repository is not really added, so apt cannot
# see the package and the install task failed the run with "No package matching
# 'truenas-proxmox-plugin' is available". It should report "would install"
# instead, and only for that reason: a missing package on a host whose repo is
# already in place, or any failure in a real run, still fails.
APT_MISSING = {"failed": True, "changed": False,
               "msg": "No package matching 'truenas-proxmox-plugin' is available"}
APT_OK_NEW = {"failed": False, "changed": True}
APT_OK_SAME = {"failed": False, "changed": False}


@pytest.mark.parametrize(
    "check, repo_new, result, failed, changed",
    [
        (True, True, APT_MISSING, False, True),     # first check run: would install
        (True, False, APT_MISSING, True, False),    # repo present, package gone: real problem
        (False, True, APT_MISSING, True, False),    # real run never hides a failure
        (False, False, APT_OK_NEW, False, True),    # real install
        (False, False, APT_OK_SAME, False, False),  # already installed
        (True, False, APT_OK_NEW, False, True),     # later check run, repo in place
    ],
)
def test_install_reports_would_install_on_a_first_check_run(check, repo_new, result, failed, changed):
    t = task(PVE_ROLE / "tasks" / "install.yml", "Install the pinned plugin without the postinst daemon restarts")
    variables = {"ansible_check_mode": check, "pve_truenas_plugin_refresh_cache": repo_new,
                 "pve_truenas_plugin_installed": result}
    assert evaluate(t["failed_when"], variables) is failed
    assert evaluate(t["changed_when"], variables) is changed


# The next step of the same check run failed: "Failed to find package
# 'truenas-proxmox-plugin' to perform selection 'hold'".
@pytest.mark.parametrize(
    "check, installed, runs",
    [
        (True, False, False),   # first check run: nothing to hold yet
        (True, True, True),     # later check run: hold is checked
        (False, False, True),   # real run: facts predate the install, hold anyway
        (False, True, True),
    ],
)
def test_hold_after_install_skips_only_a_check_run_without_the_package(check, installed, runs):
    t = task(PVE_ROLE / "tasks" / "install.yml", "Hold the plugin package straight after installing it")
    packages = {"truenas-proxmox-plugin": [{"version": "2.1.24"}]} if installed else {}
    variables = {**PVE, "ansible_check_mode": check, "ansible_facts": {"packages": packages}}
    assert evaluate(t.get("when", True), variables) is runs


# --- Kernel iSCSI boot logins, found at gate 2 on 2026-12-15 -----------------------

# The plugin's sendtargets discovery records a node for EVERY target the portal
# advertises, the old shared `proxmox-cluster` included, with the iscsid.conf
# default node.startup = automatic. open-iscsi.service runs
# `iscsiadm -m node --loginall=automatic` at boot, so a host reboot would log the
# node kernel into all of the old guest LUNs. pve already had such a record from
# 2026-12-14. Real `iscsiadm -m node` output from pve2:
ISCSI_NODES = """10.10.12.2:3260,1 iqn.2005-10.org.freenas.ctl:proxmox-cluster
10.10.12.2:3260,1 iqn.2005-10.org.freenas.ctl:proxmox-plugin
"""
BOOT = PVE_ROLE / "tasks" / "iscsi_boot.yml"


def test_iscsi_boot_guard_runs_on_every_pve_host_not_only_enabled_ones():
    main = tasks_of(PVE_ROLE / "tasks" / "main.yml")
    inc = [t for t in main if t.get("ansible.builtin.include_tasks") == "iscsi_boot.yml"]
    assert len(inc) == 1 and "when" not in inc[0]


def test_iscsid_default_startup_is_manual():
    t = task(BOOT, "Make discovered iSCSI node records manual by default")
    args = t["community.general.ini_file"] if "community.general.ini_file" in t else t["ansible.builtin.lineinfile"]
    assert args["path"] == "/etc/iscsi/iscsid.conf"
    assert "manual" in str(args.get("line", args.get("value")))


@pytest.mark.parametrize(
    "stdout, expected",
    [
        (ISCSI_NODES, [["iqn.2005-10.org.freenas.ctl:proxmox-cluster", "10.10.12.2:3260"]]),
        ("10.10.12.2:3260,1 iqn.2005-10.org.freenas.ctl:proxmox-cluster\n",
         [["iqn.2005-10.org.freenas.ctl:proxmox-cluster", "10.10.12.2:3260"]]),
        ("10.10.12.2:3260,1 iqn.2005-10.org.freenas.ctl:proxmox-plugin\n", []),
        ("", []),  # rc 21, no records
    ],
)
def test_every_record_but_the_plugins_own_is_selected(stdout, expected):
    got = foreign(stdout, [TNP])
    assert [list(x) for x in got] == expected


def foreign(stdout: str, storages: list[dict]) -> list:
    t = task(BOOT, "Select the node records that are not a plugin storage's target")
    expr = t["ansible.builtin.set_fact"]["pve_truenas_plugin_foreign_nodes"]
    return template(expr, {**PVE, "pve_truenas_plugin_storages": storages,
                           "pve_truenas_plugin_iscsi_nodes": {"stdout": stdout}})


FLASH_RECORDS = ("10.10.12.2:3260,1 iqn.2005-10.org.freenas.ctl:proxmox-plugin\n"
                 "10.10.12.2:3260,1 iqn.2005-10.org.freenas.ctl:proxmox-flash\n")


def test_a_declared_flash_target_keeps_logging_in_at_boot():
    # The hourly run sets every other target to manual startup. With one
    # hardcoded iqn it would have done that to proxmox-flash, and VMs on
    # truenas-flash would not start after a host reboot.
    assert foreign(FLASH_RECORDS, BOTH) == []


def test_an_undeclared_flash_target_would_be_set_manual():
    # Guards the test above: the list is what keeps it.
    assert [list(x) for x in foreign(FLASH_RECORDS, [TNP])] == [
        ["iqn.2005-10.org.freenas.ctl:proxmox-flash", "10.10.12.2:3260"]]


def test_foreign_targets_are_set_manual_by_the_module_never_logged_in():
    t = task(BOOT, "Stop the kernel logging into other targets at boot")
    args = t["community.general.open_iscsi"]
    assert args["auto_node_startup"] is False
    assert "login" not in args and "discover" not in args and "portal" not in args
    nodes = [["iqn.2005-10.org.freenas.ctl:proxmox-cluster", "10.10.12.2:3260"],
             ["iqn.2005-10.org.freenas.ctl:proxmox-cluster", "10.10.12.3:3260"]]
    assert template(t["loop"], {"pve_truenas_plugin_foreign_nodes": nodes}) == [
        "iqn.2005-10.org.freenas.ctl:proxmox-cluster"]
    assert template(t["loop"], {"pve_truenas_plugin_foreign_nodes": []}) == []


def test_every_declared_target_is_logged_in_by_name_at_boot():
    # Issue #411: the records are manual, so --loginall=automatic logs in to none.
    source = (PVE_ROLE / "templates" / "open-iscsi-login-plugin-targets.conf.j2").read_text()
    text = template(source, {**PVE, "ansible_managed": "x", "pve_truenas_plugin_storages": BOTH})
    lines = [line for line in text.splitlines() if line and not line.startswith("#")]
    assert lines == ["[Service]"] + [
        f"ExecStartPost=-/usr/sbin/iscsiadm -m node -T iqn.2005-10.org.freenas.ctl:{name} -p 10.10.12.2:3260 --login"
        for name in ("proxmox-plugin", "proxmox-flash")]


@pytest.mark.parametrize(
    "stdout, expected",
    [
        (FLASH_RECORDS, ["proxmox-plugin", "proxmox-flash"]),
        # A target without a record yet: the module would fail on it.
        ("10.10.12.2:3260,1 iqn.2005-10.org.freenas.ctl:proxmox-plugin\n", ["proxmox-plugin"]),
        # Whole names only.
        ("10.10.12.2:3260,1 iqn.2005-10.org.freenas.ctl:proxmox-flash2\n", []),
        ("", []),
    ],
)
def test_the_plugins_own_records_are_set_manual_after_the_drop_in(stdout, expected):
    # pve4, 2026-12-31: proxmox-flash was still automatic, --loginall=automatic
    # exited 19, and systemd skipped the ExecStartPost logins of the drop-in.
    names = [t["name"] for t in task(BOOT, "Log in to the plugin's own targets at boot")["block"]]
    own = "Make the plugin's own node records manual, the drop-in logs them in"
    assert names.index("Deploy the open-iscsi login drop-in") < names.index(own)
    t = task(BOOT, "Log in to the plugin's own targets at boot")["block"][names.index(own)]
    args = t["community.general.open_iscsi"]
    assert args == {"target": "{{ item }}", "auto_node_startup": False}
    got = template(t["loop"], {**PVE, "pve_truenas_plugin_storages": BOTH,
                               "pve_truenas_plugin_iscsi_nodes": {"stdout": stdout}})
    assert got == [f"iqn.2005-10.org.freenas.ctl:{name}" for name in expected]


def test_the_login_drop_in_is_installed_without_restarting_open_iscsi():
    block = task(BOOT, "Log in to the plugin's own targets at boot")
    assert "pve_truenas_plugin_enabled | bool" in block["when"]
    by_name = {t["name"]: t for t in block["block"]}
    dest = by_name["Deploy the open-iscsi login drop-in"]["ansible.builtin.template"]["dest"]
    assert dest == "/etc/systemd/system/open-iscsi.service.d/login-plugin-targets.conf"
    handler = by_name["Deploy the open-iscsi login drop-in"]["notify"]
    assert task(PVE_ROLE / "handlers" / "main.yml", handler)["ansible.builtin.systemd"] == {"daemon_reload": True}
    assert "ansible.builtin.systemd" not in str(block)


# --- The active assert in a widening check run (gate 4, 2026-12-15) ---------------
# The gate 4 check run failed: `pvesm set --nodes pve2,pve` is skipped in check
# mode, pve still reported `truenas-plugin truenasplugin disabled`, and the
# assert demanded `active` there.
ACTIVE = task(PVE_ROLE / "tasks" / "storage_entry.yml", "Assert the storage is active on every storage node")
LIVE_PVE2 = {"nodes": "pve2"}


@pytest.mark.parametrize(
    "check_mode, node, live, asserted",
    [
        (True, "pve", LIVE_PVE2, False),           # the node the check run would add
        (True, "pve2", LIVE_PVE2, True),           # already served: still asserted
        (False, "pve", LIVE_PVE2, True),           # real run: the set ran, assert it
        (False, "pve2", LIVE_PVE2, True),
        (True, "pve", {"nodes": "pve2,pve"}, True),  # already widened
        (True, "pve", {}, False),                  # no nodes key: nothing to vouch for
    ],
)
def test_check_mode_asserts_only_nodes_the_entry_already_serves(check_mode, node, live, asserted):
    assert evaluate(ACTIVE["when"], {"ansible_check_mode": check_mode, "item": {"item": node},
                                     "pve_truenas_plugin_live": live}) is asserted


def test_a_disabled_node_fails_the_assert_when_it_is_asserted():
    # Real `pvesm status --storage truenas-plugin` output on pve, 2026-12-15 19:03Z.
    out = "Name                  Type     Status           Total            Used       Available        %\ntruenas-plugin  truenasplugin   disabled               0               0               0      N/A"
    variables = {**PVE, "tnp_storage": TNP, "item": {"stdout": out}}
    assert not evaluate(ACTIVE["ansible.builtin.assert"]["that"], variables)
    active = out.replace("disabled", "active  ")
    assert evaluate(ACTIVE["ansible.builtin.assert"]["that"], {**PVE, "tnp_storage": TNP, "item": {"stdout": active}})


# --- Batch silences in the move play (user requirement for gate 5) ---------------

def move_play_block() -> dict:
    play = next(p for p in load(PLAYBOOK) if "move" in (p.get("tags") or []))
    blocks = [t for t in play["tasks"] if "block" in t]
    assert len(blocks) == 1
    return blocks[0]


def test_move_play_silences_before_moving_and_always_expires():
    b = move_play_block()
    names = [t["name"] for t in b["block"]]
    assert names.index("Silence each guest in the batch for the move") < names.index("Move the batch once, from a storage node")
    assert [t["name"] for t in b["always"]] == ["Expire the batch silences"]
    for t in [x for x in b["block"] if x["name"].startswith("Silence")] + b["always"]:
        assert t["when"] == "not ansible_check_mode"
        assert t["delegate_to"] == "localhost"


# Real /cluster/resources rows (trimmed), 2026-12-15.
SILENCE_RESOURCES = '[{"vmid": 116, "name": "wazuh", "node": "pve2"}, {"vmid": 118, "name": "authentik", "node": "pve2"}, {"vmid": 119, "name": "postgresql", "node": "pve"}]'


@pytest.mark.parametrize(
    "batch, names",
    [([118, 119], ["authentik", "postgresql"]), (["116"], ["wazuh"]), ([116], ["wazuh"])],
)
def test_silences_cover_exactly_the_batch_guests(batch, names):
    t = next(x for x in move_play_block()["block"] if x["name"] == "Silence each guest in the batch for the move")
    got = template(t["loop"], {"tnp_move_resources": {"stdout": SILENCE_RESOURCES}, "pve_truenas_plugin_move_batch": batch})
    assert sorted(got) == names
    matcher = t["ansible.builtin.uri"]["body"]["matchers"]
    assert len(matcher) == 1 and matcher[0]["name"] == "instance" and matcher[0]["isRegex"] is True
    assert template(matcher[0]["value"], {"item": "nginx1"}) == "nginx1(:[0-9]+)?"


def test_move_silence_ceiling_is_an_hour():
    assert PVE["pve_truenas_plugin_move_silence_minutes"] == 60


# --- Gate 8: the retire plays (2026-12-15) ------------------------------------------
RETIRE_PVE = PVE_ROLE / "tasks" / "retire_old.yml"
RETIRE_NAS = NAS_ROLE / "tasks" / "retire_old.yml"


def retire_plays() -> list[dict]:
    return [p for p in load(PLAYBOOK) if "retire" in (p.get("tags") or [])]


def test_retire_plays_run_only_when_asked_and_in_order():
    plays = retire_plays()
    assert [p["name"] for p in plays] == [
        "Refuse the retirement while anything still uses truenas-iscsi, then remove the entry",
        "Retire freenas-proxmox on both nodes together",
        "Retire the old dataset and target on the NAS",
    ]
    for p in plays:
        assert p["tags"] == ["never", "retire"]
    # Both nodes together (user decision): no serial, but any failure stops all.
    assert "serial" not in plays[1] and plays[1]["hosts"] == "proxmox" and plays[2]["hosts"] == "nas"
    # No other play may touch the old side.
    for p in load(PLAYBOOK):
        if "retire" not in (p.get("tags") or []):
            assert "retire_old" not in yaml.safe_dump(p)


def test_node_play_silences_the_node_and_expires_it():
    play = retire_plays()[1]
    pre = [t["name"] for t in play["pre_tasks"]]
    assert "Silence this node for the daemon restarts" in pre
    assert [t["name"] for t in play["post_tasks"]] == ["Expire this node's silences"]
    assert play["tasks"][0]["ansible.builtin.import_role"] == {"name": "pve/truenas_plugin", "tasks_from": "retire_old.yml"}


def guard_block() -> list[dict]:
    return next(t for t in retire_plays()[0]["tasks"] if "block" in t)["block"]


GUARD_VARS = {**PVE, "tnp_old_storage": PVE["pve_truenas_plugin_retired_storage"]}


def test_every_retire_play_stops_all_hosts_on_any_failure():
    # Check run 2026-12-15 21:59Z: the guard failed on pve2 and pve went on
    # into the per-node purge play (check mode, so nothing changed).
    for p in retire_plays():
        assert p.get("any_errors_fatal") is True, p["name"]


def test_the_guard_play_uses_no_role_default_it_cannot_see():
    # The guard play loads no role, so a bare role default is undefined there
    # (check run 2026-12-15: 'pve_truenas_plugin_move_source' is undefined).
    # Only group_vars/proxmox names may appear bare; role defaults come in
    # under tnp_role_defaults.
    play = retire_plays()[0]
    text = yaml.safe_dump(play["tasks"]).replace("tnp_role_defaults.pve_truenas_plugin_", "")
    group = yaml.safe_load((REPO / "group_vars" / "proxmox" / "vars.yml").read_text())
    used = set(re.findall(r"pve_truenas_plugin_[a-z_]+", text))
    assert used <= set(group), used - set(group)
    load_vars = play["tasks"][0]["ansible.builtin.include_vars"]
    assert load_vars["name"] == "tnp_role_defaults"   # namespaced: never overrides group_vars
    path = (PLAYBOOK.parent / load_vars["file"]).resolve()
    assert path == (PVE_ROLE / "defaults" / "main.yml").resolve()
    assert yaml.safe_load(path.read_text())["pve_truenas_plugin_retired_storage"] == "truenas-iscsi"


def test_the_purge_does_not_depend_on_the_hold_release_having_run():
    purge = task(RETIRE_PVE, "Purge freenas-proxmox and the leftover truenas-proxmox config")["ansible.builtin.apt"]
    assert purge["allow_change_held_packages"] is True and purge["purge"] is True


@pytest.mark.parametrize(
    "line, found",
    [
        ("ide2: truenas-iscsi:vm-117-cloudinit,media=cdrom,size=4M", True),
        ("unused0: truenas-iscsi:vm-116-disk-0", True),
        ("scsi0: truenas-plugin:vol-vm-116-disk-0-lun1,discard=on", False),
        ("description: moved off truenas-iscsi on 2026-12-15", False),
    ],
)
def test_the_guard_finds_any_volume_on_the_old_storage(line, found):
    contains = template(guard_block()[0]["ansible.builtin.find"]["contains"], GUARD_VARS)
    assert (re.fullmatch(contains, line) is not None) is found


# Real `pvesm status` lines, pve2 2026-12-15.
PVESM_BOTH = ("Name             Type     Status           Total            Used       Available        %\n"
              "truenas-iscsi          zfs     active      5143775304       848808104      4294967200   16.50%\n"
              "truenas-plugin  truenasplugin     active      4294967296        38663988      4256303308    0.90%")
PVESM_NEW = "\n".join(l for l in PVESM_BOTH.splitlines() if not l.startswith("truenas-iscsi"))


@pytest.mark.parametrize("status, removes", [(PVESM_BOTH, True), (PVESM_NEW, False)])
def test_the_entry_is_removed_only_while_it_exists(status, removes):
    remove = next(t for t in guard_block() if t["name"] == "Remove the old storage entry")
    assert remove["ansible.builtin.command"] == "pvesm remove {{ tnp_old_storage }}"
    assert evaluate(remove["when"], {**GUARD_VARS, "tnp_storages": {"stdout": status}}) is removes


def test_the_nas_play_waits_for_the_entry_to_be_gone():
    gate = next(t for t in retire_plays()[2]["tasks"] if t["name"].startswith("Assert the old storage"))
    assert evaluate(gate["ansible.builtin.assert"]["that"], {"tnp_storages_before_nas": {"stdout": PVESM_NEW}})
    assert not evaluate(gate["ansible.builtin.assert"]["that"], {"tnp_storages_before_nas": {"stdout": PVESM_BOTH}})


def test_every_destructive_task_is_skipped_in_check_mode():
    destructive = re.compile(r"\.delete\b|pvesm remove|-o delete|--reinstall")
    for path in (RETIRE_PVE, RETIRE_NAS):
        for t in tasks_of(path):
            cmd = t.get("ansible.builtin.command")
            text = yaml.safe_dump(cmd) if cmd else ""
            if destructive.search(text) and "reinstall" not in text and "-o delete" not in text:
                whens = t["when"] if isinstance(t["when"], list) else [t["when"]]
                assert "not ansible_check_mode" in whens, t["name"]
    # The command module skips itself in check mode; these stay commands for that.
    for t in tasks_of(RETIRE_NAS):
        if "delete" in yaml.safe_dump(t.get("ansible.builtin.command", "")):
            assert "check_mode" not in t, t["name"]


def test_the_nas_retirement_is_pinned_to_the_old_names():
    assert NAS["truenas_plugin_nas_old_dataset"] == "tank/proxmox_zfs_vms"
    assert NAS["truenas_plugin_nas_old_target_name"] == "proxmox-cluster"
    guard = tasks_of(RETIRE_NAS)[0]
    assert evaluate(guard["ansible.builtin.assert"]["that"], NAS)
    bad = {**NAS, "truenas_plugin_nas_old_dataset": "tank/proxmox_plugin"}
    assert not evaluate(guard["ansible.builtin.assert"]["that"], bad)
    bad = {**NAS, "truenas_plugin_nas_old_target_name": "proxmox-plugin"}
    assert not evaluate(guard["ansible.builtin.assert"]["that"], bad)


# Shapes of the NAS state read on 2026-12-15 (trimmed): target 6 is the old
# one with initiator group 4, target 7 the plugin's with group 5. Extent 411 is
# an orphan freenas-proxmox left behind; 500 is a plugin LUN.
NAS_TARGETS = [{"id": 6, "name": "proxmox-cluster", "groups": [{"portal": 4, "initiator": 4}]},
               {"id": 7, "name": "proxmox-plugin", "groups": [{"portal": 4, "initiator": 5}]}]
NAS_EXTENTS = [{"id": 300, "name": "tank/proxmox_zfs_vms/vm-105-cloudinit", "disk": "zvol/tank/proxmox_zfs_vms/vm-105-cloudinit"},
               {"id": 411, "name": "tank/proxmox_zfs_vms/vm-109-disk-0", "disk": "zvol/tank/proxmox_zfs_vms/vm-109-disk-0"},
               {"id": 500, "name": "vm-116-disk-0-cc560b62", "disk": "zvol/tank/proxmox_plugin/vm-116-disk-0-cc560b62"},
               {"id": 9, "name": "file-extent", "disk": None, "path": "/mnt/tank/x"}]
NAS_ASSOCS = [{"id": 1, "target": 6, "extent": 300, "lunid": 0}, {"id": 2, "target": 7, "extent": 500, "lunid": 1}]


def nas_plan(targets=NAS_TARGETS, extents=NAS_EXTENTS, assocs=NAS_ASSOCS) -> dict:
    import json
    plan, groups = (task(RETIRE_NAS, n)["ansible.builtin.set_fact"] for n in (
        "Plan the retirement", "Plan the associations and initiator groups to delete"))
    v = {**NAS,
         "tnp_old_target": {"stdout": json.dumps([t for t in targets if t["name"] == "proxmox-cluster"])},
         "tnp_extents": {"stdout": json.dumps(extents)},
         "tnp_targetextents": {"stdout": json.dumps(assocs)},
         "tnp_targets": {"stdout": json.dumps(targets)},
         "tnp_old_snaptasks": {"stdout": json.dumps([{"id": 1}])},
         "tnp_old_dataset": {"stdout": json.dumps([{"id": "tank/proxmox_zfs_vms"}])}}
    for k, expr in plan.items():
        v[k] = template(expr, v)
    for k, expr in groups.items():
        v[k] = template(expr, v)
    return v


def test_the_nas_plan_takes_only_the_old_side():
    v = nas_plan()
    assert [e["id"] for e in v["tnp_retire_extents"]] == [300, 411]   # orphan included, plugin LUN not
    assert [a["id"] for a in v["tnp_retire_assocs"]] == [1]
    assert v["tnp_retire_target"]["id"] == 6
    assert v["tnp_retire_groups"] == [4]
    assert v["tnp_retire_snaptasks"] == [1]
    other = next(t for t in tasks_of(RETIRE_NAS) if t["name"] == "Assert no old extent is attached to another target")
    assert evaluate(other["ansible.builtin.assert"]["that"], v)


def test_a_shared_initiator_group_is_kept():
    shared = [NAS_TARGETS[0], {**NAS_TARGETS[1], "groups": [{"portal": 4, "initiator": 4}]}]
    assert nas_plan(targets=shared)["tnp_retire_groups"] == []


def test_an_old_extent_on_another_target_stops_the_retirement():
    v = nas_plan(assocs=NAS_ASSOCS + [{"id": 3, "target": 7, "extent": 411, "lunid": 9}])
    other = next(t for t in tasks_of(RETIRE_NAS) if t["name"] == "Assert no old extent is attached to another target")
    assert not evaluate(other["ansible.builtin.assert"]["that"], v)


# Real `dpkg --verify libpve-storage-perl pve-manager pve-docs` lines, pve 2026-12-15.
VERIFY_PATCHED = ["??5??????   /usr/share/perl5/PVE/Storage/ZFSPlugin.pm",
                  "missing   c /etc/apt/sources.list.d/pve-enterprise.list",
                  "??5??????   /usr/share/pve-manager/js/pvemanagerlib.js"]


@pytest.mark.parametrize("lines, dirty", [
    (VERIFY_PATCHED, 2),
    (["missing   c /etc/apt/sources.list.d/pve-enterprise.list"], 0),   # conffile: never reinstall for it
    (["??5?????? c /etc/apt/sources.list.d/pve-enterprise.list"], 0),
    ([], 0),
])
def test_core_packages_are_reinstalled_only_for_a_still_patched_file(lines, dirty):
    fact = task(RETIRE_PVE, "Decide whether the core PVE packages need a reinstall")["ansible.builtin.set_fact"]
    got = template(fact["pve_truenas_plugin_core_dirty"], {"pve_truenas_plugin_dpkg_verify": {"stdout_lines": lines}})
    assert len(got) == dirty


def test_the_hold_is_released_only_for_an_installed_package():
    t = task(RETIRE_PVE, "Release the hold on freenas-proxmox")
    assert evaluate(t["when"], {"ansible_facts": {"packages": {"freenas-proxmox": [{}]}}})
    assert not evaluate(t["when"], {"ansible_facts": {"packages": {}}})


def test_each_node_restarts_in_install_order_between_its_own_ha_checks():
    names = [t["name"] for t in tasks_of(RETIRE_PVE)]
    order = ["Check cluster and HA before retiring the old plugin",
             "Purge freenas-proxmox and the leftover truenas-proxmox config",
             "Restart the storage-loading PVE daemons, one at a time",
             "Restart the local HA resource manager after the retirement",
             "Restart the HA cluster resource manager after the retirement",
             "Check cluster and HA after retiring the old plugin"]
    assert [names.index(n) for n in order] == sorted(names.index(n) for n in order)


def test_the_hourly_role_no_longer_installs_the_old_plugin():
    defaults = yaml.safe_load((REPO / "roles/pve/freenas_iscsi/defaults/main.yml").read_text())
    assert defaults["pve_freenas_v2_plugin"] is False


def test_the_dataset_destroy_outwaits_midclts_default_timeout():
    # Gate 8, 2026-12-15: the client gave up at the 60 s default while the
    # job took about 6 minutes.
    argv = task(RETIRE_NAS, "Destroy the old dataset with its zvols and snapshots")["ansible.builtin.command"]["argv"]
    assert argv[:4] == ["midclt", "-t", "{{ truenas_plugin_nas_retire_timeout_s }}", "call"]
    assert "-j" in argv and argv.index("-t") < argv.index("call")   # -t is a global option, before the sub-command
    assert NAS["truenas_plugin_nas_retire_timeout_s"] >= 1800


# --- tank-split: the flag keeps a merge inert (2026-12-16) ---------------------

GROUP = yaml.safe_load((REPO / "group_vars" / "proxmox" / "vars.yml").read_text())
TANK_SPLIT = yaml.safe_load((REPO / "group_vars" / "all" / "tank_split.yml").read_text())


def storages(enabled: bool) -> list[dict]:
    return template(GROUP["pve_truenas_plugin_storages"], {**GROUP, "tank_split_enabled": enabled})


def test_tank_split_is_on_for_the_window():
    assert TANK_SPLIT == {"tank_split_enabled": True}


def test_off_the_storages_are_exactly_what_runs_today():
    # Same list as the role default, so lvmlocal.conf, the iSCSI boot records
    # and the storage play are unchanged by the merge.
    assert storages(False) == PVE["pve_truenas_plugin_storages"] == [TNP]
    assert lvm_filter(storages(False)) == lvm_filter([TNP])


def test_on_truenas_flash_joins_with_the_agreed_names():
    assert storages(True) == BOTH


def test_a_move_to_flash_refuses_while_the_flag_is_off():
    tank_split = {"pve_truenas_plugin_move_source": "truenas-plugin",
                  "pve_truenas_plugin_move_target": "truenas-flash"}
    assert {k: PVE[k] for k in tank_split} == tank_split     # the role defaults
    assert not batch_ok([106], ["pve", "pve2"], storages=storages(False), moves=tank_split)
    assert batch_ok([106], ["pve", "pve2"], storages=storages(True), moves=tank_split)


def test_a_move_onto_its_own_source_refuses():
    same = {"pve_truenas_plugin_move_source": "truenas-flash", "pve_truenas_plugin_move_target": "truenas-flash"}
    assert not batch_ok([106], ["pve", "pve2"], storages=BOTH, moves=same)


def test_tank_split_drive_selection_moves_plugin_volumes_only():
    cfg = {"scsi0": "truenas-plugin:vol-vm-116-disk-0-lun1,discard=on,size=105984M",
           "ide2": "truenas-plugin:vol-vm-116-cloudinit-lun2,media=cdrom",
           "scsi1": "ssd_1:vm-116-disk-0,size=20G",
           "tpmstate0": "NAS:116/vm-116-disk-0.raw,size=4M",
           "unused0": "truenas-plugin:vol-vm-116-disk-9-lun9"}
    data, ci = drives(cfg, {"pve_truenas_plugin_move_source": "truenas-plugin",
                            "pve_truenas_plugin_move_target": "truenas-flash"})
    assert data == ["scsi0"] and ci == ["ide2"]


@pytest.mark.parametrize("bad", [
    [TNP, {**FLASH, "id": "truenas-plugin"}],                         # same id
    [TNP, {**FLASH, "dataset": "tank/proxmox_plugin"}],               # same dataset
    [TNP, {**FLASH, "target_iqn": TNP["target_iqn"]}],                # same target
])
def test_the_storage_list_refuses_duplicates(bad):
    that = task(PVE_ROLE / "tasks" / "storage.yml", "Assert the declared storages are distinct and never nested")["ansible.builtin.assert"]["that"]
    assert evaluate(that, {"pve_truenas_plugin_storages": BOTH})
    assert not evaluate(that, {"pve_truenas_plugin_storages": bad})


def test_the_storage_list_refuses_a_nested_dataset():
    t = task(PVE_ROLE / "tasks" / "storage.yml", "Assert no storage dataset sits inside another")
    nested = [TNP, {**FLASH, "dataset": "tank/proxmox_plugin/flash"}]
    pairs = lambda s: template(t["loop"], {"pve_truenas_plugin_storages": s})
    assert all(evaluate(t["ansible.builtin.assert"]["that"], {"item": p}) for p in pairs(BOTH))
    assert not all(evaluate(t["ansible.builtin.assert"]["that"], {"item": p}) for p in pairs(nested))


def test_the_retire_plays_keep_their_own_storage_name():
    # The move source is a live plugin storage now; the gate 8 plays purge a
    # package and destroy a NAS dataset, so they must never follow it.
    assert PVE["pve_truenas_plugin_retired_storage"] == "truenas-iscsi"
    assert PVE["pve_truenas_plugin_move_source"] != PVE["pve_truenas_plugin_retired_storage"]
    assert "move_source" not in RETIRE_PVE.read_text()
