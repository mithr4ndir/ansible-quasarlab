"""The weekly OpenVAS scan stays gentle, and a broken one never looks like a clean one."""

from __future__ import annotations

import importlib.util
import json
import os
import re
import subprocess
import sys
import time
from pathlib import Path

import pytest
import yaml
from ansible.parsing.dataloader import DataLoader
from ansible.playbook.conditional import Conditional
from ansible.template import Templar
from defusedxml import ElementTree
from jinja2 import Environment

REPO = Path(__file__).resolve().parents[1]
ROLE = REPO / "roles/scanner"
DEFAULTS = yaml.safe_load((ROLE / "defaults/main.yml").read_text())

sys.path.insert(0, str(ROLE / "files"))
spec = importlib.util.spec_from_file_location("openvas_scan", ROLE / "files/openvas-scan.py")
scan = importlib.util.module_from_spec(spec)
spec.loader.exec_module(scan)

FAMILIES = ["General", "Brute force attacks", "Default Accounts", "Web Servers"]


def result(test: str, score: float, ip: str = "192.0.2.1", port: str = "443/tcp") -> str:
    return (f'<result><name>{test}</name><host>{ip}<asset/></host><port>{port}</port><severity>{score}</severity>'
            f'<nvt oid="{test}"><tags>solution=Update it</tags><refs><ref type="cve" id="CVE-2099-1"/></refs></nvt>'
            "<description>seen</description></result>")


class FakeGvmd:
    """Answers like gvmd did in a rehearsal on 2026-12-25 (GMP 22.7)."""

    def __init__(self, results=(), status="Done", obeys=True, feed=None, profiles_after=0,
                 crashes=(), loses=0):
        self.results, self.status, self.obeys = results, status, obeys
        self.feed = feed or time.strftime("%Y%m%d%H%M", time.gmtime())
        self.kept = list(FAMILIES)
        self.profiles_after = profiles_after
        self.crashes = list(crashes)
        self.loses = loses
        self.requests: list[str] = []

    def __call__(self, request: str):
        self.requests.append(request)
        name = re.match(r"<(\w+)", request).group(1)
        body = ""
        if self.crashes and self.crashes[0] in request:
            self.crashes.pop(0)
            raise TimeoutError("timed out")
        if name == "get_feeds":
            body = f"<feed><type>NVT</type><version>{self.feed}</version></feed>"
        elif name == "get_nvt_families":
            body = "<families><family><max_nvt_count>199336</max_nvt_count></family></families>"
        elif name == "get_configs" and "config_id" not in request:
            self.profiles_after -= 1
            body = f'<config id="{scan.FULL_AND_FAST}"/>' if self.profiles_after < 0 else ""
        elif name == "get_configs" and self.profiles_after > 0:
            raise scan.ScanError("gvmd refused <get_configs: Failed to find config")
        elif name == "get_configs":
            body = "<config>" + "".join(f"<family><name>{f}</name></family>" for f in self.kept) + "</config>"
        elif name == "modify_config" and self.obeys:
            self.kept = re.findall(r"<family><name>(.*?)</name>", request)
        elif name == "start_task":
            body = "<report_id>r1</report_id>"
        elif name == "get_tasks" and "task_id" in request:
            body = f"<task><status>{self.status}</status><progress>-1</progress></task>"
        elif name == "get_tasks":
            body = '<task id="old"><name>lab</name></task><task id="other"><name>by hand</name></task>'
        elif name == "get_results":
            # Like the real one: never more than 1,000, whatever was asked for.
            first = int(re.search(r"first=(\d+)", request).group(1)) - 1
            sent = list(enumerate(self.results))[:len(self.results) - self.loses][first:first + 1000]
            body = "".join(r.replace("<result>", f'<result id="{i}">', 1) for i, r in sent)
            body += f"<result_count>9999<filtered>{len(self.results)}</filtered></result_count>"
        return ElementTree.fromstring(f'<{name}_response status="200" id="new">{body}</{name}_response>')


