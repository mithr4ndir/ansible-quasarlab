"""The Vector role must be able to add its repository key on a minimal image,
and on a host whose apt is already broken by an untrusted repo.

On 2026-09-19 vm_baseline failed on a freshly built VM with "gpg: not found",
because the role called gpg without ensuring it was installed. The same task
piped curl into gpg without pipefail, so a failed download would still have
written an empty keyring and reported success.
"""

from __future__ import annotations

import unittest
from pathlib import Path

import yaml

REPO = Path(__file__).resolve().parents[1]
TASKS = REPO / "roles" / "monitoring" / "vector" / "tasks" / "main.yml"


def load_tasks() -> list[dict]:
    return yaml.safe_load(TASKS.read_text())


def index_of(tasks: list[dict], needle: str) -> int:
    for i, t in enumerate(tasks):
        if needle.lower() in str(t.get("name", "")).lower():
            return i
    raise AssertionError(f"no task named like {needle!r}")


class VectorRepoKeyTests(unittest.TestCase):
    """Since the 2026-12-08 key rotation the key is fetched with get_url, so
    the role needs neither gpg nor curl. What still matters is order: on
    2026-12-10 every task that refreshed the apt cache failed on the untrusted
    repo, so the key and repo line must be in place before any of them."""

    def test_key_and_repo_line_precede_every_apt_cache_refresh(self):
        tasks = load_tasks()

        def refreshes(t: dict) -> bool:
            if "ansible.builtin.apt" in t:
                return bool(t["ansible.builtin.apt"].get("update_cache", False))
            if "ansible.builtin.apt_repository" in t:
                # apt_repository refreshes by default
                return bool(t["ansible.builtin.apt_repository"].get("update_cache", True))
            return False

        refresh_at = [i for i, t in enumerate(tasks) if refreshes(t)]
        self.assertTrue(refresh_at, "expected at least one apt cache refresh (Install Vector)")
        key_at = index_of(tasks, "Vector package signing key")
        repo_at = index_of(tasks, "Add Vector repository")
        self.assertLess(key_at, min(refresh_at))
        self.assertLess(repo_at, min(refresh_at))

    def test_key_install_needs_no_package(self):
        key = load_tasks()[index_of(load_tasks(), "Vector package signing key")]
        self.assertIn("ansible.builtin.get_url", key)

    def test_every_curl_into_gpg_is_guarded(self):
        """Any future curl | gpg in this role needs the same guard."""
        text = TASKS.read_text()
        for line in text.splitlines():
            if "curl" in line and "| gpg" in line:
                block = text[: text.index(line)]
                self.assertIn(
                    "pipefail", block.rsplit("- name:", 1)[-1],
                    f"unguarded pipe into gpg: {line.strip()[:70]}",
                )


if __name__ == "__main__":
    unittest.main()
