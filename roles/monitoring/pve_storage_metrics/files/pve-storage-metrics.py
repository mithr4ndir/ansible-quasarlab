#!/usr/bin/python3
"""Storage-path metrics for node_exporter's textfile collector, on a PVE host.

The pve exporter reports each PVE storage as active, its size and its usage,
but nothing about the path under it. Since the TrueNAS plugin swap
(ansible-quasarlab docs/upgrades/truenas-plugin-swap.md) VM disks reach the
NAS through the host kernel's open-iscsi, so the host now holds state that can
fail on its own: the iSCSI session, the LUNs on it, the node records that
decide what the host logs into at boot, and (by design, none) multipath maps.
This also counts the guest disks each storage holds on this node, which is how
the migration off the old storage shows up over time.

Every LUN also gets an info series naming its kernel disk (sdX), so dashboards
can join node_exporter's node_disk_* on (instance, device) and see the plugin
LUNs alone: the hosts' local SATA SSDs are sdX too. The guest it belongs to
comes from the LUN's own device identification (VPD page 0x83), where TrueNAS
puts the start of the zvol name, e.g. "vm-116-disk-0-cc".

It only reads: sysfs, the open-iscsi node records (/var/lib/iscsi/nodes on
Debian 13, /etc/iscsi/nodes before) and /etc/pve. It runs no iscsiadm,
multipath, pvesm or pvesh, so it adds no load on the NAS API and cannot hang
on a stuck session. Paths are overridable for the tests.
"""

from __future__ import annotations

import os
import re
import socket
import sys
import tempfile
import time
from collections import Counter
from pathlib import Path

SYS = Path(os.environ.get("PSM_SYS", "/sys"))
# open-iscsi 2.1 on Debian 13 keeps its node records in /var/lib/iscsi/nodes;
# older packages used /etc/iscsi/nodes. Both are read, colon-separated to override.
ISCSI_NODES = [Path(p) for p in os.environ.get(
    "PSM_ISCSI_NODES", "/var/lib/iscsi/nodes:/etc/iscsi/nodes").split(":") if p]
PVE_NODES = Path(os.environ.get("PSM_PVE_NODES", "/etc/pve/nodes"))
OUT_DIR = Path(os.environ.get("TEXTFILE_DIR", "/var/lib/node_exporter/textfiles"))
NODE = os.environ.get("PSM_NODE") or socket.gethostname().split(".")[0]
# Targets that should always have a session line, so a missing session is a 0
# and not an absent series. Space separated IQNs.
EXPECTED_TARGETS = os.environ.get("PSM_EXPECTED_TARGETS", "").split()

DISK_KEY = re.compile(r"^(scsi|virtio|sata|ide|efidisk|tpmstate|unused)(\d+)$")
# TrueNAS T10 vendor id after the 8 byte vendor: "<hex serial>-<zvol name>",
# the name cut short by the field length.
T10_VOLUME = re.compile(r"^[0-9a-f]+-(.+)$")
GUEST_VOLUME = re.compile(r"^(?:vm|base)-(\d+)-")


def short(iqn: str) -> str:
    """proxmox-plugin from iqn.2005-10.org.freenas.ctl:proxmox-plugin."""
    return iqn.rsplit(":", 1)[-1]


def esc(value: str) -> str:
    return value.replace("\\", "\\\\").replace('"', '\\"').replace("\n", "\\n")


def read(path: Path) -> str:
    try:
        return path.read_text().strip()
    except OSError:
        return ""


def hex_count(path: Path) -> int:
    text = read(path)
    try:
        return int(text, 0)
    except ValueError:
        return 0


def lun_volume(lun: Path) -> str:
    """Start of the zvol name from the LUN's VPD 0x83 T10 vendor id, or ""."""
    try:
        page = (lun / "vpd_pg83").read_bytes()
    except OSError:
        return ""
    pos, end = 4, min(len(page), 4 + int.from_bytes(page[2:4], "big"))
    while pos + 4 <= end:
        codeset, kind, length = page[pos] & 0x0F, page[pos + 1] & 0x0F, page[pos + 3]
        data = page[pos + 4:pos + 4 + length]
        pos += 4 + length
        # Designator type 1 (T10 vendor id), ASCII code set (2).
        if kind == 1 and codeset == 2 and len(data) > 8:
            text = data[8:].decode("ascii", "replace").strip("\x00").strip()
            match = T10_VOLUME.match(text)
            return match.group(1) if match else ""
    return ""