@pytest.fixture
def lab(tmp_path, monkeypatch):
    state = tmp_path / "state"
    state.mkdir()
    ports = tmp_path / "nmap.json"
    ports.write_text(json.dumps([
        {"id": "aa", "ip": "192.0.2.1", "ports": ["22/tcp", "443/tcp", "53/udp"], "timed_out": False},
        {"id": "bb", "ip": "192.0.2.2", "ports": ["80/tcp"], "timed_out": False},
        {"id": "cc", "ip": "192.0.2.3", "ports": [], "timed_out": False},
        {"id": "dd", "ip": "192.0.2.4", "ports": ["9100/tcp"], "timed_out": False},
    ]))
    env = {"SOCKET": "x", "PASSWORD_FILE": str(tmp_path / "pw"), "STATE_DIR": str(state),
           "METRICS_FILE": str(tmp_path / "m.prom"), "NMAP_RESULTS": str(ports), "SKIP": "DD",
           "ALWAYS_ON": "192.0.2.1", "EXCLUDED_FAMILIES": "Brute force attacks|Default Accounts",
           "MAX_HOSTS": "3", "MAX_CHECKS": "3", "START_TIMEOUT": "1", "SETTLE_TIME": "0", "SCAN_TIMEOUT": "5"}
    (tmp_path / "pw").write_text("p<w\n")

    class Lab:
        dir, state_dir, ports_file, gvmd = tmp_path, state, ports, None
        environment = env

        @classmethod
        def run(cls, *results: str, **behaviour) -> int:
            cls.gvmd = FakeGvmd(results, **behaviour)
            monkeypatch.setattr(scan, "Gmp", lambda path: cls.gvmd)
            return scan.main(env)

        @staticmethod
        def metric(name: str) -> int:
            line = next(x for x in (tmp_path / "m.prom").read_text().splitlines()
                        if x.startswith(f"scanner_openvas_{name} "))
            return int(line.rsplit(" ", 1)[1])

        @staticmethod
        def open(kind: str) -> int:
            line = next(x for x in (tmp_path / "m.prom").read_text().splitlines()
                        if x.startswith(f'scanner_open_findings{{scan="openvas",kind="{kind}"}}'))
            return int(line.split()[-1])

        @classmethod
        def sent(cls, name: str) -> str:
            return next(r for r in cls.gvmd.requests if r.startswith(f"<{name}"))

    return Lab


def test_a_finding_is_open_until_a_scan_no_longer_sees_it(lab):
    hole, other = result("one", 9.8), result("two", 7.5, "192.0.2.2", "80/tcp")
    assert lab.run(hole, other, result("log", 0.0)) == 0
    assert (lab.open("critical"), lab.open("high")) == (1, 1)
    first = json.loads((lab.state_dir / "latest.json").read_text())[0]
    assert (first["name"], first["cves"], first["solution"]) == ("one", ["CVE-2099-1"], "Update it")
    lab.run(hole, other)
    assert (lab.open("critical"), lab.open("high")) == (1, 1)
    lab.run(result("log", 0.0), other)
    assert (lab.open("critical"), lab.open("high")) == (0, 1)


def test_a_device_that_is_away_has_not_been_fixed(lab):
    lab.run(result("one", 5.0), result("two", 7.5, "192.0.2.2", "80/tcp"))
    everything = json.loads(lab.ports_file.read_text())
    lab.ports_file.write_text(json.dumps([h for h in everything if h["id"] != "bb"]))
    lab.run(result("one", 5.0))
    assert lab.open("high") == 1
    lab.ports_file.write_text(json.dumps(everything))
    lab.run(result("one", 5.0))
    assert lab.open("high") == 0


def test_it_scans_the_open_ports_of_everything_not_skipped(lab):
    lab.run(result("one", 5.0))
    assert "<hosts>192.0.2.1,192.0.2.2</hosts>" in lab.sent("create_target")
    assert "<port_range>T:22,80,443,U:53</port_range>" in lab.sent("create_port_list")
    assert lab.metric("hosts") == 2


