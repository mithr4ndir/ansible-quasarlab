"""The scanner reports what is new, and a broken scan never looks like a clean one."""

from __future__ import annotations

import importlib.util
import json
import stat
from pathlib import Path

import pytest
import yaml

REPO = Path(__file__).resolve().parents[1]
ROLE = REPO / "roles/scanner"
DEFAULTS = yaml.safe_load((ROLE / "defaults/main.yml").read_text())

spec = importlib.util.spec_from_file_location("nuclei_scan", ROLE / "files/nuclei-scan.py")
scan = importlib.util.module_from_spec(spec)
spec.loader.exec_module(scan)


def finding(template: str, severity: str = "high", host: str = "a.example") -> dict:
    return {"template-id": template, "host": host, "info": {"severity": severity}}


@pytest.fixture
def lab(tmp_path, monkeypatch):
    """A stub Nuclei that records its arguments and prints the findings it is given."""
    state = tmp_path / "state"
    state.mkdir()
    stub = tmp_path / "nuclei"
    stub.write_text(f"""#!/usr/bin/env python3
import pathlib, sys
here = pathlib.Path({str(tmp_path)!r})
args = sys.argv[1:]
if "-update-templates" in args:
    t = pathlib.Path(args[args.index("-update-template-dir") + 1]); t.mkdir(exist_ok=True)
    (t / "x.yaml").write_text("id: x")
    sys.exit(0)
(here / "args").write_text("\\n".join(args))
if (here / "findings").exists():
    pathlib.Path(args[args.index("-output") + 1]).write_text((here / "findings").read_text())
sys.exit(int((here / "rc").read_text()) if (here / "rc").exists() else 0)
""")
    stub.chmod(stub.stat().st_mode | stat.S_IXUSR)
    monkeypatch.setattr(scan, "site_answers", lambda site: not (tmp_path / f"down-{site}").exists())
    env = {"NUCLEI_BIN": str(stub), "STATE_DIR": str(state), "METRICS_FILE": str(tmp_path / "m.prom"),
           "SITES": "a.example b.example", "RATE_LIMIT": "30", "CONCURRENCY": "10",
           "EXCLUDED_TAGS": "dos,default-login", "SCAN_TIMEOUT": "30"}

    class Lab:
        dir = tmp_path
        state_dir = state

        @staticmethod
        def run(*findings: dict) -> int:
            (tmp_path / "findings").write_text("".join(json.dumps(f) + "\n" for f in findings))
            return scan.main(env)

        @staticmethod
        def metric(name: str) -> float:
            line = next(x for x in (tmp_path / "m.prom").read_text().splitlines() if x.startswith(name + " "))
            return float(line.rsplit(" ", 1)[1])

    return Lab


def test_first_scan_is_the_baseline(lab):
    assert lab.run(finding("one")) == 0
    assert lab.metric('scanner_nuclei_findings{severity="high"}') == 1
    assert lab.metric('scanner_nuclei_new_findings{severity="high"}') == 0


def test_only_a_new_finding_counts_as_new(lab):
    lab.run(finding("one"))
    lab.run(finding("one"), finding("two", "critical"), finding("one", host="b.example"))
    assert lab.metric('scanner_nuclei_new_findings{severity="critical"}') == 1
    assert lab.metric('scanner_nuclei_new_findings{severity="high"}') == 1
    lab.run(finding("one"), finding("two", "critical"), finding("one", host="b.example"))
    assert lab.metric('scanner_nuclei_new_findings{severity="critical"}') == 0


def test_a_failed_scan_reports_failure_and_keeps_the_old_findings(lab):
    lab.run(finding("one"))
    (lab.dir / "rc").write_text("1")
    assert lab.run() == 1
    assert lab.metric("scanner_nuclei_success") == 0
    assert lab.metric('scanner_nuclei_findings{severity="high"}') == 1
    assert "one" in (lab.state_dir / "latest.jsonl").read_text()


def test_a_site_that_is_down_makes_the_scan_incomplete(lab):
    lab.run(finding("one"))
    (lab.dir / "down-b.example").touch()
    assert lab.run() == 1
    assert lab.metric("scanner_nuclei_success") == 0
    assert lab.metric('scanner_nuclei_site_up{site="b.example"}') == 0


def test_a_clean_scan_is_a_success(lab):
    assert lab.run() == 0
    assert lab.metric("scanner_nuclei_success") == 1
    assert lab.metric('scanner_nuclei_findings{severity="high"}') == 0


def test_metrics_do_not_name_a_finding(lab):
    lab.run()
    lab.run(finding("CVE-2099-0001"))
    assert "CVE" not in (lab.dir / "m.prom").read_text()


def test_a_finding_that_comes_back_after_a_month_is_new_again():
    known: dict = {}
    findings = {"k": finding("one")}
    assert scan.update_known(known, findings, 1000) == ["k"]
    assert scan.update_known(known, findings, 2000) == []
    scan.update_known(known, {}, 2000 + scan.FORGET_AFTER + 1)
    assert scan.update_known(known, findings, 2000 + scan.FORGET_AFTER + 2) == ["k"]


def test_the_scan_is_gentle_and_private(lab):
    lab.run()
    args = (lab.dir / "args").read_text().split("\n")
    for flag in ("-no-interactsh", "-omit-raw", "-exclude-tags", "-rate-limit"):
        assert flag in args
    assert {"dos", "intrusive", "default-login", "brute-force"} <= set(DEFAULTS["scanner_nuclei_excluded_tags"])
    assert DEFAULTS["scanner_nuclei_rate_limit"] <= 50


def test_the_service_runs_without_privileges():
    unit = (ROLE / "templates/nuclei-scan.service.j2").read_text()
    for line in ("User={{ scanner_user }}", "ProtectSystem=strict", "NoNewPrivileges=true", "CapabilityBoundingSet="):
        assert line in unit.splitlines()


def test_the_scanner_gets_no_secrets():
    """No vault file, no lookup and no key: this host must not hold a way into another one."""
    files = [REPO / "playbooks/scanner.yml", REPO / "host_vars/scanner1/vars.yml"]
    files += [p for p in ROLE.rglob("*") if p.is_file() and p.suffix in {".yml", ".j2"}]
    for path in files:
        text = path.read_text()
        for word in ("vault", "lookup(", "id_ed25519", "id_rsa"):
            assert word not in text, f"{word} in {path}"
