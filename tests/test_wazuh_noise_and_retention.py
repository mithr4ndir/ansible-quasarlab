"""Wazuh must not drown in automation noise or keep data forever.

On 2026-12-12 the manager took in ~300k alerts a day. ~200k came from Ansible's
sudo (each sudo raised 5402, 17101/17102 at level 9, and 5502), ~17k from
Proxmox HA rewriting lrm_status every few seconds (rule 100041, level 10).
Nothing deleted old data, so the disk reached the 95% flood-stage watermark
with 554 shards on a 1g heap, the parent circuit breaker tripped, and Filebeat
could not index anything from 15:22 until the heap was raised by hand.

Behaviour was verified separately against Wazuh 4.14.5 (wazuh-logtest, live
syscheck) and OpenSearch 2.19.5 (the indexer's base); these tests pin the
configuration that behaviour depends on.
"""

from __future__ import annotations

import re
import unittest
import xml.etree.ElementTree as ET
from pathlib import Path

import jinja2
import yaml

REPO = Path(__file__).resolve().parents[1]
MGR = REPO / "roles" / "wazuh_manager"
RULES = MGR / "files" / "local_rules.xml"
AGENT_CONF = REPO / "roles" / "wazuh_agent" / "templates" / "ossec.conf.j2"
RETENTION = MGR / "tasks" / "retention.yml"


def rules() -> dict[str, ET.Element]:
    # Wazuh rule files hold several root-level groups; wrap them to parse.
    root = ET.fromstring(f"<root>{RULES.read_text()}</root>")
    return {r.get("id"): r for r in root.iter("rule")}


class RuleFile(unittest.TestCase):
    def test_rule_ids_are_unique(self):
        """A duplicate id is accepted silently and one of the two rules is lost."""
        ids = re.findall(r'<rule id="(\d+)"', RULES.read_text())
        dupes = sorted({i for i in ids if ids.count(i) > 1})
        self.assertEqual(dupes, [])


class OutOfMemory(unittest.TestCase):
    def test_only_a_reached_container_limit_is_lowered(self):
        """It is still logged, and a machine that runs out stays critical."""
        lowered = {i: r for i, r in rules().items() if r.findtext("if_sid") == "5108"}
        self.assertEqual(list(lowered), ["100210"])
        self.assertEqual(lowered["100210"].get("level"), "5")
        self.assertIn(")?Memory cgroup out of memory: ", lowered["100210"].findtext("regex"))


class SudoNoise(unittest.TestCase):
    def test_sudo_session_lines_are_silenced(self):
        r = rules()
        for rid, parents in (("100070", "17101,17102"), ("100071", "5502"), ("100072", "5501")):
            with self.subTest(rule=rid):
                self.assertIn(rid, r)
                self.assertEqual(r[rid].get("level"), "0")
                self.assertEqual(r[rid].findtext("if_sid").replace(" ", ""), parents)
                self.assertEqual(r[rid].findtext("program_name"), "sudo")

    def test_sudo_command_record_and_interactive_logins_untouched(self):
        """5402/5403 keep who ran what as root; sshd/su must still trip 17101/17102."""
        for rid, rule in rules().items():
            if rule.get("level") != "0":
                continue
            parents = {p.strip() for p in (rule.findtext("if_sid") or "").split(",")}
            # 100073 is the one exception, a whole-line match of an Ansible module
            # run. tests/test_wazuh_rule_accuracy.py pins what it may match.
            if rid != "100073":
                self.assertFalse(parents & {"5402", "5403"}, f"rule {rid} silences the sudo command record")
            if parents & {"17101", "17102"}:
                self.assertEqual(rule.findtext("program_name"), "sudo",
                                 f"rule {rid} silences off-hours logins beyond sudo")


