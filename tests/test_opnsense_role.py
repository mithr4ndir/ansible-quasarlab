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


def test_dhcp_range_names_the_interface_the_way_the_module_looks_it_up():
    # dnsmasq_range matches the display name ("LAN"), dnsmasq_general the id ("lan").
    # With the id the run stops before the range exists, so nobody gets an address.
    tasks = yaml.safe_load((ROLE / "tasks" / "dhcp.yml").read_text())
    (dhcp_range,) = [t["oxlorg.opnsense.dnsmasq_range"] for t in tasks if "oxlorg.opnsense.dnsmasq_range" in t]
    (general,) = [t["oxlorg.opnsense.dnsmasq_general"] for t in tasks if "oxlorg.opnsense.dnsmasq_general" in t]
    assert dhcp_range["interface"] == "{{ opnsense_if_lan_name }}"
    assert general["interfaces"] == ["{{ opnsense_if_lan }}"]
    assert (DEFAULTS["opnsense_if_lan"], DEFAULTS["opnsense_if_lan_name"]) == ("lan", "LAN")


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
        ("argocd", "herro.me", "192.168.1.150"),
        ("auth", "herro.me", "192.168.1.150"),
        ("chair", "herro.me", "192.168.1.236"),
        ("gc", "herro.me", "192.168.1.150"),
        ("graphy", "herro.me", "192.168.1.150"),
        ("jelly", "herro.me", "192.168.1.150"),
        ("jellysee", "herro.me", "192.168.1.150"),
        ("wazuh", "herro.me", "192.168.1.150"),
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
    # .141 and .144 were game servers, retired by 2026-12-30.
    assert targets == {"192.168.1.150"}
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


def test_firewall_rules_apply_without_savepoints():
    # OPNsense 26.7 removed firewall/filter/savepoint (404, staging VM
    # 2026-12-14). The role must not depend on it, must check the LAN
    # anti-lockout rule and the rule interfaces before writing a rule, and
    # must prove the API still answers after applying.
    tasks = [t for name, t in role_tasks() if name == "firewall.yml"]
    assert not any("oxlorg.opnsense.savepoint" in t for t in tasks)
    names = [t.get("name", "") for t in tasks]
    rule_at = next(i for i, t in enumerate(tasks) if "oxlorg.opnsense.rule" in t)
    assert names.index("Assert the LAN anti-lockout rule is in place") < rule_at
    assert names.index("Assert every rule interface exists") < rule_at
    assert tasks[rule_at]["oxlorg.opnsense.rule"]["reload"] is False
    apply = next(t for t in tasks if t.get("oxlorg.opnsense.raw", {}).get("url") == "firewall/filter/apply")
    probe = next(t for t in tasks if t.get("oxlorg.opnsense.raw", {}).get("url") == "core/system/status")
    assert tasks.index(apply) < tasks.index(probe)
    assert probe["until"] == "opnsense_after_apply is succeeded"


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
    index_expr = _task("port_forwards.yml", "Index existing rules by description")["ansible.builtin.set_fact"]["opnsense_dnat_by_descr"]
    forward = _task("port_forwards.yml", "Port forward {{ item.description }}")
    index = Templar(
        loader=DataLoader(), variables={"opnsense_dnat_current": {"response": {"rows": rows}}}
    ).template(index_expr)
    plan = {}
    for item in DEFAULTS["opnsense_port_forwards"]:
        variables = {"opnsense_dnat_by_descr": index, "item": item}
        variables["opnsense_dnat_uuid"] = Templar(loader=DataLoader(), variables=variables).template(
            forward["vars"]["opnsense_dnat_uuid"]
        )
        variables["opnsense_dnat_differs"] = forward["vars"]["opnsense_dnat_differs"]
        templar = Templar(loader=DataLoader(), variables=variables)
        # The task's own when:, as Ansible evaluates it. Stripping the rendered
        # string here once hid a leading space that made "| bool" False, so
        # the role never created a port forward (found 2026-12-15).
        differs = templar.template("{{ " + forward["when"] + " }}")
        url = templar.template(forward["oxlorg.opnsense.raw"]["url"])
        plan[item["description"]] = (differs is True or differs == "True", url)
    return plan


