"""The drive wear collector reports the endurance the drives really have left.

Runs roles/monitoring/drive_wear/files/drive-wear-metrics.py against a stub
smartctl that replays `smartctl -j -i -A -H` output captured from the live
drives on 2026-12-17 (tests/fixtures/drive_wear): the NAS NVMe (two WD_BLACK
SN850X at 2% / 103 TB and 0% / 11 TB, the YSR128 boot drive at 9%), the NAS
SATA (three WD Blue SA510 with average PE cycles 41, 34 and 74, five Inland
SATA SSDs whose life counter, attribute 169, reads 100 on every drive), and the
NVMe in pve and pve2 (WD SN750, 2% and 0%).

Until this collector, no smart_* metric carried any wear at all.
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parent.parent
SCRIPT = REPO / "roles" / "monitoring" / "drive_wear" / "files" / "drive-wear-metrics.py"
FIXTURES = REPO / "tests" / "fixtures" / "drive_wear"

LINE = re.compile(r'^([a-zA-Z_:][a-zA-Z0-9_:]*)(\{[^}]*\})? (\S+)$')


def stub_smartctl(tmp_path: Path, host: str, overrides: dict[str, tuple[int, str]] | None = None) -> Path:
    """A smartctl that answers from the fixture of the same device name."""
    overrides = overrides or {}
    stub = tmp_path / "smartctl"
    table = {name: list(v) for name, v in overrides.items()}
    stub.write_text(
        "#!/usr/bin/env python3\n"
        "import json, sys, pathlib\n"
        f"table = {json.dumps(table)}\n"
        "dev = pathlib.Path(sys.argv[-1]).name\n"
        "if dev in table:\n"
        "    rc, out = table[dev]\n"
        "    sys.stdout.write(out)\n"
        "    sys.exit(rc)\n"
        f"f = pathlib.Path({str(FIXTURES)!r}) / f'{host}-{{dev}}.json'\n"
        "if not f.exists():\n"
        "    sys.exit(2)\n"
        "data = json.loads(f.read_text())\n"
        "sys.stdout.write(json.dumps(data))\n"
        "sys.exit(data['smartctl']['exit_status'])\n"
    )
    stub.chmod(0o755)
    return stub


def run(tmp_path: Path, host: str, devices: list[str], overrides=None) -> tuple[str, dict]:
    dev_dir = tmp_path / "dev"
    dev_dir.mkdir(exist_ok=True)
    for d in devices:
        (dev_dir / d).touch()
    out_dir = tmp_path / "textfiles"
    out_dir.mkdir(exist_ok=True)
    env = dict(os.environ)
    env.update(
        TEXTFILE_DIR=str(out_dir),
        DW_SMARTCTL=str(stub_smartctl(tmp_path, host, overrides)),
        DW_DEVICES=f"{dev_dir}/nvme?n1 {dev_dir}/sd?",
    )
    subprocess.run([sys.executable, str(SCRIPT)], env=env, check=True, timeout=60)
    text = (out_dir / "drive_wear.prom").read_text()
    samples: dict = {}
    for line in text.splitlines():
        if not line or line.startswith("#"):
            continue
        m = LINE.match(line)
        assert m, f"unparseable line: {line!r}"
        labels = dict(re.findall(r'(\w+)="([^"]*)"', m.group(2) or ""))
        samples[(m.group(1), labels.get("device"))] = (labels, float(m.group(3)))
    return text, samples


NAS = ["sda", "sdb", "sdc", "sdd", "sde", "sdf", "sdg", "sdh", "nvme0n1", "nvme1n1", "nvme2n1"]


def test_nas_nvme_wear_matches_the_live_drives(tmp_path):
    _, s = run(tmp_path, "truenas", NAS)
    assert s[("smart_nvme_percentage_used", "nvme0n1")][1] == 2
    assert s[("smart_nvme_percentage_used", "nvme1n1")][1] == 0
    assert s[("smart_nvme_percentage_used", "nvme2n1")][1] == 9
    # data_units_written counts thousands of 512-byte units.
    units = json.loads((FIXTURES / "truenas-nvme0n1.json").read_text())["nvme_smart_health_information_log"]["data_units_written"]
    assert s[("smart_nvme_data_written_bytes", "nvme0n1")][1] == units * 512000
    assert round(s[("smart_nvme_data_written_bytes", "nvme0n1")][1] / 1e12) == 103
    assert round(s[("smart_nvme_data_written_bytes", "nvme1n1")][1] / 1e12) == 11
    assert s[("smart_nvme_available_spare_percent", "nvme0n1")][1] == 100
    assert s[("smart_nvme_available_spare_threshold_percent", "nvme0n1")][1] == 10
    assert s[("smart_nvme_available_spare_threshold_percent", "nvme2n1")][1] == 5
    assert s[("smart_nvme_media_errors_total", "nvme0n1")][1] == 0
    labels = s[("smart_nvme_percentage_used", "nvme0n1")][0]
    assert labels == {"device": "nvme0n1", "model": "WD_BLACK SN850X 4000GB", "serial": "24160W805392"}


def test_pve_hosts_nvme_wear(tmp_path):
    _, s = run(tmp_path, "pve", ["nvme0n1"])
    assert s[("smart_nvme_percentage_used", "nvme0n1")][1] == 2
    assert s[("smart_nvme_percentage_used", "nvme0n1")][0]["model"] == "WDC WDS100T2B0C-00PXH0"
    (tmp_path / "pve2").mkdir()
    _, s2 = run(tmp_path / "pve2", "pve2", ["nvme0n1"])
    assert s2[("smart_nvme_percentage_used", "nvme0n1")][1] == 0


def test_wd_sa510_erase_count_nand_and_host_writes(tmp_path):
    _, s = run(tmp_path, "truenas", NAS)
    assert [s[("smart_ata_average_erase_count", d)][1] for d in ("sdf", "sdg", "sdh")] == [41, 34, 74]
    # 241 is Host_Writes_GiB and 233 NAND_GB_Written_TLC in smartmontools' drivedb.
    assert s[("smart_ata_host_written_bytes", "sdf")][1] == 42333 * 2**30
    assert s[("smart_ata_nand_written_bytes", "sdh")][1] == 302783 * 10**9


def test_wd_sa510_host_writes_marked_unreliable_erase_and_nand_trusted(tmp_path):
    """Firmware 530400WD reports the same 241 on sdf and sdg (42333 GiB) and
    power-on hours a tenth of the pool's age, so its host-write counter is not
    credible. 173 and 233 are: NAND writes track average P/E cycles x 4 TB
    within 2-5% on all three drives (171678 vs 164000 GB, 139546 vs 136000,
    302783 vs 296000), so 173 stays the WD wear signal and 233 is unlabelled."""
    _, s = run(tmp_path, "truenas", NAS)
    for d in ("sdf", "sdg", "sdh"):
        assert s[("smart_ata_host_written_bytes", d)][0].get("reliable") == "false"
        assert "reliable" not in s[("smart_ata_average_erase_count", d)][0]
        assert "reliable" not in s[("smart_ata_nand_written_bytes", d)][0]
    for d in ("sda", "sdb", "sdc", "sdd", "sde"):
        assert "reliable" not in s[("smart_ata_host_written_bytes", d)][0]
    for d, pe in (("sdf", 41), ("sdg", 34), ("sdh", 74)):
        nand = s[("smart_ata_nand_written_bytes", d)][1]
        assert 1.0 <= nand / (pe * 4000 * 10**9) <= 1.06


def test_inland_writes_exported_and_life_counter_marked_unreliable(tmp_path):
    _, s = run(tmp_path, "truenas", NAS)
    for d, gib in (("sda", 33200), ("sdb", 30921), ("sdc", 30654), ("sdd", 33207), ("sde", 31530)):
        assert s[("smart_ata_host_written_bytes", d)][1] == gib * 2**30
        labels, value = s[("smart_ata_life_remaining_percent", d)]
        assert value == 100
        assert labels["reliable"] == "false"
        # Inland drives have no erase count or NAND writes to report.
        assert ("smart_ata_average_erase_count", d) not in s
    # A drive whose counter is trusted would say so explicitly; none here is.
    assert all(l.get("reliable") == "false" for (n, _), (l, _v) in s.items() if n == "smart_ata_life_remaining_percent")


def test_power_on_hours_for_nvme(tmp_path):
    _, s = run(tmp_path, "truenas", NAS)
    assert s[("smart_nvme_power_on_hours", "nvme0n1")][1] == 16330


def test_unreadable_and_non_local_devices(tmp_path):
    iscsi = json.dumps({"smartctl": {"exit_status": 0}, "device": {"name": "/dev/sdb", "protocol": "SCSI"},
                        "model_name": "TrueNAS iSCSI Disk", "serial_number": "x"})
    _, s = run(tmp_path, "truenas", ["sda", "sdb", "nvme0n1"],
               overrides={"sda": (2, ""), "sdb": (0, iscsi)})
    assert s[("drive_wear_scrape_ok", "sda")][1] == 0
    assert ("smart_ata_host_written_bytes", "sda") not in s
    # A SCSI device (an iSCSI LUN on a PVE host) is neither ATA nor NVMe: skipped, not an error.
    assert not any(d == "sdb" for (_n, d) in s)
    assert s[("drive_wear_scrape_ok", "nvme0n1")][1] == 1


def test_exposition_is_valid_for_the_textfile_collector(tmp_path):
    text, _ = run(tmp_path, "truenas", NAS)
    helps = [l.split()[2] for l in text.splitlines() if l.startswith("# HELP")]
    assert len(helps) == len(set(helps)), "duplicate HELP lines break node_exporter's textfile collector"
    names = {l.split("{")[0].split(" ")[0] for l in text.splitlines() if l and not l.startswith("#")}
    assert names <= set(helps)
    # Names must not collide with zfs-smart-textfile.sh, which writes the same directory.
    old = (REPO / "roles" / "truenas" / "files" / "zfs-smart-textfile.sh").read_text()
    for n in names:
        assert f"# HELP {n} " not in old
    assert "drive_wear_last_run_timestamp_seconds" in names


def test_pve_reads_local_sata_by_id_and_never_the_iscsi_luns():
    defaults = (REPO / "roles" / "monitoring" / "drive_wear" / "defaults" / "main.yml").read_text()
    assert "else '/dev/nvme?n1 /dev/disk/by-id/ata-*' }}" in defaults


def ata(model: str, temp: int) -> tuple[int, str]:
    return 0, json.dumps({"device": {"protocol": "ATA"}, "model_name": model, "serial_number": "s",
                          "temperature": {"current": temp}})


@pytest.mark.parametrize(("model", "limit"), [
    ("WDC WD120EFGX-68CPHN0", 65), ("WD Blue SA510 2.5 4TB", 70), ("WD_BLACK SN850X 4000GB", 85),
    ("WDC WDS100T2B0C-00PXH0", 70), ("Samsung SSD 870 QVO 1TB", 70), ("Samsung SSD 860 QVO 1TB", 70),
    ("Samsung SSD 850 EVO 500GB", 70), ("YSR128GHLCV-E3C-1", 70), ("NE-512 2280", 90)])
def test_temperature_and_model_limit(tmp_path, model, limit):
    _, s = run(tmp_path, "truenas", ["sdc"], overrides={"sdc": ata(model, 51)})
    assert s[("drive_temperature_celsius", "sdc")][1] == 51
    assert s[("drive_temperature_limit_celsius", "sdc")][1] == limit


def test_unknown_model_has_a_temperature_but_no_guessed_limit(tmp_path):
    _, s = run(tmp_path, "truenas", ["sdc"], overrides={"sdc": ata("New Drive", 51)})
    assert s[("drive_temperature_celsius", "sdc")][1] == 51
    assert ("drive_temperature_limit_celsius", "sdc") not in s


def test_inland_fixed_sensor_is_not_exported(tmp_path):
    _, s = run(tmp_path, "truenas", ["sdc"], overrides={"sdc": ata("Inland SATA SSD", 40)})
    assert ("drive_temperature_celsius", "sdc") not in s
    assert s[("drive_wear_scrape_ok", "sdc")][1] == 1


def test_by_id_links_resolve_to_the_disk_and_skip_partitions(tmp_path):
    (tmp_path / "sda").touch()
    (tmp_path / "sda1").touch()
    ids = tmp_path / "by-id"
    ids.mkdir()
    (ids / "ata-Samsung_S1").symlink_to(tmp_path / "sda")
    (ids / "ata-Samsung_S1-part1").symlink_to(tmp_path / "sda1")
    out = tmp_path / "textfiles"
    out.mkdir()
    stub = stub_smartctl(tmp_path, "pve", {"sda": ata("Samsung SSD 870 QVO 1TB", 36)})
    subprocess.run([sys.executable, str(SCRIPT)], check=True, timeout=60, env={
        **os.environ, "TEXTFILE_DIR": str(out), "DW_SMARTCTL": str(stub), "DW_DEVICES": f"{ids}/ata-*"})
    text = (out / "drive_wear.prom").read_text()
    assert 'drive_temperature_celsius{device="sda",model="Samsung SSD 870 QVO 1TB",serial="s"} 36' in text
    assert "sda1" not in text
