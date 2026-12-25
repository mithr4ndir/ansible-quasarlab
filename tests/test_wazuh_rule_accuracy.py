"""The custom Wazuh rules must fire on what their descriptions say.

On 2026-12-24 wazuh-logtest showed that several did not: an SSH login from
45.110.3.4 passed as a private address because the line contains "10.", "new
user" fired on new groups, and adding an account to sudo never got past level 5.

The static checks always run. The behaviour cases need the real engine, so they
run only when WAZUH_LOGTEST_CONTAINER names a running wazuh-manager container of
the pinned version that holds no real data:

    docker run -d --name wz-ruletest --network none --entrypoint sleep \\
        wazuh/wazuh-manager:<version> 3600
    WAZUH_LOGTEST_CONTAINER=wz-ruletest pytest tests/test_wazuh_rule_accuracy.py

Never point it at the live manager: it replaces local_rules.xml in the container.
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import unittest
import xml.etree.ElementTree as ET
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
RULES = REPO / "roles" / "wazuh_manager" / "files" / "local_rules.xml"
AGENT_CONF = REPO / "roles" / "wazuh_agent" / "templates" / "ossec.conf.j2"
CONTAINER = os.environ.get("WAZUH_LOGTEST_CONTAINER", "")

MODULE = "/home/ladino/.ansible/tmp/ansible-tmp-1798122189.8003874-727052-76244134931809/AnsiballZ_stat.py"
ANSIBLE = f"/bin/sh -c 'echo BECOME-SUCCESS-{'a' * 32} ; /usr/bin/python3 {MODULE}'"


def sudo(command: str, user: str = "ladino") -> str:
    return f" {user} : TTY=pts/0 ; PWD=/home/ladino ; USER=root ; COMMAND={command}"


# Commands that look like an Ansible task and must still be recorded by 5402.
NOT_ROUTINE = {
    "appended command": sudo(ANSIBLE[:-1] + " ; id'"),
    "trailing argument": sudo(ANSIBLE + " x"),
    "another user": sudo(ANSIBLE, "mallory"),
    "another path": sudo(ANSIBLE.replace("/home/ladino", "/tmp")),
    "path traversal": sudo(ANSIBLE.replace("AnsiballZ_stat", "../../x")),
    "plain command": sudo("/usr/bin/id"),
}


def rules() -> dict[str, ET.Element]:
    root = ET.fromstring(f"<root>{RULES.read_text()}</root>")
    return {r.get("id"): r for r in root.iter("rule")}


class RuleDefinitions(unittest.TestCase):
    def test_external_ssh_login_compares_addresses_not_text(self):
        rule = rules()["100002"]
        self.assertIsNone(rule.find("match"))
        nets = rule.findall("srcip")
        self.assertTrue(all(n.get("negate") == "yes" for n in nets))
        self.assertEqual({n.text for n in nets},
                         {"10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16", "127.0.0.0/8", "::1/128"})

    def test_new_user_hangs_off_the_new_user_rule(self):
        self.assertEqual(rules()["100010"].findtext("if_sid"), "5902")

    def test_removed_or_unreliable_conditions_are_not_used(self):
        """4.14 ignores same_agent with a warning; if_matched_group never fired."""
        for rid, rule in rules().items():
            with self.subTest(rule=rid):
                self.assertIsNone(rule.find("same_agent"))
                self.assertIsNone(rule.find("if_matched_group"))

    def test_failed_logins_are_counted_per_host_for_both_kinds(self):
        for rid, parent in (("100060", "5710"), ("100061", "5760")):
            self.assertEqual(rules()[rid].findtext("if_matched_sid"), parent)
            self.assertIsNotNone(rules()[rid].find("same_location"))

    def test_routine_ansible_sudo_is_a_whole_line_match(self):
        rule = rules()["100073"]
        self.assertEqual((rule.get("level"), rule.findtext("if_sid")), ("0", "5402"))
        pattern = re.compile(rule.findtext("regex"))
        self.assertTrue(pattern.pattern.startswith("^") and pattern.pattern.endswith("$"))
        self.assertRegex(sudo(ANSIBLE), pattern)
        for name, line in NOT_ROUTINE.items():
            with self.subTest(name):
                self.assertNotRegex(line, pattern)

    def test_only_an_unchanged_proxmox_key_file_is_quiet(self):
        """Log texts as recorded by the manager on 2026-12-16 and 2026-12-24."""
        rule = rules()["100023"]
        self.assertEqual((rule.get("level"), rule.findtext("if_sid")), ("3", "100020"))
        self.assertEqual(rules()["100020"].get("level"), "12")
        pattern = re.compile(rule.findtext("match"))
        pve = "/etc/pve/priv/authorized_keys"

        def event(attrs, path=pve, what="modified", mode="realtime"):
            return f"File '{path}' {what}\nMode: {mode}\nChanged attributes: {attrs}\nOld inode was: '26', now it is '104'\n"

        for attrs in ("mtime", "inode", "inode,mtime"):
            for mode in ("realtime", "scheduled"):
                with self.subTest(quiet=attrs, mode=mode):
                    self.assertRegex(event(attrs, mode=mode), pattern)
        loud = {
            "content": event("size,inode,mtime,md5,sha1,sha256"),
            "same size content": event("mtime,md5,sha1,sha256"),
            "content first": event("sha256,mtime"),
            "permissions": event("permission,mtime"),
            "owner": event("inode,uid,mtime"),
            "deleted": f"File '{pve}' deleted\nMode: realtime\n",
            "added": f"File '{pve}' added\nMode: realtime\n",
            "a user's key file": event("mtime", path="/root/.ssh/authorized_keys"),
            "longer path": event("mtime", path=pve + ".new"),
            "text inside a path": event("mtime", path="/tmp/x\n" + event("mtime")),
        }
        for name, text in loud.items():
            with self.subTest(loud=name):
                self.assertIsNone(pattern.search(text))

    def test_only_the_scanner_itself_may_scan(self):
        rule = rules()["100202"]
        self.assertEqual((rule.get("level"), rule.findtext("if_sid")), ("0", "100201"))
        pattern = re.compile(rule.findtext("field"))
        self.assertRegex("192.168.1.45", pattern)
        for other in ("192.168.1.145", "192.168.1.4", "192.168.1.451", "192.168.3.45"):
            self.assertNotRegex(other, pattern)

    def test_only_ha_heartbeats_are_ignored_not_ha_policy(self):
        m = re.search(r'<ignore type="sregex">(\^/etc/pve/ha/[^<]+)</ignore>', AGENT_CONF.read_text())
        self.assertIsNotNone(m)
        prefixes = [p.lstrip("^") for p in m.group(1).split("|")]
        self.assertEqual(prefixes, ["/etc/pve/ha/manager_status", "/etc/pve/ha/crm_commands"])
        for policy in ("resources.cfg", "rules.cfg", "groups.cfg", "fence.cfg"):
            self.assertFalse(any(f"/etc/pve/ha/{policy}".startswith(p) for p in prefixes))


# Runs inside the container: reads {name: [[location, line], ...]} on stdin and
# prints {name: [[rule id, level], ...]}. One session per case.
DRIVER = r'''
import json, socket, struct, subprocess, sys, time
SOCK = "/var/ossec/queue/sockets/logtest"
def call(params):
    s = socket.socket(socket.AF_UNIX); s.settimeout(30); s.connect(SOCK)
    b = json.dumps({"version": 1, "origin": {"name": "t", "module": "t"},
                    "command": "log_processing", "parameters": params}).encode()
    s.sendall(struct.pack("<I", len(b)) + b)
    n = struct.unpack("<I", s.recv(4, socket.MSG_WAITALL))[0]
    return json.loads(s.recv(n, socket.MSG_WAITALL))["data"]
out = {}
for name, events in json.load(sys.stdin).items():
    token, got = None, []
    for location, line in events:
        raw = line.startswith("{")
        p = {"event": line if raw else "2026-12-24T18:00:00.000000+00:00 host1 " + line,
             "log_format": "json" if raw else "syslog", "location": location}
        if token: p["token"] = token
        d = call(p); token = d["token"]; r = d["output"].get("rule", {})
        got.append([r.get("id"), r.get("level")])
    out[name] = got
print(json.dumps(out))
'''

PREPARE = r'''
E=/var/ossec/etc
[ -f $E/internal_options.conf ] || cp /var/ossec/data_tmp/exclusion/var/ossec/etc/internal_options.conf $E/
sed -i /rule_exclude/d $E/ossec.conf
cat > $E/rules/local_rules.xml
chown root:wazuh $E/internal_options.conf $E/rules/local_rules.xml
pkill wazuh-analysisd; sleep 1; rm -f /var/ossec/queue/sockets/logtest
/var/ossec/bin/wazuh-db; /var/ossec/bin/wazuh-analysisd
for i in $(seq 40); do [ -S /var/ossec/queue/sockets/logtest ] && exit 0; sleep 0.5; done
exit 1
'''


@unittest.skipUnless(CONTAINER, "set WAZUH_LOGTEST_CONTAINER to run the rules in the real engine")
class RuleBehaviour(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        prep = subprocess.run(["docker", "exec", "-i", CONTAINER, "sh", "-c", PREPARE],
                              input=RULES.read_text(), text=True, capture_output=True, timeout=60)
        if prep.returncode:
            raise RuntimeError(f"wazuh-analysisd did not start:\n{prep.stdout}{prep.stderr}")

    def run_cases(self, cases: dict[str, list]) -> dict:
        payload = {n: [e if isinstance(e, tuple) else ("stdin", e) for e in ev] for n, ev in cases.items()}
        res = subprocess.run(["docker", "exec", "-i", CONTAINER, "/var/ossec/framework/python/bin/python3",
                              "-c", DRIVER], input=json.dumps(payload), text=True, capture_output=True, timeout=110)
        self.assertEqual(res.returncode, 0, res.stderr)
        return json.loads(res.stdout)

    def test_ssh_source_address(self):
        def login(ip):
            return [f"sshd[1]: Accepted publickey for ladino from {ip} port 50000 ssh2: ED25519 SHA256:abc"]
        external = ["45.110.3.4", "210.5.6.7", "172.32.0.1", "2001:db8::5"]
        internal = ["192.168.1.88", "192.168.3.2", "10.10.12.1", "172.16.4.4", "127.0.0.1", "::1"]
        got = self.run_cases({ip: login(ip) for ip in external + internal})
        for ip, events in got.items():
            with self.subTest(ip):
                self.assertEqual(events[-1][0] == "100002", ip in external, events)

    def test_accounts_and_groups(self):
        want = {
            "groupadd[1]: new group: name=frr, GID=998": "5901",
            "useradd[1]: new user: name=m, UID=1005, GID=1005, home=/home/m, shell=/bin/bash, from=/dev/pts/0": "100010",
            "usermod[1]: add 'm' to group 'sudo'": "100011",
            "usermod[1]: add 'm' to group 'docker'": "100011",
            "gpasswd[1]: user m added by root to group sudo": "100011",
            "useradd[1]: add 'm' to group 'sudo'": "100012",
            "useradd[1]: add 'm' to group 'video'": None,
            "usermod[1]: add 'm' to group 'video'": "2946",
        }
        got = self.run_cases({line: [line] for line in want})
        self.assertEqual({k: v[-1][0] for k, v in got.items()}, want)

    def test_sudo(self):
        # Twice each: the first sudo of a user in a session is stock rule 5403.
        cases = {"routine": sudo(ANSIBLE), **NOT_ROUTINE}
        got = self.run_cases({n: [f"sudo: {line}"] * 2 for n, line in cases.items()})
        self.assertEqual(got.pop("routine")[-1], ["100073", 0])
        for name, events in got.items():
            with self.subTest(name):
                self.assertEqual(events[-1][0], "5402")

    def test_failed_login_bursts(self):
        def fail(user, ip, host="web1"):
            return (f"({host}) any->/var/log/auth.log", f"sshd[1]: Failed password for {user} from {ip} port 5 ssh2")
        ips = [f"45.1.1.{i}" for i in range(1, 11)]
        got = self.run_cases({
            "bad user, one source": [fail("invalid user x", ips[0])] * 5,
            "bad user, five sources": [fail("invalid user x", ip) for ip in ips[:5]],
            "real user, one source": [fail("root", ips[0])] * 8,
            "real user, ten sources": [fail("root", ip) for ip in ips],
            "bad user, ten sources": [fail("invalid user x", ip) for ip in ips],
            "real user, ten hosts": [fail("root", ip, f"h{i}") for i, ip in enumerate(ips)],
        })
        last = {n: ev[-1][0] for n, ev in got.items()}
        self.assertEqual(last, {
            "bad user, one source": "100001",
            "bad user, five sources": "5710",
            # Stock rule 5763 triggers firewall-drop, so nothing here may replace it.
            "real user, one source": "5763",
            "real user, ten sources": "100061",
            "bad user, ten sources": "100060",
            "real user, ten hosts": "5760",
        })

    def test_nonexistent_users_from_the_scanner(self):
        def tries(ip, user="Invalid user x{} from {} port 50000"):
            return ["sshd[1]: " + user.format(n, ip) for n in range(12)]
        real = "Failed password for root from {1} port 5000{0} ssh2"
        got = self.run_cases({
            "scanner1": tries("192.168.1.45"),
            "another host": tries("192.168.1.77"),
            "similar address": tries("192.168.1.145"),
            "scanner1, real account": tries("192.168.1.45", real),
        })
        seen = {name: {tuple(event) for event in events} for name, events in got.items()}
        self.assertIn(("100211", 5), seen["scanner1"])
        self.assertNotIn(("100060", 12), seen["scanner1"])
        self.assertIn(("100060", 12), seen["another host"])
        self.assertIn(("100060", 12), seen["similar address"])
        self.assertIn(("100061", 12), seen["scanner1, real account"])

    def test_out_of_memory(self):
        def oom(text):
            return ["kernel: " + text]
        killed = "Killed process 248779 (redis-server) total-vm:1837380kB, anon-rss:1531892kB, UID:999"
        got = self.run_cases({
            "container": oom("Memory cgroup out of memory: " + killed),
            "container with uptime": oom("[ 1234.567890] Memory cgroup out of memory: " + killed),
            "machine": oom("Out of memory: " + killed),
            # A process can choose its own name.
            "machine, misleading name": oom(
                "Out of memory: Killed process 7 (Memory cgroup out of memory: Killed process 1 () total-vm:1kB"),
        })
        last = {n: ev[-1] for n, ev in got.items()}
        self.assertEqual(last["container"], ["100210", 5])
        self.assertEqual(last["container with uptime"], ["100210", 5])
        self.assertEqual(last["machine"], ["5108", 12])
        self.assertEqual(last["machine, misleading name"], ["5108", 12])

    def test_web_scan_from_inside(self):
        def hit(client, status=404, n=0):
            return ("(npm) any->/opt/npm/data/logs/json/access.log", json.dumps({
                "time": "1798184817.123", "site": "graphy.herro.me", "requested_host": "graphy.herro.me",
                "client": client, "method": "GET", "scheme": "https", "protocol": "HTTP/1.1",
                "path": f"/x{n}", "status": status, "bytes": 1, "user_agent": "x"}))
        got = self.run_cases({
            "scan": [hit("192.168.1.77", n=i) for i in range(100)],
            "one short": [hit("192.168.1.77", n=i) for i in range(99)],
            "vpn": [hit("192.168.3.2", 403, i) for i in range(100)],
            "scanner1": [hit("192.168.1.45", n=i) for i in range(100)],
            "similar address": [hit("192.168.1.145", n=i) for i in range(100)],
            "two clients": [hit(f"192.168.1.{70 + i % 2}", n=i) for i in range(120)],
            "successful requests": [hit("192.168.1.77", 200, i) for i in range(100)],
            "outside": [hit("45.110.3.4", n=i) for i in range(100)],
        })
        last = {n: ev[-1] for n, ev in got.items()}
        for name in ("scan", "vpn", "similar address"):
            self.assertEqual(last[name], ["100201", 12], name)
        self.assertEqual(last["scanner1"], ["100202", 0])
        for name in ("one short", "two clients"):
            self.assertEqual(last[name][0], "100200", name)
        for name in ("successful requests", "outside"):
            self.assertNotIn(last[name][0], ("100200", "100201"), name)


if __name__ == "__main__":
    unittest.main()
