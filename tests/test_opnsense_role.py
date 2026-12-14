"""roles/opnsense: the pfSense translation, the blast radius, and secrets.

Run with the pinned runner:
    uv run --with pytest --with pyyaml --with "ansible-core==2.16.3" \
        pytest tests/test_opnsense_role.py

The facts asserted below were read from the live pfSense on 2026-12-13
(REST API v2 and config.xml). They are the parts of the router that, if
dropped in the translation, break something in the lab without an obvious
error: a static lease the QDevice depends on, a split-DNS override Jellyfin
depends on, the Loki host label, the WireGuard key the laptop expects.
"""

from __future__ import annotations

import configparser
import json
import ipaddress
import re
import subprocess
from pathlib import Path

import pytest
import yaml

REPO = Path(__file__).resolve().parent.parent
ROLE = REPO / "roles" / "opnsense"
DEFAULTS = yaml.safe_load((ROLE / "defaults" / "main.yml").read_text())
WRAPPER = REPO / "scripts" / "run-opnsense.sh"
LAN = ipaddress.ip_network("192.168.1.0/24")


def role_tasks() -> list[tuple[str, dict]]:
    tasks = []
    for path in sorted((ROLE / "tasks").glob("*.yml")):
        for task in yaml.safe_load(path.read_text()) or []:
            tasks.append((path.name, task))
            for inner in task.get("block", []):
                tasks.append((path.name, inner))
    return tasks


def module_of(task: dict) -> str | None:
    for key in task:
        if key.startswith("oxlorg.opnsense."):
            return key
    return None


# --- Translation of the live pfSense -------------------------------------


def test_static_leases_match_pfsense():
    leases = {(l["mac"], l["ip"]) for l in DEFAULTS["opnsense_dhcp_static_leases"]}
    assert leases == {
        ("bc:07:1d:76:4e:af", "192.168.1.2"),  # lab-sw01, TL-SG2016P
        ("00:a0:98:00:00:16", "192.168.1.16"),  # QDevice, MAC pinned after 2026-09-20
    }


def test_dhcp_pool_matches_pfsense_and_avoids_the_router_and_switch():
    pool = DEFAULTS["opnsense_dhcp_range"]
    start, end = ipaddress.ip_address(pool["start"]), ipaddress.ip_address(pool["end"])
    assert (str(start), str(end)) == ("192.168.1.50", "192.168.1.220")
    for fixed in ("192.168.1.1", "192.168.1.2", "192.168.1.16"):
        assert not start <= ipaddress.ip_address(fixed) <= end


def test_dhcp_uses_dnsmasq_with_dns_disabled():
    # Dnsmasq pings before offering; Kea would not, and the pool holds static
    # VM addresses. Port 0 keeps Dnsmasq off 53 so Unbound stays the resolver.
    tasks = dict((module_of(t), t) for _, t in role_tasks() if module_of(t))
    general = tasks["oxlorg.opnsense.dnsmasq_general"]["oxlorg.opnsense.dnsmasq_general"]
    assert general["port"] == 0
    assert not any(m and m.startswith("oxlorg.opnsense.dhcp_") for m in tasks)


def test_split_dns_overrides_match_pfsense():
    overrides = {
        (h["hostname"], h["domain"], h["value"])
        for h in DEFAULTS["opnsense_unbound_host_overrides"]
    }
    assert overrides == {
        ("chair", "herro.me", "192.168.1.236"),
        ("graphy", "herro.me", "192.168.1.150"),
        ("jelly", "herro.me", "192.168.1.150"),
        ("jellysee", "herro.me", "192.168.1.150"),
    }


def test_hostname_keeps_the_loki_label():
    # {host="core.home.arpa"}: Loki LogSourceSilent and the logs dashboard.
    assert f'{DEFAULTS["opnsense_hostname"]}.{DEFAULTS["opnsense_domain"]}' == "core.home.arpa"
    assert DEFAULTS["opnsense_lan_address"] == "192.168.1.1"


def test_syslog_goes_over_tcp_in_rfc5424_to_the_aggregator():
    assert DEFAULTS["opnsense_syslog_transport"] == "tcp4"
    assert (DEFAULTS["opnsense_syslog_target"], DEFAULTS["opnsense_syslog_port"]) == (
        "192.168.1.232",
        5514,
    )
    syslog = [t for _, t in role_tasks() if module_of(t) == "oxlorg.opnsense.syslog"]
    assert syslog and syslog[0]["oxlorg.opnsense.syslog"]["rfc5424"] is True


