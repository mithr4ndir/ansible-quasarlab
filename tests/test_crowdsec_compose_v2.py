"""CrowdSec must be managed with compose v2, never docker-compose 1.29.2.

On 2026-12-13 the 03:01 UTC security run changed the CrowdSec compose file and
community.docker.docker_compose (v1) tried to recreate the container. Docker 29
no longer returns ContainerConfig for an image, so v1 renamed and stopped the
running container, then failed with "Error starting project 'ContainerConfig'".
CrowdSec stayed down and the play aborted before the NPM log shipping tasks.

These tests read the role as data and run its version check through Jinja, the
same engine Ansible uses, so a v1 module, a wrong project name or a check that
accepts compose v1 fails here.
"""

from __future__ import annotations

import unittest
from pathlib import Path

import yaml
from ansible.plugins.test.core import TestModule as AnsibleCoreTests
from jinja2 import Environment

REPO = Path(__file__).resolve().parents[1]
ROLE = REPO / "roles" / "crowdsec"
TASKS = yaml.safe_load((ROLE / "tasks" / "main.yml").read_text())
HANDLERS = yaml.safe_load((ROLE / "handlers" / "main.yml").read_text())
DEFAULTS = yaml.safe_load((ROLE / "defaults" / "main.yml").read_text())

V1 = {"community.docker.docker_compose", "docker_compose", "community.general.docker_compose"}
V2 = "community.docker.docker_compose_v2"


def render_bool(expr: str, **variables) -> bool:
    """Evaluate a when-style expression with Ansible's own core tests (match)."""
    env = Environment()
    env.tests.update(AnsibleCoreTests().tests())
    out = env.from_string("{{ (" + expr + ") | string }}").render(**variables)
    return {"True": True, "False": False}[out]


def task(name: str) -> dict:
    return next(t for t in TASKS if t["name"] == name)


def index(name: str) -> int:
    return next(i for i, t in enumerate(TASKS) if t["name"] == name)


def yaml_files():
    for top in ("roles", "playbooks"):
        for path in sorted((REPO / top).rglob("*.y*ml")):
            if path.suffix in {".yml", ".yaml"}:
                yield path


def walk_tasks(node):
    if isinstance(node, list):
        for item in node:
            yield from walk_tasks(item)
    elif isinstance(node, dict):
        yield node
        for value in node.values():
            if isinstance(value, (list, dict)):
                yield from walk_tasks(value)


class NoComposeV1Anywhere(unittest.TestCase):
    def test_no_task_or_handler_in_the_repo_uses_the_v1_module(self):
        offenders = []
        for path in yaml_files():
            try:
                data = yaml.safe_load(path.read_text())
            except yaml.YAMLError:
                continue  # templated YAML; not task files
            for node in walk_tasks(data):
                hit = V1.intersection(node)
                if hit:
                    offenders.append(f"{path.relative_to(REPO)}: {sorted(hit)[0]}")
        self.assertEqual(offenders, [])


class CrowdSecComposeV2(unittest.TestCase):
    def test_start_task_uses_v2_with_the_v1_project_name(self):
        args = task("Start CrowdSec container")[V2]
        self.assertEqual(args["project_src"], "{{ crowdsec_config_dir }}")
        self.assertEqual(args["project_name"], "{{ crowdsec_compose_project }}")
        self.assertEqual(args["state"], "present")
        # Compose v1 named the project after the last path component. Anything
        # else and v2 starts a second CrowdSec next to the old container, and
        # both try to bind 127.0.0.1:8080.
        self.assertEqual(
            DEFAULTS["crowdsec_compose_project"],
            Path(DEFAULTS["crowdsec_config_dir"]).name,
        )

    def test_start_task_does_not_pull_latest_on_every_run(self):
        # v2 defaults to pull: policy; the image tag is :latest, so be explicit
        # that a run never upgrades CrowdSec behind the operator's back.
        self.assertEqual(task("Start CrowdSec container")[V2]["pull"], "missing")

    def test_restart_handler_uses_v2_and_the_same_project(self):
        handler = next(h for h in HANDLERS if h["name"] == "Restart crowdsec container")
        args = handler[V2]
        self.assertEqual(args["state"], "restarted")
        self.assertEqual(args["project_name"], "{{ crowdsec_compose_project }}")
        self.assertEqual(args["project_src"], "{{ crowdsec_config_dir }}")

    def test_plugin_installed_and_checked_before_first_use(self):
        start = index("Start CrowdSec container")
        self.assertLess(index("Install the docker compose plugin"), start)
        self.assertLess(index("Prove `docker compose` works before relying on it"), start)
        self.assertEqual(
            task("Install the docker compose plugin")["ansible.builtin.apt"]["name"],
            "{{ crowdsec_compose_package }}",
        )
        self.assertEqual(DEFAULTS["crowdsec_compose_package"], "docker-compose-v2")


class Idempotence(unittest.TestCase):
    """changed_when must ignore the status-only actions v2 reports on a no-op."""

    def changed(self, actions):
        expr = task("Start CrowdSec container")["changed_when"]
        return render_bool(expr, crowdsec_compose={"actions": actions})

    def test_running_container_is_not_a_change(self):
        self.assertFalse(self.changed([]))
        self.assertFalse(self.changed([{"what": "container", "id": "crowdsec", "status": "Running"}]))
        self.assertFalse(self.changed([{"what": "container", "id": "crowdsec", "status": "Waiting"}]))

    def test_recreate_is_a_change(self):
        self.assertTrue(self.changed([{"what": "container", "id": "crowdsec", "status": "Recreated"}]))
        self.assertTrue(self.changed([
            {"what": "container", "id": "crowdsec", "status": "Running"},
            {"what": "container", "id": "crowdsec", "status": "Started"},
        ]))


class VersionCheck(unittest.TestCase):
    """The check has to reject compose v1 and v2 older than 2.18."""

    def fails(self, rc, stdout):
        expr = task("Prove `docker compose` works before relying on it")["failed_when"]
        return render_bool(expr, crowdsec_compose_version={"rc": rc, "stdout": stdout})

    def test_accepts_supported_versions(self):
        # 2.40.3 is what noble-updates ships for npm on 2026-12-13.
        for out in ("2.40.3+ds1-0ubuntu1~24.04.1", "2.18.0", "2.19.1", "v2.24.6", "5.0.1", "10.0.0\n"):
            with self.subTest(out=out):
                self.assertFalse(self.fails(0, out))

    def test_rejects_v1_old_v2_and_a_missing_plugin(self):
        for rc, out in ((0, "1.29.2"), (0, "2.17.3"), (0, "2.9.0"), (0, "2.1.0"), (0, ""),
                        (1, "docker: unknown command: docker compose")):
            with self.subTest(rc=rc, out=out):
                self.assertTrue(self.fails(rc, out))


if __name__ == "__main__":
    unittest.main()
