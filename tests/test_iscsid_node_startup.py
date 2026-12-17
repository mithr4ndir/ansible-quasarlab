"""iscsid.conf node.startup must have exactly one value across the PVE roles.

roles/pve/common renders /etc/iscsi/iscsid.conf from a template whose
node.startup comes from pve_iscsi_node_startup, and notifies "Restart iSCSI".
roles/pve/truenas_plugin then sets the same line to `manual` with lineinfile,
on every PVE host. When the two disagree, every hourly ansible-proxmox run
rewrites the file twice and restarts iscsid on both nodes. That happened every
hour from 2026-12-15 to 2026-12-17; under a 1.2 GB/s guest read the 07:16Z
restart on 2026-12-17 dropped an iSCSI connection (ISCSI_ERR_TCP_CONN_CLOSE)
and fired HostIscsiConnectionErrors.
"""

from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[1]
COMMON_DEFAULTS = ROOT / "roles/pve/common/defaults/main.yml"
COMMON_TEMPLATE = ROOT / "roles/pve/common/templates/iscsid.conf.j2"
PLUGIN_ISCSI_BOOT = ROOT / "roles/pve/truenas_plugin/tasks/iscsi_boot.yml"


def _plugin_node_startup_line() -> str:
    tasks = yaml.safe_load(PLUGIN_ISCSI_BOOT.read_text())
    lines = [
        t["ansible.builtin.lineinfile"]["line"]
        for t in tasks
        if "ansible.builtin.lineinfile" in t
        and "node" in t["ansible.builtin.lineinfile"].get("regexp", "")
    ]
    assert len(lines) == 1, lines
    return lines[0]


def test_common_default_matches_what_the_plugin_role_enforces():
    default = yaml.safe_load(COMMON_DEFAULTS.read_text())["pve_iscsi_node_startup"]
    assert f"node.startup = {default}" == _plugin_node_startup_line()


def test_the_template_renders_node_startup_from_the_variable():
    assert "node.startup = {{ pve_iscsi_node_startup }}" in COMMON_TEMPLATE.read_text()


def test_no_inventory_vars_override_node_startup():
    hits = []
    for base in ("inventory", "group_vars", "host_vars"):
        for f in (ROOT / base).rglob("*.y*ml") if (ROOT / base).exists() else []:
            if "pve_iscsi_node_startup" in f.read_text(errors="ignore"):
                hits.append(str(f.relative_to(ROOT)))
    assert hits == []
