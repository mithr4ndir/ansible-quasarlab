"""Tests for the per-host sysctl map (vm_baseline_sysctl_host) and BBR on npm.

Run from the repo root:
    uv run --with pytest --with pyyaml --with jinja2 pytest roles/common/vm_baseline/tests

Why: npm serves Jellyfin to remote clients over ~86 ms of RTT, one TCP
connection per chunk. With cubic a single stream topped out near 100 Mbps and
4K chunks arrived slower than real time (1 to 2 s pauses, 2026-12-16). npm
selects BBR through host_vars; see docs/decisions/2026-12-16-npm-tcp-bbr.md.
"""

from __future__ import annotations

import unittest
from pathlib import Path

import jinja2
import yaml

ROLE = Path(__file__).resolve().parent.parent
REPO = ROLE.parent.parent.parent
DEFAULTS = ROLE / "defaults" / "main.yml"
TASKS = ROLE / "tasks" / "main.yml"
NPM_VARS = REPO / "host_vars" / "npm" / "vars.yml"


def _tasks() -> list[dict]:
    return yaml.safe_load(TASKS.read_text())


def _task(name: str) -> dict:
    for task in _tasks():
        if task.get("name") == name:
            return task
    raise AssertionError(f"task not found: {name}")


def _render(expr: str, **ctx) -> str:
    env = jinja2.Environment(undefined=jinja2.StrictUndefined)
    return env.from_string(expr).render(**ctx)


def _effective(host_map: dict) -> dict:
    defaults = yaml.safe_load(DEFAULTS.read_text())
    merged = dict(defaults["vm_baseline_sysctl"])
    merged.update(host_map)
    return merged


class SysctlHostMap(unittest.TestCase):
    def test_default_is_empty_so_other_hosts_do_not_change(self) -> None:
        defaults = yaml.safe_load(DEFAULTS.read_text())
        self.assertEqual(defaults["vm_baseline_sysctl_host"], {})

    def test_apply_loop_merges_host_over_fleet(self) -> None:
        loop = _task("Apply sysctl tuning")["loop"]
        self.assertIn("combine(vm_baseline_sysctl_host)", loop)

    def test_host_value_wins_over_fleet_value(self) -> None:
        merged = _effective({"net.core.somaxconn": 4096})
        self.assertEqual(merged["net.core.somaxconn"], 4096)
        self.assertEqual(merged["net.ipv4.tcp_tw_reuse"], 1)


class NpmUsesBbr(unittest.TestCase):
    def setUp(self) -> None:
        self.host_map = yaml.safe_load(NPM_VARS.read_text())["vm_baseline_sysctl_host"]

    def test_npm_selects_bbr_and_fq(self) -> None:
        self.assertEqual(self.host_map["net.ipv4.tcp_congestion_control"], "bbr")
        self.assertEqual(self.host_map["net.core.default_qdisc"], "fq")

    def test_npm_keeps_the_fleet_settings(self) -> None:
        merged = _effective(self.host_map)
        self.assertEqual(merged["net.core.somaxconn"], 1024)
        self.assertEqual(merged["net.ipv4.tcp_tw_reuse"], 1)

    def test_module_load_tasks_fire_only_for_bbr(self) -> None:
        defaults = yaml.safe_load(DEFAULTS.read_text())
        for name in ("Load tcp_bbr at boot where a host selects BBR",
                     "Load tcp_bbr now where a host selects BBR"):
            when = _task(name)["when"]
            # Jinja has no Ansible combine filter, so emulate it for the check.
            env = jinja2.Environment(undefined=jinja2.StrictUndefined)
            env.filters["combine"] = lambda a, b: {**a, **b}
            expr = "{{ " + when + " }}"
            on = env.from_string(expr).render(
                vm_baseline_sysctl=defaults["vm_baseline_sysctl"],
                vm_baseline_sysctl_host=self.host_map)
            off = env.from_string(expr).render(
                vm_baseline_sysctl=defaults["vm_baseline_sysctl"],
                vm_baseline_sysctl_host={})
            self.assertEqual(on, "True", name)
            self.assertEqual(off, "False", name)

    def test_boot_file_loads_tcp_bbr(self) -> None:
        task = _task("Load tcp_bbr at boot where a host selects BBR")
        self.assertEqual(task["ansible.builtin.copy"]["dest"], "/etc/modules-load.d/tcp_bbr.conf")
        self.assertEqual(task["ansible.builtin.copy"]["content"].strip(), "tcp_bbr")


if __name__ == "__main__":
    unittest.main()
