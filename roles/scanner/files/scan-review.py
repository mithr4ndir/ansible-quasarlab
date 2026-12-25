#!/usr/bin/env python3
"""List what the scans found, and accept what is meant to be there.

  sudo scan-review                    what is open and not accepted
  sudo scan-review accept ID...       accept findings, their alerts end
  sudo scan-review accept --all nmap  accept everything that scan has open
  sudo scan-review undo ID...         alert about them again
  sudo scan-review accepted           what was accepted

A fixed finding needs no command: the next scan notices. To not wait for it:
  sudo systemctl start nuclei-scan    (or nmap-scan, openvas-scan)
"""

from __future__ import annotations

import argparse
import hashlib
import os
import sys
import time
from pathlib import Path

from scanner_common import KINDS, Store, to_review


def short_id(scan: str, key: str) -> str:
    return hashlib.sha256(f"{scan}|{key}".encode()).hexdigest()[:8]


def show(stores: list[Store], accepted: bool) -> None:
    shown = 0
    for store in stores:
        entries = {k: e for k, e in store.ledger.items() if e.get("accepted", True)} if accepted else to_review(store.ledger)
        order = KINDS[store.scan]
        for key, entry in sorted(entries.items(), key=lambda x: (order.index(x[1]["kind"]) if x[1].get("kind") in order else 99,
                                                                 x[1].get("text", x[0]))):
            since = time.strftime("%Y-%m-%d", time.gmtime(entry["first_seen"]))
            # What a device calls itself ends up here. Keep it from driving the terminal.
            text = "".join(c if c.isprintable() else "?" for c in entry.get("text", key))
            print(f"{short_id(store.scan, key)}  {store.scan:<8}{entry.get('kind', '-'):<9}{since}  {text}")
            shown += 1
    if not shown:
        print("nothing")


def decide(stores: list[Store], ids: set[str], everything_of: str | None, accept: bool) -> int:
    left = set(ids)
    for store in stores:
        chosen = [k for k in store.ledger if short_id(store.scan, k) in ids]
        left -= {short_id(store.scan, k) for k in chosen}
        if store.scan == everything_of:
            chosen += to_review(store.ledger)
        # The ports of a device come with the device.
        for device in [k.split("|", 1)[1] for k in chosen if k.startswith("device|")]:
            chosen += [k for k in store.ledger if k.startswith(f"port|{device}|")]
        for key in set(chosen):
            store.ledger[key]["accepted"] = accept
        if chosen:
            store.save_ledger()
            store.write_metrics()
            print(f"{store.scan}: {len(set(chosen))} {'accepted' if accept else 'back on the list'}")
    for unknown in sorted(left):
        print(f"{unknown}: no such finding", file=sys.stderr)
    return 1 if left else 0


def main(arguments: list[str], root: Path) -> int:
    parser = argparse.ArgumentParser(prog="scan-review", description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    commands = parser.add_subparsers(dest="command")
    commands.add_parser("accepted")
    accept = commands.add_parser("accept")
    accept.add_argument("--all", choices=sorted(KINDS), metavar="SCAN", help="nuclei, nmap or openvas")
    accept.add_argument("ids", nargs="*", metavar="ID")
    commands.add_parser("undo").add_argument("ids", nargs="+", metavar="ID")
    chosen = parser.parse_args(arguments)

    stores = [Store(scan, root / scan) for scan in KINDS]
    if chosen.command == "accept":
        if not chosen.ids and not chosen.all:
            accept.error("which ones? Give IDs, or --all and a scan")
        return decide(stores, set(chosen.ids), chosen.all, accept=True)
    if chosen.command == "undo":
        return decide(stores, set(chosen.ids), None, accept=False)
    show(stores, accepted=chosen.command == "accepted")
    return 0


if __name__ == "__main__":
    state_root = Path(os.environ.get("SCANNER_STATE_DIR", "/var/lib/scanner"))
    if os.geteuid() == 0:
        # Act as the scanner account, or its next run could not read the files.
        owner = state_root.stat()
        os.setgroups([])
        os.setgid(owner.st_gid)
        os.setuid(owner.st_uid)
        os.umask(0o077)
    try:
        sys.exit(main(sys.argv[1:], state_root))
    except PermissionError:
        sys.exit("run it with sudo")