class ProxmoxHaNoise(unittest.TestCase):
    def test_lrm_status_ignored_but_node_configs_still_monitored(self):
        text = AGENT_CONF.read_text()
        syscheck = text[text.index("<syscheck>"): text.index("</syscheck>")]
        self.assertIn('<ignore type="sregex">/lrm_status</ignore>', syscheck)
        self.assertIn(">/etc/pve/nodes</directories>", syscheck)


    def test_rule_overlay_silences_only_lrm_status(self):
        """Backstop for an agent without the ignore. VM config edits must survive it."""
        rule = rules()["100042"]
        self.assertEqual(rule.get("level"), "0")
        self.assertEqual(rule.findtext("if_sid"), "100041")
        match = rule.find("match")
        self.assertEqual(match.get("type"), "pcre2")
        node = "/etc/pve/nodes/pve2"
        for path, silenced in (
            (f"{node}/lrm_status", True),
            (f"{node}/lrm_status.tmp.4242", True),
            (f"{node}/qemu-server/116.conf", False),
            (f"{node}/qemu-server/lrm_status.conf", False),
            (f"{node}/lrm_status.conf", False),
            ("/etc/pve/user.cfg", False),
        ):
            with self.subTest(path=path):
                # First line of a real syscheck event from the manager.
                event = f"File '{path}' modified\nMode: realtime\n"
                self.assertEqual(bool(re.search(match.text, event)), silenced)


class ManagerConfig(unittest.TestCase):
    """Render ossec.conf with the role defaults and check what Wazuh will read."""

    def setUp(self):
        from ansible.parsing.dataloader import DataLoader
        from ansible.template import Templar
        raw = yaml.safe_load((MGR / "defaults" / "main.yml").read_text())
        self.group_all = yaml.safe_load((REPO / "group_vars" / "all" / "main.yml").read_text())
        templar = Templar(loader=DataLoader(), variables={**self.group_all, **raw})
        self.defaults = {k: templar.template(v) for k, v in raw.items()}
        env = jinja2.Environment(undefined=jinja2.StrictUndefined)
        text = env.from_string((MGR / "templates" / "ossec.conf.j2").read_text()).render(**self.defaults)
        self.conf = ET.fromstring(text)

    def test_integration_targets_the_real_alertmanager(self):
        """#235: the hook pointed at Prometheus (.230), so every send was refused."""
        hooks = self.conf.findall("integration")
        self.assertEqual(len(hooks), 1)
        # One address for every Alertmanager client (group_vars/all/main.yml);
        # the script appends /api/v2/alerts itself.
        self.assertEqual(hooks[0].findtext("hook_url"), self.group_all["alertmanager_url"])
        self.assertNotIn("192.168.1.230", hooks[0].findtext("hook_url"))

    def test_only_high_and_critical_levels_are_forwarded(self):
        level = int(self.conf.findtext("integration/level"))
        self.assertGreaterEqual(level, 12, "level 10 forwarded ~19k alerts a day")
        # Critical CVEs are rule 23506 at level 13 and must still get through.
        self.assertLessEqual(level, 13)

    def test_vulnerability_detection_uses_the_current_block(self):
        """With only the pre-4.8 block the scanner logs 'Missing enabled field'."""
        self.assertIsNone(self.conf.find("vulnerability-detector"))
        self.assertEqual(self.conf.findtext("vulnerability-detection/enabled"), "yes")
        self.assertEqual(self.conf.findtext("vulnerability-detection/index-status"), "yes")

    def test_indexer_connector_can_authenticate(self):
        idx = self.conf.find("indexer")
        self.assertEqual(idx.findtext("enabled"), "yes")
        # The certificate SAN is 127.0.0.1, the packaged 0.0.0.0 never verifies.
        self.assertEqual([h.text for h in idx.findall("hosts/host")], ["https://127.0.0.1:9200"])
        self.assertEqual(idx.findtext("ssl/certificate"), self.defaults["wazuh_indexer_admin_cert"])
        self.assertEqual(idx.findtext("ssl/key"), self.defaults["wazuh_indexer_admin_key"])
        self.assertEqual(idx.findtext("ssl/certificate_authorities/ca"), self.defaults["wazuh_indexer_ca_cert"])