def test_password_guessing_is_taken_out_of_the_profile(lab):
    lab.run(result("one", 5.0))
    assert lab.gvmd.kept == ["General", "Web Servers"]


def test_nothing_is_scanned_when_the_profile_keeps_a_dangerous_family(lab):
    assert lab.run(result("one", 5.0), obeys=False) == 1
    assert not any(r.startswith("<start_task") for r in lab.gvmd.requests)


def test_a_renamed_family_stops_the_scan(lab, monkeypatch):
    monkeypatch.setitem(lab.environment, "EXCLUDED_FAMILIES", "Brute force attacks|No such family")
    assert lab.run(result("one", 5.0)) == 1
    assert not any(r.startswith("<start_task") for r in lab.gvmd.requests)


def test_it_waits_for_the_scan_profiles(lab):
    """gvmd refuses to look up a profile it has not loaded. The first scan stopped there."""
    assert lab.run(result("one", 5.0), profiles_after=3) == 0
    assert lab.metric("success") == 1


def test_a_skipped_device_that_is_always_on_is_not_missed(lab, monkeypatch):
    """The router is both. The first scan that finished was thrown away for it."""
    monkeypatch.setitem(lab.environment, "ALWAYS_ON", "192.0.2.1 192.0.2.4")
    assert lab.run(result("one", 5.0)) == 0
    assert lab.metric("success") == 1
    monkeypatch.setitem(lab.environment, "ALWAYS_ON", "192.0.2.1 192.0.2.2 192.0.2.4")
    assert lab.run(result("one", 5.0)) == 1


def test_findings_after_the_first_thousand_results_count(lab):
    """gvmd cuts every answer at 1,000. A high finding was lost that way."""
    noise = [result(f"log{i}", 0.0) for i in range(2300)]
    assert lab.run(*noise, result("late", 7.5)) == 0
    assert lab.open("high") == 1


@pytest.mark.parametrize("amount", [3, 1000, 1500])
def test_a_scan_with_missing_results_fails(lab, amount):
    assert lab.run(*[result(f"t{i}", 5.0) for i in range(amount)], loses=1) == 1
    assert lab.metric("success") == 0


def test_a_lost_connection_does_not_end_the_scan(lab, monkeypatch):
    """gvmd's process for the connection crashed at 67% while the scan went on."""
    monkeypatch.setattr(scan, "RETRY_DELAY", 0)
    assert lab.run(result("one", 5.0), crashes=["<get_tasks task_id", "<authenticate", "<get_results"]) == 0
    assert lab.metric("success") == 1
    requests = [re.match(r"<(\w+)", r).group(1) for r in lab.gvmd.requests]
    assert requests.count("start_task") == 1
    assert requests.count("authenticate") == 4  # the first login, two for the poll, one for the results


def test_a_gvmd_that_stays_silent_ends_the_scan(lab, monkeypatch):
    monkeypatch.setattr(scan, "RETRY_DELAY", 0)
    monkeypatch.setattr(scan, "MAX_SILENCE", 0)
    assert lab.run(result("one", 5.0), crashes=["<get_tasks task_id"]) == 1
    assert lab.metric("success") == 0


def test_only_its_own_leftovers_are_removed(lab):
    lab.run(result("one", 5.0))
    deleted = [r for r in lab.gvmd.requests if r.startswith("<delete_task")]
    assert deleted == ['<delete_task task_id="old" ultimate="1"/>']


