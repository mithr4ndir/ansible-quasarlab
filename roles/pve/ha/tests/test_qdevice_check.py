"""A stopped QDevice daemon must not be mistaken for an unconfigured QDevice.

On 2026-12-08 unattended-upgrades upgraded corosync-qdevice (3.0.3-1 to
3.0.3-1+deb12u1) on pve2 at 11:22 UTC and on pve at 14:00 UTC. The upgrade
stopped the daemon and did not start it again, so the cluster lost its tie-break
vote on both nodes. The role decided "configured" by whether
`corosync-qdevice-tool -s` could reach the running daemon, so from 15:16 UTC
every hourly run treated the cluster as never set up and ran
`pvecm qdevice setup 192.168.1.16 --force`, which re-creates the QDevice from
scratch. It only failed because its ssh-copy-id step did.

Pinned here:
- "configured" comes from corosync.conf (cluster-wide, in /etc/pve), so a
  stopped or missing daemon cannot flip it.
- every node keeps corosync-qdevice enabled and started once configured, so the
  next upgrade that stops it self-heals within one run.
- the check is read-only and runs under --check, since `when:` reads it.

Run from the repo root:
    uv run --with pytest --with pyyaml --with jinja2 pytest roles/pve/ha/tests
"""

from __future__ import annotations

import shlex
import subprocess
from pathlib import Path

import jinja2
import pytest
import yaml

ROLE = Path(__file__).resolve().parents[1]
REPO = ROLE.parents[2]
TASKS = yaml.safe_load((ROLE / "tasks" / "main.yml").read_text())
# The live /etc/pve/corosync.conf on 2026-12-08, node names and addresses redacted.
CONFIGURED = REPO / "tests" / "fixtures" / "corosync-qdevice-20261208.conf"


def task(name: str) -> dict:
    matches = [t for t in TASKS if t.get("name") == name]
    assert len(matches) == 1, f"expected exactly one task named {name!r}"
    return matches[0]


def run_check(conf: Path, tmp_path: Path) -> str:
    """Render the real check command and run it with no corosync tools on PATH."""
    check = task("Check if QDevice is already configured")
    env = jinja2.Environment(undefined=jinja2.StrictUndefined)
    env.filters["quote"] = shlex.quote
    cmd = env.from_string(check["ansible.builtin.shell"]["cmd"]).render(ha_corosync_conf=str(conf))
    # An empty bin dir plus the coreutils the check may use: the daemon's
    # tooling is absent, exactly as if corosync-qdevice were stopped.
    result = subprocess.run(
        ["/bin/sh", "-c", cmd],
        capture_output=True,
        text=True,
        env={"PATH": f"{tmp_path}:/usr/bin:/bin"},
        check=True,
    )
    return result.stdout.strip()


def test_configured_cluster_reads_as_configured_while_daemon_is_down(tmp_path: Path) -> None:
    assert run_check(CONFIGURED, tmp_path) == "configured"


def test_cluster_without_a_qdevice_reads_as_not_configured(tmp_path: Path) -> None:
    conf = tmp_path / "corosync.conf"
    text = CONFIGURED.read_text()
    start = text.index("  device {")
    end = text.index("  provider:")
    conf.write_text(text[:start] + text[end:])
    assert "model: net" not in conf.read_text()
    assert run_check(conf, tmp_path) == "not_configured"


def test_check_does_not_depend_on_the_running_daemon() -> None:
    cmd = task("Check if QDevice is already configured")["ansible.builtin.shell"]["cmd"]
    assert "corosync-qdevice-tool" not in cmd


def test_check_runs_on_every_node_and_under_check_mode() -> None:
    check = task("Check if QDevice is already configured")
    assert "when" not in check, "every node needs the result to keep its own daemon running"
    assert check.get("check_mode") is False
    assert check.get("changed_when") is False


def test_every_node_keeps_the_daemon_running_once_configured() -> None:
    keep = task("Keep corosync-qdevice running on every node")
    module = keep["ansible.builtin.systemd"]
    assert module == {"name": "corosync-qdevice", "enabled": True, "state": "started"}
    assert keep["when"] == "qdevice_status.stdout == 'configured'"


def test_setup_still_runs_once_from_one_node_only() -> None:
    setup = task("Setup QDevice (one-time)")
    assert "inventory_hostname == 'pve'" in setup["when"]
    assert "qdevice_status.stdout == 'not_configured'" in setup["when"]


def test_retired_qdevice_is_not_set_up_again() -> None:
    """Without this gate the hourly run re-adds it to the three-node cluster."""
    defaults = yaml.safe_load((ROLE / "defaults" / "main.yml").read_text())
    assert defaults["ha_qdevice_enabled"] is False
    for name in ("Install corosync-qdevice package on PVE", "Setup QDevice (one-time)"):
        assert "ha_qdevice_enabled | bool" in task(name)["when"]


if __name__ == "__main__":
    raise SystemExit(pytest.main([__file__, "-q"]))
