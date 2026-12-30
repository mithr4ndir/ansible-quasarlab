#!/usr/bin/env python3
"""Drive wear (SSD endurance) for node_exporter's textfile collector.

Until this existed no smart_* metric carried any wear: zfs-smart-textfile.sh on
the NAS reads health, temperature, CRC and reallocated sectors from /dev/sd?
only, so its NVMe drives were never read at all, and the PVE hosts had no SMART
collector. This reads `smartctl -j` (JSON, so no column scraping) for every
device in DW_DEVICES and writes drive_wear.prom next to the other textfiles.

What each drive can honestly report:

NVMe (the NAS SN850X pair and boot drive, the SN750 in pve and pve2): the
health log is standard, so percentage_used, available_spare, its threshold,
data_units_written and media_errors mean the same thing on every model.
data_units_written counts thousands of 512-byte units (NVMe base spec), hence
the 512000.

SATA attributes are vendor-defined, so they are read only for models whose
meaning is known, from smartmontools' drivedb (smartctl -P showall, 7.5):
  WD Blue SA510   241 Host_Writes_GiB, 173 Average_PE_Cycles_TLC,
                  233 NAND_GB_Written_TLC. On firmware 530400WD 241 (and
                  power-on hours) are wrong, so 241 carries reliable="false";
                  173 is the wear signal and 233 agrees with it.
  Inland SATA SSD Phison controller; drivedb has no entry for this model, so
                  241 is read as Phison's Lifetime_Writes_GiB. Its life counter,
                  169, reads 100 on every drive after 16k hours and 30+ TiB
                  written: it is exported with reliable="false" and must not be
                  alerted on.
An unknown model gets no vendor attributes rather than a guess.

Every ATA and NVMe drive also gets the drive_* metrics (health verdict,
temperature, hours, reallocated sectors, cable errors), which mean the same on
all of them. The NAS has most of these as smart_* too, from zfs-smart-textfile.sh.

Only local ATA and NVMe devices are read. On a PVE host most /dev/sd? are iSCSI
LUNs from the NAS: those are recognised in sysfs and not opened at all. The same
goes for removable USB sticks, which have no wear to report. Any other protocol
is skipped rather than reported as unreadable.

Metric names deliberately differ from zfs-smart-textfile.sh's, which writes the
same directory: node_exporter rejects a metric family whose HELP differs
between files.
"""

from __future__ import annotations

import glob
import json
import os
import subprocess
import sys
import tempfile
import time
from pathlib import Path

SMARTCTL = os.environ.get("DW_SMARTCTL", "smartctl")
DEVICES = os.environ.get("DW_DEVICES", "/dev/nvme?n1 /dev/sd?").split()
SYS_BLOCK = Path(os.environ.get("DW_SYS_BLOCK", "/sys/block"))
OUT_DIR = Path(os.environ.get("TEXTFILE_DIR", "/var/lib/node_exporter/textfiles"))
OUT = OUT_DIR / "drive_wear.prom"

GIB = 2**30
GB = 10**9

# name -> (type, help)
METRICS = {
    "smart_nvme_percentage_used": ("gauge", "NVMe percentage used: vendor estimate of rated endurance consumed, may exceed 100."),
    "smart_nvme_available_spare_percent": ("gauge", "NVMe available spare capacity, percent."),
    "smart_nvme_available_spare_threshold_percent": ("gauge", "NVMe available spare threshold, percent; below it the drive raises a critical warning."),
    "smart_nvme_data_written_bytes": ("counter", "NVMe host data written (data_units_written x 512000)."),
    "smart_nvme_media_errors_total": ("counter", "NVMe unrecovered data integrity errors."),
    "smart_nvme_power_on_hours": ("counter", "NVMe power on hours."),
    "smart_ata_host_written_bytes": ("counter", "SATA host writes from attribute 241 (GiB per smartmontools drivedb for WD SA510 and Phison). reliable=false: the counter is known to be wrong on that model."),
    "smart_ata_nand_written_bytes": ("counter", "SATA NAND writes from attribute 233 (NAND_GB_Written_TLC, WD SA510)."),
    "smart_ata_average_erase_count": ("gauge", "SATA average program/erase cycles per block (attribute 173, WD SA510)."),
    "smart_ata_life_remaining_percent": ("gauge", "SATA vendor life-left counter. reliable=false means it is known not to move; do not alert on it."),
    "drive_health_passed": ("gauge", "The drive's own overall health verdict: 1 passed, 0 failing."),
    "drive_temperature_celsius": ("gauge", "Current drive temperature."),
    "drive_temperature_limit_celsius": ("gauge", "Maximum operating temperature for the drive model (datasheet, or the drive's own warning threshold)."),
    "drive_power_on_hours": ("counter", "Power on hours. Wrong on WD Blue SA510 firmware 530400WD."),
    "drive_reallocated_sectors": ("gauge", "SATA raw count of reallocated sectors (attribute 5)."),
    "drive_crc_errors_total": ("counter", "SATA interface CRC errors over the drive's life (attribute 199): cable or connector."),
    "drive_wear_scrape_ok": ("gauge", "Whether smartctl returned usable data for the device."),
    "drive_wear_last_run_timestamp_seconds": ("gauge", "Unix time of the last completed run."),
}

