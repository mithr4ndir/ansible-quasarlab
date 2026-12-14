#!/usr/bin/env python3
"""Build a pre-seeded OPNsense 26.7 conf/config.xml from the installed default.

Translated from the pfSense 2.8.1 config (igb0 WAN DHCP, igb1 LAN, igb2 OPT1
"XFINITY" DHCP, igb3 OPT2), with the changes a first boot needs:
  - DHCP server (Dnsmasq) OFF and router advertisements OFF: never two DHCP
    servers or two routers on one segment.
  - IPv6 off on LAN (no track6, so no RA); WAN DHCPv6 is a B5 step on the box.
  - XFINITY (opt1) and OPT2 assigned but disabled (decision D1).
  - root password (bcrypt), root ssh key, sshd on LAN with keys only.
  - an API key for root (crypt $6$ hash, OPNsense ApiKeyField format).
  - web GUI cert signed by our CA, so clients verify TLS instead of skipping it.
  - initial wizard suppressed.

usage: mkconfig.py --base default-config.xml --secrets DIR --nic igb|vtnet
                   [--wan-index 0 --lan-index 1 --opt-count 2]
                   --lan-ip 192.168.1.250 --hostname core --console serial|video
                   --out config.xml

--base is /conf/config.xml of an installed OPNsense 26.7 (see the runbook).
--secrets holds root.hash (bcrypt), root.pub (ssh public key), api.key,
api.secret.hash (crypt $6$), ca.pem, web.pem, web.key. Nothing is printed.
Every assigned NIC must exist on the target: a config that names a missing
NIC is silently remapped to the factory default (LAN on the first NIC).
"""
from __future__ import annotations

import argparse
import base64
import ipaddress
import re
import uuid
import xml.etree.ElementTree as ET
from pathlib import Path


def sub(parent: ET.Element, tag: str, text: str | None = None) -> ET.Element:
    el = parent.find(tag)
    if el is None:
        el = ET.SubElement(parent, tag)
    if text is not None:
        el.text = text
    return el


