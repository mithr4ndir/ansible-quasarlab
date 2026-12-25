"""authentik: two factor login cannot be skipped, and upgrades cannot lose data.

The login itself was rehearsed on 2026-12-24 with authentik 2026.11.1 and Grafana
12.4.1 on a copy of the database: password only stops at the second factor, an
account outside the groups is denied, a recovery link does not reach Grafana, and
an address is refused after five failures. These tests pin what that rests on.
"""

from __future__ import annotations

import ipaddress
import os
import stat
import subprocess
import tempfile
import textwrap
import unittest
from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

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


class LoginEvents(unittest.TestCase):
    def test_log_goes_to_the_journal_only_with_the_filter_in_place(self):
        """Without the filter, one-time links would be readable for everybody in Loki."""
        server = COMPOSE["services"]["server"]
        self.assertEqual(server["logging"], {"driver": "journald"})
        host_vars = yaml.safe_load((REPO / "host_vars/authentik/vars.yml").read_text())
        self.assertEqual(host_vars.get("vector_authentik_container"), server["container_name"])


class Blueprint(unittest.TestCase):
    def test_second_factor_is_forced_on_the_default_flow(self):
        (stage,) = [e for e in of("authenticatorvalidatestage")
                    if e["identifiers"]["name"] == "default-authentication-mfa-validation"]
        self.assertEqual(stage["attrs"]["not_configured_action"], "configure")
        self.assertEqual(len(stage["attrs"]["configuration_stages"]), 2)
        # Codes by mail or SMS fall with the mailbox or phone number.
        self.assertEqual(set(stage["attrs"]["device_classes"]), {"static", "totp", "webauthn"})

    def test_failed_logins_hit_a_deny_stage_never_the_password_stage(self):
        """A failing policy on a stage SKIPS it, so on the password stage it would let people in."""
        (binding,) = [e for e in of("flowstagebinding")
                      if e["identifiers"]["stage"] == ("KeyOf", "deny-bad-reputation")]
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
        (provider,) = [e for e in of("oauth2provider") if e["id"] == "grafana-provider"]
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


class DatabaseDirectory(unittest.TestCase):
    def test_matches_what_the_postgres_container_sets(self):
        """root and 0755 undid the container's own setting after every restart."""
        loop = TASKS[index("Create Authentik directories")]["loop"]
        (entry,) = [e for e in loop if "authentik_postgres_data_dir" in e["path"]]
        self.assertEqual((entry["owner"], entry["mode"]), ("70", "0700"))
        # 70 is right for the alpine image only, the Debian one uses 999.
        self.assertIn("alpine", DEFAULTS["authentik_postgres_image"])


class Enrolment(unittest.TestCase):
    """Who may add a second factor, and from where."""

    def by_id(self, name: str) -> dict:
        (entry,) = [e for e in ENTRIES if e.get("id") == name]
        return entry

    def policy_on(self, binding: str) -> dict:
        (entry,) = [e for e in of("policybinding") if e["identifiers"]["target"] == ("KeyOf", binding)]
        return entry

    def test_only_a_used_or_brand_new_factor_counts(self):
        source = self.by_id("no-second-factor")["attrs"]["expression"]
        names = ("datetime", "django.utils.timezone", "authentik.stages.authenticator")
        body = "def policy(context, now, devices_for_user, timedelta):\n" + textwrap.indent(
            "\n".join(line for line in source.splitlines() if not line.startswith("from ")), "    ")
        self.assertEqual([line.split()[1] for line in source.splitlines() if line.startswith("from ")], list(names))
        scope: dict = {}
        exec(body, scope)  # noqa: S102  our own template, not input
        clock = datetime(2026, 12, 24, 12, 0)

        def refused(kind: str | None, age: int = 0, used: list | None = None):
            device = [type(kind, (), {"created": clock - timedelta(seconds=age)})()] if kind else []
            plan = {"auth_method_args": {"mfa_devices": used}} if used else {}
            context = {"flow_plan": SimpleNamespace(context=plan), "pending_user": None}
            result = scope["policy"](context, lambda: clock, lambda user, confirmed: device, timedelta)
            if device and not result:
                self.assertEqual(plan["auth_method"], "auth_mfa")
            return result, bool(plan["auth_method_args"].get("mfa_devices"))

        self.assertEqual(refused("TOTPDevice", 5), (False, True))
        self.assertEqual(refused("WebAuthnDevice", 5), (False, True))
        self.assertEqual(refused(None, used=["key"]), (False, True))
        self.assertEqual(refused(None), (True, False))
        self.assertEqual(refused("TOTPDevice", 600), (True, False))
        self.assertEqual(refused("StaticDevice", 5), (True, False))
        self.assertEqual(refused("PasswordDevice", 5), (True, False))

    def test_broken_checks_fail_closed(self):
        for binding in ("second-factor-binding", "invite-second-factor-binding", "deny-no-factor-binding"):
            with self.subTest(binding):
                self.assertIs(self.policy_on(binding)["attrs"]["failure_result"], True)
                self.assertIs(self.by_id(binding)["attrs"]["re_evaluate_policies"], True)

    def test_enrolment_from_outside_is_refused(self):
        source = self.by_id("no-factor-from-outside")["attrs"]["expression"]
        body = "def policy(ak_client_ip, has):\n    context = {'pending_user': None}\n" \
               "    ak_user_has_authenticator = lambda user: has\n" + textwrap.indent(source, "    ")
        scope = {"ip_network": ipaddress.ip_network}
        exec(body, scope)  # noqa: S102  our own template, not input
        deny = lambda ip, has: scope["policy"](ipaddress.ip_address(ip), has)
        self.assertTrue(deny("203.0.113.9", False))
        self.assertTrue(deny("2001:db8::1", False))
        self.assertTrue(deny("192.168.4.1", False))
        self.assertFalse(deny("203.0.113.9", True))
        for inside in ("192.168.1.20", "192.168.3.2", "::ffff:192.168.3.2"):
            self.assertFalse(deny(inside, False), inside)

    def test_nobody_enrols_without_an_invite(self):
        self.assertIs(self.by_id("invite-check")["attrs"]["continue_flow_without_invitation"], False)
        bindings = {e["identifiers"]["stage"][1]: e["identifiers"]["order"] for e in of("flowstagebinding")
                    if e["identifiers"]["target"] == ("KeyOf", "invite-flow") and e["identifiers"]["stage"][0] == "KeyOf"}
        self.assertEqual(min(bindings, key=bindings.get), "invite-check")
        self.assertLess(bindings["invite-write"], bindings["deny-no-second-factor"])

    def test_invited_people_are_new_viewers(self):
        attrs = self.by_id("invite-write")["attrs"]
        self.assertEqual(attrs["user_creation_mode"], "always_create")
        self.assertEqual(attrs["create_users_group"], ("KeyOf", "grafana-viewers"))


