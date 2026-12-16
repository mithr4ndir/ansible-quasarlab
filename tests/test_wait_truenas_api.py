"""The pve-guests boot gate (roles/pve/freenas_iscsi/files/wait-truenas-api.sh).

Runs the real script with curl and logger stubbed on PATH and a real TCP
listener standing in for the iSCSI portal. Retargeted 2026-12-15 from the
REST API, which TrueNAS 27 removes, to the WebSocket API plus the portal.
"""
from __future__ import annotations

import os
import re
import socket
import subprocess
import time
from pathlib import Path

import pytest
import yaml

REPO = Path(__file__).resolve().parents[1]
ROLE = REPO / "roles" / "pve" / "freenas_iscsi"
SCRIPT = ROLE / "files" / "wait-truenas-api.sh"


@pytest.fixture
def stubs(tmp_path):
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    (bin_dir / "curl").write_text(
        '#!/bin/bash\nprintf "%s\\n" "$@" >> "$STUB_DIR/curl.args"\n'
        'printf "%s" "$STUB_CODE"\n'
        # A real 101 leaves the connection open until --max-time: rc 28.
        '[ "$STUB_CODE" = 101 ] && exit 28\nexit 0\n')
    (bin_dir / "logger").write_text('#!/bin/bash\nprintf "%s\\n" "$*" >> "$STUB_DIR/log"\n')
    for f in bin_dir.iterdir():
        f.chmod(0o755)
    return tmp_path


@pytest.fixture
def portal():
    srv = socket.socket()
    srv.bind(("127.0.0.1", 0))
    srv.listen(8)
    yield f"127.0.0.1:{srv.getsockname()[1]}"
    srv.close()


def closed_port() -> str:
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    return f"127.0.0.1:{port}"


def attempts(log: str) -> int:
    return int(re.search(r"and (\d+) attempt\(s\)", log).group(1))


def run(stubs: Path, code: str, portal: str, timeout: int = 3):
    env = {**os.environ, "PATH": f"{stubs / 'bin'}:{os.environ['PATH']}", "STUB_DIR": str(stubs),
           "STUB_CODE": code, "TRUENAS_ISCSI_PORTAL": portal,
           "TRUENAS_API_TIMEOUT": str(timeout), "TRUENAS_API_INTERVAL": "1"}
    start = time.monotonic()
    proc = subprocess.run(["bash", str(SCRIPT)], env=env, capture_output=True, text=True, timeout=30)
    log = (stubs / "log").read_text() if (stubs / "log").exists() else ""
    return proc.returncode, time.monotonic() - start, log


def test_ready_when_the_websocket_upgrades_and_the_portal_answers(stubs, portal):
    rc, took, log = run(stubs, "101", portal)
    assert rc == 0 and took < 2
    assert "TrueNAS ready" in log and "after 1 attempt(s)" in log
    args = (stubs / "curl.args").read_text().splitlines()
    assert "https://10.10.12.2/api/current" in args
    assert "Upgrade: websocket" in args and "Connection: Upgrade" in args
    assert "Sec-WebSocket-Version: 13" in args


@pytest.mark.parametrize("code", [
    "401",   # the old probe's pass: REST answering without auth
    "404",   # TrueNAS 27, REST gone; also a plain GET answer
    "400",   # a plain GET to /api/current, no upgrade
    "502",   # nginx up, middlewared not
    "000",   # nothing listening
])
def test_anything_but_a_101_keeps_waiting_then_lets_the_boot_go_on(stubs, portal, code):
    rc, took, log = run(stubs, code, portal, timeout=3)
    assert rc == 0                                   # never blocks pve-guests for good
    # The deadline is in whole seconds, so 3 s means 2 to 3 s of retrying.
    assert took >= 1.9 and attempts(log) >= 2
    assert "TIMEOUT after 3s" in log and "TrueNAS ready" not in log


def test_a_closed_portal_keeps_waiting_even_with_the_api_up(stubs):
    rc, took, log = run(stubs, "101", closed_port(), timeout=3)
    assert rc == 0 and took >= 1.9 and attempts(log) >= 2
    assert "TIMEOUT" in log and "TrueNAS ready" not in log


def test_the_drop_in_passes_the_websocket_url_and_the_portal():
    text = (ROLE / "templates" / "pve-guests-wait-truenas.conf.j2").read_text()
    defaults = yaml.safe_load((ROLE / "defaults" / "main.yml").read_text())
    assert "Environment=TRUENAS_WS_URL={{ freenas_api_wait_ws_url }}" in text
    assert "Environment=TRUENAS_ISCSI_PORTAL={{ freenas_api_wait_iscsi_portal }}" in text
    assert "TRUENAS_API_URL" not in text
    assert defaults["freenas_api_wait_ws_url"] == "https://10.10.12.2/api/current"
    assert defaults["freenas_api_wait_iscsi_portal"] == "10.10.12.2:3260"
    assert "api/v2.0" not in yaml.safe_dump(defaults)


def _render(name):
    import jinja2
    defaults = yaml.safe_load((ROLE / "defaults" / "main.yml").read_text())
    env = jinja2.Environment(undefined=jinja2.StrictUndefined)
    tmpl = env.from_string((ROLE / "templates" / name).read_text())
    return tmpl.render(ansible_managed="Ansible managed", **defaults), defaults


def test_open_iscsi_waits_for_the_portal_before_the_boot_login():
    text, defaults = _render("open-iscsi-wait-truenas.conf.j2")
    lines = text.splitlines()
    assert "[Service]" in lines
    assert "ExecStartPre=/usr/local/sbin/wait-truenas-api.sh" in lines
    assert "Environment=TRUENAS_ISCSI_PORTAL=10.10.12.2:3260" in lines
    assert "Environment=TRUENAS_WS_URL=https://10.10.12.2/api/current" in lines
    # Must not replace the unit's own ExecStart lines (an empty ExecStart= would).
    assert not any(line.startswith("ExecStart=") for line in lines)


def test_open_iscsi_wait_is_bounded_and_outlasts_the_probe():
    text, defaults = _render("open-iscsi-wait-truenas.conf.j2")
    limit = [line for line in text.splitlines() if line.startswith("TimeoutStartSec=")]
    assert limit, "a oneshot has no start timeout by default; set one"
    secs = int(limit[0].split("=", 1)[1])
    assert secs > int(defaults["freenas_api_wait_timeout_secs"])
    assert secs <= int(defaults["freenas_api_wait_timeout_secs"]) + 120


def test_the_role_installs_the_open_iscsi_drop_in_and_only_reloads():
    tasks = yaml.safe_load((ROLE / "tasks" / "main.yml").read_text())
    by_name = {t.get("name"): t for t in tasks}
    deploy = by_name["Deploy open-iscsi wait-for-TrueNAS drop-in"]["ansible.builtin.template"]
    assert deploy["dest"] == "/etc/systemd/system/open-iscsi.service.d/wait-truenas-api.conf"
    assert deploy["src"] == "open-iscsi-wait-truenas.conf.j2"
    reload = by_name["Reload systemd so the new drop-ins are picked up"]
    assert reload["ansible.builtin.systemd"] == {"daemon_reload": True}
    assert "open_iscsi_dropin.changed" in reload["when"]
    assert "pve_guests_dropin.changed" in reload["when"]
    # Restarting open-iscsi on a running host logs out every iSCSI session.
    for t in tasks:
        mod = t.get("ansible.builtin.systemd") or t.get("ansible.builtin.service") or {}
        assert not (mod.get("name") in ("open-iscsi", "iscsi") and mod.get("state")), t