@pytest.mark.parametrize("broken", ["interrupted", "router missing", "old tests", "no port scan", "old port scan"])
def test_a_broken_scan_reports_failure_and_keeps_what_was_known(lab, broken):
    lab.run(result("one", 9.8))
    names = ("known.json", "latest.json")
    before = [(lab.state_dir / n).read_text() for n in names]
    results, behaviour = [result("two", 9.8)], {}
    if broken == "interrupted":
        behaviour = {"status": "Interrupted"}
    elif broken == "router missing":
        results = [result("two", 9.8, "192.0.2.2")]
    elif broken == "old tests":
        behaviour = {"feed": "202001010000"}
    elif broken == "no port scan":
        lab.ports_file.unlink()
    else:
        os.utime(lab.ports_file, (0, time.time() - 9 * 86400))
    assert lab.run(*results, **behaviour) == 1
    assert lab.metric("success") == 0
    assert lab.metric('findings{severity="critical"}') == 1
    assert [(lab.state_dir / n).read_text() for n in names] == before


def test_metrics_do_not_name_a_finding(lab):
    lab.run(result("secret-weakness", 9.8))
    text = (lab.dir / "m.prom").read_text()
    assert "secret" not in text and "192.0.2" not in text


@pytest.mark.parametrize("score,name", [(10, "critical"), (9, "critical"), (8.9, "high"), (7, "high"), (6.9, "medium"),
                                        (4, "medium"), (3.9, "low"), (0.1, "low"), (0, "info"), (-1, "info")])
def test_severity(score, name):
    assert scan.severity(score) == name


def test_password_guessing_and_denial_of_service_are_excluded_by_default():
    assert {"Brute force attacks", "Default Accounts", "Denial of Service"} <= set(
        DEFAULTS["scanner_openvas_excluded_families"])


@pytest.fixture(scope="module")
def compose() -> dict:
    text = (ROLE / "templates/compose.yaml.j2").read_text()
    return yaml.safe_load(Environment().from_string(text).render(**DEFAULTS))


def test_no_container_publishes_a_port_or_starts_by_itself(compose):
    for name, service in compose["services"].items():
        assert "ports" not in service and service.get("network_mode") is None, name
        assert not service.get("privileged"), name
        assert service["restart"] == "no", name
        assert service["mem_limit"], name


def test_only_the_scanner_itself_gets_extra_privileges(compose):
    extra = {n for n, s in compose["services"].items() if "cap_add" in s or "security_opt" in s}
    assert extra == {"ospd-openvas"}


def test_everything_but_the_feeds_is_pinned(compose):
    feeds = {"vulnerability-tests", "notus-data", "data-objects", "report-formats"}
    for name, service in compose["services"].items():
        assert ("@sha256:" in service["image"]) == (name not in feeds), name


def test_the_scan_has_no_access_to_docker_or_the_network():
    unit = (ROLE / "templates/openvas-scan.service.j2").read_text().splitlines()
    for line in ("User={{ scanner_user }}", "ProtectSystem=strict", "NoNewPrivileges=true",
                 "CapabilityBoundingSet=", "RestrictAddressFamilies=AF_UNIX"):
        assert line in unit
    assert not any("docker" in line for line in unit if line.startswith(("ExecStart=", "SupplementaryGroups")))


@pytest.fixture
def stack(tmp_path):
    """openvas-stack with a stub Docker that records its arguments."""
    stub = tmp_path / "docker"
    stub.write_text(f'#!/bin/sh\necho "$*" >> {tmp_path}/calls\n'
                    f'case "$*" in *" pull "*) [ ! -e {tmp_path}/no-pull ];; esac\n')
    stub.chmod(0o755)
    for name, action in {"swapon": f'if [ "$1" = --show=NAME ]; then cat {tmp_path}/swaps 2>/dev/null; exit 0; fi; '
                                   f'echo "$1" >> {tmp_path}/swaps', "swapoff": f"rm {tmp_path}/swaps"}.items():
        (tmp_path / name).write_text(f"#!/bin/sh\n{action}\n")
        (tmp_path / name).chmod(0o755)
    user = subprocess.run(["id", "-un"], capture_output=True, text=True, check=True).stdout.strip()

    def run(action: str) -> subprocess.CompletedProcess:
        return subprocess.run(["bash", str(ROLE / "files/openvas-stack.sh"), action], capture_output=True, text=True,
                              check=False, timeout=30,
                              env={"PATH": f"{tmp_path}:{os.environ['PATH']}", "SCANNER_USER": user,
                                   "PASSWORD_FILE": str(tmp_path / "password")})
    run.dir = tmp_path
    return run


