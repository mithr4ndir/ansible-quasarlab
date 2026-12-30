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
        DW_SYS_BLOCK=str(tmp_path / "sys"),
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


SAMSUNG = {
    "smartctl": {"exit_status": 0}, "device": {"name": "/dev/sda", "protocol": "ATA"},
    "model_name": "Samsung SSD 860 QVO 1TB", "serial_number": "TESTSERIAL",
    "smart_status": {"passed": True}, "temperature": {"current": 38}, "power_on_time": {"hours": 37574},
    "ata_smart_attributes": {"table": [
        {"id": 5, "value": 100, "raw": {"value": 0}}, {"id": 177, "value": 95, "raw": {"value": 36}},
        {"id": 199, "value": 99, "raw": {"value": 682}}, {"id": 241, "value": 99, "raw": {"value": 43327943236}}]},
}


def test_sata_drive_in_a_pve_host_reports_health_but_no_guessed_wear(tmp_path):
    _, s = run(tmp_path, "pve", ["sda"], overrides={"sda": (0, json.dumps(SAMSUNG))})
    got = {n: v for (n, d), (_l, v) in s.items() if d == "sda"}
    assert got == {"drive_wear_scrape_ok": 1, "drive_health_passed": 1, "drive_temperature_celsius": 38,
                   "drive_temperature_limit_celsius": 70,
                   "drive_power_on_hours": 37574, "drive_reallocated_sectors": 0, "drive_crc_errors_total": 682}


def test_failing_drive_is_reported_as_failing(tmp_path):
    # smartctl sets exit bit 3 when the verdict is "failing"; the output is still complete.
    bad = {**SAMSUNG, "smart_status": {"passed": False}}
    _, s = run(tmp_path, "pve", ["sda"], overrides={"sda": (8, json.dumps(bad))})
    assert s[("drive_health_passed", "sda")][1] == 0


def test_missing_values_are_left_out_not_zero(tmp_path):
    bare = {k: v for k, v in SAMSUNG.items() if k not in ("smart_status", "temperature", "power_on_time", "ata_smart_attributes")}
    _, s = run(tmp_path, "pve", ["sda"], overrides={"sda": (0, json.dumps(bare))})
    assert {n for (n, d) in s if d == "sda"} == {"drive_wear_scrape_ok", "drive_temperature_limit_celsius"}


def test_real_drives_report_what_their_capture_holds(tmp_path):
    _, s = run(tmp_path, "truenas", NAS)
    seen = 0
    for d in NAS:
        data = json.loads((FIXTURES / f"truenas-{d}.json").read_text())
        for metric, want in (("drive_health_passed", (data.get("smart_status") or {}).get("passed")),
                             ("drive_temperature_celsius", (data.get("temperature") or {}).get("current"))):
            # Not every capture kept both fields.
            assert s.get((metric, d), (None, None))[1] == (None if want is None else int(want))
            seen += want is not None
    assert seen
    assert ("drive_crc_errors_total", "nvme0n1") not in s


def test_iscsi_luns_are_never_opened(tmp_path):
    """They would count as unreadable here, since the stub has no answer for sdb."""
    lun = tmp_path / "devices/platform/host9/session3/target9:0:0/9:0:0:1/block/sdb"
    disk = tmp_path / "devices/pci0000:00/ata1/host0/target0:0:0/0:0:0:0/block/sda"
    (tmp_path / "sys").mkdir()
    for p in (lun, disk):
        p.mkdir(parents=True)
        (tmp_path / "sys" / p.name).symlink_to(p)
    _, s = run(tmp_path, "pve", ["sda", "sdb"], overrides={"sda": (0, json.dumps(SAMSUNG))})
    assert ("drive_wear_scrape_ok", "sda") in s
    assert not any(d == "sdb" for (_n, d) in s)


def sysfs_disk(tmp_path: Path, name: str, bus: str, removable: str | None, size: str) -> None:
    disk = tmp_path / "devices/pci0000:00" / bus / "block" / name
    disk.mkdir(parents=True)
    (disk / "size").write_text(size + "\n")
    if removable is not None:
        (disk / "removable").write_text(removable + "\n")
    (tmp_path / "sys").mkdir(exist_ok=True)
    (tmp_path / "sys" / name).symlink_to(disk)


@pytest.mark.parametrize("size", ["0", "2097152"])
def test_removable_usb_sticks_are_skipped(tmp_path, size):
    """A remote KVM's virtual stick, without and with an image loaded. smartctl
    does not know its USB bridge, so it raised DriveWearScrapeFailed on pve."""
    sysfs_disk(tmp_path, "sda", "ata1/host0/target0:0:0/0:0:0:0", "0", "1953525168")
    sysfs_disk(tmp_path, "sdb", "0000:00:14.0/usb3/3-13/host9/target9:0:0/9:0:0:0", "1", size)
    _, s = run(tmp_path, "pve", ["sda", "sdb"], overrides={"sda": (0, json.dumps(SAMSUNG)), "sdb": (1, "")})
    assert s[("drive_wear_scrape_ok", "sda")][1] == 1
    assert not any(d == "sdb" for (_n, d) in s)


@pytest.mark.parametrize(("bus", "removable"), [
    ("0000:00:14.0/usb3/3-1/host9/target9:0:0/9:0:0:0", "0"),   # USB hard drive
    ("0000:00:14.0/usb3/3-1/host9/target9:0:0/9:0:0:0", None),  # flag cannot be read
    ("ata5/host4/target4:0:0/4:0:0:0", "1"),                    # hot-swap SATA bay
])
def test_other_unreadable_drives_are_still_reported(tmp_path, bus, removable):
    sysfs_disk(tmp_path, "sdb", bus, removable, "1953525168")
    _, s = run(tmp_path, "pve", ["sdb"], overrides={"sdb": (2, "")})
    assert s[("drive_wear_scrape_ok", "sdb")][1] == 0


def test_default_devices_include_local_sata_everywhere():
    defaults = (REPO / "roles" / "monitoring" / "drive_wear" / "defaults" / "main.yml").read_text()
    assert "monitoring_drive_wear_devices: /dev/nvme?n1 /dev/sd?\n" in defaults


@pytest.mark.parametrize(("model", "limit"), [
    ("WDC WD120EFGX-68CPHN0", 65), ("WD Blue SA510 2.5 4TB", 70), ("WD_BLACK SN850X 4000GB", 85),
    ("WDC WDS100T2B0C-00PXH0", 70), ("Samsung SSD 870 QVO 1TB", 70), ("Samsung SSD 860 QVO 1TB", 70),
    ("Samsung SSD 850 EVO 500GB", 70), ("YSR128GHLCV-E3C-1", 70), ("NE-512 2280", 90),
    ("Inland SATA SSD", None), ("New Drive", None)])
def test_temperature_limit_per_model_and_never_a_guess(tmp_path, model, limit):
    _, s = run(tmp_path, "truenas", ["sda"], overrides={"sda": (0, json.dumps({**SAMSUNG, "model_name": model}))})
    assert s[("drive_temperature_celsius", "sda")][1] == 38
    assert s.get(("drive_temperature_limit_celsius", "sda"), (None, None))[1] == limit
