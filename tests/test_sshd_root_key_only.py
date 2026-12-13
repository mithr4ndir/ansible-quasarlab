"""Root must not log in to the hypervisors with a password.

On 2026-12-12 `sshd -T` on pve and pve2 reported `permitrootlogin yes` with
password authentication on. These tests run the real sshd parser over a config
laid out like theirs, with the drop-in the role installs.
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


def load(path: Path):
    return yaml.safe_load(path.read_text())


BLOCK = next(
    t for t in load(ROLE / "tasks" / "main.yml") if t["name"] == "Require a key for root SSH logins"
)
DROPIN = BLOCK["block"][0]["ansible.builtin.copy"]


def effective(dropin: str | None, main_tail: str) -> dict[str, str]:
    """What sshd -T reports for a Debian-style config plus an optional drop-in."""
    with tempfile.TemporaryDirectory() as d:
        root = Path(d)
        (root / "conf.d").mkdir()
        subprocess.run(["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-f", str(root / "key")], check=True)
        if dropin is not None:
            (root / "conf.d" / "10-root-key-only.conf").write_text(dropin)
        conf = root / "sshd_config"
        conf.write_text(f"Include {root}/conf.d/*.conf\nHostKey {root}/key\n{main_tail}")
        out = subprocess.run([SSHD, "-T", "-f", str(conf)], capture_output=True, text=True, check=True).stdout
    return dict(line.split(" ", 1) for line in out.splitlines() if " " in line)


@unittest.skipUnless(Path(SSHD).exists(), "sshd not installed")
class EffectiveConfig(unittest.TestCase):
    PVE = "PermitRootLogin yes\n"

    def test_dropin_overrides_the_proxmox_installer_setting(self):
        self.assertEqual(effective(None, self.PVE)["permitrootlogin"], "yes")
        self.assertIn(
            effective(DROPIN["content"], self.PVE)["permitrootlogin"],
            {"without-password", "prohibit-password"},
        )

    def test_nothing_but_root_login_changes(self):
        for tail in (self.PVE, self.PVE + "PasswordAuthentication no\n"):
            with self.subTest(tail=tail):
                before, after = effective(None, tail), effective(DROPIN["content"], tail)
                # The temporary host key path differs between the two runs.
                changed = {k for k in before if before[k] != after.get(k)} - {"hostkey"}
                self.assertEqual(changed, {"permitrootlogin"})


class RoleWiring(unittest.TestCase):
    def test_config_is_validated_before_reload(self):
        self.assertIn("sshd -t", DROPIN["validate"])
        names = [h["name"] for h in load(ROLE / "handlers" / "main.yml")]
        self.assertEqual(names, ["Validate sshd config", "Reload sshd"])
        self.assertEqual(BLOCK["block"][0]["notify"], names)

    def test_only_the_intended_hosts_opt_in(self):
        self.assertIs(load(ROLE / "defaults" / "main.yml")["sshd_root_key_only"], False)
        opted = {
            str(p.relative_to(REPO))
            for base in ("group_vars", "host_vars")
            for p in (REPO / base).rglob("*.yml")
            if "\nsshd_root_key_only: true" in p.read_text()
        }
        self.assertEqual(opted, {"group_vars/proxmox/vars.yml", "host_vars/musicbot/vars.yml"})

    def test_role_runs_in_both_playbooks(self):
        for name in ("proxmox.yml", "vm_baseline.yml"):
            with self.subTest(playbook=name):
                self.assertIn("common/sshd", load(REPO / "playbooks" / name)[0]["roles"])


if __name__ == "__main__":
    unittest.main()