# model prefix -> {metric: (attribute id, multiplier, extra labels)}
ATA_MODELS = {
    # Firmware 530400WD: 241 reads the same on sdf and sdg (42333 GiB) and
    # power-on hours are a tenth of the pool's age, so host writes are not
    # credible. 173 and 233 are: NAND writes track average P/E cycles x 4 TB
    # within 2-5% on all three drives. 173 is the WD wear signal.
    "WD Blue SA510": {
        "smart_ata_host_written_bytes": (241, GIB, {"reliable": "false"}),
        "smart_ata_nand_written_bytes": (233, GB, {}),
        "smart_ata_average_erase_count": (173, 1, {}),
    },
    "Inland SATA SSD": {
        "smart_ata_host_written_bytes": (241, GIB, {}),
        "smart_ata_life_remaining_percent": (169, 1, {"reliable": "false"}),
    },
}


# model prefix -> maximum operating temperature in Celsius, as the drive
# reports it. From the manufacturer's datasheet unless noted, and never above
# what the drive itself declares. A model that is missing here exports no limit,
# which the DriveTemperatureLimitUnknown alert reports: look it up, do not guess.
# The Inland SATA SSD is left out on purpose: its sensor always reads 40.
TEMP_LIMITS = {
    "WDC WD120EFGX": 65,         # WD Red Plus datasheet; ATA statistics page 5 agrees
    "WD Blue SA510": 70,         # SA510 datasheet; the drive counts over 65 as over-temperature
    "WD_BLACK SN850X": 85,       # SN850X datasheet; NVMe warning threshold is 90
    "WDC WDS100T2B0C": 70,       # SN550 datasheet; NVMe warning threshold is 80
    "Samsung SSD 870 QVO": 70,   # datasheet rev 1.1; SCT limit agrees
    "Samsung SSD 860 QVO": 70,   # datasheet rev 1.0; SCT limit agrees
    "Samsung SSD 850 EVO": 70,   # M.2 datasheet; SCT limit of the SATA drive agrees
    "YSR128GHLCV": 70,           # no public datasheet: NVMe warning threshold
    "NE-512": 90,                # no public datasheet: NVMe warning threshold
}


def esc(v: str) -> str:
    return v.replace("\\", "\\\\").replace('"', '\\"').replace("\n", " ")


def fmt(labels: dict[str, str]) -> str:
    return "{" + ",".join(f'{k}="{esc(str(v))}"' for k, v in labels.items()) + "}"


def read(dev: str) -> dict | None:
    """smartctl JSON, or None when the device could not be read at all."""
    try:
        p = subprocess.run([SMARTCTL, "-j", "-i", "-A", "-H", dev],
                           capture_output=True, text=True, timeout=30)
    except (OSError, subprocess.TimeoutExpired):
        return None
    # Exit bits 0-1: bad arguments or the device did not open. Higher bits are
    # findings (failing health, error log entries) that come with full output.
    if p.returncode & 3:
        return None
    try:
        return json.loads(p.stdout)
    except json.JSONDecodeError:
        return None


def is_iscsi(name: str) -> bool:
    """A LUN's sysfs path runs through its iSCSI session."""
    return "/session" in os.path.realpath(SYS_BLOCK / name)


