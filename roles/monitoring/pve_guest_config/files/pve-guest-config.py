#!/usr/bin/python3
"""Guest configuration facts for node_exporter's textfile collector, on a PVE host.

The pve exporter reports what a guest does (CPU usage, memory, uptime, up) and
a little of what it is (pve_guest_info: name, node, tags, template), but none
of what it is configured as: CPU type, sockets and cores, memory, machine
type, BIOS, OS type, QEMU agent, boot order, SCSI controller, NIC bridge and
VLAN, the disks with their storage and size, or whether a change is still
pending a reboot. This writes one info series per guest with those facts, one
series per disk, and one series per pending change, for the Platform /
Proxmox guest configuration dashboard.

It only reads /etc/pve/nodes/<this node>/{qemu-server,lxc}/<vmid>.conf, the
same files `qm config` and `pct config` print. It runs neither: `qm config`
merges pending values into its output (a VM still running cpu=host prints
cpu=x86-64-v3 once that change is queued), which is exactly the drift this
collector is meant to show, and a subprocess that waits on the pmxcfs lock
could hang the oneshot. The top section of the file is the running
configuration, the [PENDING] section is what `qm pending` lists as new, and
its `delete:` key is what `qm pending` lists as a pending removal. Snapshot
sections are ignored.

Only the keys named in this file are exported. The configs also carry
sshkeys, cipassword, descriptions and IP settings, and none of that belongs
in a metric. Paths are overridable for the tests.
"""

from __future__ import annotations

import os
import re
import socket
import sys
import tempfile
import time
from pathlib import Path

PVE_NODES = Path(os.environ.get("PGC_PVE_NODES", "/etc/pve/nodes"))
OUT_DIR = Path(os.environ.get("TEXTFILE_DIR", "/var/lib/node_exporter/textfiles"))
NODE = os.environ.get("PGC_NODE") or socket.gethostname().split(".")[0]

# A real guest config is <vmid>.conf; migrations leave 115.conf.bak.<date>.
CONF_NAME = re.compile(r"^(\d+)\.conf$")
DISK_KEY = re.compile(r"^(scsi|virtio|sata|ide|efidisk|tpmstate|unused)(\d+)$")
NET_KEY = re.compile(r"^net(\d+)$")
# PVE disk sizes are binary (qemu-img style): 150G is 150 GiB.
SIZE_UNIT = {"": 1, "K": 1024, "M": 1024**2, "G": 1024**3, "T": 1024**4, "P": 1024**5}
SIZE = re.compile(r"^(\d+(?:\.\d+)?)([KMGTP]?)$")

# Defaults PVE applies when the key is absent (qm.conf(5), pct.conf(5)).
QEMU_DEFAULTS = {
    "cpu": "kvm64", "sockets": "1", "cores": "1", "memory": "512", "bios": "seabios",
    "machine": "pc", "ostype": "other", "scsihw": "lsi", "agent": "0", "onboot": "0",
}
LXC_DEFAULTS = {"cores": "", "memory": "512", "ostype": "unmanaged", "onboot": "0"}

INFO_LABELS = (
    "id", "vmid", "name", "node", "type", "cpu_type", "sockets", "cores", "memory_mb",
    "balloon", "machine", "bios", "ostype", "agent", "onboot", "boot_order", "scsihw",
    "bridge", "vlan", "nics", "template", "tags",
)


def esc(value: str) -> str:
    """Escape a label value for the exposition format.

    Backslash, double quote and newline are the three characters the format
    escapes; spaces, commas and semicolons are legal inside the quotes.
    """
    return value.replace("\\", "\\\\").replace('"', '\\"').replace("\n", "\\n")


def labels(**kv: str) -> str:
    return "{" + ",".join(f'{k}="{esc(v)}"' for k, v in kv.items()) + "}"


def read(path: Path) -> str:
    try:
        return path.read_text()
    except OSError:
        return ""


def parse_conf(text: str) -> tuple[dict[str, str], dict[str, str]]:
    """(running config, pending section) from a PVE guest config file.

    Lines before the first [section] are the running config. [PENDING] holds
    the queued changes; any other section is a snapshot and is skipped.
    Comment lines (#...) are the description and are dropped.
    """
    current: dict[str, str] = {}
    pending: dict[str, str] = {}
    target: dict[str, str] | None = current
    for raw in text.splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("[") and line.endswith("]"):
            target = pending if line == "[PENDING]" else None
            continue
        if target is None:
            continue
        key, sep, value = line.partition(":")
        if sep:
            target[key.strip()] = value.strip()
    return current, pending