def _converged_rows() -> list[dict]:
    # The fixture predates NAT reflection; a converged rule carries purenat.
    rows = json.loads(DNAT_FIXTURE.read_text())["rows"]
    for r in rows:
        if r.get("descr") in ("NPM HTTPS", "NPM HTTP"):
            r["natreflection"] = "purenat"
    return rows


def test_port_forwards_add_update_or_skip():
    rows = _converged_rows()
    plan = _port_forward_plan(rows)
    https = next(r["uuid"] for r in rows if r.get("descr") == "NPM HTTPS")
    http = next(r["uuid"] for r in rows if r.get("descr") == "NPM HTTP")
    assert plan["NPM HTTPS"] == (False, f"firewall/d_nat/set_rule/{https}")
    assert plan["NPM HTTP"] == (True, f"firewall/d_nat/set_rule/{http}")
    missing = [r for r in rows if r.get("descr") != "NPM HTTP"]
    assert _port_forward_plan(missing)["NPM HTTP"] == (True, "firewall/d_nat/add_rule")


def test_port_forwards_turn_on_nat_reflection():
    # pfSense reflects every forward (purenat). A rule left at the system
    # default (reflection off on OPNsense) must be updated.
    rows = _converged_rows()
    for r in rows:
        if r.get("descr") == "NPM HTTPS":
            r["natreflection"] = ""
    https = next(r["uuid"] for r in rows if r.get("descr") == "NPM HTTPS")
    assert _port_forward_plan(rows)["NPM HTTPS"] == (True, f"firewall/d_nat/set_rule/{https}")
    wanted = _task("port_forwards.yml", "Port forward {{ item.description }}")["vars"]["opnsense_dnat_wanted"]
    assert "purenat" in wanted["natreflection"]


def test_port_forwards_ignore_automatic_rules():
    rows = [r for r in json.loads(DNAT_FIXTURE.read_text())["rows"] if r.get("is_automatic")]
    assert len(rows) == 2
    plan = _port_forward_plan(rows)
    assert all(v == (True, "firewall/d_nat/add_rule") for v in plan.values())


def _deleted(rows: list[dict]) -> list[str]:
    index = _task("port_forwards.yml", "Index existing rules by description")["ansible.builtin.set_fact"]
    task = next(t for n, t in role_tasks() if n == "port_forwards.yml" and "Delete port forward" in t.get("name", ""))
    variables = {"opnsense_dnat_current": {"response": {"rows": rows}},
                 "opnsense_port_forwards": DEFAULTS["opnsense_port_forwards"]}
    variables["opnsense_dnat_by_descr"] = _render(index["opnsense_dnat_by_descr"], variables)
    variables["opnsense_dnat_kept"] = _render(task["vars"]["opnsense_dnat_kept"], variables)
    return [r["uuid"] for r in _render(task["loop"], variables)]


def test_port_forwards_not_in_the_list_are_deleted():
    # Until 2026-12-31 a forward dropped from the list stayed open on the router.
    rows = _converged_rows()
    assert _deleted(rows) == []
    stale = [{"uuid": "stale-1", "descr": "Old game server"}, {"uuid": "stale-2", "descr": ""}]
    assert _deleted(rows + stale) == ["stale-1", "stale-2"]


def test_a_second_port_forward_with_a_wanted_name_is_deleted():
    rows = _converged_rows()
    https = next(r for r in rows if r.get("descr") == "NPM HTTPS")
    deleted = _deleted([*rows, dict(https, uuid="copy")])
    # One of the two stays, whichever the update task works on.
    assert deleted == [https["uuid"]]


def test_automatic_rules_are_never_deleted():
    rows = [r for r in json.loads(DNAT_FIXTURE.read_text())["rows"] if r.get("is_automatic")]
    assert len(rows) == 2 and _deleted(rows) == []


@pytest.mark.parametrize("names,ok", [(["a", "b"], True), ([], False), (["a", "a"], False)])
def test_an_empty_or_ambiguous_forward_list_is_refused(names, ok):
    task = _task("main.yml", "Assert the wanted port forwards are listed once each")
    # Before the block that talks to the router, whatever --tags says.
    order = [t["name"] for t in yaml.safe_load((ROLE / "tasks" / "main.yml").read_text())]
    assert order.index(task["name"]) < order.index("Configure the router") and task["tags"] == ["always"]
    variables = {"opnsense_port_forwards": [{"description": n} for n in names]}
    assert all(_truthy(_render(e, variables)) for e in task["ansible.builtin.assert"]["that"]) is ok


