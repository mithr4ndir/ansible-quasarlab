#!/usr/bin/env python3
"""Check the ports the last Nmap scan found with OpenVAS and report what is new.

Talks to gvmd over its socket (Greenbone Management Protocol). The containers
are started and stopped around this script by openvas-stack.

Writes to STATE_DIR, readable by the scanner account only:
  latest.json  the findings of the last complete scan
  new.txt      the ones that earlier scans did not have
  known.json   when each finding was first and last seen

Prometheus gets counts by severity, never a finding. A scan that fails or does
not cover the hosts that are always on reports failure and leaves the other
files alone, so a broken run can never look like a clean one.
"""

from __future__ import annotations

import json
import os
import socket
import sys
import time
from pathlib import Path
from xml.sax.saxutils import escape, quoteattr

from defusedxml import ElementTree

SEVERITIES = ("critical", "high", "medium", "low", "info")
FULL_AND_FAST = "daba56c8-73ec-11df-a475-002264764cea"
SCANNER = "08b69003-5fc2-4037-a479-93b440211c73"
# Everything this script creates in gvmd carries this name, so it can clean up.
NAME = "lab"
# A finding not seen for this long counts as new again when it comes back.
FORGET_AFTER = 90 * 86400
MAX_FEED_AGE = 14 * 86400
MAX_PORT_SCAN_AGE = 8 * 86400


class ScanError(Exception):
    """The scan cannot be trusted."""


class Gmp:
    """One request, one answer, over the gvmd socket."""

    def __init__(self, path: str) -> None:
        self._socket = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self._socket.settimeout(300)
        self._socket.connect(path)

    def __call__(self, request: str):
        self._socket.sendall(request.encode())
        answer = b""
        while True:
            part = self._socket.recv(1 << 20)
            if not part:
                raise ScanError("gvmd closed the connection")
            answer += part
            # The answer is one element and nothing marks its end but its own
            # closing tag, so do not parse before that tag can have arrived.
            if not part.rstrip().endswith(b">"):
                continue
            try:
                element = ElementTree.fromstring(answer)
            except ElementTree.ParseError:
                continue
            if not element.get("status", "").startswith("2"):
                raise ScanError(f"gvmd refused {request.split()[0]}: {element.get('status_text')}")
            return element


def severity(score: float) -> str:
    for name, limit in (("critical", 9.0), ("high", 7.0), ("medium", 4.0), ("low", 0.1)):
        if score >= limit:
            return name
    return "info"


def wait_for_gvmd(env: dict) -> Gmp:
    """Log in once gvmd has loaded every vulnerability test and scan profile."""
    end, reason = time.time() + int(env["START_TIMEOUT"]), ""
    # After a feed update gvmd first answers with the old tests, then reloads.
    ready_since, settle = None, int(env["SETTLE_TIME"])
    while time.time() < end:
        try:
            gmp = Gmp(env["SOCKET"])
            password = Path(env["PASSWORD_FILE"]).read_text().strip()
            gmp(f"<authenticate><credentials><username>admin</username><password>{escape(password)}"
                "</password></credentials></authenticate>")
            feed = feed_age(gmp)
            if feed is None:
                ready_since, reason = None, "the feed is still loading"
            elif gmp(f'<get_configs config_id="{FULL_AND_FAST}"/>').find("config") is None:
                reason = "the scan profiles are still loading"
            elif feed > MAX_FEED_AGE:
                raise ScanError(f"the vulnerability tests are {feed // 86400} days old")
            else:
                ready_since = ready_since or time.time()
                if time.time() - ready_since >= settle:
                    return gmp
        except OSError as error:
            ready_since, reason = None, str(error)
        time.sleep(min(10, settle))
    raise ScanError(f"gvmd was not ready in time: {reason}")


def feed_age(gmp: Gmp) -> int | None:
    """Seconds since the loaded tests were published, None while they are loading."""
    for feed in gmp("<get_feeds/>").iter("feed"):
        if feed.findtext("type") == "NVT":
            version = (feed.findtext("version") or "").strip()
            if len(version) != 12 or feed.find("currently_syncing") is not None:
                return None
            count = gmp("<get_nvt_families/>")
            if sum(int(f.findtext("max_nvt_count") or 0) for f in count.iter("family")) < 100000:
                return None
            published = time.mktime(time.strptime(version + "UTC", "%Y%m%d%H%M%Z")) - time.timezone
            return max(0, int(time.time() - published))
    return None


