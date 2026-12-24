"""Tests for the pinned, held kubectl install in tasks/main.yml.

Run from the repo root:
    python3 -m unittest discover roles/common/apps/kubectl/tests

Nothing here runs Ansible or apt. The held-package guard is a shell script, so
it is extracted from the task file verbatim and run against a fake apt-get
that replays simulation output. fixtures/apt_simulate_command_center1.txt is
the real `apt-get --simulate install kubectl=1.33.11-1.1
--allow-change-held-packages` output from command-center1 on 2026-09-13, with
kubectl held at 1.33.3-1.1 (the non-root "NOTE: This is only a simulation"
banner removed, since the task runs it as root).
"""

from __future__ import annotations

import re
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

import yaml


ROLE = Path(__file__).resolve().parent.parent
REPO = ROLE.parents[3]
TASKS = ROLE / "tasks" / "main.yml"
GROUP_VARS = REPO / "group_vars" / "all" / "main.yml"
SIMULATION = Path(__file__).resolve().parent / "fixtures" / "apt_simulate_command_center1.txt"


def load_tasks() -> list[dict]:
    return yaml.safe_load(TASKS.read_text())


def walk(tasks: list[dict]):
    for task in tasks:
        yield task
        for key in ("block", "rescue", "always"):
            yield from walk(task.get(key, []))


class PinnedVersionTests(unittest.TestCase):
    def test_kube_version_matches_the_cluster_exactly(self) -> None:
        kube_version = yaml.safe_load(GROUP_VARS.read_text())["kube_version"]
        # 1.37.4 is merged with the 1.36.8 to 1.37.4 upgrade
        # (docs/upgrades/k8s-1.37.md), not before: kube_pkg would otherwise
        # put a 1.37 kubelet next to a 1.36 API server. kubectl supports one
        # minor of skew; 1.33.11 against 1.35.12 was two.
        self.assertEqual(kube_version, "1.37.4-1.1")
        self.assertRegex(kube_version, r"^\d+\.\d+\.\d+-\d+\.\d+$")

    def test_both_roles_take_the_apt_channel_from_kube_version(self) -> None:
        # kube_pkg and this role write the same repo file. A hardcoded channel
        # in either one fights the other and installs from the wrong minor.
        kube_pkg = REPO / "roles" / "k8s" / "kube_pkg" / "tasks" / "main.yml"
        for path in (TASKS, kube_pkg):
            text = path.read_text()
            with self.subTest(path=path.name if path == TASKS else "kube_pkg"):
                self.assertNotRegex(text, r"stable:/v\d+\.\d+/")
                self.assertEqual(len(re.findall(r"stable:/v\{\{ \w+_short_version \}\}/deb/", text)), 2)
                self.assertIn("kube_version.split('.')[0] }}.{{ kube_version.split('.')[1]", text)

    def test_cmd_center_can_run_the_role_alone(self) -> None:
        # Without a tag, applying a pin change means running all of
        # cmd_center.yml, Calico and Argo CD included.
        plays = yaml.safe_load((REPO / "playbooks" / "cmd_center.yml").read_text())
        entries = [r for p in plays for r in (p.get("roles") or [])
                   if r == "common/apps/kubectl"
                   or (isinstance(r, dict) and r.get("role") == "common/apps/kubectl")]
        self.assertEqual(len(entries), 1)
        self.assertIsInstance(entries[0], dict)
        self.assertIn("kubectl", entries[0].get("tags", []))

    def test_no_unpinned_state_anywhere_in_the_role(self) -> None:
        for task in walk(load_tasks()):
            apt = task.get("ansible.builtin.apt")
            if apt and "name" in apt:
                self.assertNotEqual(apt.get("state"), "latest", task["name"])
                for name in apt["name"]:
                    self.assertIn("={{ kube_version }}", name, task["name"])


class HoldHandlingTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.tasks = load_tasks()
        cls.guard_index, cls.guard = next(
            (i, t) for i, t in enumerate(cls.tasks) if "ansible.builtin.shell" in t
            and "apt-get --simulate" in t["ansible.builtin.shell"])
        cls.block_index, cls.block = next(
            (i, t) for i, t in enumerate(cls.tasks) if "block" in t)

    def test_install_allows_changing_the_hold_for_kubectl_only(self) -> None:
        installs = [t for t in walk(self.tasks)
                    if "name" in t.get("ansible.builtin.apt", {})]
        self.assertEqual(len(installs), 1)
        apt = installs[0]["ansible.builtin.apt"]
        self.assertEqual(apt["name"], ["kubectl={{ kube_version }}"])
        self.assertEqual(apt["state"], "present")
        self.assertIs(apt["allow_change_held_packages"], True)
        self.assertIn(installs[0], self.block["block"])

    def test_hold_is_reinstated_in_always(self) -> None:
        holds = [t["ansible.builtin.dpkg_selections"] for t in self.block.get("always", [])
                 if "ansible.builtin.dpkg_selections" in t]
        self.assertEqual(holds, [{"name": "kubectl", "selection": "hold"}])
        self.assertIs(self.block.get("become"), True)

    def test_kubeadm_and_kubelet_are_never_touched(self) -> None:
        text = TASKS.read_text()
        code = "\n".join(ln for ln in text.splitlines() if not ln.lstrip().startswith("#"))
        self.assertNotRegex(code, r"kubeadm|kubelet")
        for task in walk(self.tasks):
            sel = task.get("ansible.builtin.dpkg_selections")
            if sel:
                self.assertEqual(sel["selection"], "hold")

    def test_guard_runs_before_install_and_under_check_mode(self) -> None:
        self.assertLess(self.guard_index, self.block_index)
        self.assertIs(self.guard.get("check_mode"), False)
        self.assertIs(self.guard.get("changed_when"), False)
        self.assertEqual(self.guard["args"]["executable"], "/bin/bash")
        self.assertEqual(self.guard["environment"], {"KUBE_VERSION": "{{ kube_version }}"})


class GuardScriptTests(unittest.TestCase):
    """Runs the guard's exact shell text against a fake apt-get."""

    @classmethod
    def setUpClass(cls) -> None:
        guard = next(t for t in load_tasks() if "ansible.builtin.shell" in t
                     and "apt-get --simulate" in t["ansible.builtin.shell"])
        cls.script = guard["ansible.builtin.shell"]
        cls.real_output = SIMULATION.read_text()

    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="kubectl-guard-test-"))
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.bin = self.tmp / "bin"
        self.bin.mkdir()
        for tool in ("awk", "bash", "cat"):
            found = shutil.which(tool)
            if found is None:
                self.skipTest(f"{tool} not installed")
            (self.bin / tool).symlink_to(found)
        self.argv_file = self.tmp / "apt-argv"

    def run_guard(self, apt_output: str, apt_rc: int = 0) -> subprocess.CompletedProcess:
        (self.tmp / "apt-output").write_text(apt_output)
        fake = self.bin / "apt-get"
        fake.write_text(
            "#!/bin/bash\n"
            f'printf "%s\\n" "$@" > "{self.argv_file}"\n'
            f'cat "{self.tmp / "apt-output"}"\n'
            f"exit {apt_rc}\n"
        )
        fake.chmod(0o755)
        return subprocess.run(
            [str(self.bin / "bash"), "-c", self.script],
            env={"PATH": str(self.bin), "KUBE_VERSION": "1.33.11-1.1"},
            capture_output=True, text=True, timeout=30, check=False,
        )

    def test_real_command_center1_simulation_passes(self) -> None:
        self.assertIn("Inst kubectl [1.33.3-1.1] (1.33.11-1.1", self.real_output)
        proc = self.run_guard(self.real_output)
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertEqual(self.argv_file.read_text().splitlines(),
                         ["--simulate", "install", "kubectl=1.33.11-1.1",
                          "--allow-change-held-packages"])

    def test_already_at_target_passes(self) -> None:
        output = ("kubectl is already the newest version (1.33.11-1.1).\n"
                  "0 upgraded, 0 newly installed, 0 to remove and 0 not upgraded.\n")
        self.assertEqual(self.run_guard(output).returncode, 0)

    def test_arch_qualified_kubectl_passes(self) -> None:
        output = "Inst kubectl:amd64 [1.33.3-1.1] (1.33.11-1.1 pkgs.k8s.io [amd64])\n"
        self.assertEqual(self.run_guard(output).returncode, 0)

    def test_refuses_when_another_held_package_would_change(self) -> None:
        for extra in ("Inst kubeadm [1.33.3-1.1] (1.33.11-1.1 pkgs.k8s.io [amd64])",
                      "Remv kubelet [1.33.3-1.1]",
                      "Purg cri-tools [1.33.0-1.1]",
                      "Inst kubectl-convert (1.33.11-1.1 pkgs.k8s.io [amd64])"):
            with self.subTest(extra=extra):
                proc = self.run_guard(self.real_output + extra + "\n")
                self.assertNotEqual(proc.returncode, 0)
                self.assertIn(f"would change: {extra}", proc.stdout)

    def test_apt_failure_fails_the_guard(self) -> None:
        output = "E: Version '1.33.11-1.1' for 'kubectl' was not found\n"
        proc = self.run_guard(output, apt_rc=100)
        self.assertEqual(proc.returncode, 100)


