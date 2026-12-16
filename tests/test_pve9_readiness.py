"""The pve roles must survive a PVE 8 to 9 upgrade, one node at a time.

During the upgrade one node runs trixie (PVE 9) while the other is still on
bookworm (PVE 8), and the hourly ansible-proxmox run reaches both. Before this
change pve/common wrote literal bookworm suites, so it would have pointed an
upgraded node back at PVE 8 packages, and pve/freenas_iscsi would have tried to
reinstall the v2 storage plugin that the upgrade has to remove.

No playbook is run. Task arguments are read from the roles, rendered with
Ansible's own Templar and conditionals, and lineinfile and find are executed as
real modules against temporary files.
"""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import pytest
import yaml

pytest.importorskip("ansible")
from ansible.parsing.dataloader import DataLoader  # noqa: E402
from ansible.playbook.conditional import Conditional  # noqa: E402
from ansible.template import Templar  # noqa: E402

REPO = Path(__file__).resolve().parents[1]
PVE = REPO / "roles" / "pve"
COMMON_TASKS_TEXT = (PVE / "common/tasks/main.yml").read_text()
COMMON = yaml.safe_load(COMMON_TASKS_TEXT)
COMMON_DEFAULTS = yaml.safe_load((PVE / "common/defaults/main.yml").read_text())
FREENAS_MAIN = yaml.safe_load((PVE / "freenas_iscsi/tasks/main.yml").read_text())
FREENAS_DEFAULTS = yaml.safe_load((PVE / "freenas_iscsi/defaults/main.yml").read_text())

# processor facts as Ansible reports them on the two nodes, 2026-12-13
PVE_CPU = ["0", "GenuineIntel", "Intel(R) Xeon(R) CPU E5-2678 v3 @ 2.50GHz"]
PVE2_CPU = ["0", "AuthenticAMD", "AMD Ryzen 9 5950X 16-Core Processor"]

# What proxmox-ve 9 installs, per the PVE 8 to 9 upgrade guide.
ENTERPRISE_SOURCES = """Types: deb
URIs: https://enterprise.proxmox.com/debian/pve
Suites: trixie
Components: pve-enterprise
Signed-By: /usr/share/keyrings/proxmox-archive-keyring.gpg
"""


def task(tasks: list[dict], name: str) -> dict:
    matches = [t for t in tasks if t.get("name") == name]
    assert len(matches) == 1, f"expected exactly one task named {name!r}"
    return matches[0]


def variables(release: str, **extra) -> dict:
    facts = {"distribution_release": release, "processor": extra.pop("processor", PVE_CPU)}
    return {**COMMON_DEFAULTS, **FREENAS_DEFAULTS, "ansible_facts": facts, **extra}


def render(template: str, vars_: dict) -> str:
    return Templar(loader=DataLoader(), variables=vars_).template(template)


def evaluate(condition, vars_: dict) -> bool:
    loader = DataLoader()
    conditional = Conditional(loader=loader)
    conditional.when = condition if isinstance(condition, list) else [condition]
    return conditional.evaluate_conditional(Templar(loader=loader, variables=vars_), vars_)