def remove_old(gmp: Gmp) -> None:
    for kind in ("task", "target", "port_list", "config"):
        for old in gmp(f'<get_{kind}s filter="rows=-1"/>').iter(kind):
            if old.get("id") and old.findtext("name") == NAME:
                gmp(f'<delete_{kind} {kind}_id="{old.get("id")}" ultimate="1"/>')


def create_config(gmp: Gmp, excluded: set[str]) -> str:
    """A copy of Full and fast without the families that guess passwords or stop services."""
    config = gmp(f"<create_config><copy>{FULL_AND_FAST}</copy><name>{NAME}</name></create_config>").get("id")

    def families() -> list[str]:
        found = gmp(f'<get_configs config_id="{config}" families="1"/>').find("config")
        return [f.findtext("name") for f in found.iter("family") if f.findtext("name")]

    before = families()
    if not excluded <= set(before):
        raise ScanError(f"unknown families: {', '.join(sorted(excluded - set(before)))}")
    keep = "".join(f"<family><name>{escape(name)}</name><all>1</all><growing>1</growing></family>"
                   for name in before if name not in excluded)
    gmp(f'<modify_config config_id="{config}"><family_selection><growing>0</growing>{keep}'
        "</family_selection></modify_config>")
    left = excluded & set(families())
    if left:
        raise ScanError(f"still in the profile: {', '.join(sorted(left))}")
    return config


def port_range(hosts: list[dict]) -> str:
    """Every port that is open anywhere, in gvmd's notation."""
    ports: dict[str, set[int]] = {"tcp": set(), "udp": set()}
    for host in hosts:
        for port in host["ports"]:
            number, protocol = port.split("/")
            ports[protocol].add(int(number))
    return ",".join(f"{protocol[0].upper()}:" + ",".join(map(str, sorted(numbers)))
                    for protocol, numbers in ports.items() if numbers)


def run_task(gmp: Gmp, env: dict, config: str, hosts: list[dict]) -> list[dict]:
    ports = gmp(f"<create_port_list><name>{NAME}</name><port_range>{port_range(hosts)}</port_range>"
                "</create_port_list>").get("id")
    target = gmp(f"<create_target><name>{NAME}</name><hosts>{','.join(h['ip'] for h in hosts)}</hosts>"
                 f'<port_list id="{ports}"/><alive_tests>Consider Alive</alive_tests></create_target>').get("id")
    speed = "".join(f"<preference><scanner_name>{name}</scanner_name><value>{int(env[key])}</value></preference>"
                    for name, key in (("max_hosts", "MAX_HOSTS"), ("max_checks", "MAX_CHECKS")))
    task = gmp(f'<create_task><name>{NAME}</name><config id="{config}"/><target id="{target}"/>'
               f'<scanner id="{SCANNER}"/><preferences>{speed}</preferences></create_task>').get("id")
    report = gmp(f'<start_task task_id="{task}"/>').findtext("report_id")

    end, status = time.time() + int(env["SCAN_TIMEOUT"]), ""
    while time.time() < end:
        found = gmp(f'<get_tasks task_id="{task}"/>').find("task")
        now = f"{found.findtext('status')} {found.findtext('progress')}%"
        if now != status:
            status = now
            print(status, flush=True)
        if status.startswith("Done"):
            break
        if status.startswith(("Stop", "Interrupted", "Container")):
            raise ScanError(f"the scan ended as {status}")
        time.sleep(30)
    else:
        gmp(f'<stop_task task_id="{task}"/>')
        raise ScanError(f"the scan did not end within {env['SCAN_TIMEOUT']} s")

    # Below 70 percent quality of detection it is a guess from a version number.
    wanted = quoteattr(f"report_id={report} apply_overrides=0 min_qod=70 levels=chmlg rows=-1")
    names = {h["ip"]: h for h in hosts}
    results = []
    for result in gmp(f'<get_results filter={wanted} details="1"/>').findall("result"):
        ip = (result.find("host").text or "").strip()
        score = float(result.findtext("severity") or 0)
        tags = dict(t.split("=", 1) for t in (result.findtext("nvt/tags") or "").split("|") if "=" in t)
        results.append({
            "severity": severity(score), "score": score, "name": result.findtext("name"),
            "ip": ip, "id": names.get(ip, {}).get("id", ip), "port": result.findtext("port"),
            "test": result.find("nvt").get("oid"),
            "cves": sorted(r.get("id") for r in result.iterfind("nvt/refs/ref") if r.get("type") == "cve"),
            "solution": " ".join((result.findtext("nvt/solution") or tags.get("solution", "")).split()),
            "details": (result.findtext("description") or "").strip(),
        })
    return results