if __name__ == "__main__":
    unittest.main()


KUBE_PKG = REPO / "roles" / "k8s" / "kube_pkg" / "tasks" / "main.yml"


def render(expr: str, variables: dict):
    from ansible.parsing.dataloader import DataLoader
    from ansible.template import Templar

    return Templar(loader=DataLoader(), variables=variables).template(expr)


class SingleChannelTests(unittest.TestCase):
    """kubernetes.list holds exactly one channel.

    ansible.builtin.apt_repository adds a line per channel and never removes
    the old one: the 1.33 to 1.35 pin on 2026-12-14 left both v1.33 and v1.35
    in /etc/apt/sources.list.d/kubernetes.list on command-center1.
    """

    def repo_task(self, path: Path, var: str) -> dict:
        tasks = yaml.safe_load(path.read_text())
        self.assertFalse([t for t in walk(tasks) if "ansible.builtin.apt_repository" in t])
        writes = [t for t in walk(tasks) if t.get("ansible.builtin.copy", {}).get("dest")
                  == "/etc/apt/sources.list.d/kubernetes.list"]
        self.assertEqual(len(writes), 1)
        self.assertEqual(writes[0]["register"], "repo_added")
        refresh = [t for t in walk(tasks) if t.get("ansible.builtin.apt", {}).get("update_cache")]
        self.assertEqual(len(refresh), 1)
        self.assertEqual(refresh[0]["when"], "repo_added is changed")
        return writes[0]["ansible.builtin.copy"]

    def test_both_roles_write_the_whole_file_with_one_channel(self) -> None:
        for path, var in ((TASKS, "kubectl_short_version"), (KUBE_PKG, "kube_pkg_short_version")):
            with self.subTest(path=str(path.relative_to(REPO))):
                copy = self.repo_task(path, var)
                content = render(copy["content"], {var: "1.35"})
                self.assertEqual(content.splitlines(), [
                    "deb [signed-by=/etc/apt/keyrings/kubernetes-apt-keyring.gpg] "
                    "https://pkgs.k8s.io/core:/stable:/v1.35/deb/ /"
                ])
                self.assertEqual(copy["mode"], "0644")

    def test_both_roles_write_identical_content(self) -> None:
        a = render(self.repo_task(TASKS, "kubectl_short_version")["content"],
                   {"kubectl_short_version": "1.35"})
        b = render(self.repo_task(KUBE_PKG, "kube_pkg_short_version")["content"],
                   {"kube_pkg_short_version": "1.35"})
        self.assertEqual(a, b)


class CheckModeChannelChangeTests(unittest.TestCase):
    """Under --check a channel change is reported, not applied, so apt cannot
    see the new version: the guard failed with "Version 1.35.12-1.1 for kubectl
    was not found" on 2026-12-14. The guard and the install skip only then."""

    @classmethod
    def setUpClass(cls) -> None:
        tasks = load_tasks()
        cls.guard = next(t for t in tasks if "apt-get --simulate" in t.get("ansible.builtin.shell", ""))
        cls.note = next(t for t in tasks if "ansible.builtin.debug" in t)
        block = next(t for t in tasks if "block" in t)
        cls.install = next(t for t in block["block"] if "name" in t.get("ansible.builtin.apt", {}))

    def runs(self, task: dict, check: bool, changed: bool) -> bool:
        variables = {"ansible_check_mode": check, "repo_added": {"changed": changed}}
        return render("{{ %s }}" % task["when"], variables) is True

    def test_guard_and_install_skip_only_in_check_mode_with_a_channel_change(self) -> None:
        for task in (self.guard, self.install):
            with self.subTest(task=task["name"]):
                self.assertFalse(self.runs(task, check=True, changed=True))
                self.assertTrue(self.runs(task, check=True, changed=False))
                self.assertTrue(self.runs(task, check=False, changed=True))
                self.assertTrue(self.runs(task, check=False, changed=False))

    def test_note_shows_only_when_they_skip(self) -> None:
        self.assertTrue(self.runs(self.note, check=True, changed=True))
        for check, changed in ((True, False), (False, True), (False, False)):
            self.assertFalse(self.runs(self.note, check=check, changed=changed))

    def test_hold_still_runs_in_every_case(self) -> None:
        block = next(t for t in load_tasks() if "block" in t)
        self.assertNotIn("when", block)
        for task in block["always"]:
            self.assertNotIn("when", task)
