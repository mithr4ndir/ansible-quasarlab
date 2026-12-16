"""The PVE guest configuration collector reports what each guest is set to.

Runs roles/monitoring/pve_guest_config/files/pve-guest-config.py against a
fake /etc/pve/nodes tree built from real configs read on 2026-12-16 (ssh keys,
cloud-init passwords, descriptions, UUIDs, MACs and IP settings stripped or
replaced): 110 k8cluster1 on pve, still running cpu=host with cpu=x86-64-v3
queued in [PENDING] (what `qm pending` shows as new); 103 pbs1, whose pending
section also deletes bootdisk; 9000, a template with `cpu: cputype=host` and
`agent: enabled=1`; 114, a Windows 11 guest (OVMF, q35, TPM, EFI vars, two
ISOs); 250, OPNsense with four NICs and the lsi controller; a synthetic
container, since the lab has none; a migration leftover 115.conf.bak that
must be ignored; and a guest from the other node that must not be reported
by this one.

The exact label sets below are the contract the Platform / Proxmox guest
configuration dashboard joins on (id in the pve exporter's qemu/<vmid> form).
"""

from __future__ import annotations

import os
import re
import subprocess
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parent.parent
SCRIPT = REPO / "roles" / "monitoring" / "pve_guest_config" / "files" / "pve-guest-config.py"

VM110 = """\
#Managed by Terraform.
agent: 1
balloon: 0
bios: seabios
boot: c
bootdisk: scsi0
cicustom:
cipassword: $5$NOTAREALHASH$abcdefghijklmnopqrstuvwxyz0123456789
ciupgrade: 0
ciuser: ladino
cores: 8
cpu: host
hotplug: network,disk,usb,memory,cpu
ide2: truenas-plugin:vm-110-cloudinit,media=cdrom
ipconfig0: ip=192.0.2.90/24,gw=192.0.2.1
kvm: 1
memory: 16384
meta: creation-qemu=9.0.2,ctime=1740101393
name: k8cluster1
nameserver: 192.0.2.1
net0: virtio=BC:24:11:00:00:01,bridge=vmbr0
numa: 1
onboot: 1
ostype: l26
protection: 0
scsi0: truenas-plugin:vol-vm-110-disk-0-lun3,aio=io_uring,backup=1,cache=none,discard=on,iothread=1,replicate=0,size=150G,ssd=1
scsi1: SSD1:vm-110-disk-0,aio=io_uring,backup=1,cache=none,discard=on,iothread=1,size=20G,ssd=1
scsihw: virtio-scsi-single
searchdomain: home.arpa
smbios1: uuid=00000000-0000-4000-8000-000000000110
sockets: 1
sshkeys: ssh-rsa%20AAAAB3NzaC1yc2EFAKEFAKEFAKE%20someone%40example.com%0A
tablet: 1
tags: k8s;linux
vmgenid: 00000000-0000-4000-8000-000000000001

[PENDING]
cpu: x86-64-v3
"""

VM103 = """\
#Managed by Terraform.
agent: 1
balloon: 0
bios: seabios
boot: order=scsi0
bootdisk: scsi0
cores: 4
cpu: host
ide2: truenas-plugin:vm-103-cloudinit,media=cdrom
memory: 4096
name: pbs1
net0: virtio=BC:24:11:00:00:02,bridge=vmbr0
onboot: 1
ostype: l26
scsi0: SSD1:vm-103-disk-0,aio=io_uring,cache=writeback,discard=on,iothread=1,replicate=0,size=32G,ssd=1
scsi1: SSD2:vm-103-disk-0,aio=io_uring,cache=writeback,discard=on,iothread=1,replicate=0,size=600G,ssd=1
scsihw: virtio-scsi-single
sockets: 1
tags: backup;linux;pbs
vga: serial0

[PENDING]
cpu: x86-64-v3
delete: bootdisk
"""

VM9000 = """\
agent: enabled=1
boot: c
bootdisk: scsi0
cores: 4
cpu: cputype=host
ide2: truenas-plugin:vm-9000-cloudinit,media=cdrom,size=4M
memory: 6144
name: ubuntu-24-04-cloud-init-template
net0: virtio=BC:24:11:00:00:03,bridge=vmbr0,firewall=1
numa: 1
onboot: 1
ostype: l26
scsi0: truenas-plugin:vol-base-9000-disk-0-lun22,aio=io_uring,backup=0,cache=writeback,discard=on,iothread=1,replicate=0,size=54784M,ssd=1
scsihw: virtio-scsi-single
sockets: 1
template: 1
"""

