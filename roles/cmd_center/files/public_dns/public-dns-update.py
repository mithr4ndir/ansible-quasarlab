#!/usr/bin/env python3
"""Keep public DNS names pointing at the address the internet provider gave us.

Runs on the command center, not on the routers: it leaves through whichever
router is in charge, so it sees the same address, and the DNS key stays off
the edge.

SECURITY: the names decide where the VPN connects, so this changes a record only
if all of these hold: two independent services report the same public IPv4
address, the name is in PUBLIC_DNS_NAMES, and exactly one plain A record exists
for it. It never creates or deletes a record. Problems go to the metrics file
and the log, and the next run tries again.
"""
from __future__ import annotations

import http.client
import ipaddress
import json
import os
import ssl
import sys
import tempfile
import time
from pathlib import Path
from urllib.parse import quote, urlencode

API = "api.cloudflare.com"
TIMEOUT = 10
SOURCES = (("one.one.one.one", "/cdn-cgi/trace"), ("checkip.amazonaws.com", "/"))


class Problem(Exception):
    """Something that stops an update. The message never holds the key."""


def fetch(host: str, method: str, path: str, headers: dict | None = None, body: str | None = None) -> tuple[int, str]:
    # The rule warns about Python before 3.4.3, which did not check certificates. This context does.
    context = ssl.create_default_context()
    conn = http.client.HTTPSConnection(host, timeout=TIMEOUT, context=context)  # nosemgrep: python.lang.security.audit.httpsconnection-detected.httpsconnection-detected
    try:
        conn.request(method, path, body=body, headers=headers or {})
        reply = conn.getresponse()
        return reply.status, reply.read(1_000_000).decode("utf-8", "replace")
    except (OSError, http.client.HTTPException) as error:
        raise Problem(f"{host} did not answer: {type(error).__name__}") from error
    finally:
        conn.close()


def parse_address(text: str) -> str:
    """The address from a plain answer or from Cloudflare's key=value trace."""
    lines = text.strip().splitlines()
    value = next((line[3:] for line in lines if line.startswith("ip=")), lines[0] if len(lines) == 1 else "")
    try:
        address = ipaddress.IPv4Address(value.strip())
    except ValueError as error:
        raise Problem("a service did not report an IPv4 address") from error
    if not address.is_global:
        raise Problem("a service reported an address that is not public")
    return str(address)


def public_address() -> str:
    found = set()
    for host, path in SOURCES:
        status, text = fetch(host, "GET", path)
        if status != 200:
            raise Problem(f"{host} answered {status}")
        found.add(parse_address(text))
    if len(found) != 1:
        raise Problem("the two services report different addresses")
    return found.pop()


def cloudflare(method: str, path: str, token: str, body: dict | None = None):
    status, text = fetch(API, method, "/client/v4" + path,
                         {"Authorization": f"Bearer {token}", "Content-Type": "application/json"},
                         json.dumps(body) if body is not None else None)
    try:
        data = json.loads(text)
    except ValueError as error:
        raise Problem(f"Cloudflare answered {status} without JSON") from error
    if status != 200 or not isinstance(data, dict) or data.get("success") is not True:
        raise Problem(f"Cloudflare refused {method} with {status}")
    return data["result"]


def sync(names: list[str], zone: str, token: str, dry_run: bool = False) -> dict[str, int]:
    """1 for every name that is right afterwards, 0 for the others."""
    address = public_address()
    zones = cloudflare("GET", "/zones?" + urlencode({"name": zone}), token)
    if len(zones) != 1:
        raise Problem("the zone was not found")
    base = f"/zones/{quote(zones[0]['id'], safe='')}/dns_records"
    result = {}
    for name in names:
        result[name] = 0
        try:
            records = cloudflare("GET", f"{base}?" + urlencode({"type": "A", "name": name}), token)
            if len(records) != 1 or records[0].get("proxied"):
                raise Problem("expected exactly one plain A record")
            if records[0]["content"] != address:
                print(f"{name}: {records[0]['content']} -> {address}{' (dry run)' if dry_run else ''}")
                if dry_run:
                    continue
                changed = cloudflare("PATCH", f"{base}/{quote(records[0]['id'], safe='')}", token, {"content": address})
                if changed.get("content") != address:
                    raise Problem("the record did not change")
            result[name] = 1
        except Problem as error:
            print(f"{name}: {error}", file=sys.stderr)
    return result


def write_metrics(path: Path, result: dict[str, int], ok: bool) -> None:
    lines = ["# HELP public_dns_record_ok 1 when the name points at the current public address.",
             "# TYPE public_dns_record_ok gauge",
             *(f'public_dns_record_ok{{name="{name}"}} {value}' for name, value in result.items()),
             "# HELP public_dns_update_ok 1 when the last run could compare every name.",
             "# TYPE public_dns_update_ok gauge",
             f"public_dns_update_ok {int(ok)}",
             "# HELP public_dns_last_run_timestamp_seconds When the last run ended.",
             "# TYPE public_dns_last_run_timestamp_seconds gauge",
             f"public_dns_last_run_timestamp_seconds {int(time.time())}"]
    fd, tmp = tempfile.mkstemp(dir=path.parent)
    with os.fdopen(fd, "w") as handle:
        handle.write("\n".join(lines) + "\n")
    os.chmod(tmp, 0o644)
    os.replace(tmp, path)


def main(argv: list[str]) -> int:
    dry_run = argv == ["--dry-run"]
    zone = os.environ["PUBLIC_DNS_ZONE"]
    names = os.environ["PUBLIC_DNS_NAMES"].split()
    if not names or any(not name.endswith("." + zone) for name in names):
        print("PUBLIC_DNS_NAMES must hold names inside the zone", file=sys.stderr)
        return 2
    token = os.environ.get("CF_API_TOKEN", "")
    result: dict[str, int] = {}
    try:
        if not token:
            raise Problem("no key available")
        result = sync(names, zone, token, dry_run)
    except Problem as error:
        print(error, file=sys.stderr)
    ok = bool(result) and all(result.values())
    if dry_run:
        print("all names are right" if ok else "not all names are right")
    else:
        write_metrics(Path(os.environ["PUBLIC_DNS_PROM_FILE"]), result, ok)
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