def run_module(name: str, args: dict) -> dict:
    result = subprocess.run(
        [sys.executable, "-m", f"ansible.modules.{name}"],
        input=json.dumps({"ANSIBLE_MODULE_ARGS": args}),
        capture_output=True, text=True, timeout=60, check=False,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    return json.loads(result.stdout)


def deb_suites(sources_list: str) -> list[str]:
    return [line.split()[2] for line in sources_list.splitlines() if line.startswith("deb ")]


# --- APT sources follow the running release ---------------------------------

@pytest.mark.parametrize("release", ["bookworm", "trixie"])
def test_sources_list_uses_only_the_running_release(release: str) -> None:
    content = task(COMMON, "Configure APT - no-subscription repo")["ansible.builtin.copy"]["content"]
    rendered = render(content, variables(release))
    suites = deb_suites(rendered)
    assert len(suites) == 4, rendered
    assert {s.split("-")[0] for s in suites} == {release}, rendered
    assert f"{release}-security" in suites
    assert "non-free-firmware" in rendered  # microcode lives there


def test_no_release_name_is_hardcoded_in_pve_common() -> None:
    code = "\n".join(l for l in COMMON_TASKS_TEXT.splitlines() if not l.lstrip().startswith("#"))
    for name in ("bookworm", "trixie"):
        assert name not in code, f"literal {name} in pve/common tasks"


def test_bookworm_render_keeps_todays_repos() -> None:
    """Merging before the upgrade must not move a PVE 8 node anywhere new."""
    content = task(COMMON, "Configure APT - no-subscription repo")["ansible.builtin.copy"]["content"]
    rendered = render(content, variables("bookworm"))
    assert "deb http://download.proxmox.com/debian/pve bookworm pve-no-subscription" in rendered
    assert "deb http://security.debian.org bookworm-security main contrib non-free-firmware" in rendered


@pytest.mark.parametrize(
    ("release", "expected"),
    [("bookworm", "ceph-reef"), ("trixie", "ceph-squid")],
)
def test_ceph_repo_matches_the_release(release: str, expected: str) -> None:
    vars_ = variables(release)
    assert render("{{ pve_apt_ceph_repo }}", vars_) == expected
    content = task(COMMON, "Configure Ceph repo")["ansible.builtin.copy"]["content"]
    assert render(content, vars_).split() == [
        "deb", f"http://download.proxmox.com/debian/{expected}", release, "no-subscription",
    ]


def test_empty_ceph_repo_removes_the_file_instead() -> None:
    vars_ = variables("trixie", pve_apt_ceph_repo="")
    assert not evaluate(task(COMMON, "Configure Ceph repo")["when"], vars_)
    assert evaluate(task(COMMON, "Remove Ceph repo")["when"], vars_)
    vars_ = variables("trixie")
    assert evaluate(task(COMMON, "Configure Ceph repo")["when"], vars_)
    assert not evaluate(task(COMMON, "Remove Ceph repo")["when"], vars_)


def test_duplicate_proxmox_repo_file_is_removed() -> None:
    args = task(COMMON, "Remove duplicate pve-no-subscription repo file")["ansible.builtin.file"]
    assert args == {"path": "/etc/apt/sources.list.d/pve-no-subscription.list", "state": "absent"}


# --- deb822 enterprise repos are switched off --------------------------------

def test_find_matches_the_enterprise_sources_file(tmp_path: Path) -> None:
    (tmp_path / "pve-enterprise.sources").write_text(ENTERPRISE_SOURCES)
    (tmp_path / "ceph.sources").write_text(ENTERPRISE_SOURCES.replace("/pve", "/ceph-squid"))
    (tmp_path / "debian.sources").write_text("Types: deb\nURIs: http://deb.debian.org/debian\n")
    args = dict(task(COMMON, "Find deb822 enterprise repo files")["ansible.builtin.find"])
    args["paths"] = str(tmp_path)
    found = sorted(Path(f["path"]).name for f in run_module("find", args)["files"])
    assert found == ["ceph.sources", "pve-enterprise.sources"]


def test_enterprise_sources_disabled_once(tmp_path: Path) -> None:
    path = tmp_path / "pve-enterprise.sources"
    path.write_text(ENTERPRISE_SOURCES)
    args = dict(task(COMMON, "Disable deb822 enterprise repos")["ansible.builtin.lineinfile"])
    args["path"] = str(path)
    assert run_module("lineinfile", args)["changed"] is True
    assert path.read_text().count("Enabled: no") == 1
    assert run_module("lineinfile", args)["changed"] is False
    path.write_text(ENTERPRISE_SOURCES + "Enabled: yes\n")
    run_module("lineinfile", args)
    assert "Enabled: yes" not in path.read_text()
    assert path.read_text().count("Enabled: no") == 1


# --- microcode ---------------------------------------------------------------

@pytest.mark.parametrize(
    ("cpu", "package"),
    [(PVE_CPU, "intel-microcode"), (PVE2_CPU, "amd64-microcode")],
)
def test_microcode_package_matches_the_cpu(cpu: list[str], package: str) -> None:
    t = task(COMMON, "Install CPU microcode")
    vars_ = variables("bookworm", processor=cpu)
    assert render(t["ansible.builtin.apt"]["name"], vars_) == package
    assert evaluate(t["when"], vars_)


def test_microcode_skipped_on_an_unknown_cpu_or_when_off() -> None:
    t = task(COMMON, "Install CPU microcode")
    assert not evaluate(t["when"], variables("bookworm", processor=["0", "SomethingElse"]))
    assert not evaluate(t["when"], variables("bookworm", pve_install_microcode=False))


# --- freenas-proxmox v2 is refused on PVE 9 ----------------------------------

GUARD = "Refuse the v2 plugin on anything but PVE 8 (Debian bookworm)"
INCLUDE = "Manage the freenas-proxmox v2 plugin"


@pytest.mark.parametrize(
    ("release", "enabled", "passes", "includes"),
    [
        ("bookworm", True, True, True),     # today, both nodes
        ("bookworm", False, True, False),   # PVE 8 node after its disks moved
        ("trixie", False, True, False),     # upgraded node
        ("trixie", True, False, True),      # forgot the flag: fail loudly
    ],
)
def test_guard_and_include(release: str, enabled: bool, passes: bool, includes: bool) -> None:
    vars_ = variables(release, pve_freenas_v2_plugin=enabled)
    assert evaluate(task(FREENAS_MAIN, GUARD)["ansible.builtin.assert"]["that"], vars_) is passes
    assert evaluate(task(FREENAS_MAIN, INCLUDE)["when"], vars_) is includes


def test_default_no_longer_installs_the_old_plugin() -> None:
    # Gate 8 of the TrueNAS plugin swap retired freenas-proxmox; true would
    # make the hourly run reinstall what the retire play purged.
    assert FREENAS_DEFAULTS["pve_freenas_v2_plugin"] is False


def test_guard_runs_before_the_include_and_the_boot_gate_stays_unconditional() -> None:
    names = [t["name"] for t in FREENAS_MAIN]
    assert names.index(GUARD) < names.index(INCLUDE)
    assert task(FREENAS_MAIN, INCLUDE)["ansible.builtin.include_tasks"] == "plugin_v2.yml"
    for name in names[names.index(INCLUDE) + 1:]:
        assert "when" not in task(FREENAS_MAIN, name) or "pve_freenas_v2_plugin" not in str(
            task(FREENAS_MAIN, name)["when"]
        ), name
    assert "Deploy pve-guests wait-for-TrueNAS-API drop-in" in names


# --- HA groups become rules on PVE 9 -----------------------------------------

HA = yaml.safe_load((PVE / "ha/tasks/main.yml").read_text())
MIGRATED = {"rc": 255, "stdout": "", "stderr": "cannot index groups: ha groups have been migrated to rules\n"}
PVE8_GROUPS = {"rc": 0, "stdout": "group: gpu-vms\n\tnodes pve,pve2\n\tnofailback 1\n", "stderr": ""}
BROKEN = {"rc": 255, "stdout": "", "stderr": "ipcc_send_rec[1] failed: Connection refused\n"}


def ha_vars(groups: dict) -> dict:
    return {"inventory_hostname": "pve", "ha_groups": groups, "ha_status": {"stdout": ""}}


@pytest.mark.parametrize(
    ("groups", "fails"),
    [(PVE8_GROUPS, False), (MIGRATED, False), (BROKEN, True)],
)
def test_group_check_accepts_migration_but_not_other_errors(groups: dict, fails: bool) -> None:
    t = task(HA, "Check existing HA groups")
    assert evaluate(t["failed_when"], ha_vars(groups)) is fails


def test_no_groupadd_once_groups_are_rules() -> None:
    t = task(HA, "Create HA group for GPU VMs (prefer pve2)")
    assert not evaluate(t["when"], ha_vars(MIGRATED))
    assert not evaluate(t["when"], ha_vars(PVE8_GROUPS))  # already there
    assert evaluate(t["when"], ha_vars({"rc": 0, "stdout": "", "stderr": ""}))  # fresh PVE 8


@pytest.mark.parametrize(
    ("groups", "flag"),
    [(PVE8_GROUPS, "--group gpu-vms"), (MIGRATED, "--failback 0")],
)
def test_jellyfin_add_uses_groups_only_where_they_exist(groups: dict, flag: str) -> None:
    cmd = render(task(HA, "Add jellyfin VM to HA")["ansible.builtin.command"]["cmd"], ha_vars(groups))
    assert cmd.startswith("ha-manager add vm:115 --state started")
    assert cmd.endswith(flag)
    assert ("--group" in cmd) is (flag == "--group gpu-vms")


# --- the Microsoft repo (pve8to9 FAIL on pve2, 2026-12-15) ----------------------
#
# pve2 had microsoft.list with the bullseye suite, which pve8to9 --full fails as
# "mixed old and new package repository suites"; pve had the same line commented
# out. Both nodes have PowerShell from it. The live files, read 2026-12-15:
PVE2_MICROSOFT_LIST = ("deb [arch=amd64 signed-by=/usr/share/keyrings/microsoft.gpg] "
                       "https://packages.microsoft.com/repos/microsoft-debian-bullseye-prod bullseye main\n")
MICROSOFT_BLOCK = task(COMMON, "Configure the Microsoft repo")


def microsoft_task(name: str) -> dict:
    return task(MICROSOFT_BLOCK["block"], name)


def test_microsoft_repo_on_bookworm_is_the_bookworm_suite_on_both_nodes() -> None:
    content = microsoft_task("Write the Microsoft repo for this release")["ansible.builtin.copy"]["content"]
    write = microsoft_task("Write the Microsoft repo for this release")
    pve = render(content, {**variables("bookworm", processor=PVE_CPU), **write["vars"]})
    pve2 = render(content, {**variables("bookworm", processor=PVE2_CPU), **write["vars"]})
    assert pve == pve2 == ("deb [arch=amd64 signed-by=/usr/share/keyrings/microsoft.gpg] "
                           "https://packages.microsoft.com/repos/microsoft-debian-bookworm-prod bookworm main\n")
    assert deb_suites(pve.replace("[arch=amd64 signed-by=/usr/share/keyrings/microsoft.gpg] ", "")) == ["bookworm"]
    assert pve != PVE2_MICROSOFT_LIST  # pve2 changes from bullseye
    assert evaluate(MICROSOFT_BLOCK["when"], variables("bookworm"))
    assert not evaluate(task(COMMON, "Remove the Microsoft repo on a release without a suite for it")["when"],
                        variables("bookworm"))


def test_microsoft_repo_is_removed_on_trixie_until_its_key_is_managed() -> None:
    vars_ = variables("trixie")
    assert render("{{ pve_apt_microsoft_suite }}", vars_) == ""
    assert not evaluate(MICROSOFT_BLOCK["when"], vars_)
    assert evaluate(task(COMMON, "Remove the Microsoft repo on a release without a suite for it")["when"], vars_)


def test_microsoft_repo_never_renders_a_suite_other_than_the_release() -> None:
    for release, suite in COMMON_DEFAULTS["pve_apt_microsoft_suites"].items():
        assert suite == release


def test_a_missing_microsoft_key_stops_the_play() -> None:
    check = microsoft_task("Stop when the Microsoft signing key is missing")
    vars_ = variables("bookworm", inventory_hostname="pve2")
    assert not evaluate(check["ansible.builtin.assert"]["that"], {**vars_, "pve_apt_microsoft_key": {"stat": {"exists": False}}})
    assert evaluate(check["ansible.builtin.assert"]["that"], {**vars_, "pve_apt_microsoft_key": {"stat": {"exists": True}}})
    names = [t["name"] for t in MICROSOFT_BLOCK["block"]]
    assert names.index("Stop when the Microsoft signing key is missing") < names.index(
        "Write the Microsoft repo for this release")


# --- libvirt: daemon side removed, client side kept --------------------------

DEFAULTS = yaml.safe_load((PVE / "common" / "defaults" / "main.yml").read_text())

# Installed on pve on 2026-12-16 (dpkg -l), the set the operator asked to remove.
PVE_DAEMON_PACKAGES_SEEN = {
    "libvirt-daemon", "libvirt-daemon-common", "libvirt-daemon-config-network",
    "libvirt-daemon-config-nwfilter", "libvirt-daemon-driver-interface",
    "libvirt-daemon-driver-lxc", "libvirt-daemon-driver-network",
    "libvirt-daemon-driver-nodedev", "libvirt-daemon-driver-nwfilter",
    "libvirt-daemon-driver-secret", "libvirt-daemon-driver-storage",
    "libvirt-daemon-driver-storage-disk", "libvirt-daemon-driver-storage-iscsi",
    "libvirt-daemon-driver-storage-logical", "libvirt-daemon-driver-storage-mpath",
    "libvirt-daemon-driver-storage-scsi", "libvirt-daemon-driver-vbox",
    "libvirt-daemon-driver-xen", "libvirt-daemon-lock", "libvirt-daemon-log",
    "libvirt-daemon-plugin-lockd", "libvirt-daemon-system-systemd",
}
# What guestfs-tools, libguestfs0t64, virt-viewer and libsys-virt-perl need.
CLIENT_SIDE = {"libvirt0", "libvirt-clients", "libvirt-common", "libvirt-l10n",
               "python3-libvirt", "libvirt-glib-1.0-0", "libvirt-glib-1.0-data"}


def test_libvirt_daemon_packages_are_removed_on_every_node() -> None:
    t = task(COMMON, "Remove the unused libvirt daemon side")
    args = t["ansible.builtin.apt"]
    assert args["state"] == "absent"
    assert args.get("autoremove") is False
    assert args["name"] == "{{ pve_libvirt_daemon_packages }}"
    assert "when" not in t  # both nodes; a no-op where nothing is installed


def test_every_daemon_package_seen_on_pve_is_in_the_list() -> None:
    assert PVE_DAEMON_PACKAGES_SEEN <= set(DEFAULTS["pve_libvirt_daemon_packages"])


def test_the_client_side_is_never_removed() -> None:
    listed = set(DEFAULTS["pve_libvirt_daemon_packages"])
    assert not listed & CLIENT_SIDE
    assert all(p.startswith("libvirt-daemon") for p in listed)
