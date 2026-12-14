"""Plan which guests leave a Proxmox host before its maintenance window.

Used by playbooks/maintenance-window.yml as the filter ``mw_evacuation_plan``,
from playbooks/tasks/maintenance_evacuate_plan.yml.
It is a pure function of what the window read from the cluster (pvesh
/cluster/resources, each node's CPU model, the VM configs) and the maintenance_evacuate_* settings
in group_vars/all/maintenance_windows.yml, so tests/test_maintenance_evacuation.py
can run it against real cluster state without touching a host.

What it decides, for the host being patched:

  moves   every member of an evacuated cluster beyond the first that runs on
          the host, then the control node, each with a mode:
            live     qm migrate --online, the guest keeps running
            offline  shut down, migrate, start on the target, then gate
          A VM may only move live when both hosts have the same CPU vendor,
          or its CPU type is a portable model and cross-vendor live migration
          has been opted into. pve is Intel and pve2 is AMD, and with cpu type
          host the guest sees the host CPU's flags: after a move to a CPU
          without them QEMU stops the guest. The Proxmox docs: "Live
          migrations between Intel and AMD host CPUs have no guarantee to
          work." A cluster member that cannot move live moves offline. The
          control node cannot: shutting it down kills the run, so it refuses.

  shed    guests on the target to shut down for the window when the target
          would otherwise be left with less than reserve_gib free. Only guests
          listed as sheddable, in the listed order, and only as many as needed.

  storage the node-local disks each target storage receives, and its free
          space. A disk is counted at its full virtual size, because a thin
          target can fill to that. Not enough room refuses.

  refuse  a sentence saying why the window must not start, or "" when it may.
          Every refusal happens before anything has changed.

Disks: a disk on a storage listed in shared_storages stays where it is. A disk
on any other storage must have an entry in local_storage_map for this pair of
hosts, which becomes qm migrate --targetstorage. The map back is the inverse,
per VM, so a disk returns to the storage it came from.
"""

from __future__ import annotations

import re

GIB = 1024 ** 3
DISK_KEY = re.compile(r"^(scsi|virtio|sata|ide|efidisk|tpmstate)\d+$")
SIZE = re.compile(r"(?:^|,)size=(\d+(?:\.\d+)?)([KMGT]?)(?:,|$)")
UNIT = {"": 1 / GIB, "K": 1 / 1024 ** 2, "M": 1 / 1024, "G": 1, "T": 1024}


def _size_gib(value: str) -> float:
    m = SIZE.search(str(value))
    return float(m.group(1)) * UNIT[m.group(2)] if m else 0.0


def _vendor(model: str) -> str:
    model = (model or "").lower()
    if "intel" in model:
        return "intel"
    if "amd" in model:
        return "amd"
    return "unknown:" + model


def _cpu_type(config: dict) -> str:
    # "host", "x86-64-v3,flags=+aes" and friends. No cpu key means the
    # backend default, kvm64.
    return str(config.get("cpu") or "kvm64").split(",")[0].replace("cputype=", "")


def _disks(config: dict) -> list[tuple[str, str]]:
    """(slot, storage, raw value) for every disk that holds data, cloud-init drives included."""
    out = []
    for key, value in config.items():
        if not DISK_KEY.match(key):
            continue
        value = str(value)
        volume = value.split(",")[0]
        if volume in ("none", "cdrom") or ":" not in volume:
            continue
        if "media=cdrom" in value and "cloudinit" not in volume:
            continue
        out.append((key, volume.split(":")[0], value))
    return sorted(out)


def _storage_maps(config: dict, source: str, target: str, evacuation: dict):
    """(targetstorage, return_targetstorage, problem, {target storage: GiB}).
    Empty strings and {} when all disks are shared."""
    shared = set(evacuation.get("shared_storages", []))
    pair = (evacuation.get("local_storage_map") or {}).get(source, {}).get(target, {})
    there, sizes = {}, {}
    for slot, storage, value in _disks(config):
        if storage in shared:
            continue
        if storage not in pair:
            return "", "", (f"{slot} is on {storage}, which is neither shared nor in "
                            f"local_storage_map[{source}][{target}]"), {}
        there[storage] = pair[storage]
        sizes[pair[storage]] = sizes.get(pair[storage], 0.0) + _size_gib(value)
    back = {}
    for src, dst in there.items():
        if dst in back:
            return "", "", (f"{back[dst]} and {src} would both land on {dst}, so the way "
                            f"back could not tell them apart"), {}
        back[dst] = src
    fwd = ",".join(f"{s}:{d}" for s, d in sorted(there.items()))
    rev = ",".join(f"{d}:{s}" for d, s in sorted(back.items()))
    return fwd, rev, "", sizes


