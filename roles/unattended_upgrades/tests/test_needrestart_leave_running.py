"""needrestart must not kill a job halfway.

On 2026-12-25 it restarted ansible-proxmox.service in the middle of a run.
"""

from __future__ import annotations

import re
from pathlib import Path

import jinja2
import pytest
import yaml

REPO = Path(__file__).resolve().parents[3]
ROLE = REPO / "roles" / "unattended_upgrades"


@pytest.mark.parametrize("host, kept, restarted", [
    ("command-center1", ["ansible-proxmox.service", "ansible-security.service"], ["cron.service", "ssh.service"]),
    ("scanner1", ["nuclei-scan.service", "nmap-scan.service", "openvas-scan.service"], ["wazuh-agent.service", "ssh.service"]),
])
def test_only_the_long_jobs_are_left_alone(host, kept, restarted):
    units = yaml.safe_load((REPO / "host_vars" / host / "vars.yml").read_text())[
        "unattended_upgrades_needrestart_leave_running"]
    env = jinja2.Environment(trim_blocks=True, undefined=jinja2.StrictUndefined)
    text = env.from_string((ROLE / "templates" / "needrestart-leave-running.conf.j2").read_text()).render(
        unattended_upgrades_needrestart_leave_running=units)
    patterns = re.findall(r"^\$nrconf\{override_rc\}\{qr\((.*)\)\} = 0;$", text, re.M)
    assert patterns == units
    for unit in kept:
        assert any(re.search(p, unit) for p in patterns), unit
    for unit in restarted:
        assert not any(re.search(p, unit) for p in patterns), unit


def test_other_hosts_get_no_file():
    assert yaml.safe_load((ROLE / "defaults" / "main.yml").read_text())[
        "unattended_upgrades_needrestart_leave_running"] == []