def test_port_forwards_target_live_lan_hosts_only():
    targets = {f["target"] for f in DEFAULTS["opnsense_port_forwards"]}
    assert all(ipaddress.ip_address(t) in LAN for t in targets)
    # 192.168.1.167 was the ELK VM, decommissioned 2026-03-15.
    assert "192.168.1.167" not in targets
    assert {"192.168.1.150", "192.168.1.141", "192.168.1.144"} == targets
    npm = {f["destination_port"] for f in DEFAULTS["opnsense_port_forwards"] if f["target"] == "192.168.1.150"}
    assert npm == {"80", "443"}


def test_vpn_listeners_are_open_on_wan():
    wan = {
        (r["protocol"], r["destination_port"])
        for r in DEFAULTS["opnsense_filter_rules"]
        if r["interface"] == ["wan"]
    }
    assert wan == {("UDP", "51820"), ("UDP", "1194")}


def test_rule_descriptions_are_unique():
    # The rule module matches on description, so a duplicate would make two
    # list entries fight over one rule and never converge.
    names = [r["description"] for r in DEFAULTS["opnsense_filter_rules"]]
    assert len(names) == len(set(names))
    names = [f["description"] for f in DEFAULTS["opnsense_port_forwards"]]
    assert len(names) == len(set(names))


def test_wireguard_reuses_the_pfsense_tunnel():
    server = DEFAULTS["opnsense_wireguard_server"]
    assert server["public_key"] == "yMFpw30TMf9d99Fj/3KYm2hIEZ9WAyyYnkM+ia4WKVk="
    assert (server["address"], server["port"]) == ("192.168.3.1/24", 51820)
    peers = {p["public_key"]: p["allowed_ips"] for p in DEFAULTS["opnsense_wireguard_peers"]}
    assert peers == {"bOazFfb2xjEun0TuHXVqK7GWL2U2i1JEpqPMOKNF+j8=": ["192.168.3.2/32"]}


def test_second_wan_is_off_by_default():
    assert DEFAULTS["opnsense_xfinity_enabled"] is False
    defaults = [g for g in DEFAULTS["opnsense_gateways"] if g["default_gw"]]
    assert [g["name"] for g in defaults] == ["WAN_DHCP"]


# --- Secrets ---------------------------------------------------------------


def test_no_secret_values_in_the_role():
    text = "\n".join(p.read_text() for p in ROLE.rglob("*.yml"))
    # 44-char base64 is a WireGuard key. Only public keys may appear literally.
    for match in re.finditer(r"[A-Za-z0-9+/]{43}=", text):
        line = text[: match.start()].rsplit("\n", 1)[-1]
        assert "public_key:" in line, f"key-shaped literal outside public_key: {line!r}"
    for name in ("opnsense_api_key", "opnsense_api_secret", "opnsense_wireguard_private_key"):
        assert DEFAULTS[name].startswith("{{ lookup('ansible.builtin.env', ")


def test_tasks_that_carry_secrets_are_no_log():
    for name, task in role_tasks():
        args = task.get(module_of(task) or "", {}) or {}
        if "private_key" in args or "psk" in args:
            assert task.get("no_log") is True, f"{name}: {task.get('name')}"


def test_certificate_validation_is_on_by_default():
    assert DEFAULTS["opnsense_ssl_verify"] is True


# --- Blast radius ------------------------------------------------------------


def test_opnsense_is_not_reachable_from_the_timers_or_site():
    assert "opnsense" not in (REPO / "site.yml").read_text()
    for wrapper in ("run-proxmox.sh", "run-security.sh", "run-cmd-center.sh"):
        assert "opnsense" not in (REPO / "scripts" / wrapper).read_text()
    cfg = configparser.ConfigParser()
    cfg.read(REPO / "ansible.cfg")
    assert "opnsense" not in cfg["defaults"]["inventory"]
    assert "opnsense" not in (REPO / "inventory.static.ini").read_text()


def test_the_router_inventory_holds_one_local_host():
    text = (REPO / "inventory.opnsense.ini").read_text()
    hosts = [l for l in text.splitlines() if l and not l.startswith(("#", "["))]
    assert len(hosts) == 1 and "ansible_connection=local" in hosts[0]