VM114 = """\
agent: 1
bios: ovmf
boot: order=ide2;scsi0;ide0;net0
cores: 4
cpu: x86-64-v2-AES
efidisk0: truenas-plugin:vol-vm-114-disk-0-lun10,efitype=4m,pre-enrolled-keys=1,size=528K
ide0: NAS:iso/virtio-win-0.1.266.iso,media=cdrom,size=707456K
ide2: NAS:iso/Win11_24H2_English_x64.iso,media=cdrom,size=5683090K
machine: pc-q35-9.2+pve1
memory: 8192
name: autopilot-win11
net0: virtio=BC:24:11:00:00:04,bridge=vmbr0,firewall=1
numa: 1
ostype: win11
scsi0: truenas-plugin:vol-vm-114-disk-1-lun11,backup=1,cache=writeback,discard=on,size=100G,ssd=1
scsihw: virtio-scsi-single
sockets: 1
tpmstate0: NAS:114/vm-114-disk-0.raw,size=4M,version=v2.0

[before-autopilot]
cpu: host
scsi0: truenas-iscsi:vm-114-disk-1,size=100G
"""

VM250 = """\
#OPNsense rehearsal, throwaway.
agent: 0
balloon: 0
bios: ovmf
boot: order=virtio0
cores: 2
cpu: x86-64-v3
efidisk0: SSD1:vm-250-disk-0,efitype=4m,pre-enrolled-keys=0,size=4M
machine: q35
memory: 2048
name: opnsense-ddtest
net0: virtio=BC:24:11:00:00:05,bridge=vmbr0
net1: virtio=BC:24:11:00:00:06,bridge=vmbr1,tag=20
net2: virtio=BC:24:11:00:00:07,bridge=vmbr0,link_down=1
net3: virtio=BC:24:11:00:00:08,bridge=vmbr0,link_down=1
numa: 0
onboot: 0
ostype: other
scsihw: lsi
serial0: socket
sockets: 1
tags: opnsense;staging
vga: type=serial0
virtio0: SSD1:vm-250-disk-1,backup=0,discard=on,replicate=0,size=16G
"""

# Almost everything absent: PVE's own defaults apply. The name carries the
# three characters the exposition format escapes, plus a space and a comma,
# which it does not.
VM_BARE = 'name: odd "name", with \\ and\nscsi0: /dev/disk/by-id/ata-SOMEDISK,size=1T\nide2: none,media=cdrom\nunused0: SSD1:vm-130-disk-9\n'

CT200 = """\
arch: amd64
cores: 2
features: nesting=1
hostname: ct-test
memory: 1024
mp0: SSD2:subvol-200-disk-1,mp=/data,size=50G
net0: name=eth0,bridge=vmbr0,firewall=1,hwaddr=BC:24:11:00:00:09,ip=dhcp,tag=30,type=veth
onboot: 1
ostype: debian
rootfs: SSD1:subvol-200-disk-0,size=8G
swap: 512
tags: lxc;test
unprivileged: 1
"""

SECRETS = ("NOTAREALHASH", "AAAAB3NzaC1yc2EFAKE", "192.0.2.", "Managed by Terraform", "ladino",
           "00000000-0000-4000", "BC:24:11", "home.arpa")


def write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text)


def fake_node(root: Path) -> dict[str, str]:
    qemu = root / "pve" / "pve" / "qemu-server"
    write(qemu / "110.conf", VM110)
    write(qemu / "103.conf", VM103)
    write(qemu / "9000.conf", VM9000)
    write(qemu / "114.conf", VM114)
    write(qemu / "250.conf", VM250)
    write(qemu / "130.conf", VM_BARE)
    write(qemu / "115.conf.bak.2026-05-27-migrate", VM110.replace("k8cluster1", "ghost"))
    write(qemu / "notes.conf", "name: not-a-guest\n")
    write(root / "pve" / "pve" / "lxc" / "200.conf", CT200)
    write(root / "pve" / "pve2" / "qemu-server" / "105.conf", "name: command-center1\ncores: 8\n")
    out = root / "out"
    out.mkdir()
    return {"PGC_PVE_NODES": str(root / "pve"), "PGC_NODE": "pve", "TEXTFILE_DIR": str(out)}


SAMPLE = re.compile(r'^(?P<name>[a-z_]+)(?:\{(?P<labels>.*)\})? (?P<value>\S+)$')
LABEL = re.compile(r'([a-z_]+)="((?:[^"\\]|\\.)*)"')


def unescape(value: str) -> str:
    return value.replace("\\n", "\n").replace('\\"', '"').replace("\\\\", "\\")


