"""The PVE storage path collector reports what the hosts really hold.

Runs roles/monitoring/pve_storage_metrics/files/pve-storage-metrics.py against
a fake sysfs, /etc/iscsi/nodes and /etc/pve shaped like pve2 on 2026-12-15:
one LOGGED_IN session to proxmox-plugin with LUNs whose ioerr_cnt is already
nonzero (benign rejections at attach, nothing in the kernel log), the old
proxmox-cluster record set to manual by #336, and guest configs mid-move: a
disk on truenas-plugin, its old zvol kept as unusedN, a cloud-init drive still
on truenas-iscsi, and a snapshot section that still names the old storage.

The live hosts gave the same numbers as an independent grep of their configs
(pve: 37 truenas-iscsi references, 11 guests; pve2: 23 and 9).
"""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parent.parent
SCRIPT = REPO / "roles" / "monitoring" / "pve_storage_metrics" / "files" / "pve-storage-metrics.py"
PLUGIN = "iqn.2005-10.org.freenas.ctl:proxmox-plugin"
OLD = "iqn.2005-10.org.freenas.ctl:proxmox-cluster"

VM116 = """\
agent: 1
ide2: truenas-iscsi:vm-116-cloudinit,media=cdrom,size=4M
scsi0: truenas-plugin:vol-vm-116-disk-0-lun1,aio=io_uring,cache=writeback,discard=on,iothread=1,size=105984M,ssd=1
unused0: truenas-iscsi:vm-116-disk-0
unused1: truenas-iscsi:vm-116-disk-1
vmgenid: x

[pre-move]
scsi0: truenas-iscsi:vm-116-disk-0,size=100G
"""
VM101 = """\
efidisk0: truenas-plugin:vol-vm-101-disk-0-lun2,efitype=4m,size=1M
ide0: truenas-iscsi:vm-101-disk-1,size=64G
ide2: isos:iso/virtio-win.iso,media=cdrom,size=708M
tpmstate0: NAS:101/vm-101-disk-0.raw,size=4M,version=v2.0
"""
TEMPLATE = """\
ide2: truenas-iscsi:vm-9001-cloudinit,media=cdrom
scsi0: truenas-iscsi:base-9001-disk-0,size=3G
template: 1
"""
VM_NO_DISK = "ide2: none,media=cdrom\nscsi0: /dev/disk/by-id/ata-X,size=1T\n"


def vpd_pg83(t10_id: str, naa: bytes = bytes.fromhex("6589cfc00000054f45fc4bb41c9ea207")) -> bytes:
    """VPD page 0x83 as TrueNAS serves it: a T10 vendor id, then an NAA id."""
    t10 = b"TrueNAS " + t10_id.encode()
    body = bytes([0x02, 0x01, 0x00, len(t10)]) + t10 + bytes([0x01, 0x03, 0x00, len(naa)]) + naa
    return bytes([0x00, 0x83]) + len(body).to_bytes(2, "big") + body


# (ioerr_cnt, iotmo_cnt, sdX, T10 vendor id after "TrueNAS "), one per LUN,
# ids copied from pve on 2026-12-16 (32197df has its leading zero dropped).
LUNS = [
    ("0x2", "0x0", "sdd", "95bc7663-pve-weight-proxm"),
    ("0x29", "0x1", "sde", "30a6e816-vm-116-disk-0-cc"),
    ("0x2", "0x0", "sdz", "32197df-base-9000-disk-0"),
]


def write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text)


def fake_host(root: Path, *, session_state: str = "LOGGED_IN", sessions: bool = True,
              old_startup: str = "manual", mpath: int = 0) -> dict:
    sys_ = root / "sys"
    if sessions:
        sess = sys_ / "class" / "iscsi_session" / "session1"
        write(sess / "targetname", PLUGIN + "\n")
        write(sess / "state", session_state + "\n")
        for lun, (err, tmo, sd, t10) in enumerate(LUNS):
            dev = sess / "device" / "target7:0:0" / f"7:0:0:{lun}"
            write(dev / "ioerr_cnt", err + "\n")
            write(dev / "iotmo_cnt", tmo + "\n")
            (dev / "block" / sd).mkdir(parents=True)
            (dev / "vpd_pg83").write_bytes(vpd_pg83(t10))
        # A LUN still attaching: no block device and no VPD yet, so no info line.
        (sess / "device" / "target7:0:0" / "7:0:0:3").mkdir()
    (sys_ / "block").mkdir(parents=True, exist_ok=True)
    for i in range(mpath):
        write(sys_ / "block" / f"dm-{i}" / "dm" / "uuid", f"mpath-36589cfc00000{i}\n")
    write(sys_ / "block" / "dm-9" / "dm" / "uuid", "LVM-abc\n")  # not multipath
    nodes = root / "iscsi"
    write(nodes / PLUGIN / "10.10.12.2,3260,1" / "default", "node.name = x\nnode.startup = automatic\n")
    write(nodes / OLD / "10.10.12.2,3260,1" / "default", f"node.name = y\nnode.startup = {old_startup}\n")
    pve = root / "pve" / "pve2" / "qemu-server"
    write(pve / "116.conf", VM116)
    write(pve / "101.conf", VM101)
    write(pve / "9001.conf", TEMPLATE)
    write(pve / "130.conf", VM_NO_DISK)
    write(root / "pve" / "pve" / "qemu-server" / "200.conf", "scsi0: truenas-iscsi:vm-200-disk-0\n")
    out = root / "out"
    out.mkdir()
    return {
        "PSM_SYS": str(sys_), "PSM_ISCSI_NODES": str(nodes), "PSM_PVE_NODES": str(root / "pve"),
        "PSM_NODE": "pve2", "TEXTFILE_DIR": str(out), "PSM_EXPECTED_TARGETS": PLUGIN,
    }


