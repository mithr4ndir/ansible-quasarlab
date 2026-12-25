#!/usr/bin/env python3
"""Run Nuclei against the lab's sites and report what is open.

Writes to STATE_DIR, readable by the scanner account only:
  latest.jsonl  the findings of the last complete scan
  known.json    every finding, whether it is open and whether it was accepted
  scan.log      what Nuclei printed

Prometheus gets counts by severity, never a finding: the list of weak spots
stays on this host. A scan that fails, times out or finds a site down reports
failure and leaves latest.jsonl and known.json alone, so a broken run can never
look like a clean one.
"""

from __future__ import annotations

import json
import os
import ssl
import subprocess
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

from scanner_common import KINDS, Store, update_ledger

SEVERITIES = KINDS["nuclei"]


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


def site_answers(site: str) -> bool:
    """Any HTTP answer below 500 will do. A bad certificate is a finding, not an outage."""
    context = ssl.create_default_context()
    context.check_hostname = False
    context.verify_mode = ssl.CERT_NONE
    opener = urllib.request.build_opener(_NoRedirect, urllib.request.HTTPSHandler(context=context))
    try:
        with opener.open(f"https://{site}/", timeout=15) as answer:
            return answer.status < 500
    except urllib.error.HTTPError as error:
        return error.code < 500
    except (OSError, ValueError):
        return False


def finding_key(finding: dict) -> str:
    parts = (finding.get("template-id"), finding.get("matcher-name"), finding.get("host"))
    return "|".join(str(p or "") for p in parts)


def severity(finding: dict) -> str:
    value = str((finding.get("info") or {}).get("severity", "")).lower()
    return value if value in SEVERITIES else "unknown"


def read_findings(path: Path) -> dict[str, dict]:
    """One entry per finding. A line that does not parse raises: the file is incomplete."""
    findings = {}
    for line in path.read_text().splitlines():
        if line.strip():
            finding = json.loads(line)
            findings[finding_key(finding)] = finding
    return findings


def count(findings: list[dict]) -> dict[str, int]:
    totals = {f'{{severity="{s}"}}': 0 for s in SEVERITIES}
    for finding in findings:
        totals[f'{{severity="{severity(finding)}"}}'] += 1
    return totals


def run_nuclei(env: dict, state_dir: Path, sites: list[str], output: Path) -> bool:
    binary, templates = env["NUCLEI_BIN"], state_dir / "templates"
    targets = state_dir / "targets.txt"
    targets.write_text("".join(f"https://{site}\n" for site in sites))
    scan = [
        binary, "-list", str(targets), "-templates", str(templates),
        "-type", "http,ssl", "-exclude-tags", env["EXCLUDED_TAGS"],
        "-rate-limit", env["RATE_LIMIT"], "-concurrency", env["CONCURRENCY"], "-bulk-size", str(len(sites)),
        # SECURITY: no callbacks through ProjectDiscovery's servers, which would
        # tell them about these hosts, and no copies of the answers on disk.
        "-no-interactsh", "-omit-raw",
        "-disable-update-check", "-no-color", "-stats", "-stats-interval", "60",
        "-jsonl", "-output", str(output),
    ]
    with (state_dir / "scan.log").open("w") as log:
        for command, limit in (
            ([binary, "-update-templates", "-update-template-dir", str(templates), "-no-color"], 600),
            (scan, int(env["SCAN_TIMEOUT"])),
        ):
            try:
                code = subprocess.run(command, stdout=log, stderr=subprocess.STDOUT, timeout=limit, check=False).returncode
            except subprocess.TimeoutExpired:
                print(f"{command[1]} did not end within {limit} s", file=sys.stderr)
                return False
            if code != 0:
                print(f"{command[1]} ended with {code}, see scan.log", file=sys.stderr)
                return False
    if not any(templates.rglob("*.yaml")):
        print("no templates were installed", file=sys.stderr)
        return False
    return True


def text(finding: dict) -> str:
    name = (finding.get("info") or {}).get("name") or finding.get("template-id")
    return f"{name} at {finding.get('matched-at') or finding.get('host')}"


def main(env: dict) -> int:
    started = int(time.time())
    store = Store("nuclei", Path(env["STATE_DIR"]))
    sites = env["SITES"].split()
    up = [site for site in sites if site_answers(site)]
    for site in sorted(set(sites) - set(up)):
        print(f"{site} does not answer", file=sys.stderr)
    gauges = {"site_up": {f'{{site="{site}"}}': int(site in up) for site in sites}}

    output = store.dir / "running.jsonl"
    output.unlink(missing_ok=True)
    complete = bool(up) and run_nuclei(env, store.dir, up, output) and len(up) == len(sites)
    if complete:
        # Nuclei writes no file when it finds nothing.
        output.touch()
        findings = read_findings(output)
        update_ledger(store.ledger, {k: {"kind": severity(f), "text": text(f)} for k, f in findings.items()},
                      lambda key: True, int(time.time()))
        store.save_ledger()
        output.replace(store.dir / "latest.jsonl")
        gauges["findings"] = count(list(findings.values()))
    return store.finish(env["METRICS_FILE"], started, complete, gauges)


if __name__ == "__main__":
    sys.exit(main(dict(os.environ)))
