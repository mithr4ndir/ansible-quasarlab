"""Every Alertmanager client takes its address from one variable (#235).

The Wazuh integration carried its own literal, http://192.168.1.230:9093.
192.168.1.230 is the Prometheus LoadBalancer, so every level 10+ alert was
refused ("Connection refused" in ossec.log) until #270 corrected the literal.
Four copies of the address existed then; this keeps it to one, in
group_vars/all/main.yml, and resolves each consumer the way a play does.
"""

from __future__ import annotations

import re
import xml.etree.ElementTree as ET
from pathlib import Path

import jinja2
import pytest
import yaml
from ansible.parsing.dataloader import DataLoader
from ansible.template import Templar

REPO = Path(__file__).resolve().parents[1]
GROUP_ALL = yaml.safe_load((REPO / "group_vars" / "all" / "main.yml").read_text())
URL = GROUP_ALL["alertmanager_url"]


def resolve(var_file: Path, name: str):
    """Value of `name` from var_file, with group_vars/all in scope as in a play."""
    raw = yaml.safe_load(var_file.read_text())
    templar = Templar(loader=DataLoader(), variables={**GROUP_ALL, **raw})
    return templar.template(raw[name])


def test_the_one_address_is_the_alertmanager_load_balancer():
    assert URL == "http://192.168.1.233:9093"
    assert not URL.endswith("/")


@pytest.mark.parametrize(("var_file", "name", "suffix"), [
    ("roles/wazuh_manager/defaults/main.yml", "wazuh_alertmanager_url", ""),
    ("roles/pve/notifications/defaults/main.yml", "pve_notifications_alertmanager_url", "/api/v2/alerts"),
    ("group_vars/all/maintenance_windows.yml", "maintenance_alertmanager_url", ""),
])
def test_each_client_resolves_to_the_shared_address(var_file, name, suffix):
    assert resolve(REPO / var_file, name) == URL + suffix


def test_uptime_kuma_probes_the_shared_address():
    monitors = resolve(REPO / "roles/uptime_kuma/defaults/main.yml", "uptime_kuma_http_monitors")
    [am] = [m for m in monitors if m["id"] == "alertmanager"]
    assert am["url"] == URL + "/-/ready"


def test_wazuh_hook_renders_to_the_shared_address():
    defaults_file = REPO / "roles/wazuh_manager/defaults/main.yml"
    raw = yaml.safe_load(defaults_file.read_text())
    templar = Templar(loader=DataLoader(), variables={**GROUP_ALL, **raw})
    variables = {k: templar.template(v) for k, v in raw.items()}
    text = jinja2.Environment(undefined=jinja2.StrictUndefined).from_string(
        (REPO / "roles/wazuh_manager/templates/ossec.conf.j2").read_text()).render(**variables)
    hooks = [i.findtext("hook_url") for i in ET.fromstring(text).findall("integration")
             if i.findtext("name") == "custom-alertmanager"]
    assert hooks == [URL]


CODE = [p for top in ("roles", "group_vars", "host_vars", "playbooks")
        for p in sorted((REPO / top).rglob("*"))
        if p.is_file() and "/tests/" not in str(p) and p.suffix in {".yml", ".yaml", ".j2", ".py", ".sh", ".cfg", ".ini", ""}
        and not p.read_bytes().startswith(b"$ANSIBLE_VAULT")]


def test_no_other_copy_of_the_address_and_no_dead_one():
    copies, dead = [], []
    for p in CODE:
        try:
            text = p.read_text()
        except UnicodeDecodeError:
            continue
        rel = str(p.relative_to(REPO))
        if re.search(r"192\.168\.1\.233:9093", text) and rel != "group_vars/all/main.yml":
            copies.append(rel)
        if re.search(r"192\.168\.1\.230:9093", text):
            dead.append(rel)
    assert copies == [], f"use alertmanager_url instead of a literal: {copies}"
    assert dead == [], f"192.168.1.230 is Prometheus, nothing listens on 9093: {dead}"


def test_pfsense_syslog_heal_unit_renders_to_the_shared_address():
    defaults = yaml.safe_load((REPO / "roles/cmd_center/defaults/main.yml").read_text())
    text = jinja2.Environment(undefined=jinja2.StrictUndefined).from_string(
        (REPO / "roles/cmd_center/templates/pfsense-syslog-heal.service.j2").read_text()).render(
            **{**defaults, **GROUP_ALL, "ansible_user": "ladino", "ansible_managed": "managed",
               "ansible_automation_repo_path": "/var/lib/ansible-quasarlab/repo"})
    assert f"Environment=PSH_ALERTMANAGER_URL={URL}\n" in text

