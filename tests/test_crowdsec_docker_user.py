"""CrowdSec bans must reach the websites, not only the host.

On 2026-12-12 the bouncer on npm hooked only INPUT. NPM runs in Docker, so web
traffic goes through FORWARD, DOCKER-USER was empty, and 25 banned IPs showed up
in NPM's access logs while the bouncer unit reported healthy.

The edit is run through the real lineinfile module against the config shipped by
crowdsec-firewall-bouncer 0.0.38 (tests/fixtures), not matched as text.
"""

from __future__ import annotations

import json
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

import yaml

REPO = Path(__file__).resolve().parents[1]
ROLE = REPO / "roles" / "crowdsec"
FIXTURE = REPO / "tests" / "fixtures" / "crowdsec-firewall-bouncer-0.0.38.yaml"
TASKS = yaml.safe_load((ROLE / "tasks" / "main.yml").read_text())


def task(name: str) -> dict:
    return next(t for t in TASKS if t["name"] == name)


def index(name: str) -> int:
    return next(i for i, t in enumerate(TASKS) if t["name"] == name)


def apply_edit(path: Path) -> dict:
    args = dict(task("Hook the bouncer into DOCKER-USER")["ansible.builtin.lineinfile"])
    args.pop("validate")  # needs the bouncer binary, which only npm has
    args["path"] = str(path)
    proc = subprocess.run(
        [sys.executable, "-m", "ansible.modules.lineinfile"],
        input=json.dumps({"ANSIBLE_MODULE_ARGS": args}),
        capture_output=True, text=True, timeout=60, check=False,
    )
    if proc.returncode != 0:
        raise AssertionError(proc.stdout + proc.stderr)
    return json.loads(proc.stdout)


class ConfigEdit(unittest.TestCase):
    def setUp(self):
        self.dir = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.dir)
        self.conf = self.dir / "bouncer.yaml"

    def test_package_default_gains_docker_user_and_nothing_else(self):
        shutil.copy(FIXTURE, self.conf)
        before = yaml.safe_load(FIXTURE.read_text())
        self.assertEqual(before["iptables_chains"], ["INPUT"], "fixture no longer shows the defect")
        self.assertTrue(apply_edit(self.conf)["changed"])
        after = yaml.safe_load(self.conf.read_text())
        self.assertEqual(after.pop("iptables_chains"), ["INPUT", "DOCKER-USER"])
        before.pop("iptables_chains")
        self.assertEqual(after, before)

    def test_second_run_changes_nothing(self):
        """Otherwise the bouncer restarts every 30 minutes."""
        shutil.copy(FIXTURE, self.conf)
        apply_edit(self.conf)
        self.assertFalse(apply_edit(self.conf)["changed"])

    def test_added_after_input_when_the_commented_entry_is_gone(self):
        text = "\n".join(l for l in FIXTURE.read_text().splitlines() if "DOCKER-USER" not in l)
        self.conf.write_text(text + "\n")
        apply_edit(self.conf)
        self.assertEqual(
            yaml.safe_load(self.conf.read_text())["iptables_chains"], ["INPUT", "DOCKER-USER"])


class RoleWiring(unittest.TestCase):
    def test_edit_is_validated_conditional_and_restarts_the_bouncer(self):
        t = task("Hook the bouncer into DOCKER-USER")
        # -t wipes the running bouncer's rules, -T only parses the file.
        self.assertEqual(t["ansible.builtin.lineinfile"]["validate"].split()[-1], "-T")
        self.assertIn("crowdsec_docker_user_chain", t["when"])
        self.assertEqual(t["notify"], "Restart crowdsec bouncer")

    def test_bouncer_starts_after_docker_with_a_reload(self):
        content = task("Order the bouncer after Docker")["ansible.builtin.copy"]["content"]
        self.assertIn("After=docker.service", content.splitlines())
        handlers = yaml.safe_load((ROLE / "handlers" / "main.yml").read_text())
        h = next(h for h in handlers if h["name"] == "Restart crowdsec bouncer")
        self.assertIs(h["ansible.builtin.systemd"]["daemon_reload"], True)

    def test_live_rule_is_checked_after_the_restart(self):
        flush = index("Apply pending bouncer changes before verifying them")
        verify = index("Verify bans apply to Docker traffic")
        self.assertLess(index("Hook the bouncer into DOCKER-USER"), flush)
        self.assertLess(flush, verify)
        self.assertIn("-C DOCKER-USER -j CROWDSEC_CHAIN", TASKS[verify]["ansible.builtin.command"]["cmd"])
        self.assertNotIn("failed_when", TASKS[verify])
        self.assertNotIn("ignore_errors", TASKS[verify])


if __name__ == "__main__":
    unittest.main()
