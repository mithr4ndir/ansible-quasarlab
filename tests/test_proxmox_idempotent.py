"""proxmox.yml must report changed=0 when there is nothing to change.

Three tasks reported changed on every hourly run, so AnsiblePlaybookMadeChanges
fired permanently and hid real drift:

- freenas-proxmox was unheld and re-held around an install that did nothing.
- open-iscsi was started on pve2, where the unit's ConditionDirectoryNotEmpty
  is false (no iSCSI targets), so systemd skipped it and it stayed inactive.

No playbook is run here. The real task arguments are read from the roles, the
conditions are evaluated with Ansible's own templating, and the real modules
and dpkg-query are executed against temporary directories.

Run from the repo root:
    uv run --with pytest --with pyyaml --with "ansible-core==2.16.3" \\
        pytest -rs tests/test_proxmox_idempotent.py
"""

from __future__ import annotations

import json
import os
import shutil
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
COMMON = yaml.safe_load((PVE / "common/tasks/main.yml").read_text())
FREENAS = yaml.safe_load((PVE / "freenas_iscsi/tasks/plugin_v2.yml").read_text())
SERVICES = yaml.safe_load((PVE / "common/defaults/main.yml").read_text())["pve_iscsi_services"]
PIN = yaml.safe_load((PVE / "freenas_iscsi/defaults/main.yml").read_text())["freenas_proxmox_version"]
OMIT = "__omit_for_test__"

needs_dpkg = pytest.mark.skipif(shutil.which("dpkg-query") is None, reason="dpkg is not installed")


def task(tasks: list[dict], name: str) -> dict:
    matches = [t for t in tasks if t.get("name") == name]
    assert len(matches) == 1, f"expected exactly one task named {name!r}"
    return matches[0]


def evaluate(condition: str, variables: dict) -> bool:
    loader = DataLoader()
    conditional = Conditional(loader=loader)
    conditional.when = [condition]
    return conditional.evaluate_conditional(Templar(loader=loader, variables=variables), variables)


