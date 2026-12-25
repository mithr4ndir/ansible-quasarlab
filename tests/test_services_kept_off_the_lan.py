"""Services without a login that nobody uses from another host stay closed."""

from pathlib import Path

import yaml

REPO = Path(__file__).resolve().parents[1]


def test_openrgb_only_answers_the_host_itself():
    tasks = yaml.safe_load((REPO / "roles/pve/openrgb/tasks/main.yml").read_text())
    block = next(task["block"] for task in tasks if "block" in task)
    content = next(t["ansible.builtin.copy"]["content"] for t in block if "ansible.builtin.copy" in t)
    settings = [line for line in content.splitlines() if line and not line.startswith("#")]
    assert settings == ["[Service]", "IPAddressDeny=any", "IPAddressAllow=localhost"]


def test_pve2_gets_the_openrgb_role():
    plays = yaml.safe_load((REPO / "playbooks/proxmox.yml").read_text())
    roles = [r["role"] for p in plays if p["hosts"] == "pve2" for r in p["roles"]]
    assert "pve/openrgb" in roles


def test_the_command_center_runs_no_iperf3_server():
    tasks = yaml.safe_load((REPO / "roles/cmd_center/tasks/packages.yml").read_text())
    unit = next(t["ansible.builtin.systemd"] for t in tasks if "iperf3" in str(t.get("ansible.builtin.systemd")))
    assert unit["state"] == "stopped"
    assert unit["enabled"] is False