class Breakglass(unittest.TestCase):
    """Runs the script with a fake docker that records its arguments."""

    script = "authentik-breakglass"

    def run_script(self, *args: str, docker: str = "exit 0"):
        with tempfile.TemporaryDirectory() as tmp:
            fake = Path(tmp, "docker")
            fake.write_text(f'#!/bin/bash\nprintf "%s\\n" "$@" >> {tmp}/calls\n{docker}\n')
            fake.chmod(fake.stat().st_mode | stat.S_IXUSR)
            logger = Path(tmp, "logger")
            logger.write_text(f'#!/bin/bash\necho "$@" >> {tmp}/log\n')
            logger.chmod(0o755)
            res = subprocess.run(["bash", str(ROLE / "files" / self.script), *args], capture_output=True,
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



class ResetEndsWaitingLogins(unittest.TestCase):
    def test_sessions_without_a_user_are_ended_after_the_devices_are_gone(self):
        text = (ROLE / "files/authentik-breakglass").read_text()
        self.assertIn("Q(authenticatedsession__isnull=True) | Q(authenticatedsession__user=u)", text)
        self.assertLess(text.index("d.delete()"), text.index("Session.objects.filter"))

    def test_every_run_checks_the_guards_after_applying(self):
        task = TASKS[index("Check that the login flow has its guards")]
        self.assertNotIn("when", task)
        self.assertGreater(index("Check that the login flow has its guards"), index("Apply the Authentik blueprint"))
        orders = sorted(e["identifiers"]["order"] for e in of("flowstagebinding")
                        if e["identifiers"]["target"][0] == "Find")
        self.assertIn(str(orders), task["failed_when"])


class Invite(Breakglass):
    script = "authentik-invite"

    def test_link_is_printed_but_not_logged(self):
        res, calls, log = self.run_script("create", "friend", "f@example.test", docker="echo RESULT SECRETTOKEN")
        self.assertEqual(res.stdout.strip(), "https://auth.herro.me/if/flow/quasarlab-invite/?itoken=SECRETTOKEN")
        self.assertIn("action=create user=friend", log)
        self.assertNotIn("SECRETTOKEN", log)
        self.assertIn("INV_EMAIL=f@example.test", calls)

    def test_unknown_user_is_an_error(self):
        res, _, log = self.run_script("revoke", "nobody", docker="echo PROBLEM no such account")
        self.assertEqual((res.returncode, res.stdout, log), (1, "", ""))
        self.assertIn("no such account", res.stderr)

    def test_bad_input_never_reaches_docker(self):
        for args in ((), ("nonsense",), ("create", "friend"), ("create", "a'b", "a@b.cd"), ("create", "ok", "a'b@c.de"),
                     ("create", "ok", "a@b.cd", "extra"), ("revoke", "$(id)"), ("revoke", "ladino"),
                     ("create", "akadmin", "a@b.cd")):
            with self.subTest(args):
                res, calls, _ = self.run_script(*args)
                self.assertEqual((res.returncode, calls), (2, ""))

    def test_username_is_data_not_code(self):
        _, calls, _ = self.run_script("revoke", "someone", docker="echo RESULT done")
        self.assertIn("INV_USER=someone", calls)
        self.assertEqual(calls.count("someone"), 1)


if __name__ == "__main__":
    unittest.main()