def mw_evacuation_plan(resources, configs, node_models, host, evacuation, clusters, control_node,
                       inventory_hosts=None, ha_resources=None):
    """See the module docstring. Arguments:

    resources        pvesh get /cluster/resources (nodes and VMs) as a list
    configs          {vmid (str or int): VM config dict} for the VMs on ``host``
    node_models      {node: CPU model string}, from /nodes/<node>/status cpuinfo.model
    host             the Proxmox host being patched
    evacuation       the maintenance_evacuate_* group_vars, without the prefix
    clusters         maintenance_clusters from group_vars
    control_node     maintenance_control_node
    inventory_hosts  groups['all'], to keep shed guests the inventory knows
    ha_resources     pvesh get /cluster/ha/resources, as a list of {"sid": "vm:115", ...}

    evacuation keys: enabled, clusters, control_node, reserve_gib, sheddable,
    cross_vendor_cpu_types, cross_vendor_live, shared_storages, local_storage_map.
    """
    configs = {str(k): v for k, v in (configs or {}).items()}
    ha_vmids = {str(r.get("sid", "")).split(":")[-1] for r in (ha_resources or [])}
    plan = {"host": host, "target": "", "moves": [], "shed": [], "staying": [], "storage": {},
            "target_free_gib": 0.0, "need_gib": 0.0, "reserve_gib": 0.0, "refuse": ""}

    nodes = {r["node"]: r for r in resources if r.get("type") == "node"}
    vms = [r for r in resources if r.get("type") == "qemu" and not r.get("template")]
    running_here = sorted((v for v in vms if v.get("node") == host and v.get("status") == "running"),
                          key=lambda v: v["vmid"])
    names_here = [v["name"] for v in running_here]
    by_name = {v["name"]: v for v in running_here}

    if not evacuation.get("enabled", False):
        plan["staying"] = names_here
        return plan

    others = sorted(n for n, r in nodes.items() if n != host and r.get("status") == "online")
    if len(others) != 1:
        plan["staying"] = names_here
        plan["refuse"] = (f"Evacuating {host} needs exactly one other online Proxmox node, "
                          f"found {others or 'none'}. Nothing was changed.")
        return plan
    target = others[0]
    plan["target"] = target

    # Who leaves: every member of an evacuated cluster beyond the first in the
    # cluster's own order, then the control node. The control node goes first
    # in execution (see the "Make room on the target" play), but is planned here last.
    leaving = []
    for cluster in evacuation.get("clusters", []):
        here = [m for m in clusters.get(cluster, []) if m in by_name]
        leaving += [(m, cluster) for m in here[1:]]
    if evacuation.get("control_node", False) and control_node in by_name:
        leaving.append((control_node, ""))

    same_vendor = _vendor(node_models.get(host, "")) == _vendor(node_models.get(target, ""))
    portable = set(evacuation.get("cross_vendor_cpu_types", []))
    cross_ok = bool(evacuation.get("cross_vendor_live", False))

    for name, cluster in leaving:
        vm = by_name[name]
        config = configs.get(str(vm["vmid"]))
        if config is None:
            plan["refuse"] = f"No config was read for {name} (vm {vm['vmid']}). Nothing was changed."
            break
        # qm migrate on an HA resource hands the move to the HA stack and
        # returns before it ends, and HA may move it again. Not handled here.
        if str(vm["vmid"]) in ha_vmids:
            plan["refuse"] = (f"{name} is an HA resource; move it with ha-manager, not this step. "
                              f"Nothing was changed.")
            break
        if any(k.startswith("hostpci") for k in config):
            plan["refuse"] = (f"{name} has a passed-through PCI device and cannot leave {host}. "
                              f"Nothing was changed.")
            break
        fwd, rev, problem, sizes = _storage_maps(config, host, target, evacuation)
        if problem:
            plan["refuse"] = f"{name} cannot leave {host}: {problem}. Nothing was changed."
            break
        cpu = _cpu_type(config)
        if same_vendor or (cross_ok and cpu in portable):
            mode, why = "live", ("same CPU vendor" if same_vendor else f"cpu {cpu} is portable")
        elif cluster:
            mode, why = "offline", (f"cpu {cpu} across {node_models.get(host, '?')} and "
                                    f"{node_models.get(target, '?')}")
        else:
            plan["refuse"] = (
                f"{name} runs this playbook and would have to move live from {host} to {target}, but its "
                f"cpu type is {cpu} and the hosts are {node_models.get(host, '?')} and "
                f"{node_models.get(target, '?')}. Live migration across CPU vendors is not safe with that type"
                f"{'' if cpu in portable else ' (not in cross_vendor_cpu_types)'}"
                f"{'' if cross_ok else ' and cross_vendor_live is false'}. Move it to {target} by hand before "
                f"the window, or give it a portable cpu type and opt in. Nothing was changed.")
            break
        plan["moves"].append({
            "name": name, "vmid": int(vm["vmid"]), "cluster": cluster, "mode": mode, "why": why,
            "maxmem_gib": round(vm.get("maxmem", 0) / GIB, 1),
            "targetstorage": fwd, "return_targetstorage": rev,
            "local_disk_gib": {k: round(v, 1) for k, v in sorted(sizes.items())},
        })

    moving = {m["name"] for m in plan["moves"]}
    plan["staying"] = [n for n in names_here if n not in moving]
    if plan["refuse"]:
        plan["moves"] = []
        plan["staying"] = names_here
        return plan

    # Room on the target's node-local storage. Checked before memory, so a
    # move that cannot land never sheds a guest first.
    stores = {r.get("storage"): r for r in resources
              if r.get("type") == "storage" and r.get("node") == target}
    for move in plan["moves"]:
        for store, gib in move["local_disk_gib"].items():
            entry = plan["storage"].setdefault(store, {"need_gib": 0.0, "free_gib": 0.0})
            entry["need_gib"] = round(entry["need_gib"] + gib, 1)
    for store, entry in sorted(plan["storage"].items()):
        row = stores.get(store)
        if row is None or row.get("status") != "available":
            plan["refuse"] = (f"Storage {store} is not available on {target}, so the local disks bound for it "
                              f"cannot move. Nothing was changed.")
            break
        entry["free_gib"] = round((row.get("maxdisk", 0) - row.get("disk", 0)) / GIB, 1)
        if entry["free_gib"] < entry["need_gib"]:
            plan["refuse"] = (f"{store} on {target} has {entry['free_gib']:.1f} GiB free and the disks moving onto "
                              f"it are {entry['need_gib']:.1f} GiB. Nothing was changed.")
            break
    if plan["refuse"]:
        plan["moves"], plan["staying"] = [], names_here
        return plan

    # Headroom on the target, in GiB. The moving guests are counted at their
    # full configured memory: balloon is off on all of them, and a live
    # migration copies every page.
    node = nodes[target]
    free = (node.get("maxmem", 0) - node.get("mem", 0)) / GIB
    need = sum(m["maxmem_gib"] for m in plan["moves"])
    reserve = float(evacuation.get("reserve_gib", 8))
    plan.update(target_free_gib=round(free, 1), need_gib=round(need, 1), reserve_gib=reserve)

    if plan["moves"] and free - need < reserve:
        on_target = {v["name"]: v for v in vms if v.get("node") == target and v.get("status") == "running"}
        freed = 0.0
        for name in evacuation.get("sheddable", []):
            if free + freed - need >= reserve:
                break
            vm = on_target.get(name)
            if vm is None or (inventory_hosts is not None and name not in inventory_hosts):
                continue
            # What stopping it gives back is what it uses now, not its maximum.
            mem = round(vm.get("mem", 0) / GIB, 1)
            plan["shed"].append({"name": name, "vmid": int(vm["vmid"]), "mem_gib": mem})
            freed += mem
        if free + freed - need < reserve:
            plan["refuse"] = (
                f"{target} has {free:.1f} GiB free, the guests leaving {host} need {need:.1f} GiB and "
                f"{reserve:.0f} GiB must stay free. Shutting down "
                f"{', '.join(s['name'] for s in plan['shed']) or 'no sheddable guest'} gives back "
                f"{freed:.1f} GiB, which is not enough. Nothing was changed.")
            plan["moves"], plan["shed"], plan["staying"] = [], [], names_here
    return plan


class FilterModule:
    def filters(self):
        return {"mw_evacuation_plan": mw_evacuation_plan}
