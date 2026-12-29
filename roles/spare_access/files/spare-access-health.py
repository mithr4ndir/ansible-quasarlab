#!/usr/bin/env python3
"""Writes spare_access_connected: 1 when signed in, online and the routes are approved.

A spare key nobody checks is found broken on the day it is needed. The routes
count too: without them a device connects and reaches nothing.
"""
from __future__ import annotations

import json
import os
import subprocess
import tempfile
import time
from pathlib import Path

OUT = Path(os.environ.get("TEXTFILE_DIR", "/var/lib/node_exporter/textfiles")) / "spare_access.prom"


def tailscale(*args: str) -> dict:
    try:
        done = subprocess.run(["tailscale", *args], capture_output=True, text=True, timeout=20)
        data = json.loads(done.stdout)
    except (OSError, subprocess.TimeoutExpired, json.JSONDecodeError):
        return {}
    return data if isinstance(data, dict) else {}


def connected() -> bool:
    status = tailscale("status", "--json", "--peers=false")
    me = status.get("Self") or {}
    wanted = set(tailscale("debug", "prefs").get("AdvertiseRoutes") or [])
    return (status.get("BackendState") == "Running" and me.get("Online") is True
            and bool(wanted) and wanted <= set(me.get("AllowedIPs") or []))


def main() -> None:
    text = (
        "# HELP spare_access_connected 1 when the spare way in is signed in, online and its routes are approved.\n"
        "# TYPE spare_access_connected gauge\n"
        f"spare_access_connected {int(connected())}\n"
        "# HELP spare_access_last_run_timestamp_seconds When this was last checked.\n"
        "# TYPE spare_access_last_run_timestamp_seconds gauge\n"
        f"spare_access_last_run_timestamp_seconds {int(time.time())}\n"
    )
    fd, tmp = tempfile.mkstemp(dir=OUT.parent)
    with os.fdopen(fd, "w") as handle:
        handle.write(text)
    os.chmod(tmp, 0o644)
    os.replace(tmp, OUT)


if __name__ == "__main__":
    main()
