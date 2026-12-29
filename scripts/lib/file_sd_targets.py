#!/usr/bin/env python3
"""Build Prometheus file_sd targets for every host in the scraped groups.

    file_sd_targets.py INVENTORY_JSON PREVIOUS_TARGETS_JSON PORT > vm-targets.json

INVENTORY_JSON is `ansible-inventory --list` output. PREVIOUS_TARGETS_JSON is
what the ConfigMap holds now (an empty file or `[]` when there is none).

A host with an address gets a target. A host that Proxmox reports running but
that has no address this time keeps the target it had before, and is named on
stderr. That is what dropped k8cluster3 on 2026-12-13: its guest agent listed a
Calico interface first, the inventory gave it no ansible_host, and the old
script left it out without a word, so NodeDown could not fire for it. A host
that is not running, or has left the inventory, is dropped as before.
"""

from __future__ import annotations

import json
import sys
from typing import Any


# pve_monitored: Proxmox nodes with the agents but none of the `linux` roles.
SCRAPED_GROUPS = ("linux", "pve_monitored", "spare_access")


def group_hosts(data: dict[str, Any], group: str) -> set[str]:
    node = data.get(group, {})
    hosts = set(node.get("hosts", []))
    for child in node.get("children", []):
        hosts |= group_hosts(data, child)
    return hosts


def build(inventory: dict[str, Any], previous: list[dict[str, Any]], port: str
          ) -> tuple[list[dict[str, Any]], list[str], list[str]]:
    """Return (targets, kept from the previous list, running but left out)."""
    hostvars = inventory.get("_meta", {}).get("hostvars", {})
    before = {entry.get("labels", {}).get("instance"): entry for entry in previous}
    targets: list[dict[str, Any]] = []
    kept: list[str] = []
    missing: list[str] = []
    hosts = set().union(*(group_hosts(inventory, group) for group in SCRAPED_GROUPS))
    for host in sorted(hosts):
        hv = hostvars.get(host, {})
        ip = hv.get("ansible_host", "")
        if ip:
            targets.append({"targets": [f"{ip}:{port}"], "labels": {"instance": host}})
        elif hv.get("proxmox_status") == "running":
            if host in before:
                targets.append(before[host])
                kept.append(host)
            else:
                missing.append(host)
    return targets, kept, missing


def main(argv: list[str]) -> int:
    if len(argv) != 4:
        print(__doc__.strip().splitlines()[2].strip(), file=sys.stderr)
        return 2
    with open(argv[1], encoding="utf-8") as handle:
        inventory = json.load(handle)
    with open(argv[2], encoding="utf-8") as handle:
        text = handle.read().strip()
    previous = json.loads(text) if text else []
    targets, kept, missing = build(inventory, previous, argv[3])
    for host in kept:
        print(f"WARNING: {host} is running but has no address in the inventory; "
              "kept its previous target", file=sys.stderr)
    for host in missing:
        print(f"WARNING: {host} is running but has no address in the inventory and "
              "no previous target; it is not scraped", file=sys.stderr)
    print(json.dumps(targets, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
