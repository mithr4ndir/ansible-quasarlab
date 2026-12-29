"""An IP KVM's empty virtual USB stick is not a drive; a dead SATA disk still is."""

from __future__ import annotations

import os
import subprocess
from pathlib import Path

import pytest
import yaml

SCRIPT = Path(__file__).resolve().parents[1] / "roles/truenas/files/zfs-smart-textfile.sh"


@pytest.mark.parametrize(("bus", "size", "reported"), [
    ("usb3/3-8/host9", 0, False),       # the KVM's empty stick
    ("usb3/3-8/host9", 1000, True),     # a real USB disk
    ("ata4/host3", 0, True),            # a SATA disk that lost its size
])
def test_only_an_empty_usb_device_is_skipped(tmp_path: Path, bus: str, size: int, reported: bool) -> None:
    disk = tmp_path / "devices" / bus / "block/sde"
    for path in (disk, tmp_path / "class", tmp_path / "bin", tmp_path / "dev", tmp_path / "out"):
        path.mkdir(parents=True)
    (disk / "size").write_text(f"{size}\n", encoding="utf-8")
    (tmp_path / "class/sde").symlink_to(disk)
    (tmp_path / "dev/sde").touch()
    for name, body in {"smartctl": "exit 1", "zpool": "exit 0", "zfs": "exit 0"}.items():
        stub = tmp_path / "bin" / name
        stub.write_text(f"#!/bin/sh\n{body}\n", encoding="utf-8")
        stub.chmod(0o755)
    subprocess.run(["bash", str(SCRIPT)], check=False, capture_output=True, timeout=30, env={
        **os.environ, "PATH": f"{tmp_path / 'bin'}:{os.environ['PATH']}",
        "TEXTFILE_DIR": str(tmp_path / "out"), "SYS_CLASS_BLOCK": str(tmp_path / "class"),
        "SMART_DEV_GLOB": str(tmp_path / "dev/sd?")})
    out = (tmp_path / "out/zfs_smart.prom").read_text(encoding="utf-8")
    assert "smart_devices_total 0" in out
    assert any(line.startswith("smart_scrape_ok{") for line in out.splitlines()) is reported


@pytest.mark.parametrize(("bus", "size", "listed"), [
    ("usb3/3-8/host9", 0, False), ("usb3/3-8/host9", 1000, True), ("ata4/host3", 0, True)])
def test_role_discovery_uses_the_same_rule(tmp_path: Path, bus: str, size: int, listed: bool) -> None:
    tasks = yaml.safe_load((SCRIPT.parents[1] / "tasks/main.yml").read_text(encoding="utf-8"))
    cmd = next(t for t in tasks if t["name"] == "Discover attached SATA disks")["ansible.builtin.shell"]["cmd"]
    disk = tmp_path / "devices" / bus / "block/sde"
    for path in (disk, tmp_path / "class", tmp_path / "dev"):
        path.mkdir(parents=True)
    (disk / "size").write_text(f"{size}\n", encoding="utf-8")
    (tmp_path / "class/sde").symlink_to(disk)
    (tmp_path / "dev/sde").touch()
    cmd = cmd.replace("/sys/class/block", str(tmp_path / "class")).replace("/dev/sd?", str(tmp_path / "dev/sd?"))
    result = subprocess.run(["bash", "-c", cmd], check=True, capture_output=True, text=True, timeout=30)
    assert result.stdout.split() == ([str(tmp_path / "dev/sde")] if listed else [])
