"""scripts/opnsense-preseed/mkconfig.py: the pre-seeded OPNsense config.xml.

The base is a sanitized /conf/config.xml from an installed OPNsense 26.7 (cert
material and the root hash replaced). Each property below was either rehearsed
on a VM on 2026-12-14 or would put a second DHCP server or router on the LAN if
it regressed.
"""

from __future__ import annotations

import base64
import re
import subprocess
import sys
import xml.etree.ElementTree as ET
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]
SCRIPT = REPO / "scripts" / "opnsense-preseed" / "mkconfig.py"
BASE = REPO / "tests" / "fixtures" / "opnsense-26.7-default-config.xml"
KEY = "A" * 76 + "AA=="


@pytest.fixture
def secrets(tmp_path: Path) -> Path:
    d = tmp_path / "secrets"
    d.mkdir()
    (d / "root.hash").write_text("$2y$10$" + "b" * 53)
    (d / "root.pub").write_text("ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIFixture test@fixture\n")
    (d / "api.key").write_text(KEY)
    (d / "api.secret.hash").write_text("$6$saltsalt$" + "h" * 86)
    (d / "ca.pem").write_text("-----BEGIN CERTIFICATE-----\nCA\n-----END CERTIFICATE-----\n")
    (d / "web.pem").write_text("-----BEGIN CERTIFICATE-----\nWEB\n-----END CERTIFICATE-----\n")
    (d / "web.key").write_text("-----BEGIN PRIVATE KEY-----\nWEBKEY\n-----END PRIVATE KEY-----\n")
    return d


def build(tmp_path: Path, secrets: Path, *extra: str, check: bool = True) -> subprocess.CompletedProcess:
    out = tmp_path / "config.xml"
    return subprocess.run(
        [sys.executable, str(SCRIPT), "--base", str(BASE), "--secrets", str(secrets), "--out", str(out), *extra],
        capture_output=True, text=True, check=check,
    )


def load(tmp_path: Path) -> ET.Element:
    return ET.parse(tmp_path / "config.xml").getroot()


def ifmap(root: ET.Element) -> dict[str, dict[str, str]]:
    return {i.tag: {c.tag: (c.text or "") for c in i} for i in root.find("interfaces") if i.tag != "lo0"}


def test_base_fixture_is_the_dangerous_default(tmp_path):
    # The point of the generator: a stock 26.7 config serves DHCP and RA on LAN.
    root = ET.parse(BASE).getroot()
    dnsmasq = root.find("dnsmasq")
    assert dnsmasq.findtext("enable") == "1"
    assert dnsmasq.findall("dhcp_ranges")
    assert dnsmasq.find("dhcp").findtext("enable_ra") == "1"
    assert root.find("trigger_initial_wizard") is not None


def test_dhcp_server_and_router_advertisements_are_off(tmp_path, secrets):
    build(tmp_path, secrets, "--nic", "igb", "--lan-ip", "192.168.1.250")
    dnsmasq = load(tmp_path).find("dnsmasq")
    assert dnsmasq.findtext("enable") == "0"
    assert dnsmasq.findall("dhcp_ranges") == []
    assert dnsmasq.find("dhcp").findtext("enable_ra") == "0"


def test_box_mapping_matches_pfsense(tmp_path, secrets):
    build(tmp_path, secrets, "--nic", "igb", "--lan-ip", "192.168.1.1")
    m = ifmap(load(tmp_path))
    assert m["wan"]["if"] == "igb0" and m["wan"]["ipaddr"] == "dhcp" and m["wan"]["enable"] == "1"
    assert m["wan"]["blockpriv"] == "1" and m["wan"]["blockbogons"] == "1"
    assert m["lan"] == {"enable": "1", "if": "igb1", "descr": "LAN", "ipaddr": "192.168.1.1", "subnet": "24"}
    # Assigned but disabled (decision D1); no IPv6 on LAN, so no RA.
    assert m["opt1"]["if"] == "igb2" and "enable" not in m["opt1"]
    assert m["opt2"]["if"] == "igb3" and "enable" not in m["opt2"]
    assert all("ipaddrv6" not in v and "track6-interface" not in v for v in m.values())


