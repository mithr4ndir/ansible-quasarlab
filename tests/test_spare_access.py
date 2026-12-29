"""The spare way in lets a signed-in device reach the listed targets and nothing else."""
from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import jinja2
import pytest

ROLE = Path(__file__).resolve().parent.parent / "roles" / "spare_access"
VALUES = {
    "spare_access_targets": [{"ip": "192.0.2.10", "port": 22}, {"ip": "192.0.2.20", "port": 443}],
    "spare_access_admin_ips": ["192.0.2.10"],
    "spare_access_scrape_ips": ["192.0.2.30"],
    "spare_access_dns_ip": "192.0.2.1",
}


def chain(name: str) -> list[str]:
    env = jinja2.Environment(undefined=jinja2.StrictUndefined, trim_blocks=True)
    text = env.from_string((ROLE / "templates" / "nftables.conf.j2").read_text()).render(VALUES)
    body = text.split(f"chain {name} {{", 1)[1].split("\n  }", 1)[0]
    return [line.strip() for line in body.splitlines() if line.strip()]


def test_only_the_targets_are_forwarded():
    rules = chain("forward")
    assert "policy drop;" in rules[0]
    assert rules[1:] == [
        "ct state established,related accept",
        'iifname "tailscale0" ip daddr 192.0.2.10 tcp dport 22 accept',
        'iifname "tailscale0" ip daddr 192.0.2.20 tcp dport 443 accept',
    ]


def test_signed_in_devices_cannot_reach_the_container_itself():
    rules = chain("input")
    assert "policy drop;" in rules[0]
    drop = rules.index('iifname "tailscale0" drop')
    assert all("dport" not in rule for rule in rules[:drop])


def test_container_cannot_start_connections_into_the_lab():
    rules = chain("output")
    assert rules[-2] == 'oifname "eth0" meta nfproto ipv6 drop'
    assert rules[-1] == 'oifname "eth0" ip daddr { 10.0.0.0/8, 172.16.0.0/12, 192.168.0.0/16 } drop'
    assert [r for r in rules if "dport" in r] == [
        "ip daddr 192.0.2.1 udp dport 53 accept", "ip daddr 192.0.2.1 tcp dport 53 accept"]


ROUTES = ["192.0.2.10/32", "192.0.2.20/32"]
GOOD = {"BackendState": "Running", "Self": {"Online": True, "AllowedIPs": ["100.64.0.1/32", *ROUTES]}}


@pytest.mark.parametrize(("status", "routes", "want"), [
    (GOOD, ROUTES, 1),
    ({"BackendState": "NeedsLogin"}, ROUTES, 0),
    ({**GOOD, "Self": {**GOOD["Self"], "Online": False}}, ROUTES, 0),
    ({**GOOD, "Self": {"Online": True, "AllowedIPs": ["100.64.0.1/32"]}}, ROUTES, 0),
    (GOOD, None, 0),
    ("not json", ROUTES, 0),
])
def test_health(tmp_path, status, routes, want):
    (tmp_path / "status").write_text(json.dumps(status) if isinstance(status, dict) else status)
    (tmp_path / "prefs").write_text(json.dumps({"AdvertiseRoutes": routes}))
    stub = tmp_path / "tailscale"
    stub.write_text(f"#!/bin/sh\n[ \"$1\" = status ] && exec cat {tmp_path}/status\nexec cat {tmp_path}/prefs\n")
    stub.chmod(0o755)
    subprocess.run([sys.executable, str(ROLE / "files" / "spare-access-health.py")], check=True, timeout=30,
                   env={**os.environ, "TEXTFILE_DIR": str(tmp_path), "PATH": f"{tmp_path}:{os.environ['PATH']}"})
    assert f"spare_access_connected {want}\n" in (tmp_path / "spare_access.prom").read_text()
