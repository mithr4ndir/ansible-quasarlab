"""playbooks/k8s_etcd_metrics.yml opens etcd's metrics listener without harm.

etcd was never monitored (k8s-argocd #244): kubeadm binds its metrics to
127.0.0.1:2381. The playbook rewrites that one flag in each static pod manifest,
one member at a time, and records it in kubeadm-config so `kubeadm upgrade`
keeps it.

The fixtures are the live files from 2026-12-13: /etc/kubernetes/manifests/etcd.yaml
(kept verbatim as .txt, so ansible-lint does not restyle kubeadm's indentation)
on k8cluster1 (etcd 3.6.6) and the kubeadm-config ClusterConfiguration
(kubeadm v1.35.12, v1beta4). Neither holds key material, only file paths.
"""

from __future__ import annotations

import re
from pathlib import Path

import yaml
from ansible.parsing.dataloader import DataLoader
from ansible.template import Templar

REPO = Path(__file__).resolve().parents[1]
PLAYBOOK = REPO / "playbooks" / "k8s_etcd_metrics.yml"
PLAYS = yaml.safe_load(PLAYBOOK.read_text())
ROLLOUT, KUBEADM = PLAYS
FIXTURES = REPO / "tests" / "fixtures" / "etcd_metrics"
MANIFEST = (FIXTURES / "etcd-k8cluster1.manifest.txt").read_text()
CLUSTER_CONFIG = (FIXTURES / "cluster-configuration.yaml").read_text()
URL = ROLLOUT["vars"]["k8s_etcd_metrics_url"]


def task(play: dict, name_part: str) -> dict:
    hits = [t for t in play["tasks"] if name_part in t.get("name", "")]
    assert len(hits) == 1, (name_part, [t.get("name") for t in hits])
    return hits[0]


def template(expr, variables: dict):
    return Templar(loader=DataLoader(), variables=variables).template(expr)


def apply_replace(text: str) -> str:
    """ansible.builtin.replace is Python re.subn with MULTILINE."""
    args = task(ROLLOUT, "Serve etcd metrics on every interface")["ansible.builtin.replace"]
    replacement = template(args["replace"], {"k8s_etcd_metrics_url": URL})
    return re.compile(args["regexp"], re.MULTILINE).sub(replacement, text)


def test_fixture_is_the_kubeadm_default():
    assert "    - --listen-metrics-urls=http://127.0.0.1:2381\n" in MANIFEST


def test_edit_changes_only_the_metrics_flag():
    new = apply_replace(MANIFEST)
    assert "    - --listen-metrics-urls=http://0.0.0.0:2381\n" in new
    diff = [(a, b) for a, b in zip(MANIFEST.splitlines(), new.splitlines()) if a != b]
    assert diff == [("    - --listen-metrics-urls=http://127.0.0.1:2381",
                     "    - --listen-metrics-urls=http://0.0.0.0:2381")]
    # Still a valid pod, and the probes kubeadm points at 127.0.0.1:2381 still
    # land on the listener, which now binds every interface.
    pod = yaml.safe_load(new)
    assert pod["kind"] == "Pod"
    container = pod["spec"]["containers"][0]
    ports = {p["name"]: p["containerPort"] for p in container["ports"]}
    for kind in ("livenessProbe", "readinessProbe", "startupProbe"):
        probe = container[kind]["httpGet"]
        assert (probe["host"], ports[probe["port"]]) == ("127.0.0.1", 2381), kind


def test_edit_is_idempotent():
    once = apply_replace(MANIFEST)
    assert apply_replace(once) == once


def test_flag_count_assertion_sees_the_fixture_line():
    """Evaluated through Ansible's templating, escapes included."""
    check = task(ROLLOUT, "exactly one metrics flag")
    import base64
    variables = {"k8s_etcd_manifest_raw": {"content": base64.b64encode(MANIFEST.encode()).decode()}}
    flags = template(check["vars"]["flags"], variables)
    assert flags == ["    - --listen-metrics-urls=http://127.0.0.1:2381"]
    doubled = MANIFEST + "    - --listen-metrics-urls=http://127.0.0.1:2381\n"
    variables = {"k8s_etcd_manifest_raw": {"content": base64.b64encode(doubled.encode()).decode()}}
    assert len(template(check["vars"]["flags"], variables)) == 2