def test_staging_mapping_assigns_only_existing_nics(tmp_path, secrets):
    # The staging VM has two NICs, LAN first. Naming a third would be silently
    # remapped to the factory default (LAN on the first NIC) at boot.
    build(tmp_path, secrets, "--nic", "vtnet", "--wan-index", "1", "--lan-index", "0",
          "--opt-count", "0", "--lan-ip", "192.168.1.254", "--hostname", "core-stage")
    m = ifmap(load(tmp_path))
    assert set(m) == {"wan", "lan"}
    assert m["lan"]["if"] == "vtnet0" and m["wan"]["if"] == "vtnet1"


def test_api_key_is_stored_as_two_fields(tmp_path, secrets):
    # ApiKeyField::get() in 26.7 only matches count(explode("|")) == 2. The
    # four-field form add() writes booted fine on the VM and every call was 401.
    build(tmp_path, secrets, "--nic", "igb", "--lan-ip", "192.168.1.250")
    user = next(u for u in load(tmp_path).find("system").findall("user") if u.findtext("name") == "root")
    apikeys = user.findtext("apikeys")
    assert apikeys.split("|") == [KEY, "$6$saltsalt$" + "h" * 86]
    assert user.findtext("password").startswith("$2y$")
    assert base64.b64decode(user.findtext("authorizedkeys")).startswith(b"ssh-ed25519 ")


def test_ssh_keys_only_on_lan_and_no_wizard(tmp_path, secrets):
    build(tmp_path, secrets, "--nic", "igb", "--lan-ip", "192.168.1.250")
    root = load(tmp_path)
    ssh = root.find("system").find("ssh")
    assert ssh.findtext("enabled") == "enabled"
    assert ssh.findtext("passwordauth") == "0"
    assert ssh.findtext("interfaces") == "lan"
    assert root.find("trigger_initial_wizard") is None


def test_web_cert_chain_is_wired_and_the_ca_key_is_not_included(tmp_path, secrets):
    build(tmp_path, secrets, "--nic", "igb", "--lan-ip", "192.168.1.250")
    root = load(tmp_path)
    ca = root.find("ca")
    cert = root.find("cert")
    assert ca.findtext("prv") in ("", None)
    assert base64.b64decode(ca.findtext("crt")).startswith(b"-----BEGIN CERTIFICATE-----\nCA")
    assert cert.findtext("caref") == ca.findtext("refid")
    assert root.find("system").find("webgui").findtext("ssl-certref") == cert.findtext("refid")
    assert base64.b64decode(cert.findtext("prv")).startswith(b"-----BEGIN PRIVATE KEY-----")


def test_nothing_secret_is_printed(tmp_path, secrets):
    result = build(tmp_path, secrets, "--nic", "igb", "--lan-ip", "192.168.1.250")
    for name in ("api.key", "api.secret.hash", "root.hash", "web.key"):
        assert (secrets / name).read_text().strip()[:20] not in result.stdout + result.stderr


@pytest.mark.parametrize(
    "args",
    [
        ["--nic", "igb", "--lan-ip", "10.0.0.1"],
        ["--nic", "igb", "--lan-ip", "192.168.1.250", "--hostname", "Core;rm"],
        ["--nic", "igb", "--lan-ip", "192.168.1.250", "--wan-index", "1", "--lan-index", "1"],
        ["--nic", "em", "--lan-ip", "192.168.1.250"],
    ],
    ids=["lan-outside-subnet", "bad-hostname", "same-nic", "unknown-driver"],
)
def test_bad_input_is_refused(tmp_path, secrets, args):
    result = build(tmp_path, secrets, *args, check=False)
    assert result.returncode != 0
    assert not (tmp_path / "config.xml").exists()


def test_malformed_api_key_is_refused(tmp_path, secrets):
    (secrets / "api.key").write_text("short")
    result = build(tmp_path, secrets, "--nic", "igb", "--lan-ip", "192.168.1.250", check=False)
    assert result.returncode != 0
    assert "malformed" in (result.stdout + result.stderr)


