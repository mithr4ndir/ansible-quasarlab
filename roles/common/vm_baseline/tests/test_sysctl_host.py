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
NPM_DECISION = REPO / "docs" / "decisions" / "2026-12-16-npm-tcp-bbr.md"

# What npm ran with before the send buffer ceiling was raised, read on the host
# on 2026-12-21. The role does not remove a sysctl it stops managing, so a
# rollback has to put this exact value back by hand.
NPM_TCP_WMEM_BEFORE = "4096 16384 4194304"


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


class NpmSendBufferCeiling(unittest.TestCase):
    """tcp_wmem on npm: only the autotuning ceiling is raised.

    1 Gbps across about 86 ms of round trip is about 11 MB in flight, and a
    connection cannot have more in flight than its send buffer holds. The
    kernel default ceiling is 4 MB.
    """

    def setUp(self) -> None:
        self.host_map = yaml.safe_load(NPM_VARS.read_text())["vm_baseline_sysctl_host"]
        self.value = self.host_map["net.ipv4.tcp_wmem"]

    def test_value_is_a_string_of_three_integers(self) -> None:
        # A YAML list or a bare number would reach the sysctl module as
        # something other than "min default max".
        self.assertIsInstance(self.value, str)
        parts = self.value.split()
        self.assertEqual(len(parts), 3, self.value)
        for part in parts:
            self.assertTrue(part.isdigit(), self.value)

    def test_min_and_default_are_unchanged_and_only_the_max_is_raised(self) -> None:
        before = [int(n) for n in NPM_TCP_WMEM_BEFORE.split()]
        after = [int(n) for n in self.value.split()]
        self.assertEqual(after[:2], before[:2])
        self.assertEqual(after[2], 32 * 1024 * 1024)
        self.assertGreater(after[2], before[2])

    def test_values_are_ordered(self) -> None:
        low, default, high = (int(n) for n in self.value.split())
        self.assertLessEqual(low, default)
        self.assertLessEqual(default, high)

    def test_ceiling_covers_one_gigabit_at_the_measured_round_trip(self) -> None:
        in_flight = 1_000_000_000 / 8 * 0.086
        self.assertGreaterEqual(int(self.value.split()[2]), 2 * in_flight)

    def test_bbr_and_fq_are_still_selected(self) -> None:
        self.assertEqual(self.host_map["net.ipv4.tcp_congestion_control"], "bbr")
        self.assertEqual(self.host_map["net.core.default_qdisc"], "fq")

    def test_decision_doc_gives_the_exact_rollback_value(self) -> None:
        doc = NPM_DECISION.read_text(encoding="utf-8")
        self.assertIn(f'sysctl -w net.ipv4.tcp_wmem="{NPM_TCP_WMEM_BEFORE}"', doc)
        self.assertIn(f'net.ipv4.tcp_wmem: "{self.value}"', doc)


if __name__ == "__main__":
    unittest.main()