def lun_devices() -> list[tuple[str, str, str, str, str]]:
    """(target, lun, sdX, vmid or "", volume prefix) for every attached LUN."""
    out = []
    for sess in sorted((SYS / "class" / "iscsi_session").glob("session*")):
        target = read(sess / "targetname")
        if not target:
            continue
        for lun in (sess / "device").glob("target*/*:*:*:*"):
            blocks = sorted(b.name for b in (lun / "block").glob("*"))
            if not blocks:
                continue  # not (yet) a block device
            volume = lun_volume(lun)
            guest = GUEST_VOLUME.match(volume)
            out.append((target, lun.name.rsplit(":", 1)[-1], blocks[0],
                        guest.group(1) if guest else "", volume))
    return sorted(out, key=lambda r: (r[0], int(r[1]) if r[1].isdigit() else 0, r[2]))


def iscsi_sessions() -> tuple[Counter, Counter, Counter, Counter]:
    """Sessions by (target, state); LUNs, io errors and io timeouts by target."""
    sessions: Counter = Counter()
    luns: Counter = Counter()
    errors: Counter = Counter()
    timeouts: Counter = Counter()
    for sess in sorted((SYS / "class" / "iscsi_session").glob("session*")):
        target = read(sess / "targetname")
        if not target:
            continue
        sessions[(target, read(sess / "state") or "unknown")] += 1
        # session -> device -> targetH:C:T -> H:C:T:L, one per LUN.
        for lun in (sess / "device").glob("target*/*:*:*:*"):
            luns[target] += 1
            errors[target] += hex_count(lun / "ioerr_cnt")
            timeouts[target] += hex_count(lun / "iotmo_cnt")
    return sessions, luns, errors, timeouts


def node_records() -> list[tuple[str, str, int]]:
    """(target, portal, startup automatic) for every recorded iSCSI node."""
    out, seen = [], set()
    defaults = [d for base in ISCSI_NODES for d in sorted(base.glob("*/*/default"))]
    for default in defaults:
        key_ = (default.parent.parent.name, default.parent.name)
        if key_ in seen:  # one directory may be a symlink to the other
            continue
        seen.add(key_)
        startup = ""
        for line in read(default).splitlines():
            key, _, value = line.partition("=")
            if key.strip() == "node.startup":
                startup = value.strip()
        out.append((default.parent.parent.name, default.parent.name,
                    1 if startup == "automatic" else 0))
    return out


def multipath_maps() -> int:
    """Device-mapper devices owned by multipath (dm uuid mpath-...)."""
    return sum(1 for uuid in (SYS / "block").glob("dm-*/dm/uuid")
               if read(uuid).startswith("mpath-"))


def guest_disks() -> tuple[Counter, Counter]:
    """Disk references per (storage, kind, template) and guests per storage.

    Only the guest's current config counts: a snapshot section ([name]) can
    still name the old storage after a move and is not a disk in use.
    """
    disks: Counter = Counter()
    guests: dict[str, set] = {}
    for conf in sorted((PVE_NODES / NODE / "qemu-server").glob("*.conf")):
        vmid = conf.stem
        entries = []
        template = "0"
        for line in read(conf).splitlines():
            if line.startswith("["):
                break
            key, _, value = line.partition(":")
            key, value = key.strip(), value.strip()
            if key == "template" and value == "1":
                template = "1"
            match = DISK_KEY.match(key)
            if not match:
                continue
            volume = value.split(",", 1)[0]
            if volume in ("none", "") or volume.startswith("/") or ":" not in volume:
                continue
            storage, volname = volume.split(":", 1)
            bus = match.group(1)
            if bus == "unused":
                kind = "unused"
            elif bus in ("efidisk", "tpmstate"):
                kind = bus
            elif "cloudinit" in volname:
                kind = "cloudinit"
            elif "media=cdrom" in value:
                continue  # an ISO, not a disk
            else:
                kind = "disk"
            entries.append((storage, kind))
        for storage, kind in entries:
            disks[(storage, kind, template)] += 1
            if kind != "unused" and template == "0":
                guests.setdefault(storage, set()).add(vmid)
    return disks, Counter({s: len(v) for s, v in guests.items()})


