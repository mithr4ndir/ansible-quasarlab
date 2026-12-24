"""authentik: two factor login cannot be skipped, and upgrades cannot lose data.

The login itself was rehearsed on 2026-12-24 with authentik 2026.11.1 and Grafana
12.4.1 on a copy of the database: password only stops at the second factor, an
account outside the groups is denied, a recovery link does not reach Grafana, and
an address is refused after five failures. These tests pin what that rests on.
"""

from __future__ import annotations

import os
import stat
import subprocess
import tempfile
import unittest
from pathlib import Path

import jinja2
import yaml

REPO = Path(__file__).resolve().parents[1]
ROLE = REPO / "roles" / "authentik"


class Tagged(yaml.SafeLoader):
    """Keeps authentik's !Find, !KeyOf and !Env as (tag, value)."""


def _tag(loader, suffix, node):
    kinds = {yaml.ScalarNode: loader.construct_scalar, yaml.SequenceNode: loader.construct_sequence}
    return (suffix, kinds[type(node)](node))


Tagged.add_multi_constructor("!", _tag)
ENTRIES = yaml.load((ROLE / "templates/quasarlab-sso.yaml.j2").read_text(), Tagged)["entries"]
DEFAULTS = yaml.safe_load((ROLE / "defaults/main.yml").read_text())
TASKS = yaml.safe_load((ROLE / "tasks/main.yml").read_text())
COMPOSE = yaml.safe_load(
    jinja2.Environment(trim_blocks=True, undefined=jinja2.StrictUndefined)
    .from_string((ROLE / "templates/docker-compose.yml.j2").read_text())
    .render(**DEFAULTS)
)


def of(model: str) -> list[dict]:
    return [e for e in ENTRIES if e["model"].endswith(model)]


def index(name: str) -> int:
    return [t["name"] for t in TASKS].index(name)


class Blueprint(unittest.TestCase):
    def test_second_factor_is_forced_on_the_default_flow(self):
        (stage,) = of("authenticatorvalidatestage")
        self.assertEqual(stage["identifiers"]["name"], "default-authentication-mfa-validation")
        self.assertEqual(stage["attrs"]["not_configured_action"], "configure")
        self.assertEqual(len(stage["attrs"]["configuration_stages"]), 2)
        # Codes by mail or SMS fall with the mailbox or phone number.
        self.assertEqual(set(stage["attrs"]["device_classes"]), {"static", "totp", "webauthn"})

    def test_failed_logins_hit_a_deny_stage_never_the_password_stage(self):
        """A failing policy on a stage SKIPS it, so on the password stage it would let people in."""
        (binding,) = of("flowstagebinding")
        self.assertEqual(binding["identifiers"]["stage"], ("KeyOf", "deny-bad-reputation"))
        self.assertLess(binding["identifiers"]["order"], 10)
        self.assertIs(binding["attrs"]["evaluate_on_plan"], False)
        self.assertIs(binding["attrs"]["re_evaluate_policies"], True)
        (policy,) = of("reputationpolicy")
        self.assertIs(policy["attrs"]["check_username"], False)
        self.assertGreaterEqual(policy["attrs"]["threshold"], -5)

    def test_grafana_is_open_to_its_two_groups_only(self):
        bound = [e["identifiers"]["group"] for e in of("policybinding")
                 if e["identifiers"]["target"] == ("KeyOf", "grafana-app")]
        self.assertEqual(bound, [("KeyOf", "grafana-admins"), ("KeyOf", "grafana-viewers")])

    def test_grafana_client(self):
        (provider,) = of("oauth2provider")
        attrs = provider["attrs"]
        self.assertEqual(attrs["client_type"], "confidential")
        self.assertEqual(attrs["client_secret"], ("Env", "GRAFANA_OIDC_CLIENT_SECRET"))
        self.assertEqual(attrs["redirect_uris"],
                         [{"matching_mode": "strict", "url": "https://graphy.herro.me/login/generic_oauth"}])

    def test_groups_do_not_grant_authentik_admin(self):
        for group in of("core.group"):
            self.assertIs(group["attrs"]["is_superuser"], False)

    def test_later_changes_to_the_account_are_kept(self):
        for user in of("core.user"):
            self.assertEqual(user["state"], "created")