def is_usb_stick(name: str) -> bool:
    """Removable media on USB, such as the virtual stick of a remote KVM.

    USB hard drives are not flagged removable, so they are still read. If the
    flag cannot be read, the device is kept: a false alert beats a missed drive.
    """
    if "/usb" not in os.path.realpath(SYS_BLOCK / name):
        return False
    try:
        return (SYS_BLOCK / name / "removable").read_text().strip() == "1"
    except OSError:
        return False


def common(data: dict, attrs: dict) -> dict[str, int]:
    """What every ATA and NVMe drive reports the same way."""
    def raw(attr_id: int):
        return ((attrs.get(attr_id) or {}).get("raw") or {}).get("value")

    passed = (data.get("smart_status") or {}).get("passed")
    found = {
        "drive_health_passed": int(passed) if isinstance(passed, bool) else None,
        "drive_temperature_celsius": (data.get("temperature") or {}).get("current"),
        "drive_power_on_hours": (data.get("power_on_time") or {}).get("hours"),
        "drive_reallocated_sectors": raw(5),
        "drive_crc_errors_total": raw(199),
    }
    return {k: v for k, v in found.items() if isinstance(v, int)}


def collect() -> list[str]:
    samples: dict[str, list[str]] = {name: [] for name in METRICS}
    devices: list[str] = []
    for pattern in DEVICES:
        devices.extend(sorted(glob.glob(pattern)))
    for dev in devices:
        name = os.path.basename(dev)
        if is_iscsi(name) or is_usb_stick(name):
            continue
        data = read(dev)
        if data is None:
            samples["drive_wear_scrape_ok"].append(f'{{device="{esc(name)}"}} 0')
            continue
        protocol = (data.get("device") or {}).get("protocol", "")
        if protocol not in ("ATA", "NVMe"):
            continue
        samples["drive_wear_scrape_ok"].append(f'{{device="{esc(name)}"}} 1')
        lbl = {"device": name, "model": data.get("model_name", "unknown"),
               "serial": data.get("serial_number", "unknown")}
        attrs = {a.get("id"): a for a in (data.get("ata_smart_attributes") or {}).get("table", [])}
        for metric, value in common(data, attrs).items():
            samples[metric].append(f"{fmt(lbl)} {value}")
        limit = next((v for prefix, v in TEMP_LIMITS.items() if lbl["model"].startswith(prefix)), None)
        if limit is not None:
            samples["drive_temperature_limit_celsius"].append(f"{fmt(lbl)} {limit}")
        if protocol == "NVMe":
            log = data.get("nvme_smart_health_information_log") or {}
            for metric, key, mult in (
                ("smart_nvme_percentage_used", "percentage_used", 1),
                ("smart_nvme_available_spare_percent", "available_spare", 1),
                ("smart_nvme_available_spare_threshold_percent", "available_spare_threshold", 1),
                ("smart_nvme_data_written_bytes", "data_units_written", 512000),
                ("smart_nvme_media_errors_total", "media_errors", 1),
                ("smart_nvme_power_on_hours", "power_on_hours", 1),
            ):
                if isinstance(log.get(key), int):
                    samples[metric].append(f"{fmt(lbl)} {log[key] * mult}")
            continue
        spec = next((v for prefix, v in ATA_MODELS.items() if lbl["model"].startswith(prefix)), {})
        for metric, (attr_id, mult, extra) in spec.items():
            raw = ((attrs.get(attr_id) or {}).get("raw") or {}).get("value")
            if isinstance(raw, int):
                samples[metric].append(f"{fmt({**lbl, **extra})} {raw * mult}")
    samples["drive_wear_last_run_timestamp_seconds"].append(f" {int(time.time())}")

    lines: list[str] = []
    for metric, (mtype, help_text) in METRICS.items():
        lines.append(f"# HELP {metric} {help_text}")
        lines.append(f"# TYPE {metric} {mtype}")
        lines.extend(f"{metric}{s}" if not s.startswith(" ") else f"{metric}{s}" for s in samples[metric])
    return lines


def main() -> int:
    text = "\n".join(collect()) + "\n"
    # Atomic: node_exporter reads the directory on every scrape.
    fd, tmp = tempfile.mkstemp(dir=OUT_DIR, prefix=".drive_wear.")
    try:
        with os.fdopen(fd, "w") as f:
            f.write(text)
        os.chmod(tmp, 0o644)
        os.replace(tmp, OUT)
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise
    return 0


if __name__ == "__main__":
    sys.exit(main())