def test_forward_deletion_comes_after_the_additions_and_is_applied():
    names = [t.get("name", "") for n, t in role_tasks() if n == "port_forwards.yml"]
    delete = next(i for i, n in enumerate(names) if n.startswith("Delete port forward"))
    assert names.index("Fail on a rejected port forward") < delete < names.index("Apply destination NAT")
    assert "opnsense_dnat_deleted is changed" in _task("port_forwards.yml", "Apply destination NAT")["when"]


# --- The router pair ---------------------------------------------------------


@pytest.mark.parametrize("change,ok", [
    ({}, True),
    ({"status": "BACKUP"}, False),
    ({"advskew": "100"}, False),  # the standby, while it stands in
    ({"subnet": "192.168.9.1"}, False),
    (None, False),
], ids=["primary", "not-in-charge", "standby-in-charge", "other-address", "no-carp"])
def test_the_role_only_runs_on_the_primary_router_in_charge(change, ok):
    row = {"interface": "LAN", "vhid": "1", "advbase": "1", "advskew": "0", "subnet": "192.168.1.1",
           "status": "MASTER", "mode": "carp"}
    rows = [] if change is None else [dict(row, **change)]
    task = _task("main.yml", "Assert this is the primary router and it is in charge")
    variables = {"opnsense_vip": {"response": {"rows": rows}}, "opnsense_lan_address": DEFAULTS["opnsense_lan_address"]}
    assert _truthy(_render(task["ansible.builtin.assert"]["that"][0], variables)) is ok


def test_the_pair_check_cannot_be_skipped_and_comes_before_every_change():
    assert DEFAULTS["opnsense_pair"] is True
    assert DEFAULTS["opnsense_api_host"] == DEFAULTS["opnsense_lan_address"]
    block = next(t for n, t in role_tasks() if n == "main.yml" and "block" in t)["block"]
    names = [t["name"] for t in block]
    guard = names.index("Assert this is the primary router and it is in charge")
    assert guard < min(i for i, t in enumerate(block) if "ansible.builtin.import_tasks" in t)
    for name in ("Read which router holds the shared address", names[guard]):
        assert block[names.index(name)]["tags"] == ["always"]


# --- Guards rendered against real OPNsense 26.7.11p1 responses -------------
# Fixtures captured from the converged staging VM on 2026-12-14 (keys in the
# WireGuard row replaced). Each guard is evaluated with Ansible's own Templar
# both ways: it must pass on the real response and fail on a broken one.

FIXTURES = REPO / "tests" / "fixtures"


def _render(expr: str, variables: dict):
    from ansible.parsing.dataloader import DataLoader
    from ansible.plugins.loader import init_plugin_loader
    from ansible.template import Templar

    init_plugin_loader()
    templar = Templar(loader=DataLoader(), variables=variables)
    expr = expr.strip()
    return templar.template(expr if expr.startswith("{{") else "{{ " + expr + " }}")


def _truthy(value) -> bool:
    return str(value).strip() == "True"


def _task(file: str, name: str) -> dict:
    return next(t for n, t in role_tasks() if n == file and t.get("name") == name)


def test_anti_lockout_guard_reads_the_real_rule_list():
    task = _task("firewall.yml", "Assert the LAN anti-lockout rule is in place")
    expr = task["ansible.builtin.assert"]["that"][0]
    rows = json.loads((FIXTURES / "opnsense-filter-search-26.7.11.json").read_text())["rows"]
    assert _truthy(_render(expr, {"opnsense_filter_current": {"response": {"rows": rows}}}))
    without = [r for r in rows if (r.get("description") or "").lower() != "anti-lockout rule"]
    assert len(without) < len(rows)
    assert not _truthy(_render(expr, {"opnsense_filter_current": {"response": {"rows": without}}}))


def test_rule_interface_guard_needs_the_openvpn_group():
    task = _task("firewall.yml", "Assert every rule interface exists")
    live = json.loads((FIXTURES / "opnsense-filter-interfaces-26.7.11.json").read_text())

    def missing(response: dict) -> list:
        variables = {"opnsense_rule_interfaces": {"response": response},
                     "opnsense_filter_rules": DEFAULTS["opnsense_filter_rules"]}
        for k, v in task["vars"].items():
            variables[k] = _render(v, variables)
        return _render("opnsense_wanted | difference(opnsense_available)", variables)

    assert missing(live) == []
    # Before bootstrap B8 the openvpn group does not exist.
    pruned = json.loads(json.dumps(live))
    for group in pruned.values():
        group["items"] = [i for i in group.get("items", []) if i["value"] != "openvpn"]
    assert missing(pruned) == ["openvpn"]