def b64file(path: Path) -> str:
    return base64.b64encode(path.read_bytes()).decode()


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--base", required=True)
    ap.add_argument("--secrets", required=True)
    ap.add_argument("--nic", choices=["igb", "vtnet"], required=True)
    ap.add_argument("--lan-ip", required=True)
    ap.add_argument("--hostname", default="core")
    ap.add_argument("--domain", default="home.arpa")
    ap.add_argument("--console", choices=["serial", "video"], default="serial")
    ap.add_argument("--wan-index", type=int, default=0)
    ap.add_argument("--lan-index", type=int, default=1)
    ap.add_argument("--opt-count", type=int, choices=[0, 1, 2], default=2)
    ap.add_argument("--out", required=True)
    a = ap.parse_args()

    lan_ip = ipaddress.ip_address(a.lan_ip)
    if lan_ip not in ipaddress.ip_network("192.168.1.0/24"):
        raise SystemExit("LAN IP must be in 192.168.1.0/24")
    if not re.fullmatch(r"[a-z][a-z0-9-]{0,30}", a.hostname):
        raise SystemExit("bad hostname")
    sec = Path(a.secrets)
    tree = ET.parse(a.base)
    root = tree.getroot()

    # No first-login wizard.
    for el in root.findall("trigger_initial_wizard"):
        root.remove(el)

    system = root.find("system")
    sub(system, "hostname", a.hostname)
    sub(system, "domain", a.domain)
    sub(system, "timezone", "America/Los_Angeles")  # pfSense: US/Pacific
    for el in system.findall("dnsserver"):
        system.remove(el)
    for ns in ("1.1.1.1", "8.8.8.8"):  # as on pfSense
        ET.SubElement(system, "dnsserver").text = ns
    sub(system, "primaryconsole", a.console)
    sub(system, "secondaryconsole", "video" if a.console == "serial" else "serial")

    user = next(u for u in system.findall("user") if u.findtext("name") == "root")
    sub(user, "password", (sec / "root.hash").read_text().strip())
    sub(user, "authorizedkeys", b64file(sec / "root.pub"))
    key = (sec / "api.key").read_text().strip()
    secret_hash = (sec / "api.secret.hash").read_text().strip()
    if not re.fullmatch(r"[A-Za-z0-9+/=]{80}", key) or not secret_hash.startswith("$6$"):
        raise SystemExit("api key material malformed")
    # Exactly two fields. ApiKeyField::get() (26.7) only matches lines with
    # count(explode("|")) == 2, although add() writes key|hash|created|descr:
    # a four-field pre-seed boots fine and every API call answers 401.
    sub(user, "apikeys", f"{key}|{secret_hash}")

    ssh = sub(system, "ssh")
    sub(ssh, "group", "admins")
    sub(ssh, "enabled", "enabled")
    sub(ssh, "permitrootlogin", "1")
    sub(ssh, "passwordauth", "0")
    sub(ssh, "interfaces", "lan")

    # Interfaces, translated from pfSense (igbN) or renamed for a VM (vtnetN).
    ifs = root.find("interfaces")
    for tag in ("wan", "lan", "opt1", "opt2"):
        el = ifs.find(tag)
        if el is not None:
            ifs.remove(el)
    if a.wan_index == a.lan_index:
        raise SystemExit("WAN and LAN need different NICs")
    used = {a.wan_index, a.lan_index}
    spare = [n for n in range(2 + a.opt_count) if n not in used]
    if len(spare) < a.opt_count:
        raise SystemExit("not enough NIC indexes for the OPT interfaces")
    nic = lambda n: f"{a.nic}{n}"  # noqa: E731
    wan = ET.SubElement(ifs, "wan")
    for k, v in (("enable", "1"), ("if", nic(a.wan_index)), ("descr", "WAN"), ("ipaddr", "dhcp"),
                 ("blockpriv", "1"), ("blockbogons", "1")):
        ET.SubElement(wan, k).text = v
    lan = ET.SubElement(ifs, "lan")
    for k, v in (("enable", "1"), ("if", nic(a.lan_index)), ("descr", "LAN"), ("ipaddr", str(lan_ip)),
                 ("subnet", "24")):
        ET.SubElement(lan, k).text = v
    if a.opt_count >= 1:  # pfSense opt1 on igb2: the XFINITY WAN, disabled (D1)
        opt1 = ET.SubElement(ifs, "opt1")
        for k, v in (("if", nic(spare[0])), ("descr", "XFINITY"), ("ipaddr", "dhcp"),
                     ("blockpriv", "1"), ("blockbogons", "1")):
            ET.SubElement(opt1, k).text = v
    if a.opt_count >= 2:  # pfSense opt2 on igb3, never enabled
        opt2 = ET.SubElement(ifs, "opt2")
        for k, v in (("if", nic(spare[1])), ("descr", "OPT2")):
            ET.SubElement(opt2, k).text = v

    # DHCP and RA off. Dnsmasq is the DHCP server in a default 26.7 install.
    dnsmasq = root.find("dnsmasq")
    sub(dnsmasq, "enable", "0")
    sub(dnsmasq.find("dhcp"), "enable_ra", "0")
    for r in dnsmasq.findall("dhcp_ranges"):
        dnsmasq.remove(r)

    # Web GUI certificate signed by our CA.
    ca_ref = uuid.uuid4().hex[:13]
    cert_ref = uuid.uuid4().hex[:13]
    for el in root.findall("ca"):
        root.remove(el)
    ca = ET.SubElement(root, "ca", {"uuid": str(uuid.uuid4())})
    for k, v in (("refid", ca_ref), ("descr", "QuasarLab OPNsense staging CA"),
                 ("crt", b64file(sec / "ca.pem")), ("prv", ""), ("serial", "1")):
        ET.SubElement(ca, k).text = v
    cert = root.find("cert")
    sub(cert, "refid", cert_ref)
    sub(cert, "descr", "Web GUI TLS certificate (core.home.arpa)")
    sub(cert, "caref", ca_ref)
    sub(cert, "crt", b64file(sec / "web.pem"))
    sub(cert, "prv", b64file(sec / "web.key"))
    sub(system.find("webgui"), "ssl-certref", cert_ref)

    ET.indent(tree, "  ")
    tree.write(a.out, encoding="unicode", xml_declaration=True)
    print(f"wrote {a.out}: {a.nic} mapping, LAN {lan_ip}/24, hostname {a.hostname}.{a.domain}, DHCP off")


if __name__ == "__main__":
    main()