class Containers(unittest.TestCase):
    def test_no_docker_socket_and_not_root(self):
        for name, service in COMPOSE["services"].items():
            with self.subTest(name):
                self.assertNotIn("user", service)
                self.assertFalse([v for v in service.get("volumes", []) if "docker.sock" in v])

    def test_only_npm_may_name_the_client(self):
        for name in ("server", "worker"):
            self.assertEqual(COMPOSE["services"][name]["environment"]["AUTHENTIK_LISTEN__TRUSTED_PROXY_CIDRS"],
                             "127.0.0.0/8,192.168.1.150/32")

    def test_image_is_pinned_by_digest(self):
        self.assertRegex(DEFAULTS["authentik_image"], r":\d+\.\d+\.\d+@sha256:[0-9a-f]{64}$")


class Upgrades(unittest.TestCase):
    BLOCK = "Protect the database from an image change"

    def test_guard_and_dump_come_before_any_file_or_container_changes(self):
        for later in ("Template Authentik environment file", "Template Authentik docker-compose",
                      "Start Authentik stack"):
            self.assertLess(index(self.BLOCK), index(later))
        names = [t["name"] for t in TASKS[index(self.BLOCK)]["block"]]
        self.assertEqual(names, ["Refuse to change the release series unattended", "Dump the Authentik database"])
        self.assertIs(DEFAULTS["authentik_allow_series_change"], False)

    def test_series_guard(self):
        """Runs the real condition. A first version compared two equal wrong values and never refused."""
        env = jinja2.Environment(undefined=jinja2.StrictUndefined)
        env.filters["bool"] = lambda v: str(v).lower() in ("true", "yes", "1")
        (condition,) = TASKS[index(self.BLOCK)]["block"][0]["ansible.builtin.assert"]["that"]
        repo = "ghcr.io/goauthentik/server:"

        def allowed(running, target, switch=False):
            return bool(env.compile_expression(condition)(
                authentik_running_image={"stdout": repo + running}, authentik_image=repo + target,
                authentik_allow_series_change=switch))

        self.assertFalse(allowed("2025.10", "2026.11.1"))
        self.assertFalse(allowed("2026.1.0", "2026.11.1@sha256:00"))
        self.assertFalse(allowed("2025.10", "2026.11.1", "false"))
        self.assertTrue(allowed("2025.10", "2025.12.6", "true"))
        self.assertTrue(allowed("2026.11.1@sha256:aa", "2026.11.2@sha256:bb"))


class Breakglass(unittest.TestCase):
    """Runs the script with a fake docker that records its arguments."""

    def run_script(self, *args: str, docker: str = "exit 0"):
        with tempfile.TemporaryDirectory() as tmp:
            fake = Path(tmp, "docker")
            fake.write_text(f'#!/bin/bash\nprintf "%s\\n" "$@" >> {tmp}/calls\n{docker}\n')
            fake.chmod(fake.stat().st_mode | stat.S_IXUSR)
            logger = Path(tmp, "logger")
            logger.write_text(f'#!/bin/bash\necho "$@" >> {tmp}/log\n')
            logger.chmod(0o755)
            res = subprocess.run(["bash", str(ROLE / "files/authentik-breakglass"), *args], capture_output=True,
                                 text=True, timeout=20, env={**os.environ, "PATH": f"{tmp}:{os.environ['PATH']}"})
            read = lambda n: Path(tmp, n).read_text() if Path(tmp, n).exists() else ""
            return res, read("calls"), read("log")

    def test_link_is_printed_but_not_logged(self):
        res, _, log = self.run_script("link", docker="echo /recovery/use-token/SECRETTOKEN/")
        self.assertEqual(res.stdout.strip(), "http://192.168.1.50:9000/recovery/use-token/SECRETTOKEN/")
        self.assertIn("action=link user=akadmin", log)
        self.assertNotIn("SECRETTOKEN", log)

    def test_unknown_user_is_an_error(self):
        res, _, _ = self.run_script("link", "nobody", docker="exit 1")
        self.assertEqual(res.returncode, 1)
        self.assertEqual(res.stdout, "")

    def test_bad_input_never_reaches_docker(self):
        for args in ((), ("nonsense",), ("link", "a'b"), ("link", "$(id)"), ("reset-2fa",), ("reset-2fa", "a b")):
            with self.subTest(args):
                res, calls, _ = self.run_script(*args)
                self.assertEqual((res.returncode, calls), (2, ""))

    def test_username_is_data_not_code(self):
        _, calls, _ = self.run_script("reset-2fa", "someone", docker="echo RESULT removed 1")
        self.assertIn("BG_USER=someone", calls)
        self.assertEqual(calls.count("someone"), 1)


if __name__ == "__main__":
    unittest.main()
