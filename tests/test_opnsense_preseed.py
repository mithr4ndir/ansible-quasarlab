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
