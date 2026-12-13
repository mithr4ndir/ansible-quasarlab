"""The two containers on npm (CrowdSec and Nginx Proxy Manager) run pinned images.

Both ran `:latest` until 2026-12-13, so what ran depended on when the image was
last pulled, and Renovate had nothing to track. NPM's compose file was not in
the repo at all. These tests read the role as data: a pin that drifts back to a
bare tag, loses its digest or its Renovate comment, or a compose template that
stops matching the hand-written file it replaced, fails here.
"""

from __future__ import annotations

import re
import unittest
from pathlib import Path

import yaml
from jinja2 import Environment, StrictUndefined

REPO = Path(__file__).resolve().parents[1]
ROLE = REPO / "roles" / "crowdsec"
DEFAULTS_TEXT = (ROLE / "defaults" / "main.yml").read_text()
DEFAULTS = yaml.safe_load(DEFAULTS_TEXT)
TASKS = yaml.safe_load((ROLE / "tasks" / "main.yml").read_text())
V2 = "community.docker.docker_compose_v2"

# The "Container images in role defaults" customManagers regex from the Renovate
# config (ansible-quasarlab #287), with RE2's (?<name>) written as Python's
# (?P<name>). If renovate.json5 changes that pattern, change this one too.
RENOVATE_REGEX = re.compile(
    r'\n[a-z0-9_]+_image:\s*"(?P<depName>[^:"@\s]+):(?P<currentValue>[^@"\s]+)'
    r'(?:@(?P<currentDigest>sha256:[a-f0-9]{64}))?"'
)
PIN = re.compile(r"^(?P<repo>[a-z0-9./_-]+):(?P<tag>[A-Za-z0-9._-]+)@sha256:[a-f0-9]{64}$")

PINS = {
    "crowdsec_image": "crowdsecurity/crowdsec",
    "npm_image": "jc21/nginx-proxy-manager",
}

# /opt/npm/docker-compose.yml on npm as it was before the role took it over
# (written by hand 2025-02-21). The template must describe the same service.
HAND_WRITTEN_NPM_COMPOSE = """
version: "3"
services:
  npm:
    image: jc21/nginx-proxy-manager:latest
    container_name: npm
    restart: always
    ports:
      - "80:80"
      - "443:443"
      - "81:81"  # Web UI
    volumes:
      - ./data:/data
      - ./letsencrypt:/etc/letsencrypt
"""


def render(template: str, **extra) -> dict:
    env = Environment(undefined=StrictUndefined, keep_trailing_newline=True)
    variables = {**DEFAULTS, "ansible_managed": "Ansible managed", **extra}
    text = (ROLE / "templates" / template).read_text()
    return yaml.safe_load(env.from_string(text).render(**variables))


def task(name: str) -> dict:
    return next(t for t in TASKS if t["name"] == name)


def index(name: str) -> int:
    return next(i for i, t in enumerate(TASKS) if t["name"] == name)


class ImagesArePinned(unittest.TestCase):
    def test_each_image_is_tag_plus_digest_never_latest(self):
        for var, repo in PINS.items():
            with self.subTest(var=var):
                m = PIN.match(DEFAULTS[var])
                self.assertIsNotNone(m, DEFAULTS[var])
                self.assertEqual(m["repo"], repo)
                self.assertNotIn("latest", m["tag"])

    def test_crowdsec_pin_is_the_version_that_was_running(self):
        # v1.7.6's registry digest equals the image running on npm on 2026-12-13,
        # so this change does not upgrade CrowdSec. Renovate proposes upgrades.
        self.assertTrue(DEFAULTS["crowdsec_image"].startswith("crowdsecurity/crowdsec:v1.7.6@sha256:63b595fe"))

    def test_npm_pin_is_the_digest_that_was_running(self):
        # The 2.12.3 tag was re-pushed on 2025-03-12; the running build is from
        # 2025-02-06 and only reachable by digest.
        self.assertTrue(DEFAULTS["npm_image"].startswith("jc21/nginx-proxy-manager:2.12.3@sha256:02c15b64"))