def render() -> str:
    sessions, luns, errors, timeouts = iscsi_sessions()
    for iqn in EXPECTED_TARGETS:
        sessions.setdefault((iqn, "LOGGED_IN"), 0)
    targets = sorted({t for t, _ in sessions} | set(luns))
    disks, guests = guest_disks()
    lines = [
        "# HELP pve_iscsi_sessions Kernel iSCSI sessions on this host, by target and state.",
        "# TYPE pve_iscsi_sessions gauge",
    ]
    for (target, state), n in sorted(sessions.items()):
        lines.append(f'pve_iscsi_sessions{{target="{esc(short(target))}",iqn="{esc(target)}",state="{esc(state)}"}} {n}')
    lines += [
        "# HELP pve_iscsi_luns SCSI devices (LUNs) attached through the target's sessions.",
        "# TYPE pve_iscsi_luns gauge",
        "# HELP pve_iscsi_scsi_io_errors Sum of ioerr_cnt over the target's LUNs. Includes benign rejections at attach; for display, not alerting.",
        "# TYPE pve_iscsi_scsi_io_errors gauge",
        "# HELP pve_iscsi_scsi_io_timeouts Sum of iotmo_cnt (commands that timed out) over the target's LUNs.",
        "# TYPE pve_iscsi_scsi_io_timeouts gauge",
    ]
    for target in targets:
        lbl = f'target="{esc(short(target))}"'
        lines.append(f"pve_iscsi_luns{{{lbl}}} {luns[target]}")
        lines.append(f"pve_iscsi_scsi_io_errors{{{lbl}}} {errors[target]}")
        lines.append(f"pve_iscsi_scsi_io_timeouts{{{lbl}}} {timeouts[target]}")
    lines += [
        "# HELP pve_iscsi_lun_device_info Kernel disk behind each LUN, for joining node_disk_* on (instance, device). vmid and volume come from the LUN's VPD 0x83 id; volume is the start of the zvol name only.",
        "# TYPE pve_iscsi_lun_device_info gauge",
    ]
    for target, lun, device, vmid, volume in lun_devices():
        lines.append(
            f'pve_iscsi_lun_device_info{{target="{esc(short(target))}",lun="{esc(lun)}",'
            f'device="{esc(device)}",vmid="{esc(vmid)}",volume="{esc(volume)}"}} 1')
    lines += [
        "# HELP pve_iscsi_node_startup_automatic 1 when open-iscsi logs into this recorded target at boot.",
        "# TYPE pve_iscsi_node_startup_automatic gauge",
    ]
    records = node_records()
    for target, portal, auto in records:
        lines.append(f'pve_iscsi_node_startup_automatic{{target="{esc(short(target))}",portal="{esc(portal)}"}} {auto}')
    lines += [
        # 0 while a session is logged in means the boot-login check cannot see anything.
        "# HELP pve_iscsi_node_records iSCSI node records the collector could read.",
        "# TYPE pve_iscsi_node_records gauge",
        f"pve_iscsi_node_records {len(records)}",
    ]
    lines += [
        "# HELP pve_multipath_maps Device-mapper multipath maps on this host.",
        "# TYPE pve_multipath_maps gauge",
        f"pve_multipath_maps {multipath_maps()}",
        "# HELP pve_guest_disks Disk references in the current config of the guests on this node, by storage and kind.",
        "# TYPE pve_guest_disks gauge",
    ]
    for (storage, kind, template), n in sorted(disks.items()):
        lines.append(f'pve_guest_disks{{storage="{esc(storage)}",kind="{kind}",template="{template}"}} {n}')
    lines += [
        "# HELP pve_guests_on_storage Non-template guests on this node with at least one disk in use on the storage.",
        "# TYPE pve_guests_on_storage gauge",
    ]
    for storage, n in sorted(guests.items()):
        lines.append(f'pve_guests_on_storage{{storage="{esc(storage)}"}} {n}')
    lines += [
        "# HELP pve_storage_metrics_last_run_timestamp_seconds Unix time of the last successful run.",
        "# TYPE pve_storage_metrics_last_run_timestamp_seconds gauge",
        f"pve_storage_metrics_last_run_timestamp_seconds {int(time.time())}",
    ]
    return "\n".join(lines) + "\n"


def main() -> int:
    text = render()
    # Atomic: node_exporter reads the directory on every scrape.
    fd, tmp = tempfile.mkstemp(dir=OUT_DIR, prefix=".pve_storage.")
    try:
        with os.fdopen(fd, "w") as fh:
            fh.write(text)
        os.chmod(tmp, 0o644)
        os.replace(tmp, OUT_DIR / "pve_storage.prom")
    except BaseException:
        os.unlink(tmp)
        raise
    return 0


if __name__ == "__main__":
    sys.exit(main())
