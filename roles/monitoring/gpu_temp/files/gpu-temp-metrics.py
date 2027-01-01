#!/usr/bin/env python3
"""NVIDIA GPU temperature for node_exporter's textfile collector, no driver.

pve2's card only shows the host console, and the NVIDIA and nouveau drivers
stay blacklisted there, so there is no nvidia-smi and no hwmon sensor. This
maps the card's registers read-only through sysfs and reads the temperature
register that nouveau uses on Pascal and later (gp100_temp_get): 0x020460,
bit 29 = reading valid, bits 3 to 16 = degrees C times 256.

Only chips in CHIPSETS are read: the register means something else on others.
Checked on a TU102 (chipset 0x162), which read 49 C idle.

A card that a driver owns is left alone. nvidia-smi reports it there, and
under vfio-pci it belongs to a VM. A sleeping card answers all ones, so it is
reported as unreadable, never as a temperature.
"""

from __future__ import annotations

import mmap
import os
import struct
import sys
from pathlib import Path

PCI_DEVICES = Path(os.environ.get("PCI_DEVICES", "/sys/bus/pci/devices"))
TEXTFILE_DIR = Path(os.environ.get("TEXTFILE_DIR", "/var/lib/node_exporter/textfiles"))
NVIDIA = "0x10de"
DISPLAY_CLASS = "0x03"
CHIP_ID = 0x0
TEMPERATURE = 0x020460
VALID = 0x20000000
MAP_BYTES = 0x21000
CHIPSETS = {0x162}


def decode(chip_id: int, register: int) -> float | None:
    """Degrees C, or None when the card did not give a usable reading."""
    if chip_id == 0xFFFFFFFF or (chip_id >> 20) & 0x1FF not in CHIPSETS:
        return None
    if register == 0xFFFFFFFF or not register & VALID:
        return None
    return (register & 0x1FFF8) / 256


def read_card(device: Path) -> float | None:
    if (device / "driver").exists():
        return None
    try:
        fd = os.open(device / "resource0", os.O_RDONLY | os.O_SYNC)
        try:
            with mmap.mmap(fd, MAP_BYTES, mmap.MAP_SHARED, mmap.PROT_READ) as regs:
                chip_id, register = (
                    struct.unpack("<I", regs[at : at + 4])[0] for at in (CHIP_ID, TEMPERATURE)
                )
        finally:
            os.close(fd)
    except (OSError, ValueError) as error:
        print(f"{device.name}: {error}", file=sys.stderr)
        return None
    return decode(chip_id, register)


def cards() -> list[Path]:
    return sorted(
        device
        for device in PCI_DEVICES.iterdir()
        if (device / "vendor").read_text().strip() == NVIDIA
        and (device / "class").read_text().startswith(DISPLAY_CLASS)
    )


def render(readings: dict[str, float | None]) -> str:
    lines = [
        "# HELP gpu_temperature_celsius GPU core temperature, read from the card without a driver.",
        "# TYPE gpu_temperature_celsius gauge",
        *(f'gpu_temperature_celsius{{pci="{p}"}} {t:.1f}' for p, t in readings.items() if t is not None),
        "# HELP gpu_temperature_readable 1 when the card gave a temperature, 0 when it did not answer.",
        "# TYPE gpu_temperature_readable gauge",
        *(f'gpu_temperature_readable{{pci="{p}"}} {int(t is not None)}' for p, t in readings.items()),
    ]
    return "\n".join(lines) + "\n"


def main() -> None:
    text = render({device.name: read_card(device) for device in cards()})
    target = TEXTFILE_DIR / "gpu_temp.prom"
    partial = target.with_suffix(".prom.tmp")
    partial.write_text(text)
    partial.chmod(0o644)
    partial.replace(target)


if __name__ == "__main__":
    main()