class RenovateCanTrackThePins(unittest.TestCase):
    def test_every_pin_matches_the_renovate_regex_with_its_own_dep_name(self):
        found = {m["depName"]: m for m in RENOVATE_REGEX.finditer(DEFAULTS_TEXT)}
        for var, repo in PINS.items():
            with self.subTest(var=var):
                self.assertIn(repo, found)
                m = found[repo]
                self.assertIsNotNone(m["currentDigest"], "the digest must be inside the matched pin")
                self.assertIn(f'{var}: "{repo}:{m["currentValue"]}@{m["currentDigest"]}"', DEFAULTS_TEXT)

    def test_no_image_reference_in_the_role_bypasses_the_pins(self):
        for path in sorted(ROLE.rglob("*")):
            if path.is_file():
                with self.subTest(path=path.name):
                    lines = [l for l in path.read_text().splitlines() if not l.lstrip().startswith("#")]
                    self.assertNotRegex("\n".join(lines), r":latest\b")
                    for line in lines:
                        if re.match(r"\s*image:", line):
                            self.assertRegex(line, r"image: \{\{ (crowdsec|npm)_image \}\}$")


class NpmComposeMatchesTheHandWrittenFile(unittest.TestCase):
    def test_same_service_except_the_pinned_image(self):
        old = yaml.safe_load(HAND_WRITTEN_NPM_COMPOSE)["services"]["npm"]
        new = render("npm-docker-compose.yml.j2")["services"]["npm"]
        self.assertEqual(new.pop("image"), DEFAULTS["npm_image"])
        old.pop("image")
        self.assertEqual(new, old)

    def test_only_the_npm_service_and_no_obsolete_version_key(self):
        rendered = render("npm-docker-compose.yml.j2")
        self.assertEqual(set(rendered), {"services"})
        self.assertEqual(set(rendered["services"]), {"npm"})

    def test_crowdsec_compose_uses_the_pin(self):
        rendered = render("docker-compose.yml.j2")
        self.assertEqual(rendered["services"]["crowdsec"]["image"], DEFAULTS["crowdsec_image"])


class NpmIsAdoptedNotDuplicated(unittest.TestCase):
    def test_project_name_is_what_compose_v1_derived_from_the_directory(self):
        # v1 named the project after /opt/npm; the running container, and the
        # npm_default network CrowdSec joins, carry com.docker.compose.project=npm.
        self.assertEqual(DEFAULTS["npm_compose_project"], Path(DEFAULTS["npm_dir"]).name)
        self.assertEqual(DEFAULTS["npm_docker_network"], DEFAULTS["npm_compose_project"] + "_default")

    def test_start_task_uses_v2_on_the_templated_project_and_never_pulls_newer(self):
        args = task("Start NPM container")[V2]
        self.assertEqual(args["project_src"], "{{ npm_dir }}")
        self.assertEqual(args["project_name"], "{{ npm_compose_project }}")
        self.assertEqual(args["state"], "present")
        self.assertEqual(args["pull"], "missing")

    def test_template_lands_in_the_project_directory(self):
        self.assertEqual(task("Template the NPM docker-compose file")["ansible.builtin.template"]["dest"],
                         "{{ npm_dir }}/docker-compose.yml")

    def test_order_template_then_npm_then_crowdsec(self):
        # CrowdSec joins NPM's network as external, so NPM comes up first, and
        # the compose plugin must be proven before either v2 task.
        self.assertLess(index("Prove `docker compose` works before relying on it"), index("Template the NPM docker-compose file"))
        self.assertLess(index("Template the NPM docker-compose file"), index("Start NPM container"))
        self.assertLess(index("Start NPM container"), index("Start CrowdSec container"))

    def test_npm_log_dir_still_resolves_to_the_same_path(self):
        rendered = render("docker-compose.yml.j2")
        self.assertIn("/opt/npm/data/logs:/var/log/npm:ro", rendered["services"]["crowdsec"]["volumes"])


if __name__ == "__main__":
    unittest.main()