def run(env: dict[str, str]) -> tuple[str, list[tuple[str, dict[str, str], float]]]:
    proc = subprocess.run([sys.executable, str(SCRIPT)], env={**os.environ, **env},
                          capture_output=True, text=True, timeout=30)
    assert proc.returncode == 0, proc.stderr
    out = Path(env["TEXTFILE_DIR"])
    assert not list(out.glob(".pve_guest_config.*")), "temp file left behind"
    text = (out / "pve_guest_config.prom").read_text()
    samples = []
    for line in text.splitlines():
        if not line or line.startswith("#"):
            continue
        match = SAMPLE.match(line)
        assert match, f"not a valid sample line: {line!r}"
        labels = {k: unescape(v) for k, v in LABEL.findall(match.group("labels") or "")}
        samples.append((match.group("name"), labels, float(match.group("value"))))
    return text, samples


def info(samples, vmid: str) -> dict[str, str]:
    found = [lbl for name, lbl, _ in samples if name == "pve_guest_config_info" and lbl["vmid"] == vmid]
    assert len(found) == 1, found
    return found[0]


def test_running_config_not_pending_values(tmp_path):
    """110 runs cpu=host; qm config would already print x86-64-v3."""
    _, s = run(fake_node(tmp_path))
    vm = info(s, "110")
    assert vm == {
        "id": "qemu/110", "vmid": "110", "name": "k8cluster1", "node": "pve", "type": "qemu",
        "cpu_type": "host", "sockets": "1", "cores": "8", "memory_mb": "16384", "balloon": "0",
        "machine": "pc", "bios": "seabios", "ostype": "l26", "agent": "1", "onboot": "1",
        "boot_order": "scsi0", "scsihw": "virtio-scsi-single", "bridge": "vmbr0", "vlan": "",
        "nics": "1", "template": "0", "tags": "k8s;linux",
    }


def test_pending_changes_set_and_delete(tmp_path):
    _, s = run(fake_node(tmp_path))
    pending = sorted((lbl["vmid"], lbl["key"], lbl["change"]) for name, lbl, _ in s
                     if name == "pve_guest_config_pending")
    assert pending == [("103", "bootdisk", "delete"), ("103", "cpu", "set"), ("110", "cpu", "set")]
    for name, lbl, _ in s:
        if name == "pve_guest_config_pending" and lbl["vmid"] == "110":
            assert lbl == {"id": "qemu/110", "vmid": "110", "name": "k8cluster1", "node": "pve",
                           "key": "cpu", "change": "set"}


def test_cpu_type_agent_and_template_forms(tmp_path):
    _, s = run(fake_node(tmp_path))
    tpl = info(s, "9000")
    assert (tpl["cpu_type"], tpl["agent"], tpl["template"], tpl["boot_order"]) == ("host", "1", "1", "scsi0")
    win = info(s, "114")
    assert (win["cpu_type"], win["bios"], win["machine"], win["ostype"]) == ("x86-64-v2-AES", "ovmf", "pc-q35-9.2+pve1", "win11")
    assert win["boot_order"] == "ide2;scsi0;ide0;net0"
    assert win["onboot"] == "0"  # absent, PVE default
    assert win["balloon"] == "8192"  # absent, defaults to the memory size
    ops = info(s, "250")
    assert (ops["agent"], ops["scsihw"], ops["nics"], ops["bridge"], ops["vlan"]) == ("0", "lsi", "4", "vmbr0", "")
    assert ops["tags"] == "opnsense;staging"


def test_defaults_when_keys_are_absent(tmp_path):
    _, s = run(fake_node(tmp_path))
    bare = info(s, "130")
    assert bare["name"] == 'odd "name", with \\ and'
    assert (bare["cpu_type"], bare["sockets"], bare["cores"], bare["memory_mb"]) == ("kvm64", "1", "1", "512")
    assert (bare["bios"], bare["machine"], bare["ostype"], bare["scsihw"]) == ("seabios", "pc", "other", "lsi")
    assert (bare["agent"], bare["onboot"], bare["boot_order"], bare["bridge"], bare["nics"]) == ("0", "0", "", "", "0")