def test_every_start_sets_a_new_password_only_the_scanner_can_read(stack):
    seen = set()
    for _ in range(2):
        assert stack("start").returncode == 0
        password = (stack.dir / "password").read_text().strip()
        assert len(password) > 30 and f"--new-password={password}" in (stack.dir / "calls").read_text()
        assert (stack.dir / "password").stat().st_mode & 0o777 == 0o600
        seen.add(password)
    assert len(seen) == 2


def test_a_failed_feed_update_still_scans(stack):
    (stack.dir / "no-pull").touch()
    outcome = stack("start")
    assert outcome.returncode == 0 and "could not update" in outcome.stderr


def test_stop_stops_the_containers_and_forgets_the_password(stack):
    stack("start")
    assert stack("stop").returncode == 0
    assert not (stack.dir / "password").exists()
    calls = (stack.dir / "calls").read_text()
    assert " stop " in calls and "down" not in calls


def skip_list_is_accepted(skip) -> bool:
    check = yaml.safe_load((ROLE / "tasks/openvas.yml").read_text())[0]
    variables = {**check["vars"], "scanner_openvas_skip": skip}
    conditional = Conditional(loader=DataLoader())
    conditional.when = check["ansible.builtin.assert"]["that"]
    return conditional.evaluate_conditional(Templar(loader=DataLoader(), variables=variables), variables)


@pytest.mark.parametrize("skip, accepted", [
    ([], True),
    (["02:00:00:00:00:01", "192.0.2.1"], True),
    (["02:00:00:00:00:0A"], False),
    (["02-00-00-00-00-01"], False),
    (["02:00:00:00:00:01 "], False),
    ("02:00:00:00:00:01", False),
])
def test_the_devices_to_skip_are_written_the_way_the_port_scan_reports_them(skip, accepted):
    """An entry that matches nothing would be scanned after all."""
    assert skip_list_is_accepted(skip) is accepted


def test_the_devices_to_skip_are_not_readable_in_the_repository():
    host = REPO / "host_vars/scanner1"
    assert (host / "vault.yml").read_text().startswith("$ANSIBLE_VAULT;")
    text = (host / "vars.yml").read_text()
    # A plain reference: a default() would scan everything when the vault is missing.
    assert yaml.safe_load(text)["scanner_openvas_skip"] == "{{ vault_scanner_openvas_skip }}"
    assert not re.search(r"([0-9a-fA-F]{2}[:-]){5}[0-9a-fA-F]{2}", text)


def test_only_redis_has_room_in_swap_for_the_pages_a_scan_fetches(compose):
    """1.5 GB was full at 6% and 4 GB at 29%: one device answered every address with a 76 KB page."""
    for name, service in compose["services"].items():
        if name != "redis-server":
            assert service["memswap_limit"] == service["mem_limit"], name
    redis = compose["services"]["redis-server"]
    assert (redis["mem_limit"], redis["memswap_limit"]) == ("4g", f"{4 + DEFAULTS['scanner_openvas_swap_gb']}g")


def test_the_swap_is_only_on_during_a_scan(stack):
    swaps = stack.dir / "swaps"
    for _ in range(2):  # a start after a stop that never came must not fail
        assert stack("start").returncode == 0
        assert swaps.read_text() == "/var/lib/openvas.swap\n"
    for _ in range(2):
        assert stack("stop").returncode == 0
        assert not swaps.exists()


def test_the_scanner_does_not_write_a_debug_log(compose):
    assert "s/127/128/" not in str(compose["services"]["configure-openvas"]["command"])
