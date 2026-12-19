"""SSH password logins are off on every host the sshd role manages.

On 2026-12-19 `sshd -T` reported `passwordauthentication yes` on pve, pve2 and
musicbot. Everywhere else it was off only because the Ubuntu cloud image ships
60-cloudimg-settings.conf. These tests run the real sshd parser over configs
laid out like those hosts, with the drop-in the role installs.
"""

from __future__ import annotations

import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

import yaml

REPO = Path(__file__).resolve().parents[1]
ROLE = REPO / "roles" / "common" / "sshd"
SSHD = shutil.which("sshd") or "/usr/sbin/sshd"
DEST = "/etc/ssh/sshd_config.d/10-quasarlab-no-password.conf"


def load(path: Path):
    return yaml.safe_load(path.read_text())


TASKS = load(ROLE / "tasks" / "main.yml")
BLOCK = next(t for t in TASKS if t["name"] == "Turn off SSH password logins")
STEPS = {t["name"]: t for t in BLOCK["block"]}
COPY_TASK = STEPS["Install the no-password drop-in"]
DROPIN = COPY_TASK["ansible.builtin.copy"]


def effective(files: dict[str, str], main_tail: str) -> dict[str, str]:
    """sshd -T for a Debian-style main config that includes the given drop-ins."""
    with tempfile.TemporaryDirectory() as d:
        root = Path(d)
        (root / "conf.d").mkdir()
        subprocess.run(["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-f", str(root / "key")], check=True)
        for name, text in files.items():
            (root / "conf.d" / name).write_text(text)
        conf = root / "sshd_config"
        conf.write_text(f"Include {root}/conf.d/*.conf\nHostKey {root}/key\n{main_tail}")
        out = subprocess.run([SSHD, "-T", "-f", str(conf)], capture_output=True, text=True, check=True).stdout
    return dict(line.split(" ", 1) for line in out.splitlines() if " " in line)


NAME = Path(DEST).name
PVE_MAIN = "PermitRootLogin yes\nPasswordAuthentication yes\nKbdInteractiveAuthentication yes\n"
CLOUDIMG = {"60-cloudimg-settings.conf": "PasswordAuthentication yes\n"}


@unittest.skipUnless(Path(SSHD).exists(), "sshd not installed")
class EffectiveConfig(unittest.TestCase):
    def test_off_over_a_main_file_that_allows_passwords(self):
        before = effective({}, PVE_MAIN)
        self.assertEqual(before["passwordauthentication"], "yes")
        after = effective({NAME: DROPIN["content"]}, PVE_MAIN)
        self.assertEqual(after["passwordauthentication"], "no")
        self.assertEqual(after["kbdinteractiveauthentication"], "no")

    def test_off_even_if_a_later_drop_in_allows_passwords(self):
        after = effective({NAME: DROPIN["content"], **CLOUDIMG}, "")
        self.assertEqual(after["passwordauthentication"], "no")

    def test_only_password_settings_change(self):
        for tail in (PVE_MAIN, ""):
            with self.subTest(tail=tail):
                before, after = effective({}, tail), effective({NAME: DROPIN["content"]}, tail)
                changed = {k for k in before if before[k] != after.get(k)} - {"hostkey"}
                self.assertLessEqual(changed, {"passwordauthentication", "kbdinteractiveauthentication"})
                self.assertNotIn("permitrootlogin", changed)


class RoleWiring(unittest.TestCase):
    def test_drop_in_sorts_before_the_cloud_image_file(self):
        self.assertEqual(DROPIN["dest"], DEST)
        self.assertLess(NAME, "60-cloudimg-settings.conf")

    def test_validated_before_reload(self):
        self.assertIn("sshd -t", DROPIN["validate"])
        names = [h["name"] for h in load(ROLE / "handlers" / "main.yml")]
        self.assertEqual(COPY_TASK["notify"], names)
        order = [t["name"] for t in BLOCK["block"]]
        self.assertLess(order.index("Install the no-password drop-in"), order.index("Verify password logins are off"))

    def test_lockout_guard_runs_before_the_drop_in(self):
        order = [t["name"] for t in BLOCK["block"]]
        self.assertLess(order.index("Refuse to lock out the connecting user"), order.index("Install the no-password drop-in"))
        stat = STEPS["Find the connecting user's authorized keys"]
        self.assertIs(stat["ansible.builtin.stat"]["follow"], True)
        self.assertEqual(stat["loop"], ["authorized_keys", "authorized_keys2"])

    def test_on_by_default_and_nobody_opts_out(self):
        self.assertIs(load(ROLE / "defaults" / "main.yml")["sshd_password_auth_disabled"], True)
        opted_out = [
            str(p.relative_to(REPO))
            for base in ("group_vars", "host_vars")
            for p in (REPO / base).rglob("*.yml")
            if "sshd_password_auth_disabled" in p.read_text()
        ]
        self.assertEqual(opted_out, [])

    def test_role_covers_vms_and_hypervisors_not_the_nas(self):
        baseline = load(REPO / "playbooks" / "vm_baseline.yml")[0]
        self.assertIn("common/sshd", baseline["roles"])
        self.assertEqual(baseline["hosts"], "linux:!proxmox:!nas")
        pve = load(REPO / "playbooks" / "proxmox.yml")[0]
        self.assertIn("common/sshd", pve["roles"])
        self.assertEqual(pve["hosts"], "proxmox")


if __name__ == "__main__":
    unittest.main()