def test_output_is_xml_with_declaration(tmp_path, secrets):
    build(tmp_path, secrets, "--nic", "igb", "--lan-ip", "192.168.1.250")
    text = (tmp_path / "config.xml").read_text()
    assert text.startswith("<?xml")
    assert re.search(r"<hostname>core</hostname>", text)
    assert re.search(r"<domain>home.arpa</domain>", text)


DEFAULTS = REPO / "roles" / "opnsense" / "defaults" / "main.yml"
WG_PRIV = "c" * 43 + "="
WG_PUB = "d" * 43 + "="


@pytest.fixture
def wg_secrets(secrets: Path) -> Path:
    (secrets / "wg.key").write_text(WG_PRIV + "\n")
    (secrets / "wg.pub").write_text(WG_PUB + "\n")
    return secrets


def test_wan_mac_is_cloned_on_wan_only(tmp_path, secrets):
    # AT&T IP passthrough hands the public address to pfSense igb0's MAC.
    build(tmp_path, secrets, "--nic", "igb", "--lan-ip", "192.168.1.254", "--wan-mac", "00:E0:97:1D:49:56")
    m = ifmap(load(tmp_path))
    assert m["wan"]["spoofmac"] == "00:e0:97:1d:49:56"
    assert all("spoofmac" not in m[i] for i in ("lan", "opt1", "opt2"))


def test_no_wan_mac_means_no_spoofmac(tmp_path, secrets):
    build(tmp_path, secrets, "--nic", "igb", "--lan-ip", "192.168.1.254")
    assert "spoofmac" not in ifmap(load(tmp_path))["wan"]


@pytest.mark.parametrize("mac", ["00:e0:97:1d:49", "00-e0-97-1d-49-56", "01:00:5e:00:00:01", "zz:e0:97:1d:49:56"])
def test_bad_wan_mac_is_refused(tmp_path, secrets, mac):
    r = build(tmp_path, secrets, "--nic", "igb", "--lan-ip", "192.168.1.254", "--wan-mac", mac, check=False)
    assert r.returncode != 0 and not (tmp_path / "config.xml").exists()


def test_wireguard_matches_the_role_defaults(tmp_path, wg_secrets):
    import yaml

    r = build(tmp_path, wg_secrets, "--nic", "igb", "--lan-ip", "192.168.1.254",
              "--wireguard-defaults", str(DEFAULTS))
    d = yaml.safe_load(DEFAULTS.read_text())
    wg = load(tmp_path).find("OPNsense/wireguard")
    assert wg.findtext("general/enabled") == "1"
    servers = wg.findall("server/servers/server")
    assert len(servers) == 1
    s = servers[0]
    srv = d["opnsense_wireguard_server"]
    assert (s.findtext("name"), s.findtext("port"), s.findtext("mtu"), s.findtext("tunneladdress")) == (
        srv["name"], str(srv["port"]), str(srv["mtu"]), srv["address"])
    assert (s.findtext("privkey"), s.findtext("pubkey"), s.findtext("enabled")) == (WG_PRIV, WG_PUB, "1")
    clients = wg.findall("client/clients/client")
    assert [c.findtext("name") for c in clients] == [p["name"] for p in d["opnsense_wireguard_peers"]]
    for c, p in zip(clients, d["opnsense_wireguard_peers"]):
        assert c.findtext("pubkey") == p["public_key"]
        assert c.findtext("tunneladdress") == ",".join(p["allowed_ips"])
    # The server links every peer by uuid, as the 26.7 model stores it.
    assert s.findtext("peers").split(",") == [c.get("uuid") for c in clients]
    # A throwaway key is flagged, and the private key is never printed.
    assert "replaces it" in r.stdout and WG_PRIV not in r.stdout + r.stderr