def options(value: str) -> dict[str, str]:
    """`a=1,b=2,flag` into a dict; bare words map to an empty string."""
    out: dict[str, str] = {}
    for part in value.split(","):
        if not part:
            continue
        key, _, val = part.partition("=")
        out[key.strip()] = val.strip()
    return out


def cpu_type(value: str) -> str:
    """`host`, `cputype=host,flags=...` and `x86-64-v3` all give the model."""
    if "=" not in value:
        return value.split(",", 1)[0]
    return options(value).get("cputype", "")


def flag(value: str) -> str:
    """`1`, `0`, `enabled=1,fstrim_cloned_disks=1` and `enabled=0` to 1/0."""
    if "=" not in value:
        return "1" if value in ("1", "yes", "on", "true") else "0"
    return "1" if options(value).get("enabled", "0") == "1" else "0"


def boot_order(conf: dict[str, str]) -> str:
    """`boot: order=scsi0;ide2;net0` gives that list; legacy `boot: c` gives bootdisk."""
    boot = conf.get("boot", "")
    if "order=" in boot:
        return options(boot).get("order", "")
    if conf.get("bootdisk"):
        return conf["bootdisk"]
    return boot


def first_nic(conf: dict[str, str]) -> tuple[str, str, int]:
    """(bridge, vlan tag) of the lowest-numbered NIC, and how many NICs there are."""
    nics = sorted((int(m.group(1)), v) for k, v in conf.items() if (m := NET_KEY.match(k)))
    if not nics:
        return "", "", 0
    opts = options(nics[0][1])
    return opts.get("bridge", ""), opts.get("tag", ""), len(nics)


def size_bytes(value: str) -> int:
    match = SIZE.match(value.strip().upper())
    if not match:
        return 0
    return int(float(match.group(1)) * SIZE_UNIT[match.group(2)])


def disks(conf: dict[str, str]) -> list[tuple[str, str, str, int]]:
    """(disk key, storage, kind, bytes) for every volume the guest owns.

    ISO images on a cdrom and `none` drives are not the guest's disks and are
    left out. Cloud-init drives, EFI vars, TPM state and unusedN volumes are
    kept, each under its own kind, because they occupy storage.
    """
    out = []
    for key, value in conf.items():
        match = DISK_KEY.match(key)
        if not match:
            continue
        volume, _, rest = value.partition(",")
        opts = options(rest)
        if volume in ("none", ""):
            continue
        bus = match.group(1)
        if volume.startswith("/"):
            storage, kind = "", "passthrough"
        elif ":" in volume:
            storage, volname = volume.split(":", 1)
            if bus == "unused":
                kind = "unused"
            elif bus in ("efidisk", "tpmstate"):
                kind = bus
            elif "cloudinit" in volname:
                kind = "cloudinit"
            elif opts.get("media") == "cdrom":
                continue  # an ISO, not a disk
            else:
                kind = "disk"
        else:
            continue
        out.append((key, storage, kind, size_bytes(opts.get("size", ""))))
    return sorted(out)


def lxc_disks(conf: dict[str, str]) -> list[tuple[str, str, str, int]]:
    """rootfs and mpN volumes of a container; bind mounts (paths) are passthrough."""
    out = []
    for key, value in conf.items():
        if key != "rootfs" and not re.match(r"^mp\d+$", key):
            continue
        volume, _, rest = value.partition(",")
        if volume.startswith("/"):
            storage, kind = "", "passthrough"
        elif ":" in volume:
            storage, kind = volume.split(":", 1)[0], ("rootfs" if key == "rootfs" else "mountpoint")
        else:
            continue
        out.append((key, storage, kind, size_bytes(options(rest).get("size", ""))))
    return sorted(out)


def qemu_info(vmid: str, conf: dict[str, str]) -> dict[str, str]:
    get = lambda k: conf.get(k, QEMU_DEFAULTS.get(k, ""))  # noqa: E731
    bridge, vlan, nics = first_nic(conf)
    # PVE's balloon default is the memory size (ballooning on, target = memory).
    return {
        "id": f"qemu/{vmid}", "vmid": vmid, "name": conf.get("name", ""), "node": NODE,
        "type": "qemu", "cpu_type": cpu_type(get("cpu")), "sockets": get("sockets"),
        "cores": get("cores"), "memory_mb": get("memory"),
        "balloon": conf.get("balloon", get("memory")), "machine": get("machine"),
        "bios": get("bios"), "ostype": get("ostype"), "agent": flag(get("agent")),
        "onboot": flag(get("onboot")), "boot_order": boot_order(conf), "scsihw": get("scsihw"),
        "bridge": bridge, "vlan": vlan, "nics": str(nics),
        "template": flag(conf.get("template", "0")), "tags": conf.get("tags", ""),
    }


