"""roles/monitoring/gpu_temp: the register decoding and what gets exported."""

from __future__ import annotations

import importlib.util
import struct
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[1] / "roles/monitoring/gpu_temp/files/gpu-temp-metrics.py"
spec = importlib.util.spec_from_file_location("gpu_temp_metrics", SCRIPT)
gpu = importlib.util.module_from_spec(spec)
spec.loader.exec_module(gpu)

TU102 = 0x162000A1


def make_card(root: Path, name="0000:0a:00.0", chip=TU102, reg=0x20003150, cls="0x030000", vendor="0x10de"):
    device = root / name
    device.mkdir(parents=True)
    (device / "vendor").write_text(vendor + "\n")
    (device / "class").write_text(cls + "\n")
    bar = bytearray(0x21000)
    struct.pack_into("<I", bar, 0, chip)
    struct.pack_into("<I", bar, 0x020460, reg)
    (device / "resource0").write_bytes(bar)
    return device


@pytest.fixture
def run(tmp_path, monkeypatch):
    pci, out = tmp_path / "pci", tmp_path / "out"
    pci.mkdir()
    out.mkdir()
    monkeypatch.setattr(gpu, "PCI_DEVICES", pci)
    monkeypatch.setattr(gpu, "TEXTFILE_DIR", out)

    def go():
        gpu.main()
        assert [p.name for p in out.iterdir()] == ["gpu_temp.prom"]
        lines = (out / "gpu_temp.prom").read_text().splitlines()
        return [line for line in lines if not line.startswith("#")]

    return pci, go


def test_a_real_reading_from_the_card(run):
    pci, go = run
    make_card(pci)
    assert go() == [
        'gpu_temperature_celsius{pci="0000:0a:00.0"} 49.3',
        'gpu_temperature_readable{pci="0000:0a:00.0"} 1',
    ]


@pytest.mark.parametrize(
    "chip, reg",
    [
        (0xFFFFFFFF, 0xFFFFFFFF),  # asleep or off the bus: would decode as 512 C
        (TU102, 0xFFFFFFFF),
        (TU102, 0x00003150),  # valid bit not set
        (0x124000A1, 0x20003150),  # another chip, where the register may differ
    ],
)
def test_no_temperature_is_made_up(run, chip, reg):
    pci, go = run
    make_card(pci, chip=chip, reg=reg)
    assert go() == ['gpu_temperature_readable{pci="0000:0a:00.0"} 0']


def test_a_card_owned_by_a_driver_is_not_opened(run):
    pci, go = run
    device = make_card(pci)
    (device / "driver").mkdir()
    (device / "resource0").unlink()
    assert go() == ['gpu_temperature_readable{pci="0000:0a:00.0"} 0']


def test_only_nvidia_display_devices_are_read(run):
    pci, go = run
    make_card(pci, name="0000:0a:00.1", cls="0x040300")
    make_card(pci, name="0000:05:00.0", vendor="0x8086")
    assert go() == []