def test_wireguard_with_the_pfsense_key_is_not_flagged(tmp_path, wg_secrets):
    import yaml

    pub = yaml.safe_load(DEFAULTS.read_text())["opnsense_wireguard_server"]["public_key"]
    (wg_secrets / "wg.pub").write_text(pub)
    r = build(tmp_path, wg_secrets, "--nic", "igb", "--lan-ip", "192.168.1.254",
              "--wireguard-defaults", str(DEFAULTS))
    assert "replaces it" not in r.stdout


def test_malformed_wireguard_key_is_refused(tmp_path, wg_secrets):
    (wg_secrets / "wg.key").write_text("not-a-key")
    r = build(tmp_path, wg_secrets, "--nic", "igb", "--lan-ip", "192.168.1.254",
              "--wireguard-defaults", str(DEFAULTS), check=False)
    assert r.returncode != 0 and "malformed" in r.stderr


def test_no_wireguard_option_leaves_the_base_alone(tmp_path, secrets):
    base_wg = ET.tostring(ET.parse(BASE).getroot().find("OPNsense/wireguard"))
    build(tmp_path, secrets, "--nic", "igb", "--lan-ip", "192.168.1.254")
    assert ET.tostring(load(tmp_path).find("OPNsense/wireguard")) == base_wg


# --- Local users carried from pfSense (OpenVPN local auth) -----------------
# Synthetic hashes: a fixed bcrypt-shaped string, not anyone's password.
FAKE_HASH = "$2y$10$" + "A" * 53


def pf_config(tmp_path: Path, users: list[tuple[str, str, str]]) -> Path:
    p = tmp_path / "pf.xml"
    body = "".join(
        f"<user><scope>user</scope><name>{n}</name><descr>{n} desc</descr><uid>{uid}</uid>"
        f"<groupname>admins</groupname><bcrypt-hash>{h}</bcrypt-hash></user>"
        for n, uid, h in users)
    p.write_text(f"<pfsense><system><user><name>admin</name><uid>0</uid></user>{body}</system></pfsense>")
    return p


def test_pfsense_users_keep_their_hash_but_not_admin(tmp_path, secrets):
    pf = pf_config(tmp_path, [("ladino", "2000", FAKE_HASH), ("damian", "2001", FAKE_HASH)])
    build(tmp_path, secrets, "--nic", "igb", "--lan-ip", "192.168.1.254",
          "--pfsense-config", str(pf), "--users", "ladino,damian")
    system = load(tmp_path).find("system")
    users = {u.findtext("name"): u for u in system.findall("user")}
    assert set(users) == {"root", "ladino", "damian"}
    for name, uid in (("ladino", "2000"), ("damian", "2001")):
        u = users[name]
        assert u.findtext("password") == FAKE_HASH and u.findtext("uid") == uid
        assert u.findtext("scope") == "user" and u.findtext("disabled") == "0"
        assert u.findtext("apikeys") == "" and u.findtext("authorizedkeys") == ""
    admins = next(g for g in system.findall("group") if g.findtext("name") == "admins")
    assert [m.text for m in admins.findall("member")] == ["0"]


@pytest.mark.parametrize("users,hash_,err", [
    ("root", FAKE_HASH, "refusing"),
    ("admin", FAKE_HASH, "refusing"),
    ("Bad Name", FAKE_HASH, "refusing"),
    ("ghost", FAKE_HASH, "not in"),
    ("ladino", "$6$sha512crypt", "no bcrypt hash"),
])
def test_pfsense_user_carry_refuses_bad_input(tmp_path, secrets, users, hash_, err):
    pf = pf_config(tmp_path, [("ladino", "2000", hash_)])
    r = build(tmp_path, secrets, "--nic", "igb", "--lan-ip", "192.168.1.254",
              "--pfsense-config", str(pf), "--users", users, check=False)
    assert r.returncode != 0 and err in r.stderr


def test_users_need_the_pfsense_config(tmp_path, secrets):
    r = build(tmp_path, secrets, "--nic", "igb", "--lan-ip", "192.168.1.254", "--users", "ladino", check=False)
    assert r.returncode != 0 and "--pfsense-config" in r.stderr
