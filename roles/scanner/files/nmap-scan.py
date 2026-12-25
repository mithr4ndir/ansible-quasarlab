#!/usr/bin/env python3
"""Look for every device and open port on the LAN and report what is new.

Writes to STATE_DIR, readable by the scanner account only:
  latest.json  every device and its open ports in the last complete scan
  new.txt      what that scan found that earlier ones did not
  known.json   when each device and port was first and last seen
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
import xml.etree.ElementTree as ElementTree
from pathlib import Path

# A device or port not seen for this long counts as new again when it comes back.
FORGET_AFTER = 90 * 86400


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


def entries(hosts: list[dict], rules: list[str]) -> dict[str, str]:
    """What there is to know, as key to readable text."""
    found = {}
    for host in hosts:
        label = " ".join(x for x in (host["ip"], host["id"] if host["id"] != host["ip"] else "",
                                     host["name"], host["vendor"]) if x)
        if not host["service"]:
            found[f"device|{host['id']}"] = f"new device: {label}"
        for port in host["ports"]:
            if not ignored(host, port, rules):
                found[f"port|{host['id']}|{port}"] = f"new open port: {port} on {label}"
    return found


def update_known(known: dict, found: dict[str, str], now: int) -> list[str]:
    """Record what was found and return the keys that are new."""
    new = [key for key in found if key not in known]
    for key in found:
        known.setdefault(key, {"first_seen": now})["last_seen"] = now
    for key in [k for k, v in known.items() if now - v["last_seen"] > FORGET_AFTER]:
        del known[key]
    return new


def write_atomic(path: Path, text: str) -> None:
    temporary = path.with_name(path.name + ".tmp")
    temporary.write_text(text)
    temporary.replace(path)


def render_metrics(state: dict) -> str:
    lines = []
    for name, text in (
        ("success", "Whether the last scan was complete (1) or not (0)."),
        ("last_run_timestamp_seconds", "When the last scan ended."),
        ("last_success_timestamp_seconds", "When the last complete scan ended, 0 for never."),
        ("duration_seconds", "How long the last scan took."),
        ("devices", "Devices in the last complete scan."),
        ("open_ports", "Open ports in the last complete scan."),
        ("new_devices", "Devices in the last complete scan that were not known before."),
        ("new_ports", "New open ports in the last complete scan on devices that were known before."),
    ):
        lines += [f"# HELP scanner_nmap_{name} {text}", f"# TYPE scanner_nmap_{name} gauge",
                  f"scanner_nmap_{name} {int(state.get(name, 0))}"]
    return "\n".join(lines) + "\n"


def run_nmap(env: dict, state_dir: Path, output: Path) -> bool:
    command = [
        env["NMAP_BIN"], "-sS", "-sU", "-p", f"T:1-65535,U:{env['UDP_PORTS']}",
        # No version probes and no scripts: some devices crash on odd input.
        "-T4", "--max-rate", env["MAX_RATE"], "--max-retries", "2", "--host-timeout", env["HOST_TIMEOUT"],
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
    state_dir, started = Path(env["STATE_DIR"]), int(time.time())
    state_file, known_file = state_dir / "state.json", state_dir / "known.json"
    state = json.loads(state_file.read_text()) if state_file.exists() else {}
    output = state_dir / "running.xml"
    output.unlink(missing_ok=True)

    hosts = read_hosts(output, env["SERVICE_RANGE"]) if run_nmap(env, state_dir, output) else []
    seen = {host["ip"] for host in hosts if not host["timed_out"]}
    missing = [ip for ip in env["ALWAYS_ON"].split() if ip not in seen]
    if missing:
        print(f"not scanned: {' '.join(missing)}", file=sys.stderr)
    for host in hosts:
        if host["timed_out"]:
            print(f"{host['ip']} was given up on after {env['HOST_TIMEOUT']}", file=sys.stderr)

    state["success"] = bool(hosts) and not missing
    if state["success"]:
        found = entries(hosts, env["IGNORED_PORTS"].split())
        # The first scan is the starting point. Everything in it is old news.
        first = not known_file.exists()
        known = {} if first else json.loads(known_file.read_text())
        new = update_known(known, found, int(time.time()))
        new = [] if first else new
        new_devices = {key.split("|")[1] for key in new if key.startswith("device|")}
        write_atomic(known_file, json.dumps(known, indent=1, sort_keys=True))
        write_atomic(state_dir / "latest.json", json.dumps(hosts, indent=1))
        write_atomic(state_dir / "new.txt", "".join(found[key] + "\n" for key in new))
        state["devices"] = len({h["id"] for h in hosts if not h["service"]})
        state["open_ports"] = sum(len(h["ports"]) for h in hosts)
        state["new_devices"] = len(new_devices)
        # The ports of a new device come with the device.
        state["new_ports"] = sum(k.startswith("port|") and k.split("|")[1] not in new_devices for k in new)
        state["last_success_timestamp_seconds"] = int(time.time())
    output.unlink(missing_ok=True)
    state["last_run_timestamp_seconds"] = int(time.time())
    state["duration_seconds"] = state["last_run_timestamp_seconds"] - started
    write_atomic(state_file, json.dumps(state))
    Path(env["METRICS_FILE"]).write_text(render_metrics(state))
    print(json.dumps(state))
    return 0 if state["success"] else 1


if __name__ == "__main__":
    sys.exit(main(dict(os.environ)))