def test_disks_by_storage_kind_and_size(tmp_path):
    _, s = run(fake_node(tmp_path))
    got = {(lbl["vmid"], lbl["disk"]): (lbl["storage"], lbl["kind"], v) for name, lbl, v in s
           if name == "pve_guest_config_disks"}
    assert got == {
        ("110", "ide2"): ("truenas-plugin", "cloudinit", 0),
        ("110", "scsi0"): ("truenas-plugin", "disk", 150 * 1024**3),
        ("110", "scsi1"): ("SSD1", "disk", 20 * 1024**3),
        ("103", "ide2"): ("truenas-plugin", "cloudinit", 0),
        ("103", "scsi0"): ("SSD1", "disk", 32 * 1024**3),
        ("103", "scsi1"): ("SSD2", "disk", 600 * 1024**3),
        ("9000", "ide2"): ("truenas-plugin", "cloudinit", 4 * 1024**2),
        ("9000", "scsi0"): ("truenas-plugin", "disk", 54784 * 1024**2),
        ("114", "efidisk0"): ("truenas-plugin", "efidisk", 528 * 1024),
        ("114", "scsi0"): ("truenas-plugin", "disk", 100 * 1024**3),
        ("114", "tpmstate0"): ("NAS", "tpmstate", 4 * 1024**2),
        ("250", "efidisk0"): ("SSD1", "efidisk", 4 * 1024**2),
        ("250", "virtio0"): ("SSD1", "disk", 16 * 1024**3),
        ("130", "scsi0"): ("", "passthrough", 1024**4),
        ("130", "unused0"): ("SSD1", "unused", 0),
        ("200", "rootfs"): ("SSD1", "rootfs", 8 * 1024**3),
        ("200", "mp0"): ("SSD2", "mountpoint", 50 * 1024**3),
    }
    # The ISOs on 114 and the `none` cdrom on 130 are not disks, and the
    # snapshot section of 114 must not add a truenas-iscsi disk.
    assert not [lbl for name, lbl, _ in s if name == "pve_guest_config_disks" and lbl["storage"] == "truenas-iscsi"]
    disk_labels = [lbl for name, lbl, _ in s if name == "pve_guest_config_disks" and lbl["vmid"] == "114"][0]
    assert set(disk_labels) == {"id", "vmid", "name", "node", "disk", "storage", "kind"}


def test_container_reported_with_its_own_fields(tmp_path):
    _, s = run(fake_node(tmp_path))
    ct = info(s, "200")
    assert ct["id"] == "lxc/200" and ct["type"] == "lxc" and ct["name"] == "ct-test"
    assert (ct["cores"], ct["memory_mb"], ct["ostype"], ct["onboot"]) == ("2", "1024", "debian", "1")
    assert (ct["bridge"], ct["vlan"], ct["nics"], ct["tags"]) == ("vmbr0", "30", "1", "lxc;test")
    assert (ct["cpu_type"], ct["machine"], ct["bios"], ct["agent"]) == ("", "", "", "")


def test_only_this_nodes_real_configs(tmp_path):
    _, s = run(fake_node(tmp_path))
    vmids = sorted(lbl["vmid"] for name, lbl, _ in s if name == "pve_guest_config_info")
    assert vmids == ["103", "110", "114", "130", "200", "250", "9000"]
    assert all(lbl["node"] == "pve" for name, lbl, _ in s if name != "pve_guest_config_last_run_timestamp_seconds")
    names = {lbl["name"] for name, lbl, _ in s if name == "pve_guest_config_info"}
    assert "ghost" not in names and "command-center1" not in names and "not-a-guest" not in names


def test_secrets_and_identifiers_never_leave_the_config(tmp_path):
    text, s = run(fake_node(tmp_path))
    for secret in SECRETS:
        assert secret not in text, secret
    assert "pve_guest_config_last_run_timestamp_seconds" in text
    assert {name for name, _, _ in s} == {"pve_guest_config_info", "pve_guest_config_disks",
                                          "pve_guest_config_pending", "pve_guest_config_last_run_timestamp_seconds"}


def test_label_escaping_round_trips(tmp_path):
    text, _ = run(fake_node(tmp_path))
    line = [l for l in text.splitlines() if 'vmid="130"' in l and l.startswith("pve_guest_config_info")][0]
    assert 'name="odd \\"name\\", with \\\\ and"' in line


def test_runs_with_no_guests(tmp_path):
    env = {"PGC_PVE_NODES": str(tmp_path / "nopve"), "PGC_NODE": "pve", "TEXTFILE_DIR": str(tmp_path)}
    text, s = run(env)
    assert [name for name, _, _ in s] == ["pve_guest_config_last_run_timestamp_seconds"]
    assert text.count("# TYPE") == 4


@pytest.mark.parametrize("size,expected", [("150G", 150 * 1024**3), ("54784M", 54784 * 1024**2),
                                           ("528K", 528 * 1024), ("1T", 1024**4), ("4194304", 4194304),
                                           ("1.5G", int(1.5 * 1024**3)), ("", 0), ("big", 0)])
def test_size_parsing(size, expected):
    import importlib.util
    spec = importlib.util.spec_from_file_location("pgc", SCRIPT)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    assert module.size_bytes(size) == expected
