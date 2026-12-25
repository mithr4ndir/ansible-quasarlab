"""A new VM must refresh its package list before auditd is installed.

scanner1 (2026-12-25) still had the list of its template. The mirror no longer
had those versions, and the whole security run failed.
"""

from pathlib import Path

import yaml

TASKS = Path(__file__).resolve().parents[1] / "roles/wazuh_agent/tasks/main.yml"


def test_auditd_install_refreshes_an_old_package_list():
    task = next(t for t in yaml.safe_load(TASKS.read_text()) if t["name"] == "Install auditd")
    assert 0 < task["ansible.builtin.apt"]["cache_valid_time"] <= 86400