def _wg_when(row_overrides: dict | None, private_key: str = "FIXTUREprivFIXTUREprivFIXTUREprivFIXTUREpr=") -> bool:
    task = _task("wireguard.yml", "WireGuard server {{ opnsense_wireguard_server.name }}")
    rows = json.loads((FIXTURES / "opnsense-wg-search-26.7.11.json").read_text())["rows"]
    if row_overrides is None:
        rows = []
    else:
        rows[0].update(row_overrides)
    server = dict(DEFAULTS["opnsense_wireguard_server"], public_key="FIXTUREpubFIXTUREpubFIXTUREpubFIXTUREpubFI=")
    variables = {
        "opnsense_wg_servers": {"response": {"rows": rows}},
        "opnsense_wireguard_server": server,
        "opnsense_wireguard_peers": DEFAULTS["opnsense_wireguard_peers"],
        "opnsense_wireguard_private_key": private_key,
    }
    variables["opnsense_wg_row"] = _render(task["vars"]["opnsense_wg_row"], variables)
    return _truthy(_render(task["when"], variables))


def test_wireguard_server_is_left_alone_when_it_matches():
    # The module alone reported a change on every run (search_server's own
    # empty allowed_ips field hides tunneladdress from it).
    assert _wg_when({}) is False


@pytest.mark.parametrize(
    "override",
    [None, {"port": "51821"}, {"mtu": "1500"}, {"tunneladdress": "192.168.4.1/24"},
     {"%peers": ""}, {"enabled": "0"}, {"pubkey": "other"}],
    ids=["missing", "port", "mtu", "address", "peers", "disabled", "pubkey"],
)
def test_wireguard_server_drift_is_corrected(override):
    assert _wg_when(override) is True


def test_wireguard_server_private_key_drift_is_corrected():
    assert _wg_when({}, private_key="another") is True


def _node_exporter_when(current: dict) -> bool:
    task = _task("monitoring.yml", "Enable node_exporter on the LAN address")
    variables = {"opnsense_lan_address": "192.168.1.254", "opnsense_node_exporter_get": {"response": current}}
    variables["opnsense_node_exporter_wanted"] = _render(
        json.dumps(task["vars"]["opnsense_node_exporter_wanted"]), variables)
    variables["opnsense_node_exporter_current"] = _render(task["vars"]["opnsense_node_exporter_current"], variables)
    return _truthy(_render(task["when"], variables))


def test_node_exporter_collectors_are_enabled_and_idempotent():
    converged = json.loads((FIXTURES / "opnsense-nodeexporter-get-26.7.11.json").read_text())
    assert _node_exporter_when(converged) is False
    # What the plugin ships with: every collector off, listening everywhere.
    fresh = {"general": dict(converged["general"], listenaddress="0.0.0.0",
                             **{c: "0" for c in ("cpu", "filesystem", "meminfo", "netdev", "loadavg", "zfs")})}
    assert _node_exporter_when(fresh) is True
    wanted = _task("monitoring.yml", "Enable node_exporter on the LAN address")["vars"]["opnsense_node_exporter_wanted"]
    assert {c for c in ("cpu", "filesystem", "meminfo", "netdev", "loadavg") if wanted[c] == "1"} == {
        "cpu", "filesystem", "meminfo", "netdev", "loadavg"}


@pytest.mark.parametrize("version,ok", [("26.7", False), ("26.7.10", False), ("26.7.11", True),
                                         ("26.7.11p1", True), ("27.1", True)])
def test_firmware_guard_refuses_the_broken_release(version, ok):
    task = _task("main.yml", "Assert the firmware is past the broken 26.7 release web server")
    expr = task["ansible.builtin.assert"]["that"][0]
    variables = {"opnsense_firmware": {"response": {"product": {"product_version": version}}},
                 "opnsense_min_version": DEFAULTS["opnsense_min_version"]}
    assert _truthy(_render(expr, variables)) is ok


