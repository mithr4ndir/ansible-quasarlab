"""The weekly port scan reports what is new, and a broken scan never looks like a quiet network."""

from __future__ import annotations

import importlib.util
import json
import stat
import sys
from pathlib import Path

import pytest
import yaml
from defusedxml import EntitiesForbidden

REPO = Path(__file__).resolve().parents[1]
ROLE = REPO / "roles/scanner"
DEFAULTS = yaml.safe_load((ROLE / "defaults/main.yml").read_text())

sys.path.insert(0, str(ROLE / "files"))
spec = importlib.util.spec_from_file_location("nmap_scan", ROLE / "files/nmap-scan.py")
scan = importlib.util.module_from_spec(spec)
spec.loader.exec_module(scan)
import scanner_common as scan_common  # noqa: E402

ROUTER, LAPTOP, NODE = "00:00:5E:00:53:01", "00:00:5E:00:53:02", "00:00:5E:00:53:03"


def host(ip: str, mac: str, *ports: str, timed_out: bool = False) -> str:
    rows = "".join(
        f'<port protocol="{p.split("/")[1]}" portid="{p.split("/")[0]}"><state state="{(p.split("/") + ["open"])[2]}"/></port>'
        for p in ports)
    return (f'<host{" timedout=" + chr(34) + "true" + chr(34) if timed_out else ""}><status state="up"/>'
            f'<address addr="{ip}" addrtype="ipv4"/><address addr="{mac}" addrtype="mac" vendor="Acme"/>'
            f"<hostnames/><ports>{rows}</ports></host>")


@pytest.fixture
def lan(tmp_path):
    """A stub Nmap that records its arguments and writes the hosts it is given."""
    state = tmp_path / "state"
    state.mkdir()
    stub = tmp_path / "nmap"
    stub.write_text(f"""#!/usr/bin/env python3
import pathlib, sys
here = pathlib.Path({str(tmp_path)!r})
args = sys.argv[1:]
(here / "args").write_text("\\n".join(args))
pathlib.Path(args[args.index("-oX") + 1]).write_text((here / "xml").read_text())
sys.exit(int((here / "rc").read_text()) if (here / "rc").exists() else 0)
""")
    stub.chmod(stub.stat().st_mode | stat.S_IXUSR)
    env = {"NMAP_BIN": str(stub), "STATE_DIR": str(state), "METRICS_FILE": str(tmp_path / "m.prom"),
           "NETWORK": "192.0.2.0/24", "EXCLUDE": "192.0.2.9", "ALWAYS_ON": "192.0.2.1",
           "SERVICE_RANGE": "192.0.2.200-192.0.2.210", "IGNORED_PORTS": "192.0.2.3:30000-32767",
           "UDP_PORTS": "53,161", "MIN_RATE": "500", "MAX_RATE": "1000", "HOST_TIMEOUT": "1h", "SCAN_TIMEOUT": "30"}

    class Lan:
        dir = tmp_path
        state_dir = state

        @staticmethod
        def run(*hosts: str, xml: str | None = None) -> int:
            (tmp_path / "xml").write_text(xml or f"<!DOCTYPE nmaprun>\n<nmaprun>{''.join(hosts)}</nmaprun>")
            return scan.main(env)

        @staticmethod
        def metric(name: str) -> int:
            line = next(x for x in (tmp_path / "m.prom").read_text().splitlines()
                        if x.startswith(f"scanner_nmap_{name} "))
            return int(line.split()[1])

        @staticmethod
        def open(kind: str) -> int:
            line = next(x for x in (tmp_path / "m.prom").read_text().splitlines()
                        if x.startswith(f'scanner_open_findings{{scan="nmap",kind="{kind}"}}'))
            return int(line.split()[-1])

        @staticmethod
        def accept_all() -> None:
            ledger = json.loads((state / "known.json").read_text())
            for entry in ledger.values():
                entry["accepted"] = True
            (state / "known.json").write_text(json.dumps(ledger))

        @staticmethod
        def listed() -> str:
            ledger = json.loads((state / "known.json").read_text())
            return "\n".join(e["text"] for e in scan_common.to_review(ledger).values())

    return Lan


router = host("192.0.2.1", ROUTER, "53/tcp", "443/tcp", "161/udp/open|filtered", "22/tcp/closed")


def test_everything_is_listed_until_it_was_accepted(lan):
    assert lan.run(router) == 0
    assert (lan.metric("devices"), lan.metric("open_ports")) == (1, 2)
    assert (lan.open("device"), lan.open("port")) == (1, 2)
    lan.accept_all()
    lan.run(router)
    assert (lan.open("device"), lan.open("port")) == (0, 0)


def test_a_port_is_open_until_it_is_closed(lan):
    lan.run(host("192.0.2.1", ROUTER, "443/tcp"))
    lan.accept_all()
    for _ in range(3):
        lan.run(host("192.0.2.1", ROUTER, "443/tcp", "4444/tcp"))
        assert (lan.open("device"), lan.open("port")) == (0, 1)
        assert lan.listed().startswith("4444/tcp on 192.0.2.1")
    lan.run(host("192.0.2.1", ROUTER, "443/tcp"))
    assert lan.open("port") == 0


def test_a_port_on_a_device_that_sleeps_is_not_closed(lan):
    lan.run(router)
    lan.accept_all()
    lan.run(router, host("192.0.2.2", LAPTOP, "22/tcp"))
    assert (lan.open("device"), lan.open("port")) == (1, 1)
    lan.run(router)
    assert (lan.open("device"), lan.open("port")) == (0, 1)
    lan.run(router, host("192.0.2.2", LAPTOP, timed_out=True))
    assert (lan.open("device"), lan.open("port")) == (1, 1)
    lan.run(router, host("192.0.2.2", LAPTOP))
    assert (lan.open("device"), lan.open("port")) == (1, 0)


