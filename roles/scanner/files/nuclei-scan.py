#!/usr/bin/env python3
"""Run Nuclei against the lab's sites and report what is new.

Writes to STATE_DIR, readable by the scanner account only:
  latest.jsonl  the findings of the last complete scan
  known.json    when each finding was first and last seen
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

SEVERITIES = ("critical", "high", "medium", "low", "info", "unknown")
# A finding not seen for this long counts as new again when it comes back.
FORGET_AFTER = 30 * 86400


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


def update_known(known: dict, findings: dict[str, dict], now: int) -> list[str]:
    """Record the findings and return the keys that are new."""
    new = [key for key in findings if key not in known]
    for key, finding in findings.items():
        entry = known.setdefault(key, {"first_seen": now})
        entry.update(last_seen=now, severity=severity(finding))
    for key in [k for k, v in known.items() if now - v["last_seen"] > FORGET_AFTER]:
        del known[key]
    return new


def count(findings: list[dict]) -> dict[str, int]:
    totals = dict.fromkeys(SEVERITIES, 0)
    for finding in findings:
        totals[severity(finding)] += 1
    return totals


def write_atomic(path: Path, text: str) -> None:
    temporary = path.with_name(path.name + ".tmp")
    temporary.write_text(text)
    temporary.replace(path)


def render_metrics(state: dict) -> str:
    lines = []

    def gauge(name: str, text: str, samples: list[tuple[str, float]]) -> None:
        lines.extend([f"# HELP {name} {text}", f"# TYPE {name} gauge"])
        lines.extend(f"{name}{labels} {value}" for labels, value in samples)

    gauge("scanner_nuclei_success", "Whether the last scan was complete (1) or not (0).",
          [("", int(state["success"]))])
    gauge("scanner_nuclei_last_run_timestamp_seconds", "When the last scan ended.", [("", state["last_run"])])
    gauge("scanner_nuclei_last_success_timestamp_seconds", "When the last complete scan ended, 0 for never.",
          [("", state.get("last_success", 0))])
    gauge("scanner_nuclei_duration_seconds", "How long the last scan took.", [("", state["duration"])])
    gauge("scanner_nuclei_site_up", "Whether the site answered before the scan.",
          [(f'{{site="{site}"}}', int(up)) for site, up in sorted(state["sites"].items())])
    for name, text in (("findings", "Findings of the last complete scan."),
                       ("new_findings", "Findings of the last complete scan that were not known before.")):
        gauge(f"scanner_nuclei_{name}", text,
              [(f'{{severity="{s}"}}', state.get(name, {}).get(s, 0)) for s in SEVERITIES])
    return "\n".join(lines) + "\n"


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


def main(env: dict) -> int:
    state_dir, started = Path(env["STATE_DIR"]), int(time.time())
    sites = env["SITES"].split()
    state_file, known_file = state_dir / "state.json", state_dir / "known.json"
    state = json.loads(state_file.read_text()) if state_file.exists() else {}
    state["sites"] = {site: site_answers(site) for site in sites}
    up = [site for site, answers in state["sites"].items() if answers]
    for site in sorted(set(sites) - set(up)):
        print(f"{site} does not answer", file=sys.stderr)

    output = state_dir / "running.jsonl"
    output.unlink(missing_ok=True)
    complete = bool(up) and run_nuclei(env, state_dir, up, output)
    if complete and len(up) == len(sites):
        # Nuclei writes no file when it finds nothing.
        output.touch()
        findings = read_findings(output)
        first = not known_file.exists()
        known = {} if first else json.loads(known_file.read_text())
        new = update_known(known, findings, int(time.time()))
        write_atomic(known_file, json.dumps(known, indent=1, sort_keys=True))
        output.replace(state_dir / "latest.jsonl")
        # The first scan is the starting point. Everything in it is old news.
        state["new_findings"] = count([] if first else [findings[k] for k in new])
        state["findings"] = count(list(findings.values()))
        state["last_success"] = int(time.time())
        state["success"] = True
    else:
        state["success"] = False
    state["last_run"] = int(time.time())
    state["duration"] = state["last_run"] - started
    write_atomic(state_file, json.dumps(state))
    Path(env["METRICS_FILE"]).write_text(render_metrics(state))
    print(json.dumps({k: state.get(k) for k in ("success", "duration", "findings", "new_findings")}))
    return 0 if state["success"] else 1


if __name__ == "__main__":
    sys.exit(main(dict(os.environ)))
