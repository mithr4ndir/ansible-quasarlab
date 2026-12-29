"""Wazuh login through authentik: who gets in, and the local admin always does.

Rehearsed on 2026-12-24 with authentik 2026.11.1 and Wazuh 4.14.11 on an isolated
copy: password only, a recovery link, an account outside the group, a replayed and
an altered response are all refused, and broken settings are undone. These tests
pin what that rests on.
"""

from __future__ import annotations

import io
import os
import subprocess
import sys
import tempfile
import unittest
import urllib.error
from contextlib import redirect_stderr, redirect_stdout
from importlib.machinery import SourceFileLoader
from importlib.util import module_from_spec, spec_from_loader
from pathlib import Path
from unittest import mock

import jinja2
import yaml

REPO = Path(__file__).resolve().parents[1]
ROLE = REPO / "roles" / "wazuh_manager"
APPLY = ROLE / "files" / "wazuh-apply-login-config"


class Tagged(yaml.SafeLoader):
    """Keeps authentik's !Find and !KeyOf as (tag, value)."""


def _tag(loader, suffix, node):
    kinds = {yaml.ScalarNode: loader.construct_scalar, yaml.SequenceNode: loader.construct_sequence}
    return (suffix, kinds[type(node)](node))


Tagged.add_multi_constructor("!", _tag)
ENTRIES = yaml.load((REPO / "roles/authentik/templates/quasarlab-sso.yaml.j2").read_text(), Tagged)["entries"]
DEFAULTS = yaml.safe_load((ROLE / "defaults/main.yml").read_text())
SSO_TASKS = yaml.safe_load((ROLE / "tasks/sso.yml").read_text())


def render(name: str, **extra) -> dict:
    env = jinja2.Environment(trim_blocks=True, undefined=jinja2.StrictUndefined)
    return yaml.safe_load(env.from_string((ROLE / "templates" / name).read_text()).render(**{**DEFAULTS, **extra}))


def entry(id_: str) -> dict:
    (found,) = [e for e in ENTRIES if e.get("id") == id_]
    return found


class StagingDirectory(unittest.TestCase):
    def test_indexer_can_list_it_but_not_read_the_secrets(self):
        """At start the indexer walks all of /etc/wazuh-indexer looking for logging
        settings, and one directory it cannot list stops it. On 2026-12-28 a 0700
        root directory kept it down after a reboot, days after it was created."""
        self.assertTrue(DEFAULTS["wazuh_sso_staging_dir"].startswith("/etc/wazuh-indexer/"))
        (made,) = [t["ansible.builtin.file"] for t in SSO_TASKS
                   if t.get("ansible.builtin.file", {}).get("path") == "{{ wazuh_sso_staging_dir }}"]
        self.assertEqual((made["owner"], made["group"], made["mode"]), ("root", "wazuh-indexer", "0750"))
        stored = [t[m] for t in SSO_TASKS for m in ("ansible.builtin.copy", "ansible.builtin.template")
                  if "wazuh_sso_staging_dir" in t.get(m, {}).get("dest", "")]
        self.assertEqual(len(stored), 2)
        for file in stored:
            self.assertEqual((file["owner"], file["group"], file["mode"]), ("root", "root", "0600"))


class Authentik(unittest.TestCase):
    def test_group_and_second_factor_are_both_required(self):
        self.assertEqual(entry("wazuh-app")["attrs"]["policy_engine_mode"], "all")
        bindings = [e for e in ENTRIES if e["model"].endswith("policybinding")
                    and e["identifiers"].get("target") == ("KeyOf", "wazuh-app")]
        self.assertEqual({b["identifiers"].get("group") or b["identifiers"].get("policy") for b in bindings},
                         {("KeyOf", "wazuh-admins"), ("KeyOf", "used-second-factor")})
        (policy,) = [b for b in bindings if "policy" in b["identifiers"]]
        self.assertIs(policy["attrs"]["enabled"], True)
        self.assertIs(policy["attrs"]["failure_result"], False)

    def test_provider_signs_and_matches_the_indexer(self):
        attrs = entry("wazuh-provider")["attrs"]
        saml = render("indexer-security-config.yml.j2", wazuh_sso_exchange_key="k" * 64)
        saml = saml["config"]["dynamic"]["authc"]["saml_auth_domain"]["http_authenticator"]["config"]
        self.assertTrue(attrs["sign_assertion"] and attrs["sign_response"])
        self.assertEqual(attrs["audience"], saml["sp"]["entity_id"])
        self.assertEqual(attrs["issuer_override"], saml["idp"]["entity_id"])
        self.assertEqual(attrs["acs_url"], saml["kibana_url"] + "_opendistro/_security/saml/acs")
        self.assertEqual(entry("wazuh-roles")["attrs"]["saml_name"], saml["roles_key"])
        self.assertEqual(attrs["session_valid_not_on_or_after"], f"hours={DEFAULTS['wazuh_sso_session_hours']}")

    def test_no_invite_leads_to_wazuh(self):
        self.assertNotIn("wazuh", (REPO / "roles/authentik/files/authentik-invite").read_text())


