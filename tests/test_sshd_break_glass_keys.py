"""Root keeps a working SSH key on the Proxmox hosts when pmxcfs is down.

/root/.ssh/authorized_keys is a symlink into /etc/pve there, so it is unreadable
while pve-cluster is stopped. The role writes the operator keys to
authorized_keys2 on the local disk. These tests render the real task and run the
real copy module against a temporary directory, with no playbook and no host.
"""

from __future__ import annotations

import json
import os
import shutil
import stat
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

import yaml
from ansible.parsing.dataloader import DataLoader
from ansible.plugins.loader import init_plugin_loader
from ansible.template import Templar

# Outside the CLI, ansible.builtin.* lookups resolve only after this.
init_plugin_loader([])

REPO = Path(__file__).resolve().parents[1]
ROLE = REPO / "roles" / "common" / "sshd"
KEYS_FILE = REPO / "roles" / "common" / "vm_baseline" / "defaults" / "main.yml"


def load(path: Path):
    return yaml.safe_load(path.read_text())


TASKS = load(ROLE / "tasks" / "main.yml")
BLOCK = next(t for t in TASKS if t["name"] == "Keep a root SSH key that works without /etc/pve")
COPY = BLOCK["block"][0]["ansible.builtin.copy"]
VERIFY = BLOCK["block"][1]
KEYS = load(KEYS_FILE)["vm_baseline_authorized_keys"]


def templar(**variables) -> Templar:
    return Templar(loader=DataLoader(), variables=variables)


def rendered() -> str:
    return templar(role_path=str(ROLE)).template(COPY["content"])


def run_copy(dest: Path, content: str) -> dict:
    """Run the copy module with the task's own options, as the current user."""
    with tempfile.TemporaryDirectory() as d:
        src = Path(d) / "src"
        src.write_text(content)
        args = {k: v for k, v in COPY.items() if k not in {"content", "owner", "group", "validate"}}
        args |= {"src": str(src), "dest": str(dest), "_ansible_remote_tmp": d}
        if shutil.which("ssh-keygen"):
            args["validate"] = COPY["validate"].replace("/usr/bin/ssh-keygen", shutil.which("ssh-keygen"))
        out = subprocess.run(
            [sys.executable, "-m", "ansible.modules.copy"],
            input=json.dumps({"ANSIBLE_MODULE_ARGS": args}),
            capture_output=True,
            text=True,
            check=False,
        )
    return json.loads(out.stdout)


class Content(unittest.TestCase):
    def test_holds_exactly_the_repo_keys_one_per_line(self):
        lines = rendered().splitlines()
        self.assertGreater(len(KEYS), 0)
        self.assertEqual([line for line in lines if not line.startswith("#")], KEYS)

    def test_explains_itself_on_the_host(self):
        comment = " ".join(line for line in rendered().splitlines() if line.startswith("#"))
        for word in ("Break-glass", "pmxcfs", "Managed by Ansible"):
            self.assertIn(word, comment)


class FileOnDisk(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.ssh = Path(tmp.name) / ".ssh"
        self.ssh.mkdir()
        self.pve = Path(tmp.name) / "pve_authorized_keys"
        self.pve.write_text("cluster file, not ours\n")
        (self.ssh / "authorized_keys").symlink_to(self.pve)
        self.dest = self.ssh / "authorized_keys2"

    def assert_installed(self):
        self.assertFalse(self.dest.is_symlink())
        self.assertEqual(stat.S_IMODE(os.lstat(self.dest).st_mode), 0o600)
        self.assertEqual(self.dest.read_text(), rendered())
        self.assertTrue((self.ssh / "authorized_keys").is_symlink())
        self.assertEqual(self.pve.read_text(), "cluster file, not ours\n")

    def test_creates_a_real_0600_file_and_is_idempotent(self):
        self.assertIs(run_copy(self.dest, rendered()).get("changed"), True)
        self.assert_installed()
        self.assertIs(run_copy(self.dest, rendered()).get("changed"), False)

    def test_replaces_a_symlink_instead_of_writing_through_it(self):
        self.dest.symlink_to(self.pve)
        self.assertIs(run_copy(self.dest, rendered()).get("changed"), True)
        self.assert_installed()

    @unittest.skipUnless(shutil.which("ssh-keygen"), "ssh-keygen not installed")
    def test_a_file_without_a_key_is_refused(self):
        self.assertIs(run_copy(self.dest, "# no keys here\n").get("failed"), True)
        self.assertFalse(self.dest.exists())


class Wiring(unittest.TestCase):
    def test_destination_and_ownership(self):
        self.assertEqual(COPY["dest"], "/root/.ssh/authorized_keys2")
        self.assertEqual((COPY["owner"], COPY["group"], COPY["mode"]), ("root", "root", "0600"))

    def test_verify_fails_when_sshd_does_not_read_the_file(self):
        def fails(line: str) -> bool:
            result = {"rc": 0, "stdout_lines": ["port 22", line]}
            t = templar(sshd_break_glass_effective=result)
            return t.template("{{ " + VERIFY["failed_when"] + " }}")

        self.assertIs(fails("authorizedkeysfile .ssh/authorized_keys .ssh/authorized_keys2"), False)
        self.assertIs(fails("authorizedkeysfile .ssh/authorized_keys"), True)
        self.assertIs(fails("authorizedkeysfile /etc/ssh/keys/authorized_keys2"), True)

    def test_keys_land_before_root_login_is_restricted(self):
        names = [t["name"] for t in TASKS]
        self.assertLess(names.index(BLOCK["name"]), names.index("Require a key for root SSH logins"))

    def test_only_the_proxmox_group_opts_in(self):
        self.assertEqual(BLOCK["when"], "sshd_root_break_glass_keys | bool")
        self.assertIs(load(ROLE / "defaults" / "main.yml")["sshd_root_break_glass_keys"], False)
        opted = {
            str(p.relative_to(REPO))
            for base in ("group_vars", "host_vars")
            for p in (REPO / base).rglob("*.yml")
            if "\nsshd_root_break_glass_keys: true" in p.read_text()
        }
        self.assertEqual(opted, {"group_vars/proxmox/vars.yml"})


if __name__ == "__main__":
    unittest.main()