def test_a_known_device_with_another_address_is_not_new(lan):
    lan.run(router, host("192.0.2.2", LAPTOP, "22/tcp"))
    lan.accept_all()
    lan.run(router, host("192.0.2.77", LAPTOP, "22/tcp"))
    assert lan.listed() == ""


def test_a_service_address_that_moves_to_another_node_is_not_new(lan):
    lan.run(router, host("192.0.2.3", NODE), host("192.0.2.201", ROUTER, "80/tcp"))
    lan.accept_all()
    lan.run(router, host("192.0.2.3", NODE), host("192.0.2.201", NODE, "80/tcp"))
    assert lan.listed() == ""
    assert lan.metric("devices") == 2
    lan.run(router, host("192.0.2.201", NODE, "80/tcp", "81/tcp"))
    assert lan.open("port") == 1


def test_a_service_that_was_removed_is_closed(lan):
    lan.run(router, host("192.0.2.201", NODE, "80/tcp"))
    assert lan.open("port") == 3
    lan.run(router)
    assert lan.open("port") == 2


def test_ignored_ports_are_ignored_on_that_host_only(lan):
    lan.run(host("192.0.2.1", ROUTER, "31000/tcp"), host("192.0.2.3", NODE, "31000/tcp", "29999/tcp"))
    assert lan.open("port") == 2
    assert "31000/tcp on 192.0.2.1" in lan.listed() and "29999/tcp on 192.0.2.3" in lan.listed()


@pytest.mark.parametrize("broken", ["exit code", "router missing", "router timed out"])
def test_a_broken_scan_reports_failure_and_keeps_what_was_known(lan, broken):
    lan.run(router)
    before = {n: (lan.state_dir / n).read_text() for n in ("known.json", "latest.json")}
    hosts = [router]
    if broken == "exit code":
        (lan.dir / "rc").write_text("1")
    elif broken == "router missing":
        hosts = [host("192.0.2.2", LAPTOP, "22/tcp")]
    else:
        hosts = [host("192.0.2.1", ROUTER, timed_out=True)]
    assert lan.run(*hosts) == 1
    assert lan.metric("success") == 0
    assert lan.metric("devices") == 1
    assert before == {n: (lan.state_dir / n).read_text() for n in before}


def test_half_written_output_is_an_error(lan):
    lan.run(router)
    with pytest.raises(scan.ElementTree.ParseError):
        lan.run(xml="<nmaprun><host>")
    assert "192.0.2.1" in (lan.state_dir / "latest.json").read_text()


def test_output_with_entities_is_refused(lan):
    with pytest.raises(EntitiesForbidden):
        lan.run(xml='<!DOCTYPE nmaprun [<!ENTITY a "aaaa">]><nmaprun>&a;</nmaprun>')


def test_metrics_do_not_name_a_device(lan):
    lan.run(router)
    lan.run(router, host("192.0.2.2", LAPTOP, "22/tcp"))
    text = (lan.dir / "m.prom").read_text().lower()
    assert "192.0.2" not in text and LAPTOP.lower() not in text


def test_the_scan_is_gentle(lan):
    lan.run(router)
    args = (lan.dir / "args").read_text().split("\n")
    assert "--max-rate" in args
    assert not {"-sV", "-A", "-sC", "--script", "-O", "-T5"} & set(args)
    assert DEFAULTS["scanner_nmap_min_rate"] < DEFAULTS["scanner_nmap_max_rate"] <= 3000


def test_a_scan_of_a_full_lan_fits_in_the_time_a_host_gets():
    """The first scan went too slowly and gave up on every host."""
    assert "--min-rate" in (ROLE / "files/nmap-scan.py").read_text()
    # 70 hosts, half of them dropping what is closed, so that is sent twice.
    packets = 65535 * (35 + 35 * 2)
    minutes = int(DEFAULTS["scanner_nmap_host_timeout"].removesuffix("m"))
    assert packets / DEFAULTS["scanner_nmap_min_rate"] < minutes * 60 / 2
    assert minutes * 60 < DEFAULTS["scanner_nmap_timeout_seconds"]


def test_the_scan_cannot_fill_the_connection_table():
    """It did on 2026-12-25, and the kernel dropped the scan's own packets."""
    waiting = DEFAULTS["scanner_nmap_max_rate"] * DEFAULTS["scanner_conntrack_syn_sent_seconds"]
    assert waiting < DEFAULTS["scanner_conntrack_max"] / 4


def test_a_failed_scan_is_not_also_reported_as_a_service_that_is_down():
    """ServiceDown is critical and repeats every hour. The scans have their own alerts."""
    host = yaml.safe_load((REPO / "host_vars/scanner1/vars.yml").read_text())
    units = host["node_exporter_systemd_units"]
    assert units and all(unit.endswith(".timer") for unit in units)


def test_raw_sockets_are_the_only_privilege():
    unit = (ROLE / "templates/nmap-scan.service.j2").read_text().splitlines()
    for line in ("User={{ scanner_user }}", "ProtectSystem=strict", "NoNewPrivileges=true",
                 "AmbientCapabilities=CAP_NET_RAW", "CapabilityBoundingSet=CAP_NET_RAW"):
        assert line in unit
