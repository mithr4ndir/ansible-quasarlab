"""Hardening settings of several roles, and the certificate renewal.

The tasks are read from the roles and rendered with Ansible's own Templar and
Conditional, so a change to a role is what these tests see.
"""

from __future__ import annotations

import base64
import json
import re
import ssl
from pathlib import Path

import pytest
import yaml
from ansible.parsing.dataloader import DataLoader
from ansible.playbook.conditional import Conditional
from ansible.template import Templar

REPO = Path(__file__).resolve().parents[1]


def load(path: str):
    return yaml.safe_load((REPO / path).read_text())


def task(tasks: list, name: str) -> dict:
    found = [t for t in tasks if t.get("name") == name]
    assert len(found) == 1, name
    return found[0]


def render(expr, variables: dict):
    return Templar(loader=DataLoader(), variables=variables).template(expr)


def applies(when, variables: dict) -> bool:
    conditional = Conditional(loader=DataLoader())
    conditional.when = when if isinstance(when, list) else [when]
    return conditional.evaluate_conditional(Templar(loader=DataLoader(), variables=variables), variables)


def api_ciphers() -> str:
    edit = task(load("roles/wazuh_manager/tasks/main.yml"), "Allow only current ciphers on the Wazuh API")
    block = render(edit["ansible.builtin.blockinfile"]["block"], load("roles/wazuh_manager/defaults/main.yml"))
    assert edit["notify"] == "Restart wazuh-manager"
    return yaml.safe_load(block)["https"]["ssl_ciphers"]


def test_the_wazuh_api_offers_only_forward_secret_authenticated_ciphers():
    # wazuh_apid.py passes the value through .upper().
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.set_ciphers(api_ciphers().upper())
    names = [c["name"] for c in context.get_ciphers() if c["protocol"] != "TLSv1.3"]
    assert sorted(names) == sorted(api_ciphers().split(":"))
    assert names and all(re.match(r"ECDHE-RSA-.*(GCM|CHACHA20)", n) for n in names)


@pytest.mark.parametrize("current, changes", [("all", True), ("loopback-only", False)])
def test_the_backup_servers_take_mail_from_themselves_only(current, changes):
    tasks = load("roles/pbs/tasks/main.yml")
    change = task(tasks, "Take mail from this host only")
    assert change["ansible.builtin.command"] == "postconf -e inet_interfaces=loopback-only"
    assert applies(change["when"], {"pbs_postfix_interfaces": {"stdout": current + "\n"}}) is changes
    restart = task(tasks, "Restart Postfix")
    assert restart["ansible.builtin.systemd"] == {"name": "postfix", "state": "restarted"}
    assert tasks.index(restart) > tasks.index(change)


@pytest.mark.parametrize("weak, changes", [(["AES128-CBC", "NONE"], True), ([], False)])
def test_truenas_has_no_weak_ssh_ciphers(weak, changes):
    change = task(load("roles/truenas/tasks/main.yml"), "Turn off the weak SSH ciphers")
    config = {"truenas_ssh_raw": {"stdout": json.dumps({"tcpport": 22, "weak_ciphers": weak})}}
    assert applies(change["when"], config) is changes
    argv = [render(a, {}) for a in change["ansible.builtin.command"]["argv"]]
    payload = argv[3] if isinstance(argv[3], dict) else json.loads(argv[3])
    assert argv[:3] == ["midclt", "call", "ssh.update"] and payload == {"weak_ciphers": []}


KUBELET, ARGOCD = load("playbooks/k8s_serving_certs.yml")


def test_kubelets_are_renewed_one_at_a_time_between_gates():
    assert KUBELET["serial"] == 1 and KUBELET["any_errors_fatal"] is True
    names = [t["name"] for t in KUBELET["tasks"]]
    gates = [i for i, t in enumerate(KUBELET["tasks"])
             if t.get("ansible.builtin.import_tasks") == "tasks/k8s_reboot_gates.yml"]
    assert len(gates) == 2 and gates[0] < names.index("Renew it") < gates[1]


def test_a_failed_renewal_puts_the_old_pair_back_and_stops():
    rescue = task(KUBELET["tasks"], "Renew it")["rescue"]
    assert 'mv "$f.old" "$f"' in rescue[0]["ansible.builtin.shell"]
    assert "ansible.builtin.fail" in rescue[-1]


@pytest.mark.parametrize("play, name, register", [
    (KUBELET, "Check how long the kubelet certificate is valid", "k8s_kubelet_cert"),
    (ARGOCD, "Check how long it is valid", "argocd_cert_check"),
])
@pytest.mark.parametrize("stdout, due, fails", [
    ("Certificate will expire", True, False),
    ("Certificate will not expire", False, False),
    ("", False, True),
])
def test_only_a_readable_answer_decides(play, name, register, stdout, due, fails):
    check = task(play["tasks"], name)
    answer = {register: {"stdout": stdout, "rc": 1}}
    assert applies(check["changed_when"], answer) is due
    assert applies(check["failed_when"], answer) is fails


def test_only_the_certificate_is_taken_out_of_the_argocd_secret():
    block = task(ARGOCD["tasks"], "Renew it")["block"]
    argv = render(task(block, "Remove the old pair from the secret")["ansible.builtin.command"]["argv"],
                  {"k8s_kubectl": ["kubectl"], "argocd_namespace": "argocd"})
    patch = json.loads(argv[-1]) if isinstance(argv[-1], str) else argv[-1]
    assert patch == [{"op": "remove", "path": "/data/tls.crt"}, {"op": "remove", "path": "/data/tls.key"}]


def test_the_private_key_of_argocd_is_never_read():
    text = (REPO / "playbooks/k8s_serving_certs.yml").read_text()
    assert "jsonpath={.data.tls\\\\.crt}" in text and "jsonpath={.data.tls\\\\.key" not in text
    assert render("{{ x | b64decode }}", {"x": base64.b64encode(b"a").decode()}) == "a"


def test_the_weekly_scans_are_on():
    defaults = load("roles/scanner/defaults/main.yml")
    assert defaults["scanner_nmap_timer_enabled"] and defaults["scanner_openvas_timer_enabled"]