def run(env: dict) -> dict[str, float]:
    proc = subprocess.run([sys.executable, str(SCRIPT)], env={**os.environ, **env},
                          capture_output=True, text=True, timeout=30)
    assert proc.returncode == 0, proc.stderr
    text = (Path(env["TEXTFILE_DIR"]) / "pve_storage.prom").read_text()
    assert not list(Path(env["TEXTFILE_DIR"]).glob(".pve_storage.*")), "temp file left behind"
    samples = {}
    for line in text.splitlines():
        if line and not line.startswith("#"):
            key, value = line.rsplit(" ", 1)
            samples[key] = float(value)
    return samples


def test_session_luns_and_counters(tmp_path):
    s = run(fake_host(tmp_path))
    assert s[f'pve_iscsi_sessions{{target="proxmox-plugin",iqn="{PLUGIN}",state="LOGGED_IN"}}'] == 1
    assert s['pve_iscsi_luns{target="proxmox-plugin"}'] == 4
    assert s['pve_iscsi_scsi_io_errors{target="proxmox-plugin"}'] == 2 + 0x29 + 2
    assert s['pve_iscsi_scsi_io_timeouts{target="proxmox-plugin"}'] == 1
    assert s["pve_multipath_maps"] == 0


def test_lun_device_info_names_the_kernel_disk_and_guest(tmp_path):
    s = run(fake_host(tmp_path))
    got = {k: v for k, v in s.items() if k.startswith("pve_iscsi_lun_device_info")}
    assert got == {
        'pve_iscsi_lun_device_info{target="proxmox-plugin",lun="0",device="sdd",vmid="",volume="pve-weight-proxm"}': 1,
        'pve_iscsi_lun_device_info{target="proxmox-plugin",lun="1",device="sde",vmid="116",volume="vm-116-disk-0-cc"}': 1,
        'pve_iscsi_lun_device_info{target="proxmox-plugin",lun="2",device="sdz",vmid="9000",volume="base-9000-disk-0"}': 1,
    }


def test_lun_device_info_survives_a_missing_or_odd_vpd_page(tmp_path):
    env = fake_host(tmp_path)
    luns = Path(env["PSM_SYS"]) / "class" / "iscsi_session" / "session1" / "device" / "target7:0:0"
    (luns / "7:0:0:0" / "vpd_pg83").unlink()
    (luns / "7:0:0:1" / "vpd_pg83").write_bytes(b"\x00\x83\x00\xff\x02\x01")  # truncated
    (luns / "7:0:0:2" / "vpd_pg83").write_bytes(vpd_pg83("no serial prefix"))
    s = run(env)
    for lun, sd in (("0", "sdd"), ("1", "sde"), ("2", "sdz")):
        key = f'pve_iscsi_lun_device_info{{target="proxmox-plugin",lun="{lun}",device="{sd}",vmid="",volume=""}}'
        assert s[key] == 1


def test_lost_session_is_zero_not_absent(tmp_path):
    s = run(fake_host(tmp_path, sessions=False))
    assert s[f'pve_iscsi_sessions{{target="proxmox-plugin",iqn="{PLUGIN}",state="LOGGED_IN"}}'] == 0


def test_failed_session_reports_its_state(tmp_path):
    s = run(fake_host(tmp_path, session_state="FAILED"))
    assert s[f'pve_iscsi_sessions{{target="proxmox-plugin",iqn="{PLUGIN}",state="FAILED"}}'] == 1
    assert s[f'pve_iscsi_sessions{{target="proxmox-plugin",iqn="{PLUGIN}",state="LOGGED_IN"}}'] == 0