def finding_key(finding: dict) -> str:
    return "|".join((finding["test"], finding["id"], finding["port"]))


def update_known(known: dict, findings: dict[str, dict], now: int) -> list[str]:
    """Record the findings and return the keys that are new."""
    new = [key for key in findings if key not in known]
    for key in findings:
        known.setdefault(key, {"first_seen": now})["last_seen"] = now
    for key in [k for k, v in known.items() if now - v["last_seen"] > FORGET_AFTER]:
        del known[key]
    return new


def count(findings: list[dict]) -> dict[str, int]:
    totals = dict.fromkeys(SEVERITIES, 0)
    for finding in findings:
        totals[finding["severity"]] += 1
    return totals


def write_atomic(path: Path, text: str) -> None:
    temporary = path.with_name(path.name + ".tmp")
    temporary.write_text(text)
    temporary.replace(path)


def render_metrics(state: dict) -> str:
    lines = []
    for name, text in (
        ("success", "Whether the last scan was complete (1) or not (0)."),
        ("last_run_timestamp_seconds", "When the last scan ended."),
        ("last_success_timestamp_seconds", "When the last complete scan ended, 0 for never."),
        ("duration_seconds", "How long the last scan took."),
        ("hosts", "Hosts in the last complete scan."),
    ):
        lines += [f"# HELP scanner_openvas_{name} {text}", f"# TYPE scanner_openvas_{name} gauge",
                  f"scanner_openvas_{name} {int(state.get(name, 0))}"]
    for name, text in (("findings", "Findings of the last complete scan."),
                       ("new_findings", "Findings of the last complete scan that were not known before.")):
        lines += [f"# HELP scanner_openvas_{name} {text}", f"# TYPE scanner_openvas_{name} gauge"]
        lines += [f'scanner_openvas_{name}{{severity="{s}"}} {state.get(name, {}).get(s, 0)}' for s in SEVERITIES]
    return "\n".join(lines) + "\n"


def read_targets(env: dict) -> list[dict]:
    path = Path(env["NMAP_RESULTS"])
    if not path.exists() or time.time() - path.stat().st_mtime > MAX_PORT_SCAN_AGE:
        raise ScanError("there is no port scan of the last week to work from")
    skip = {entry.lower() for entry in env["SKIP"].split()}
    return [h for h in json.loads(path.read_text()) if h["ports"] and not {h["ip"], h["id"]} & skip]


def main(env: dict) -> int:
    state_dir, started = Path(env["STATE_DIR"]), int(time.time())
    state_file, known_file = state_dir / "state.json", state_dir / "known.json"
    state = json.loads(state_file.read_text()) if state_file.exists() else {}
    state["success"] = False
    try:
        hosts = read_targets(env)
        gmp = wait_for_gvmd(env)
        remove_old(gmp)
        config = create_config(gmp, set(env["EXCLUDED_FAMILIES"].split("|")))
        results = run_task(gmp, env, config, hosts)
        missing = set(env["ALWAYS_ON"].split()) - {r["ip"] for r in results}
        if missing:
            raise ScanError(f"no results for {' '.join(sorted(missing))}")
        findings = {finding_key(r): r for r in results if r["severity"] != "info"}
        # The first scan is the starting point. Everything in it is old news.
        first = not known_file.exists()
        known = {} if first else json.loads(known_file.read_text())
        new = update_known(known, findings, int(time.time()))
        new = [] if first else new
        ordered = sorted(findings.values(), key=lambda f: -f["score"])
        write_atomic(known_file, json.dumps(known, indent=1, sort_keys=True))
        write_atomic(state_dir / "latest.json", json.dumps(ordered, indent=1))
        write_atomic(state_dir / "new.txt", "".join(
            f"{findings[k]['severity']}: {findings[k]['name']} on {findings[k]['ip']} {findings[k]['port']}\n" for k in new))
        state.update(success=True, hosts=len(hosts), findings=count(results),
                     new_findings=count([findings[k] for k in new]),
                     last_success_timestamp_seconds=int(time.time()))
    except (ScanError, OSError) as error:
        print(error, file=sys.stderr)
    state["last_run_timestamp_seconds"] = int(time.time())
    state["duration_seconds"] = state["last_run_timestamp_seconds"] - started
    write_atomic(state_file, json.dumps(state))
    Path(env["METRICS_FILE"]).write_text(render_metrics(state))
    print(json.dumps(state))
    return 0 if state["success"] else 1


if __name__ == "__main__":
    sys.exit(main(dict(os.environ)))