def test_wrapper_is_executable_in_git():
    # #288 committed it 100644, so the documented `scripts/run-opnsense.sh`
    # answered "Permission denied" on command-center1.
    mode = subprocess.run(["git", "ls-files", "-s", str(WRAPPER.relative_to(REPO))], cwd=REPO,
                          capture_output=True, text=True, check=True).stdout.split()[0]
    assert mode == "100755"


def test_unbound_acls_send_a_description():
    # Optional in the module, required by OPNsense 26.7: "Field 'description' must be set".
    task = next(t for _, t in role_tasks() if module_of(t) == "oxlorg.opnsense.unbound_acl")
    assert task["oxlorg.opnsense.unbound_acl"]["description"]


@pytest.mark.parametrize("enabled,expected", [(True, True), (False, False), ("{{ false }}", False)])
def test_disabled_gateways_are_skipped(enabled, expected):
    # A gateway on a disabled interface is rejected ("Option [] not in list"),
    # and XFINITY's opt1 stays disabled while D1 is off.
    task = next(t for _, t in role_tasks() if module_of(t) == "oxlorg.opnsense.gateway")
    item = dict(DEFAULTS["opnsense_gateways"][1], enabled=enabled)
    assert _truthy(_render(task["when"], {"item": item})) is expected


# --- Parity audit 2026-12-15: OpenVPN, Monit, Unbound ----------------------

def test_wrapper_loads_the_openvpn_keys_from_1password():
    text = WRAPPER.read_text()
    for env, field in (("OPNSENSE_OVPN_SERVER_KEY_B64", "server_key_b64"), ("OPNSENSE_OVPN_TLS_KEY_B64", "tls_key_b64")):
        assert re.search(rf"^{env}\s+\S+\s+op://Infrastructure/OPNsense OpenVPN/{field}$", text, re.M), env
        assert f"lookup('ansible.builtin.env', '{env}')" in (ROLE / "defaults" / "main.yml").read_text()


def test_openvpn_role_files_are_public_certificates_only():
    for name in ("openvpn-ca.pem", "openvpn-server.pem"):
        text = (ROLE / "files" / name).read_text()
        assert text.startswith("-----BEGIN CERTIFICATE-----") and text.count("BEGIN") == 1
        assert "PRIVATE" not in text and "Static key" not in text


def test_openvpn_key_tasks_are_no_log():
    for name in ("Assert OpenVPN key material is present", "OpenVPN tls-crypt key"):
        assert _task("openvpn.yml", name).get("no_log") is True
    cert = next(t for n, t in role_tasks() if n == "openvpn.yml" and "prv_payload" in json.dumps(t))
    assert cert.get("no_log") is True


def test_openvpn_matches_the_pfsense_server():
    s = DEFAULTS["opnsense_openvpn_server"]
    assert (s["port"], s["tunnel_network"], s["ca"], s["certificate"]) == (1194, "192.168.2.0/24", "Nebulis-CA", "openvpn_real")
    assert s["local_networks"] == ["192.168.2.0/24", "192.168.1.0/24"]
    assert s["dns_servers"] == ["192.168.2.1"]
    assert s["data_ciphers"] == ["AES-256-GCM", "AES-128-GCM", "CHACHA20-POLY1305"]
    task = _task("openvpn.yml", "OpenVPN server {{ opnsense_openvpn_server.name }}")["oxlorg.opnsense.openvpn_server"]
    assert task["auth_mode"] == ["Local Database"] and task["verify_client_cert"] == "require"
    assert task["authentication"] == "SHA256" and task["protocol"] == "udp4"


@pytest.mark.parametrize("status,starts", [("stopped", True), ("running", False), ("", True)])
def test_monit_is_started_when_reconfigure_left_it_stopped(status, starts):
    task = _task("monit.yml", "Start Monit")
    variables = {"opnsense_reload": True, "opnsense_monit_status": {"response": {"status": status}}}
    assert _truthy(_render(task["when"], variables)) is starts


@pytest.mark.parametrize("ident,ver,sets", [("1", "1", False), ("0", "1", True), ("1", "0", True)])
def test_unbound_identity_and_version_stay_hidden(ident, ver, sets):
    task = _task("dns.yml", "Hide Unbound identity and version")
    adv = {"hideidentity": ident, "hideversion": ver}
    variables = {"opnsense_unbound_settings": {"response": {"unbound": {"advanced": adv}}}}
    assert _truthy(_render(task["when"], variables)) is sets
