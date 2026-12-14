"""scripts/opnsense-preseed/{mkwriter.py,writer.sh,cutover.sh}: the writer USB
stick for the spare FW4B and the cut-over helper.

writer.sh and cutover.sh run on FreeBSD (OPNsense), so they were exercised end
to end in an isolated QEMU VM on 2026-12-14 (docs/upgrades/opnsense-spare-cutover.md).
These tests pin the properties that make them safe: what is checked before a
disk is wiped, the order wipe, write, verify, power off, and the manifest
format that mkwriter.py writes and writer.sh parses.
"""

from __future__ import annotations

import importlib.util
import re
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]
D = REPO / "scripts" / "opnsense-preseed"
WRITER = (D / "writer.sh").read_text()
CUTOVER = (D / "cutover.sh").read_text()


def load_mkwriter():
    spec = importlib.util.spec_from_file_location("mkwriter", D / "mkwriter.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


mk = load_mkwriter()

FIELDS = {
    "name": "preseed-fw4b.raw", "rawsize": "17179869184", "rawsha256": "a" * 64,
    "zsize": "639915496", "zsha256": "b" * 64, "products": "FW4B",
    "min_disk_bytes": "100000000000", "max_disk_bytes": "260000000000",
}


def shell_function(src: str, name: str) -> str:
    m = re.search(rf"^{name}\(\) \{{.*?^\}}$", src, re.S | re.M)
    if not m:  # one-line form
        m = re.search(rf"^{name}\(\) \{{.*\}}$", src, re.M)
    assert m, f"{name} not found"
    return m.group(0)


def test_scripts_parse_and_are_executable():
    for f in ("writer.sh", "cutover.sh"):
        subprocess.run(["sh", "-n", str(D / f)], check=True)
    for f in ("writer.sh", "cutover.sh", "mkwriter.py", "mkconfig.py"):
        assert (D / f).stat().st_mode & 0o111, f


def test_manifest_round_trip_and_size():
    sector = mk.manifest(FIELDS)
    assert len(sector) == 512 and sector.startswith(b"magic=OPNWRITER1\n")
    assert mk.parse_manifest(sector) == {"magic": "OPNWRITER1", **FIELDS}


def test_manifest_refuses_values_writer_sh_would_drop():
    with pytest.raises(SystemExit):
        mk.manifest({**FIELDS, "name": "x;reboot"})
    with pytest.raises(SystemExit):
        mk.manifest({**FIELDS, "name": "x" * 600})


def test_writer_sh_parses_the_manifest_mkwriter_writes(tmp_path):
    # The real field() from writer.sh, under /bin/sh, on the real manifest bytes.
    sector = mk.manifest({**FIELDS, "products": "FW4B,Standard PC (Q35 + ICH9, 2009)"})
    (tmp_path / "m").write_bytes(sector)
    script = (shell_function(WRITER, "field")
              + '\nMANIFEST=$(tr -d "\\000" < "$1")\n'
              + 'for k in magic zsize rawsha256 products nosuchkey; do echo "$k=[$(field $k)]"; done\n')
    out = subprocess.run(["sh", "-c", script, "sh", str(tmp_path / "m")],
                         capture_output=True, text=True, check=True).stdout
    assert "magic=[OPNWRITER1]" in out
    assert "zsize=[639915496]" in out
    assert f"rawsha256=[{'a' * 64}]" in out
    assert "products=[FW4B,Standard PC (Q35 + ICH9, 2009)]" in out
    assert "nosuchkey=[]" in out


def test_writer_sh_ignores_a_value_with_shell_metacharacters(tmp_path):
    raw = b"magic=OPNWRITER1\nzsize=1;reboot\nproducts=$(id)\n".ljust(512, b"\0")
    (tmp_path / "m").write_bytes(raw)
    script = (shell_function(WRITER, "field") + '\nMANIFEST=$(tr -d "\\000" < "$1")\n'
              + 'echo "z=[$(field zsize)] p=[$(field products)]"\n')
    out = subprocess.run(["sh", "-c", script, "sh", str(tmp_path / "m")],
                         capture_output=True, text=True, check=True).stdout
    assert out.strip() == "z=[] p=[]"


def order(src: str, *needles: str) -> list[int]:
    pos = []
    for n in needles:
        i = src.find(n)
        assert i >= 0, f"missing: {n}"
        pos.append(i)
    return pos


def test_every_check_comes_before_the_wipe():
    checks = ['field magic)" = "OPNWRITER1"', "smbios.system.product", 'n -eq 1 ]',
              "ada[0-9]*) ;;", '-ge "$MINB"', '[ "$got" = "$ZSHA" ] ||']
    pos = order(WRITER, *checks, "gpart destroy -F")
    assert pos[-1] == max(pos)


def test_wipe_write_verify_poweroff_order():
    a, b, c, d, e, f = order(WRITER, "gpart destroy -F", "oseek=$((TSECS - 32768))",
                             "zstd -dcq | dd", '[ "$got" = "$RSHA" ]', "gpart recover", "halt -p")
    assert a < b < c < d < e < f
    # Only the success path powers off; fail() halts and the LED stays on.
    assert WRITER.count("halt -p") == 1
    assert re.search(r"fail\(\) \{.*?\n    halt\n", WRITER, re.S)


def test_stick_reads_stay_at_64k():
    # QEMU's umass returned 0 bytes for 128 KiB reads and CAM errors at 1 MiB.
    assert 'payload() { dd if="$P" bs=64k iseek=16' in WRITER
    assert not re.search(r'if="\$P" bs=(1m|128k)', WRITER)


def test_live_system_never_starts():
    src = (D / "mkwriter.py").read_text()
    assert "init_script=\\\"/writer.sh\\\"" in src or 'init_script="/writer.sh"' in src
    # writer.sh never falls through to /etc/rc: both exits end in an endless sleep.
    assert WRITER.rstrip().endswith("while :; do sleep 3600; done")


def gpt_image(tmp_path: Path, label: str) -> Path:
    img = tmp_path / "disk.img"
    with img.open("wb") as f:
        f.truncate(16 * 1024 * 1024)
    layout = ("label: gpt\n"
              "start=2048, size=4096, type=C12A7328-F81F-11D2-BA4B-00A0C93EC93B\n"
              f"start=8192, size=8192, type=0FC63DAF-8483-4772-8E79-3D69D8477DE4, name={label}\n")
    subprocess.run(["sfdisk", "-q", str(img)], input=layout, text=True, check=True)
    return img


@pytest.mark.skipif(shutil.which("sfdisk") is None, reason="sfdisk (util-linux) not installed")
def test_read_log_finds_the_partition_on_a_whole_stick(tmp_path, capsys):
    img = gpt_image(tmp_path, "opnpayload")
    off = 8192 * 512
    with img.open("r+b") as f:
        f.seek(off)
        f.write(mk.manifest(FIELDS))
        f.seek(off + mk.LOG_OFFSET)
        f.write(b"2026-12-14T00:00:00Z start\n2026-12-14T00:05:00Z result=OK; powering off\n")
    with pytest.raises(SystemExit) as e:
        mk.read_log(str(img))
    assert e.value.code == 0
    out = capsys.readouterr().out
    assert "result=OK" in out and "a" * 64 in out


@pytest.mark.skipif(shutil.which("sfdisk") is None, reason="sfdisk (util-linux) not installed")
def test_read_log_fails_when_the_writer_never_ran(tmp_path, capsys):
    img = gpt_image(tmp_path, "opnpayload")
    with img.open("r+b") as f:
        f.seek(8192 * 512)
        f.write(mk.manifest(FIELDS))
    with pytest.raises(SystemExit) as e:
        mk.read_log(str(img))
    assert e.value.code == 1
    assert "never ran" in capsys.readouterr().out


@pytest.mark.skipif(shutil.which("sfdisk") is None, reason="sfdisk (util-linux) not installed")
def test_read_log_refuses_a_disk_without_the_payload(tmp_path):
    img = gpt_image(tmp_path, "something")
    with pytest.raises(SystemExit, match="no partition labelled opnpayload"):
        mk.read_log(str(img))


@pytest.mark.skipif(shutil.which("sgdisk") is None, reason="sgdisk (gdisk) not installed")
def test_payload_partition_is_added_after_the_installer(tmp_path):
    img = gpt_image(tmp_path, "efi")
    off = mk.add_payload_partition(img, 3 * 1024 * 1024 + 7)
    out = subprocess.run(["sgdisk", "-i=5", str(img)], capture_output=True, text=True, check=True).stdout
    assert "opnpayload" in out
    assert off % (1024 * 1024) == 0 and off > 8192 * 512
    assert img.stat().st_size >= off + mk.DATA_OFFSET + 4 * 1024 * 1024


def run_is_ip(addr: str) -> int:
    script = shell_function(CUTOVER, "is_ip") + '\nis_ip "$1"\n'
    return subprocess.run(["sh", "-c", script, "sh", addr]).returncode


@pytest.mark.parametrize("addr,ok", [
    ("192.168.1.1", True), ("192.168.1.254", True), ("192.168.1.0", False), ("192.168.1.255", False),
    ("192.168.2.1", False), ("192.168.1.1; reboot", False), ("10.0.0.1", False), ("", False),
])
def test_cutover_only_accepts_lan_host_addresses(addr, ok):
    assert (run_is_ip(addr) == 0) is ok


def test_cutover_checks_pfsense_by_arp_and_reverts_when_unconfirmed():
    alive = shell_function(CUTOVER, "arp_alive")
    assert "arp -n" in alive and "arp -d" in alive
    wait = CUTOVER[CUTOVER.index("\nconfirm-wait)\n"):CUTOVER.index("\nok)\n")]
    assert wait
    # Unconfirmed: the address goes back BEFORE the power-off.
    assert wait.index('set_lan_ip "$orig"') < wait.index("shutdown -p now")
    # The LAN address only changes after six silent checks (60 s).
    old = CUTOVER[CUTOVER.index("\nwait-old)\n"):CUTOVER.index("\nconfirm-wait)\n")]
    assert old
    assert old.index("silent -ge 6") < old.index('set_lan_ip "$new"')