@pytest.mark.parametrize("startup,expected", [("manual", 0), ("automatic", 1)])
def test_old_target_boot_login_is_visible(tmp_path, startup, expected):
    s = run(fake_host(tmp_path, old_startup=startup))
    assert s['pve_iscsi_node_startup_automatic{target="proxmox-cluster",portal="10.10.12.2,3260,1"}'] == expected
    assert s['pve_iscsi_node_startup_automatic{target="proxmox-plugin",portal="10.10.12.2,3260,1"}'] == 1


def test_multipath_maps_counted_only_for_mpath_uuids(tmp_path):
    assert run(fake_host(tmp_path, mpath=2))["pve_multipath_maps"] == 2


def test_guest_disks_by_storage_and_kind(tmp_path):
    s = run(fake_host(tmp_path))
    expected = {
        'pve_guest_disks{storage="truenas-plugin",kind="disk",template="0"}': 1,
        'pve_guest_disks{storage="truenas-plugin",kind="efidisk",template="0"}': 1,
        'pve_guest_disks{storage="truenas-iscsi",kind="cloudinit",template="0"}': 1,
        'pve_guest_disks{storage="truenas-iscsi",kind="disk",template="0"}': 1,
        'pve_guest_disks{storage="truenas-iscsi",kind="unused",template="0"}': 2,
        'pve_guest_disks{storage="truenas-iscsi",kind="cloudinit",template="1"}': 1,
        'pve_guest_disks{storage="truenas-iscsi",kind="disk",template="1"}': 1,
        'pve_guest_disks{storage="NAS",kind="tpmstate",template="0"}': 1,
        'pve_guests_on_storage{storage="truenas-plugin"}': 2,
        'pve_guests_on_storage{storage="truenas-iscsi"}': 2,
        'pve_guests_on_storage{storage="NAS"}': 1,
    }
    got = {k: v for k, v in s.items() if k.startswith(("pve_guest_disks", "pve_guests_on_storage"))}
    # Exact match: the snapshot section, the ISO, "none", the passthrough
    # disk and the other node's guest must all be left out.
    assert got == expected


def test_runs_with_nothing_present(tmp_path):
    env = {"PSM_SYS": str(tmp_path / "nosys"), "PSM_ISCSI_NODES": str(tmp_path / "noiscsi"),
           "PSM_PVE_NODES": str(tmp_path / "nopve"), "PSM_NODE": "pve2",
           "TEXTFILE_DIR": str(tmp_path), "PSM_EXPECTED_TARGETS": ""}
    s = run(env)
    assert s["pve_multipath_maps"] == 0
    assert "pve_storage_metrics_last_run_timestamp_seconds" in s


def test_node_records_found_in_var_lib_iscsi(tmp_path):
    """open-iscsi 2.1 (Debian 13) keeps the records in /var/lib/iscsi/nodes and
    /etc/iscsi/nodes is gone. Seen on pve and pve2 on 2026-12-17: the boot-login
    metric had no series at all, so PveIscsiUnexpectedBootLogin checked nothing."""
    env = fake_host(tmp_path, old_startup="automatic")
    env["PSM_ISCSI_NODES"] = f"{tmp_path / 'etc-gone'}:{env['PSM_ISCSI_NODES']}"
    s = run(env)
    assert s['pve_iscsi_node_startup_automatic{target="proxmox-cluster",portal="10.10.12.2,3260,1"}'] == 1
    assert s["pve_iscsi_node_records"] == 2


def test_node_records_in_both_directories_count_once(tmp_path):
    env = fake_host(tmp_path)
    nodes = Path(env["PSM_ISCSI_NODES"])
    twin = tmp_path / "etc-iscsi-nodes"
    twin.symlink_to(nodes, target_is_directory=True)
    env["PSM_ISCSI_NODES"] = f"{nodes}:{twin}"
    s = run(env)
    assert s["pve_iscsi_node_records"] == 2
    text = (Path(env["TEXTFILE_DIR"]) / "pve_storage.prom").read_text()
    assert text.count('pve_iscsi_node_startup_automatic{target="proxmox-plugin"') == 1
    assert text.count("# HELP pve_iscsi_node_records") == 1


def test_no_readable_records_is_a_zero_not_silence(tmp_path):
    env = fake_host(tmp_path)
    env["PSM_ISCSI_NODES"] = str(tmp_path / "nowhere")
    s = run(env)
    assert s["pve_iscsi_node_records"] == 0
    assert not [k for k in s if k.startswith("pve_iscsi_node_startup_automatic")]


def test_default_reads_the_debian_13_location():
    src = SCRIPT.read_text()
    assert '"/var/lib/iscsi/nodes:/etc/iscsi/nodes"' in src
