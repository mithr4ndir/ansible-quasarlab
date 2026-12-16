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
  - optional: WAN MAC cloned from pfSense igb0 (--wan-mac), so the AT&T
    gateway's IP passthrough, which is bound to that MAC, keeps handing the
    public address to the new box.
  - optional: the WireGuard instance and peers from roles/opnsense/defaults
    (--wireguard-defaults), keys from wg.key/wg.pub in --secrets. The role's
    first run replaces the key with the real one (P3) when they differ.

usage: mkconfig.py --base default-config.xml --secrets DIR --nic igb|vtnet
                   [--wan-index 0 --lan-index 1 --opt-count 2]
                   --lan-ip 192.168.1.250 --hostname core --console serial|video
                   [--wan-mac 00:e0:97:1d:49:56]
                   [--wireguard-defaults roles/opnsense/defaults/main.yml]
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


WG_KEY = re.compile(r"[A-Za-z0-9+/]{43}=")


def add_wireguard(root: ET.Element, defaults: Path, sec: Path) -> None:
    """WireGuard instance and peers in the shape the 26.7 MVC model stores them
    (copied from the staging VM after the role converged it)."""
    import yaml  # only needed for this option

    d = yaml.safe_load(defaults.read_text())
    srv, peers = d["opnsense_wireguard_server"], d["opnsense_wireguard_peers"]
    priv = (sec / "wg.key").read_text().strip()
    pub = (sec / "wg.pub").read_text().strip()
    if not (WG_KEY.fullmatch(priv) and WG_KEY.fullmatch(pub)):
        raise SystemExit("wireguard key material malformed")
    opn = root.find("OPNsense")
    for el in opn.findall("wireguard"):
        opn.remove(el)
    wg = ET.SubElement(opn, "wireguard")
    clients = ET.SubElement(ET.SubElement(wg, "client", {"version": "1.0.0"}), "clients")
    peer_ids = []
    for p in peers:
        if not WG_KEY.fullmatch(p["public_key"]):
            raise SystemExit(f"peer {p['name']}: bad public key")
        pid = str(uuid.uuid4())
        peer_ids.append(pid)
        c = ET.SubElement(clients, "client", {"uuid": pid})
        for k, v in (("enabled", "1"), ("name", p["name"]), ("pubkey", p["public_key"]), ("psk", None),
                     ("tunneladdress", ",".join(p["allowed_ips"])), ("serveraddress", None),
                     ("serverport", None), ("keepalive", str(p.get("keepalive", "")))):
            ET.SubElement(c, k).text = v
    ET.SubElement(ET.SubElement(wg, "general", {"version": "0.0.1"}), "enabled").text = "1"
    servers = ET.SubElement(ET.SubElement(wg, "server", {"version": "1.0.1"}), "servers")
    s = ET.SubElement(servers, "server", {"uuid": str(uuid.uuid4())})
    for k, v in (("enabled", "1"), ("name", srv["name"]), ("instance", "0"), ("pubkey", pub),
                 ("privkey", priv), ("port", str(srv["port"])), ("mtu", str(srv["mtu"])), ("dns", None),
                 ("tunneladdress", srv["address"]), ("disableroutes", "0"), ("gateway", None),
                 ("carp_depend_on", None), ("peers", ",".join(peer_ids)), ("debug", "0"),
                 ("endpoint", None), ("peer_dns", None), ("allowed_ips", None)):
        ET.SubElement(s, k).text = v
    if pub != srv.get("public_key"):
        print("note: wg.pub is not the pfSense tunnel key; the role's first run replaces it (P3)")


BCRYPT = re.compile(r"\$2[aby]\$[0-9]{2}\$[./A-Za-z0-9]{53}")
USERNAME = re.compile(r"[a-z][a-z0-9_.-]{0,31}")


def add_pfsense_users(system: ET.Element, pfsense_config: Path, names: list[str]) -> None:
    """Carry local users from a pfSense config.xml with their existing bcrypt
    password hashes, so OpenVPN (server_tls_user: certificate plus local
    password) keeps accepting the same people with the same passwords. The
    API cannot do this: it stores a new password, not a hash.

    Deliberately not carried: admin group membership (pfSense put both users
    in "admins", page-all; here root is the only administrator), user
    certificates (client side only), dashboard settings.
    """
    pf = ET.parse(pfsense_config).getroot()
    existing = {u.findtext("name") for u in system.findall("user")}
    for name in names:
        if not USERNAME.fullmatch(name) or name in ("root", "admin"):
            raise SystemExit(f"refusing to carry user {name!r}")
        if name in existing:
            raise SystemExit(f"user {name} already exists in the base config")
        src = next((u for u in pf.findall("system/user") if u.findtext("name") == name), None)
        if src is None:
            raise SystemExit(f"user {name} not in {pfsense_config}")
        pw = (src.findtext("bcrypt-hash") or "").strip()
        if not BCRYPT.fullmatch(pw):
            raise SystemExit(f"user {name}: no bcrypt hash in the pfSense config")
        uid = (src.findtext("uid") or "").strip()
        if not uid.isdigit() or int(uid) < 2000:
            raise SystemExit(f"user {name}: unexpected uid {uid!r}")
        u = ET.SubElement(system, "user", {"uuid": str(uuid.uuid4())})
        for k, v in (("uid", uid), ("name", name), ("disabled", "1" if src.find("disabled") is not None else "0"),
                     ("scope", "user"), ("expires", (src.findtext("expires") or "").strip()),
                     ("authorizedkeys", ""), ("otp_seed", ""), ("shell", ""),
                     # $2b$ and $2y$ are the same algorithm; PHP's password_verify reads both.
                     ("password", pw), ("pwd_changed_at", ""), ("landing_page", ""), ("comment", ""),
                     ("email", ""), ("apikeys", ""), ("priv", ""), ("language", ""),
                     ("descr", (src.findtext("descr") or "").strip()), ("dashboard", "")):
            ET.SubElement(u, k).text = v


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
    ap.add_argument("--wan-mac", help="clone this MAC on WAN (pfSense igb0)")
    ap.add_argument("--wireguard-defaults", help="role defaults file with opnsense_wireguard_*")
    ap.add_argument("--pfsense-config", help="pfSense config.xml to carry --users from")
    ap.add_argument("--users", default="", help="comma-separated local users to carry (OpenVPN)")
    ap.add_argument("--out", required=True)
    a = ap.parse_args()

    wan_mac = None
    if a.wan_mac:
        wan_mac = a.wan_mac.lower()
        if not re.fullmatch(r"[0-9a-f]{2}(:[0-9a-f]{2}){5}", wan_mac):
            raise SystemExit("bad --wan-mac")
        if int(wan_mac[:2], 16) & 1:
            raise SystemExit("--wan-mac is a multicast address")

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

    users = [u for u in a.users.split(",") if u]
    if users and not a.pfsense_config:
        raise SystemExit("--users needs --pfsense-config")
    if users:
        add_pfsense_users(system, Path(a.pfsense_config), users)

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
    if wan_mac:
        ET.SubElement(wan, "spoofmac").text = wan_mac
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

    if a.wireguard_defaults:
        add_wireguard(root, Path(a.wireguard_defaults), sec)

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
    extra = (f", WAN MAC {wan_mac}" if wan_mac else "") + (", WireGuard" if a.wireguard_defaults else "")
    print(f"wrote {a.out}: {a.nic} mapping, LAN {lan_ip}/24, hostname {a.hostname}.{a.domain}, DHCP off{extra}")


if __name__ == "__main__":
    main()