class Indexer(unittest.TestCase):
    def test_local_login_comes_first_and_orders_are_unique(self):
        dynamic = render("indexer-security-config.yml.j2", wazuh_sso_exchange_key="k" * 64)["config"]["dynamic"]
        self.assertIs(dynamic["http"]["anonymous_auth_enabled"], False)
        domains = dynamic["authc"]
        orders = [d["order"] for d in domains.values()]
        self.assertEqual(len(orders), len(set(orders)))
        local = domains["basic_internal_auth_domain"]
        self.assertEqual(local["order"], min(orders))
        self.assertTrue(local["http_enabled"] and local["transport_enabled"])
        self.assertIs(local["http_authenticator"]["challenge"], False)
        self.assertIs(domains["saml_auth_domain"]["transport_enabled"], False)


class Dashboard(unittest.TestCase):
    TEMPLATE = "dashboard-opensearch-dashboards.yml.j2"

    def test_both_logins_are_offered(self):
        conf = render(self.TEMPLATE)
        self.assertEqual(conf["opensearch_security.auth.type"], ["basicauth", "saml"])
        self.assertIs(conf["opensearch_security.auth.multiple_auth_enabled"], True)
        self.assertIs(conf["opensearch_security.session.keepalive"], False)
        self.assertEqual(conf["opensearch_security.session.ttl"], 8 * 3600 * 1000)

    def test_switch_takes_it_away(self):
        self.assertFalse([k for k in render(self.TEMPLATE, wazuh_sso_enabled=False) if "auth.type" in k])


class Tasks(unittest.TestCase):
    def test_everything_that_handles_a_secret_is_silent(self):
        named = {t["name"]: t for t in SSO_TASKS}
        for name in ("Read the key that signs dashboard sessions", "Write the login settings of the indexer",
                     "Load the login settings into the indexer", "Read the API account of the dashboard",
                     "Give authentik logins the administrator role in the Wazuh API"):
            self.assertIs(named[name].get("no_log"), True, name)

    def test_a_failure_cannot_reach_the_manager_or_the_agents(self):
        plays = yaml.safe_load((REPO / "playbooks/wazuh.yml").read_text())
        self.assertEqual(plays[-1]["tasks"][0]["ansible.builtin.include_role"],
                         {"name": "wazuh_manager", "tasks_from": "sso.yml"})
        self.assertNotIn("sso.yml", (ROLE / "tasks/main.yml").read_text())

    def test_only_complete_metadata_is_stored(self):
        (task,) = [t for t in SSO_TASKS if t["name"] == "Store the authentik metadata"]
        env = jinja2.Environment(undefined=jinja2.StrictUndefined)
        good = f'<x entityID="{DEFAULTS["wazuh_sso_idp_entity_id"]}"><IDPSSODescriptor/><X509Certificate/></x>'

        def stored(**answer):
            return all(env.compile_expression(c)(**DEFAULTS, wazuh_sso_metadata=answer) for c in task["when"])

        self.assertTrue(stored(status=200, content=good))
        self.assertFalse(stored(status=-1))
        self.assertFalse(stored(status=503, content=good))
        for part in ("IDPSSODescriptor", "X509Certificate", "entityID"):
            self.assertFalse(stored(status=200, content=good.replace(part, "")), part)


class Apply(unittest.TestCase):
    """The real script against a stand-in indexer."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = root = Path(tmp.name)
        tools = root / "home/plugins/opensearch-security/tools"
        for d in (tools, root / "bin", root / "sec", root / "staged"):
            d.mkdir(parents=True)
        for f, old, new in (("config.yml", "old", "new"), ("authentik-metadata.xml", "<old/>", "<new/>")):
            (root / "sec" / f).write_text(old)
            (root / "staged" / f).write_text(new)
        (root / "loaded").write_text("old")
        # The files sso, admin_old, admin_new and restore say what works.
        self.works(sso=True, admin_old=True, admin_new=True, restore=True)
        (tools / "securityadmin.sh").write_text(f"""