class IndexerHeap(unittest.TestCase):
    def test_heap_raised_and_rendered_symmetrically(self):
        defaults = yaml.safe_load((MGR / "defaults" / "main.yml").read_text())
        m = re.fullmatch(r"(\d+)g", defaults["wazuh_indexer_heap"])
        self.assertIsNotNone(m)
        self.assertGreaterEqual(int(m.group(1)), 4, "1g tripped the breaker at 554 shards")
        tmpl = (MGR / "templates" / "indexer-heap.options.j2").read_text()
        self.assertIn("-Xms{{ wazuh_indexer_heap }}", tmpl)
        self.assertIn("-Xmx{{ wazuh_indexer_heap }}", tmpl)

    def test_heap_and_retention_wired_into_role(self):
        tasks = yaml.safe_load((MGR / "tasks" / "main.yml").read_text())
        names = [t.get("name", "") for t in tasks]
        heap = next(i for i, t in enumerate(tasks) if "heap.options" in str(t))
        ret = next(i for i, t in enumerate(tasks)
                   if t.get("ansible.builtin.include_tasks") == "retention.yml")
        ready = names.index("Wait for Wazuh Indexer to be ready")
        self.assertLess(ready, ret, "retention talks to the indexer, so it must be up")
        self.assertEqual(tasks[heap].get("notify"), "Restart wazuh-indexer")


class Retention(unittest.TestCase):
    def setUp(self):
        self.text = RETENTION.read_text()
        self.tasks = yaml.safe_load(self.text)

    def test_retention_days_default(self):
        defaults = yaml.safe_load((MGR / "defaults" / "main.yml").read_text())
        self.assertEqual(defaults["wazuh_retention_days"], 90)
        self.assertIn("wazuh-alerts-4.x-*", defaults["wazuh_ism_index_patterns"])

    def test_indexer_calls_use_client_cert_not_passwords(self):
        for t in self.tasks:
            uri = t.get("ansible.builtin.uri")
            if not uri:
                continue
            with self.subTest(task=t["name"]):
                self.assertIn("127.0.0.1", uri["url"])
                self.assertEqual(uri["client_cert"], "{{ wazuh_indexer_admin_cert }}")
                self.assertNotIn("password", uri)
                self.assertNotIn("user", uri)

    def test_policy_spells_out_retry_so_reruns_are_noops(self):
        policy = next(t for t in self.tasks if "wazuh_ism_policy" in t.get("ansible.builtin.set_fact", {}))
        states = policy["ansible.builtin.set_fact"]["wazuh_ism_policy"]["states"]
        delete = next(s for s in states if s["name"] == "delete")
        self.assertEqual(delete["actions"][0]["retry"], {"count": 3, "backoff": "exponential", "delay": "1m"})
        hot = next(s for s in states if s["name"] == "hot")
        self.assertEqual(hot["transitions"][0]["conditions"]["min_index_age"], "{{ wazuh_retention_days }}d")

    def test_policy_update_is_conditional_and_uses_seq_no(self):
        write = next(t for t in self.tasks if t["name"] == "Write the retention policy")
        self.assertEqual(write["when"], "wazuh_ism_needs_write | bool")
        self.assertIn("if_seq_no", write["ansible.builtin.uri"]["url"])

    def test_log_pruning_only_touches_rotated_wazuh_files(self):
        service = next(t for t in self.tasks if "wazuh-log-retention.service" in str(t))
        content = service["ansible.builtin.copy"]["content"]
        execs = [l for l in content.splitlines() if l.startswith("ExecStart=")]
        self.assertEqual(len(execs), 2)
        self.assertNotIn("\\", content, "systemd rewrites backslashes in ExecStart")
        prune = execs[0]
        self.assertIn("-name 'ossec-alerts-*' -o -name 'ossec-archive-*'", prune)
        self.assertIn("-mtime +{{ wazuh_retention_days }}", prune)
        self.assertIn("-xdev", prune)
        self.assertTrue(all("/var/ossec/logs/" in e for e in execs))


if __name__ == "__main__":
    unittest.main()