def test_firewall_rules_apply_under_a_savepoint():
    tasks = [t for name, t in role_tasks() if name == "firewall.yml"]
    actions = [t["oxlorg.opnsense.savepoint"]["action"] for t in tasks if "oxlorg.opnsense.savepoint" in t]
    assert actions == ["create", "apply", "cancel_rollback"]
    rules = [t for t in tasks if "oxlorg.opnsense.rule" in t]
    assert rules and rules[0]["oxlorg.opnsense.rule"]["reload"] is False


@pytest.mark.parametrize("flag", ["-i", "--inventory=x", "-ifoo", "--inventory-file"])
def test_wrapper_refuses_another_inventory(flag: str, tmp_path: Path):
    # Argument parsing happens before anything is sourced, so this never
    # reaches 1Password or the automation checkout.
    result = subprocess.run(
        ["bash", str(WRAPPER), flag, "x"],
        capture_output=True,
        text=True,
        timeout=10,
        env={"PATH": "/usr/bin:/bin", "HOME": str(tmp_path), "ANSIBLE_AUTOMATION_REPO_DIR": str(tmp_path)},
    )
    assert result.returncode == 2
    assert "not allowed" in result.stderr


def test_wrapper_parses():
    subprocess.run(["bash", "-n", str(WRAPPER)], check=True)


# --- Port forward idempotence ---------------------------------------------
# The d_nat API has no module, so port_forwards.yml decides add, update or
# skip in Jinja. The fixture is a real search_rule response from OPNsense
# 26.7.11 (audit blobs removed) holding the two anti-lockout rows plus
# "NPM HTTPS" as wanted and "NPM HTTP" pointing at the wrong port (8080).
# Rendered with Ansible's own Templar: a first version of this logic passed
# None through string templating and broke on the first missing rule.

DNAT_FIXTURE = REPO / "tests" / "fixtures" / "opnsense-dnat-search-26.7.11.json"


def _port_forward_plan(rows: list[dict]) -> dict[str, tuple[bool, str]]:
    from ansible.parsing.dataloader import DataLoader
    from ansible.plugins.loader import init_plugin_loader
    from ansible.template import Templar

    init_plugin_loader()
    tasks = yaml.safe_load((ROLE / "tasks" / "port_forwards.yml").read_text())
    index_expr = tasks[1]["ansible.builtin.set_fact"]["opnsense_dnat_by_descr"]
    forward = tasks[2]
    index = Templar(
        loader=DataLoader(), variables={"opnsense_dnat_current": {"response": {"rows": rows}}}
    ).template(index_expr)
    plan = {}
    for item in DEFAULTS["opnsense_port_forwards"]:
        variables = {"opnsense_dnat_by_descr": index, "item": item}
        variables["opnsense_dnat_uuid"] = Templar(loader=DataLoader(), variables=variables).template(
            forward["vars"]["opnsense_dnat_uuid"]
        )
        templar = Templar(loader=DataLoader(), variables=variables)
        differs = templar.template(forward["vars"]["opnsense_dnat_differs"])
        url = templar.template(forward["oxlorg.opnsense.raw"]["url"])
        plan[item["description"]] = (str(differs).strip() == "True", url)
    return plan


def test_port_forwards_add_update_or_skip():
    rows = json.loads(DNAT_FIXTURE.read_text())["rows"]
    plan = _port_forward_plan(rows)
    https = next(r["uuid"] for r in rows if r.get("descr") == "NPM HTTPS")
    http = next(r["uuid"] for r in rows if r.get("descr") == "NPM HTTP")
    assert plan["NPM HTTPS"] == (False, f"firewall/d_nat/set_rule/{https}")
    assert plan["NPM HTTP"] == (True, f"firewall/d_nat/set_rule/{http}")
    for name in ("Enshrouded", "Enshrouded Steam advertisement", "Palworld query", "Palworld game"):
        assert plan[name] == (True, "firewall/d_nat/add_rule")


def test_port_forwards_ignore_automatic_rules():
    rows = [r for r in json.loads(DNAT_FIXTURE.read_text())["rows"] if r.get("is_automatic")]
    assert len(rows) == 2
    plan = _port_forward_plan(rows)
    assert all(v == (True, "firewall/d_nat/add_rule") for v in plan.values())