def run_module(name: str, args: dict, env: dict | None = None) -> dict:
    result = subprocess.run(
        [sys.executable, "-m", f"ansible.modules.{name}"],
        input=json.dumps({"ANSIBLE_MODULE_ARGS": args}),
        capture_output=True,
        text=True,
        env={**os.environ, **(env or {})},
        timeout=60,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    return json.loads(result.stdout)


def dpkg_admindir(tmp_path: Path, status: str | None) -> dict:
    """A throwaway dpkg database, selected through DPKG_ADMINDIR."""
    admindir = tmp_path / "dpkg"
    for sub in ("info", "updates", "triggers"):
        (admindir / sub).mkdir(parents=True)
    (admindir / "available").touch()
    (admindir / "status").write_text(
        ""
        if status is None
        else (
            f"Package: freenas-proxmox\nStatus: {status}\nMaintainer: test <test@example.invalid>\n"
            "Architecture: all\nVersion: 2.4.0-1\nDescription: test\n\n"
        )
    )
    return {"DPKG_ADMINDIR": str(admindir)}


def install_would_run(tmp_path: Path, status: str | None, pin: str) -> bool:
    check = task(FREENAS, "Read the installed freenas-proxmox version")
    argv = check["ansible.builtin.command"]["argv"]
    result = subprocess.run(
        argv,
        capture_output=True,
        text=True,
        env={**os.environ, **dpkg_admindir(tmp_path, status)},
        timeout=60,
    )
    registered = {"rc": result.returncode, "stdout": result.stdout.rstrip("\r\n")}
    assert not evaluate(check["failed_when"], {"freenas_proxmox_installed": registered}), result.stderr
    install = task(FREENAS, "Install freenas-proxmox package")
    return evaluate(
        install["when"],
        {"freenas_proxmox_installed": registered, "freenas_proxmox_version": pin},
    )


@needs_dpkg
@pytest.mark.parametrize(
    ("status", "pin", "expected"),
    [
        ("hold ok installed", "2.4.0-1", False),  # pve and pve2 today
        ("install ok installed", "2.4.0-1", False),
        ("hold ok installed", "2.5.0-1", True),  # the pin moved
        ("deinstall ok config-files", "2.4.0-1", True),  # removed, version remains
        (None, "2.4.0-1", True),  # fresh node
    ],
)
def test_install_runs_only_when_the_version_differs(
    tmp_path: Path, status: str | None, pin: str, expected: bool
) -> None:
    assert install_would_run(tmp_path, status, pin) is expected


def test_fixture_version_is_the_shipped_pin() -> None:
    assert PIN == "2.4.0-1", "the pin moved: update the fixture versions in this file"


def test_version_read_never_reports_changed_and_runs_in_check_mode() -> None:
    check = task(FREENAS, "Read the installed freenas-proxmox version")
    assert check["changed_when"] is False
    assert check["check_mode"] is False


def test_version_read_fails_on_a_real_dpkg_error() -> None:
    check = task(FREENAS, "Read the installed freenas-proxmox version")
    assert evaluate(check["failed_when"], {"freenas_proxmox_installed": {"rc": 2}})


def test_package_is_never_unheld_and_install_can_override_the_hold() -> None:
    selections = [
        t["ansible.builtin.dpkg_selections"]["selection"]
        for t in FREENAS
        if "ansible.builtin.dpkg_selections" in t
    ]
    assert selections == ["hold"], "an unhold reports changed every run and drops the protection"
    names = [t["name"] for t in FREENAS]
    install = task(FREENAS, "Install freenas-proxmox package")
    assert install["ansible.builtin.apt"]["allow_change_held_packages"] is True
    hold = task(FREENAS, "Hold freenas-proxmox against blanket apt upgrades")
    assert names.index(install["name"]) < names.index(hold["name"])
    assert "when" not in hold, "a hold removed by hand has to come back"


@needs_dpkg
@pytest.mark.parametrize(
    ("status", "changed"), [("hold ok installed", False), ("install ok installed", True)]
)
def test_hold_reports_changed_only_when_it_is_missing(
    tmp_path: Path, status: str, changed: bool
) -> None:
    args = task(FREENAS, "Hold freenas-proxmox against blanket apt upgrades")[
        "ansible.builtin.dpkg_selections"
    ]
    result = run_module(
        "dpkg_selections", {**args, "_ansible_check_mode": True}, dpkg_admindir(tmp_path, status)
    )
    assert result["changed"] is changed


def service_states(tmp_path: Path, *, node: bool = False, session: bool = False) -> dict[str, str]:
    """Run the real find task on stand-in directories, then template each state."""
    args = dict(task(COMMON, "Check whether open-iscsi has any targets to log in to")["ansible.builtin.find"])
    assert args["paths"] == ["/etc/iscsi/nodes", "/sys/class/iscsi_session"]
    nodes, sessions = tmp_path / "nodes", tmp_path / "iscsi_session"
    nodes.mkdir()
    sessions.mkdir()
    if node:
        (nodes / "iqn.2005-10.org.example:target").mkdir()
    if session:
        # Entries under /sys/class are symlinks to the device directory.
        device = tmp_path / "device"
        device.mkdir()
        (sessions / "session1").symlink_to(device)
    found = run_module("find", {**args, "paths": [str(nodes), str(sessions)]})
    assert found["changed"] is False

    module = task(COMMON, "Enable iSCSI and multipath services")["ansible.builtin.systemd"]
    assert module["enabled"] is True
    return {
        item: Templar(
            loader=DataLoader(),
            variables={"item": item, "pve_iscsi_targets": found, "omit": OMIT},
        ).template(module["state"])
        for item in SERVICES
    }


def test_open_iscsi_is_not_started_without_targets(tmp_path: Path) -> None:
    assert service_states(tmp_path) == {"iscsid": "started", "open-iscsi": OMIT, "multipathd": "started"}


@pytest.mark.parametrize("present", ["node", "session"])
def test_open_iscsi_is_started_when_the_unit_condition_holds(tmp_path: Path, present: str) -> None:
    assert set(service_states(tmp_path, **{present: True}).values()) == {"started"}
