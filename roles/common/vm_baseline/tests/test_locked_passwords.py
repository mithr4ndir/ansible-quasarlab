"""Unused passwords stay locked, and the lock never creates an account."""

from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[4]
TASKS = yaml.safe_load((ROOT / "roles/common/vm_baseline/tasks/main.yml").read_text())


def _task(name: str) -> dict:
    return next(t for t in TASKS if t["name"] == name)


@pytest.mark.parametrize(
    ("host", "user"), [("wazuh", "ladino"), ("jellyfin", "ubuntu"), ("postgresql", "ubuntu")]
)
def test_host_locks_the_account(host: str, user: str) -> None:
    # Read as text: some of these files hold !vault values, which plain YAML rejects.
    lines = (ROOT / f"host_vars/{host}/vars.yml").read_text().splitlines()
    assert lines.count(f"vm_baseline_locked_passwords: [{user}]") == 1


def test_lock_only_touches_existing_accounts() -> None:
    task = _task("Lock the passwords nobody logs in with")
    assert task["ansible.builtin.user"] == {"name": "{{ item }}", "password_lock": True}
    assert task["when"] == "item in ansible_facts.getent_passwd"


def test_keys_are_installed_before_the_password_is_locked() -> None:
    names = [t["name"] for t in TASKS]
    keys = names.index("Authorize the operator SSH keys for the ansible user")
    assert keys < names.index("Lock the passwords nobody logs in with")


def test_no_account_is_locked_by_default() -> None:
    defaults = yaml.safe_load((ROOT / "roles/common/vm_baseline/defaults/main.yml").read_text())
    assert defaults["vm_baseline_locked_passwords"] == []