def test_no_backup_lands_in_the_manifests_directory():
    """The kubelet runs every file there; a backup would be a second etcd."""
    replace = task(ROLLOUT, "Serve etcd metrics on every interface")["ansible.builtin.replace"]
    assert replace["backup"] is False
    copy = task(ROLLOUT, "Keep a copy of the manifest")["ansible.builtin.copy"]
    assert not copy["dest"].startswith("/etc/kubernetes/manifests")


def test_one_member_at_a_time_behind_the_gates():
    assert ROLLOUT["serial"] == 1 and ROLLOUT["any_errors_fatal"] is True
    names = [t.get("name", "") for t in ROLLOUT["tasks"]]
    edit = names.index("Serve etcd metrics on every interface")
    gates = [i for i, t in enumerate(ROLLOUT["tasks"])
             if t.get("ansible.builtin.import_tasks") == "tasks/k8s_reboot_gates.yml"]
    assert len(gates) == 2 and gates[0] < edit < gates[1]
    wait = names.index("Wait for the kubelet to restart this etcd member, and for it to be ready")
    probe = names.index("Check the metrics answer on the node address")
    assert edit < wait < probe < gates[1]
    for t in (ROLLOUT["tasks"][wait], ROLLOUT["tasks"][probe]):
        assert "not ansible_check_mode" in t["when"]


def kubeadm_vars(cluster_config: str) -> dict:
    v = dict(KUBEADM["vars"])
    v["k8s_kubeadm_config"] = {"stdout": cluster_config}
    return v


def new_config(cluster_config: str) -> dict:
    return template("{{ k8s_cluster_config_new }}", kubeadm_vars(cluster_config))


def test_kubeadm_config_gains_the_flag_and_nothing_else():
    old = yaml.safe_load(CLUSTER_CONFIG)
    new = new_config(CLUSTER_CONFIG)
    assert new["etcd"]["local"]["extraArgs"] == [{"name": "listen-metrics-urls", "value": URL}]
    assert new["etcd"]["local"]["dataDir"] == old["etcd"]["local"]["dataDir"]
    new_rest = {k: v for k, v in new.items() if k != "etcd"}
    old_rest = {k: v for k, v in old.items() if k != "etcd"}
    assert new_rest == old_rest


def test_kubeadm_config_keeps_other_args_and_replaces_an_old_value():
    cfg = yaml.safe_load(CLUSTER_CONFIG)
    cfg["etcd"]["local"]["extraArgs"] = [
        {"name": "quota-backend-bytes", "value": "8589934592"},
        {"name": "listen-metrics-urls", "value": "http://127.0.0.1:2381"},
    ]
    new = new_config(yaml.safe_dump(cfg))
    assert new["etcd"]["local"]["extraArgs"] == [
        {"name": "quota-backend-bytes", "value": "8589934592"},
        {"name": "listen-metrics-urls", "value": URL},
    ]


def test_kubeadm_config_write_is_skipped_once_done():
    write = task(KUBEADM, "Write the metrics flag into kubeadm-config")
    first = kubeadm_vars(CLUSTER_CONFIG)
    assert template("{{ " + write["when"] + " }}", first) is True
    done = yaml.safe_dump(new_config(CLUSTER_CONFIG))
    assert template("{{ " + write["when"] + " }}", kubeadm_vars(done)) is False


def test_kubeadm_config_written_is_parseable_v1beta4():
    rendered = template("{{ k8s_cluster_config_new | to_nice_yaml(indent=2) }}", kubeadm_vars(CLUSTER_CONFIG))
    parsed = yaml.safe_load(rendered)
    assert parsed["apiVersion"] == "kubeadm.k8s.io/v1beta4"
    assert parsed["kind"] == "ClusterConfiguration"
    assert parsed["controlPlaneEndpoint"] == "192.168.1.20:6443"
