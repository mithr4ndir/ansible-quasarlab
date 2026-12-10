"""Vector must survive Datadog's 2026-12-08 key rotation and a Loki outage at boot.

On 2026-12-10 the 03:00 unattended-upgrades reboot took every VM down at once,
k8s nodes included, so Loki was gone while hosts came back. The packaged unit
runs `vector validate` as ExecStartPre, validate runs sink healthchecks, the
Loki healthcheck got "connection refused" and exited 78. Restart=always with
no RestartSec hit StartLimitBurst=5 in under a second and systemd gave up for
good. Vector stayed dead on 12 hosts after Loki came back.

The same morning every playbook failed `apt update`: apt.vector.dev is now
signed by subkey E49714E41E4A57313AACFC333C9F4A9B1ACBAD72 of primary
FBC83025C7F26E39DBCCDCD9ED518768DAA61968, which no host trusted. The old key
task used `creates:` so it could never pick a new key up.
"""

from __future__ import annotations

import re
import unittest
from pathlib import Path

import yaml

REPO = Path(__file__).resolve().parents[1]
ROLE = REPO / "roles" / "monitoring" / "vector"
TASKS = ROLE / "tasks" / "main.yml"
DEFAULTS = ROLE / "defaults" / "main.yml"
TEMPLATE = ROLE / "templates" / "vector.yaml.j2"
BOOTSTRAP = REPO / "scripts" / "bootstrap-vector.sh"

# Pinned by Datadog's own installer (install.datadoghq.com/vector/setup.sh).
NEW_PRIMARY = "FBC83025C7F26E39DBCCDCD9ED518768DAA61968"
NEW_KEYRING = "/usr/share/keyrings/vector-packages.gpg"
OLD_KEYRING = "/usr/share/keyrings/datadog-archive-keyring.gpg"


def tasks() -> list[dict]:
    return yaml.safe_load(TASKS.read_text())


def repo_tasks(state: str) -> list[str]:
    out = []
    for t in tasks():
        mod = t.get("ansible.builtin.apt_repository")
        if mod and mod.get("state", "present") == state:
            out.append(mod["repo"])
    return out


class NewSigningKey(unittest.TestCase):
    def test_fingerprint_is_pinned_in_defaults(self):
        defaults = yaml.safe_load(DEFAULTS.read_text())
        self.assertEqual(defaults.get("vector_repo_key_fingerprint"), NEW_PRIMARY)

    def test_key_task_verifies_fingerprint_before_installing(self):
        key = next(t for t in tasks() if NEW_KEYRING in str(t))
        cmd = key["ansible.builtin.shell"]["cmd"]
        self.assertIn("pipefail", cmd)
        self.assertEqual(key["ansible.builtin.shell"]["executable"], "/bin/bash")
        self.assertIn("vector_repo_key_fingerprint", cmd, "the download must be checked against the pin")
        # The keyring is only moved into place after the check, so a bad
        # download never leaves a file that `creates:` would then trust forever.
        self.assertLess(cmd.index("vector_repo_key_fingerprint"), cmd.index("mv "))
        self.assertEqual(key["ansible.builtin.shell"].get("creates"), NEW_KEYRING)

    def test_repo_line_trusts_new_key(self):
        present = repo_tasks("present")
        self.assertEqual(len(present), 1)
        m = re.search(r"signed-by=([^\]\s]+)", present[0])
        self.assertIsNotNone(m)
        self.assertIn(NEW_KEYRING, m.group(1).split(","))

    def test_old_repo_line_is_removed(self):
        """apt rejects two lines for one repo with different Signed-By values."""
        absent = repo_tasks("absent")
        self.assertIn(
            f"deb [signed-by={OLD_KEYRING}] https://apt.vector.dev/ stable vector-0", absent
        )
        names = [t.get("name", "") for t in tasks()]
        first_absent = next(i for i, t in enumerate(tasks())
                            if t.get("ansible.builtin.apt_repository", {}).get("state") == "absent")
        first_present = next(i for i, t in enumerate(tasks())
                             if t.get("ansible.builtin.apt_repository", {}).get("state", "present") == "present"
                             and "ansible.builtin.apt_repository" in t)
        self.assertLess(first_absent, first_present, names)

    def test_bootstrap_script_uses_new_key(self):
        text = BOOTSTRAP.read_text()
        self.assertIn(NEW_PRIMARY, text)
        self.assertIn(f"signed-by={NEW_KEYRING}", text)


class SurvivesLokiOutageAtBoot(unittest.TestCase):
    def test_loki_sink_healthcheck_disabled(self):
        text = TEMPLATE.read_text()
        self.assertRegex(
            text, r"type: loki\n(?:\s+#.*\n)*\s+healthcheck:\n\s+enabled: false",
            "ExecStartPre=vector validate runs this healthcheck; Loki down at boot = exit 78",
        )

    def test_systemd_dropin_spaces_out_restarts(self):
        dropin = next(t for t in tasks() if "vector.service.d" in str(t.get("ansible.builtin.copy", "")))
        content = dropin["ansible.builtin.copy"]["content"]
        m = re.search(r"RestartSec=(\d+)", content)
        self.assertIsNotNone(m)
        # Package ships StartLimitBurst=5 in StartLimitInterval=10: five
        # restarts must not fit in ten seconds.
        self.assertGreater(int(m.group(1)) * 4, 10)

    def test_dropin_directory_created_first(self):
        """copy does not create parent dirs; vector.service.d exists on no host."""
        ts = tasks()
        copy_at = next(i for i, t in enumerate(ts) if "vector.service.d" in str(t.get("ansible.builtin.copy", "")))
        dirs = [i for i, t in enumerate(ts)
                if t.get("ansible.builtin.file", {}).get("path") == "/etc/systemd/system/vector.service.d"
                and t["ansible.builtin.file"].get("state") == "directory"]
        self.assertTrue(dirs, "no task creates /etc/systemd/system/vector.service.d")
        self.assertLess(min(dirs), copy_at)


if __name__ == "__main__":
    unittest.main()
