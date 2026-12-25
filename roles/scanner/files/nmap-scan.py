#!/usr/bin/env python3
"""Look for every device and open port on the LAN and report what is unexpected.

Writes to STATE_DIR, readable by the scanner account only:
  latest.json  every device and its open ports in the last complete scan
  known.json   every device and port, whether it is there and whether it was accepted
  scan.log     what Nmap printed

Prometheus gets counts, never an address or a port. A scan that fails or does
not see the hosts that are always on reports failure and leaves the other files
alone, so a broken run can never look like a quiet network.
"""

from __future__ import annotations

import ipaddress
import json
import os
import subprocess
import sys
import time
from pathlib import Path

from defusedxml import ElementTree
from scanner_common import Store, update_ledger, write_atomic


def in_range(address: str, span: str) -> bool:
    first, last = (ipaddress.ip_address(x) for x in span.split("-"))
    return first <= ipaddress.ip_address(address) <= last


def read_hosts(path: Path, service_range: str) -> list[dict]:
    """The hosts that are up. An XML file Nmap did not finish does not parse, and raises."""
    hosts = []
    for node in ElementTree.parse(path).getroot().iter("host"):
        if node.find("status").get("state") != "up":
            continue
        addresses = {a.get("addrtype"): a for a in node.iter("address")}
        ip, mac = addresses["ipv4"].get("addr"), addresses.get("mac")
        name = node.find("hostnames/hostname")
        # Kubernetes service addresses move between nodes, so they answer with
        # the MAC of whichever node holds them today. Everything else keeps its
        # MAC when DHCP gives it another address.
        service = in_range(ip, service_range)
        hosts.append({
            "id": ip if service or mac is None else mac.get("addr").lower(),
            "ip": ip,
            "service": service,
            "name": name.get("name") if name is not None else "",
            "vendor": mac.get("vendor", "") if mac is not None else "",
            "timed_out": node.get("timedout") == "true",
            "ports": sorted(
                (f"{p.get('portid')}/{p.get('protocol')}" for p in node.iter("port")
                 if p.find("state").get("state") == "open"),
                key=lambda port: (port.split("/")[1], int(port.split("/")[0])),
            ),
        })
    return hosts


def ignored(host: dict, port: str, rules: list[str]) -> bool:
    """A rule is address:first-last."""
    for rule in rules:
        address, span = rule.split(":")
        first, last = (int(x) for x in span.split("-"))
        if host["ip"] == address and first <= int(port.split("/")[0]) <= last:
            return True
    return False


def findings(hosts: list[dict], rules: list[str]) -> dict[str, dict]:
    """Every device and every open port, by a key that starts with what it is about."""
    found = {}
    for host in hosts:
        label = " ".join(x for x in (host["ip"], host["id"] if host["id"] != host["ip"] else "",
                                     host["name"], host["vendor"]) if x)
        if not host["service"]:
            found[f"device|{host['id']}"] = {"kind": "device", "text": label}
        for port in host["ports"]:
            if not ignored(host, port, rules):
                found[f"port|{host['id']}|{port}"] = {"kind": "port", "text": f"{port} on {label}"}
    return found


def was_covered(key: str, hosts: list[dict]) -> bool:
    """A device that is gone is gone. A port on a device that did not answer may still be open."""
    kind, device = key.split("|")[:2]
    # An ID with dots is a service address. Those do not sleep.
    return kind == "device" or "." in device or device in {h["id"] for h in hosts if not h["timed_out"]}


def run_nmap(env: dict, state_dir: Path, output: Path) -> bool:
    command = [
        env["NMAP_BIN"], "-sS", "-sU", "-p", f"T:1-65535,U:{env['UDP_PORTS']}",
        # No version probes and no scripts: some devices crash on odd input.
        "-T4", "--min-rate", env["MIN_RATE"], "--max-rate", env["MAX_RATE"], "--max-retries", "1",
        "--host-timeout", env["HOST_TIMEOUT"],
        "--stats-every", "5m", "--exclude", env["EXCLUDE"], "-oX", str(output), env["NETWORK"],
    ]
    with (state_dir / "scan.log").open("w") as log:
        try:
            code = subprocess.run(command, stdout=log, stderr=subprocess.STDOUT,
                                  timeout=int(env["SCAN_TIMEOUT"]), check=False).returncode
        except subprocess.TimeoutExpired:
            print(f"Nmap did not end within {env['SCAN_TIMEOUT']} s", file=sys.stderr)
            return False
    if code != 0:
        print(f"Nmap ended with {code}, see scan.log", file=sys.stderr)
    return code == 0


def main(env: dict) -> int:
    started = int(time.time())
    store = Store("nmap", Path(env["STATE_DIR"]))
    output = store.dir / "running.xml"
    output.unlink(missing_ok=True)

    hosts = read_hosts(output, env["SERVICE_RANGE"]) if run_nmap(env, store.dir, output) else []
    seen = {host["ip"] for host in hosts if not host["timed_out"]}
    missing = [ip for ip in env["ALWAYS_ON"].split() if ip not in seen]
    if missing:
        print(f"not scanned: {' '.join(missing)}", file=sys.stderr)
    for host in hosts:
        if host["timed_out"]:
            print(f"{host['ip']} was given up on after {env['HOST_TIMEOUT']}", file=sys.stderr)

    complete, gauges = bool(hosts) and not missing, {}
    if complete:
        update_ledger(store.ledger, findings(hosts, env["IGNORED_PORTS"].split()),
                      lambda key: was_covered(key, hosts), int(time.time()))
        store.save_ledger()
        write_atomic(store.dir / "latest.json", json.dumps(hosts, indent=1))
        gauges = {"devices": len({h["id"] for h in hosts if not h["service"]}),
                  "open_ports": sum(len(h["ports"]) for h in hosts)}
    output.unlink(missing_ok=True)
    return store.finish(env["METRICS_FILE"], started, complete, gauges)


if __name__ == "__main__":
    sys.exit(main(dict(os.environ)))