if [ "$1" = -backup ]; then cp {root}/loaded "$2/config.yml"; exit; fi
if [ "$(cat "$2")" = old ] && [ ! -e {root}/restore ]; then exit 1; fi
cp "$2" {root}/loaded
if [ -e {root}/reboot ]; then rm {root}/reboot; kill -9 $PPID; fi
""")
        (root / "bin/curl").write_text(f"""#!/bin/bash
state=$(cat {root}/loaded)
if [[ " $* " == *" -K "* ]]; then
  [ -e {root}/admin_$state ] && printf 200 || printf 401
elif [ "$state" = new ] && [ -e {root}/sso ]; then echo 'WWW-Authenticate: X-Security-IdP realm="x"'
fi
""")
        (root / "bin/sleep").write_text("#!/bin/bash\n")
        for f in ("curl", "sleep"):
            (root / "bin" / f).chmod(0o755)

    def works(self, **flags):
        for name, on in flags.items():
            (self.root / name).touch() if on else (self.root / name).unlink(missing_ok=True)

    def apply(self):
        r = self.root
        env = {**os.environ, "PATH": f"{r}/bin:{os.environ['PATH']}", "INDEXER_HOME": str(r / "home"),
               "INDEXER_CERTS": str(r), "INDEXER_SECURITY": str(r / "sec"), "STAGED_DIR": str(r / "staged"),
               "BACKUP_DIR": str(r / "bak")}
        return subprocess.run(["bash", str(APPLY)], input="pw\n", env=env, text=True, capture_output=True)

    def state(self):
        return ((self.root / "loaded").read_text(), (self.root / "sec/config.yml").read_text(),
                (self.root / "sec/authentik-metadata.xml").read_text(), (self.root / "bak/pending").exists())

    OLD = ("old", "old", "<old/>", False)
    NEW = ("new", "new", "<new/>", False)

    def test_good_settings_stay_and_a_second_run_changes_nothing(self):
        done = self.apply()
        self.assertEqual((done.returncode, self.state()), (0, self.NEW), done.stderr)
        self.assertEqual(self.apply().stdout.strip(), "unchanged")

    def test_undone_when_sso_does_not_start(self):
        self.works(sso=False)
        done = self.apply()
        self.assertEqual((done.returncode, self.state()), (1, self.OLD))
        self.assertIn("the old ones are back", done.stderr)

    def test_undone_when_the_local_admin_is_locked_out(self):
        self.works(admin_new=False)
        self.assertEqual((self.apply().returncode, self.state()), (1, self.OLD))

    def test_not_started_when_the_local_admin_does_not_work(self):
        self.works(admin_old=False)
        self.assertEqual((self.apply().returncode, self.state()), (1, self.OLD))

    def test_a_failed_restore_is_reported_and_tried_again(self):
        self.works(sso=False, restore=False)
        self.assertIn("restoring FAILED", self.apply().stderr)
        self.assertTrue(self.state()[-1])
        self.works(restore=True)
        self.apply()
        self.assertEqual(self.state(), self.OLD)

    def test_a_lockout_cut_short_by_a_reboot_is_undone_by_the_next_run(self):
        self.works(admin_new=False, reboot=True)
        self.apply()
        self.assertEqual(self.state(), ("new", "new", "<new/>", True))
        self.assertEqual((self.apply().returncode, self.state()), (1, self.OLD))

    def test_settings_replaced_by_hand_are_applied_again(self):
        self.apply()
        (self.root / "loaded").write_text("old")
        self.assertIn("applied", self.apply().stdout)
        self.assertEqual(self.state(), self.NEW)

    def test_old_backups_go_but_the_first_stays(self):
        for n in range(20):
            (self.root / f"bak/20250101-0000{n:02d}").mkdir(parents=True)
        self.apply()
        kept = sorted(p.name for p in (self.root / "bak").glob("20*"))
        self.assertEqual((len(kept), kept[0]), (11, "20250101-000000"))


class ApiRole(unittest.TestCase):
    """The real script against a stand-in API."""

    def setUp(self):
        loader = SourceFileLoader("wazuh_sso_api_role", str(ROLE / "files/wazuh-sso-api-role"))
        self.module = module_from_spec(spec_from_loader(loader.name, loader))
        with mock.patch.object(sys, "dont_write_bytecode", True):
            loader.exec_module(self.module)
        self.clock = 0.0
        self.module.time = mock.Mock(monotonic=lambda: self.clock, sleep=self.sleep)
        self.rules, self.attached, self.errors = [], [1, 2], []
        self.busy_until = 0
        self.module.send = self.send

    def sleep(self, seconds):
        self.clock += seconds

    def send(self, method, path, auth, body=None):
        if self.clock < self.busy_until:
            raise self.http(429)
        if path.endswith("/authenticate"):
            return {"data": {"token": "t"}}
        if self.errors:
            raise self.errors.pop(0)
        items = []
        if path.startswith("/security/roles/1/rules"):
            self.attached.append(100)
        elif path.startswith("/security/roles?"):
            items = [{"name": "administrator", "rules": self.attached}]
        elif method == "GET":
            items = self.rules
        else:
            self.rules = items = [{"id": 100, **body}]
        return {"data": {"affected_items": items, "total_failed_items": 0}}

    def run_main(self):
        out = io.StringIO()
        with mock.patch.object(sys, "stdin", io.StringIO('{"user": "u", "password": "hidden-pw"}')), redirect_stdout(out):
            self.module.main()
        return out.getvalue().strip()

    def http(self, code):
        return urllib.error.HTTPError("u", code, "m", {}, None)

    def test_created_attached_then_left_alone(self):
        self.assertEqual(self.run_main(), "changed")
        self.assertIn(100, self.attached)
        self.assertEqual(self.rules[0]["rule"], {"FIND": {"backend_roles": "admin"}})
        self.assertEqual(self.run_main(), "unchanged")

    def test_a_different_rule_is_corrected(self):
        self.rules, self.attached = [{"id": 100, "name": "authentik_admins", "rule": {}}], [1, 100]
        self.assertEqual(self.run_main(), "changed")
        self.assertEqual(self.rules[0]["rule"], self.module.RULE)

    def test_revoked_tokens_and_a_starting_api_are_waited_for(self):
        self.errors = [self.http(401), ConnectionRefusedError()]
        self.assertEqual(self.run_main(), "changed")

    def test_a_busy_api_is_waited_for_until_its_limit_starts_again(self):
        self.busy_until = 61
        self.assertEqual(self.run_main(), "changed")

    def test_an_api_that_stays_busy_is_left_for_the_next_run(self):
        self.busy_until = float("inf")
        with self.assertRaises(SystemExit) as stopped, redirect_stderr(io.StringIO()) as err:
            self.run_main()
        self.assertEqual(stopped.exception.code, 75)
        self.assertEqual(err.getvalue().strip(), "Wazuh API, login: HTTP 429")
        self.assertLessEqual(self.clock, 80)

    def test_waiting_is_limited_for_all_calls_together(self):
        real, self.busy_until = self.send, 50

        def busy_again(method, path, auth, body=None):
            answer = real(method, path, auth, body)
            if not path.endswith("/authenticate"):
                self.busy_until = self.clock + 50
            return answer

        self.module.send = busy_again
        with self.assertRaises(SystemExit) as stopped, redirect_stderr(io.StringIO()):
            self.run_main()
        self.assertEqual(stopped.exception.code, 75)
        self.assertLessEqual(self.clock, 80)

    def test_only_a_busy_api_is_no_failure_and_only_a_change_is_a_change(self):
        named = {t["name"]: t for t in SSO_TASKS}
        env = jinja2.Environment(undefined=jinja2.StrictUndefined)
        env.tests["skipped"] = lambda result: result.get("skipped", False)
        accepted = named["Report an administrator role that could not be given"]["ansible.builtin.assert"]["that"]
        changed = named["Give authentik logins the administrator role in the Wazuh API"]["changed_when"]

        def check(expression, **result):
            return env.compile_expression(expression)(wazuh_sso_api=result)

        for rc, ok in ((0, True), (75, True), (1, False), (2, False)):
            self.assertIs(check(accepted, rc=rc), ok, rc)
        self.assertIs(check(accepted, msg="no rc"), False)
        self.assertIs(check(accepted, skipped=True), True)
        for stdout, is_change in (("changed", True), ("unchanged", False), ("", False)):
            self.assertIs(check(changed, rc=0, stdout=stdout), is_change, stdout)

    def test_failure_names_the_step_and_not_the_password(self):
        self.errors = [self.http(403)]
        with self.assertRaises(SystemExit) as stopped:
            self.run_main()
        self.assertEqual(str(stopped.exception), "Wazuh API, GET /security/rules?limit=500: HTTP 403")


if __name__ == "__main__":
    unittest.main()