def lxc_info(vmid: str, conf: dict[str, str]) -> dict[str, str]:
    get = lambda k: conf.get(k, LXC_DEFAULTS.get(k, ""))  # noqa: E731
    bridge, vlan, nics = first_nic(conf)
    return {
        "id": f"lxc/{vmid}", "vmid": vmid, "name": conf.get("hostname", ""), "node": NODE,
        "type": "lxc", "cpu_type": "", "sockets": "", "cores": get("cores"),
        "memory_mb": get("memory"), "balloon": "", "machine": "", "bios": "",
        "ostype": get("ostype"), "agent": "", "onboot": flag(get("onboot")), "boot_order": "",
        "scsihw": "", "bridge": bridge, "vlan": vlan, "nics": str(nics),
        "template": flag(conf.get("template", "0")), "tags": conf.get("tags", ""),
    }


def pending_changes(pending: dict[str, str]) -> list[tuple[str, str]]:
    """(key, set|delete) for every queued change, deletes from the `delete:` list."""
    out = [(key, "set") for key in pending if key != "delete"]
    out += [(key.strip(), "delete") for key in pending.get("delete", "").split(",") if key.strip()]
    return sorted(out)


def guests() -> list[tuple[dict[str, str], list, list]]:
    out = []
    for kind, folder in (("qemu", "qemu-server"), ("lxc", "lxc")):
        for conf_path in sorted((PVE_NODES / NODE / folder).glob("*.conf")):
            match = CONF_NAME.match(conf_path.name)
            if not match:
                continue
            vmid = match.group(1)
            current, pending = parse_conf(read(conf_path))
            if not current:
                continue
            if kind == "qemu":
                out.append((qemu_info(vmid, current), disks(current), pending_changes(pending)))
            else:
                out.append((lxc_info(vmid, current), lxc_disks(current), pending_changes(pending)))
    return out


def render() -> str:
    found = guests()
    lines = [
        "# HELP pve_guest_config_info Configuration of a guest on this node, from its /etc/pve config. Always 1.",
        "# TYPE pve_guest_config_info gauge",
    ]
    for info, _, _ in found:
        lines.append("pve_guest_config_info" + labels(**{k: info[k] for k in INFO_LABELS}) + " 1")
    lines += [
        "# HELP pve_guest_config_disks Size in bytes of a volume the guest owns, by disk key, storage and kind.",
        "# TYPE pve_guest_config_disks gauge",
    ]
    for info, vols, _ in found:
        for disk, storage, kind, size in vols:
            lines.append("pve_guest_config_disks" + labels(
                id=info["id"], vmid=info["vmid"], name=info["name"], node=NODE,
                disk=disk, storage=storage, kind=kind) + f" {size}")
    lines += [
        "# HELP pve_guest_config_pending A configuration change queued for the guest's next restart (qm pending). Always 1.",
        "# TYPE pve_guest_config_pending gauge",
    ]
    for info, _, changes in found:
        for key, change in changes:
            lines.append("pve_guest_config_pending" + labels(
                id=info["id"], vmid=info["vmid"], name=info["name"], node=NODE,
                key=key, change=change) + " 1")
    lines += [
        "# HELP pve_guest_config_last_run_timestamp_seconds Unix time of the last successful run.",
        "# TYPE pve_guest_config_last_run_timestamp_seconds gauge",
        f"pve_guest_config_last_run_timestamp_seconds {int(time.time())}",
    ]
    return "\n".join(lines) + "\n"


def main() -> int:
    text = render()
    # Atomic: node_exporter reads the directory on every scrape.
    fd, tmp = tempfile.mkstemp(dir=OUT_DIR, prefix=".pve_guest_config.")
    try:
        with os.fdopen(fd, "w") as fh:
            fh.write(text)
        os.chmod(tmp, 0o644)
        os.replace(tmp, OUT_DIR / "pve_guest_config.prom")
    except BaseException:
        os.unlink(tmp)
        raise
    return 0


if __name__ == "__main__":
    sys.exit(main())
