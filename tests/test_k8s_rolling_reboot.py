"""The rolling reboot must stop for every state that could cost etcd its quorum.

Nothing here runs the playbook. Each gate's own `until` or `that`
is evaluated with ansible-core's templar against output in the format the real
commands print, so a gate that would pass a bad cluster fails here. The HAProxy
gate is a shell pipeline, so that one is executed, with journalctl stubbed.

The sample lines were captured on 2026-12-12: kubectl, qm and HAProxy from the
lab, etcdctl from a throwaway 3-member etcd 3.5.24 with one member stopped.
"""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

import pytest
import yaml

pytest.importorskip("ansible")
from ansible.parsing.dataloader import DataLoader  # noqa: E402
from ansible.playbook.conditional import Conditional  # noqa: E402
from ansible.plugins.loader import init_plugin_loader  # noqa: E402
from ansible.template import Templar  # noqa: E402

REPO = Path(__file__).resolve().parent.parent
PLAY = yaml.safe_load((REPO / "playbooks/k8s_rolling_reboot.yml").read_text())[0]
GATES = yaml.safe_load((REPO / "playbooks/tasks/k8s_reboot_gates.yml").read_text())
BLOCK = next(task for task in PLAY["tasks"] if "block" in task)

NODES = ["k8cluster1", "k8cluster2", "k8cluster3"]
HERE = "k8cluster2"
BOOT = "e949e7bf-19ad-4468-a1b2-f8709a9f124c"
REBOOT_STARTED = 1797108600  # 2026-12-12T20:50:00Z
MUTATORS = {"Cordon the node", "Drain the node", "Reboot the node and wait for SSH", "Uncordon the node"}

init_plugin_loader([])


def task(name: str, tasks: list = PLAY["tasks"] + GATES + BLOCK["block"] + BLOCK["rescue"]) -> dict:
    return next(t for t in tasks if t["name"].startswith(name))


def variables(item: dict, **extra) -> dict:
    return {
        "groups": {"k8s": NODES, "lb": ["nginx1", "nginx2"], "proxmox": ["pve", "pve2"]},
        "hostvars": {HERE: {"ansible_host": "192.168.1.89"}},
        "inventory_hostname": HERE,
        "kubeconfig_path": "/home/ladino/.kube/config",
        "k8s_boot_id": {"stdout": BOOT},
        "k8s_gate_since": 0,
        "ansible_check_mode": False,
        **PLAY["vars"],
        **item.get("vars", {}),
        **extra,
    }


def render(value, item: dict, **extra):
    return Templar(loader=DataLoader(), variables=variables(item, **extra)).template(value)


def passes(conditions, item: dict, **extra) -> bool:
    values = variables(item, **extra)
    conditional = Conditional(loader=DataLoader())
    conditional.when = conditions if isinstance(conditions, list) else [conditions]
    return conditional.evaluate_conditional(Templar(loader=DataLoader(), variables=values), values)


def gate(name: str, stdout: str, rc: int = 0, **extra) -> bool:
    item = task(name)
    result = {"rc": rc, "stdout": stdout, "stdout_lines": stdout.splitlines()}
    return passes(item["until"], item, **{item["register"]: result}, **extra)


# --- nodes -------------------------------------------------------------------

NODES_OK = f"""\
k8cluster1   True   <none>   c0ea4375-494a-45de-b777-77a0cffd5914
k8cluster2   True   <none>   {BOOT}
k8cluster3   True   <none>   51289b54-b464-4539-8e48-a583a9f5a751"""


def node_gate(stdout: str, **extra) -> bool:
    return gate("Gate on every node Ready", stdout, **extra)


def test_node_gate_passes_a_healthy_cluster():
    assert node_gate(NODES_OK)


@pytest.mark.parametrize(
    "bad",
    [
        NODES_OK.replace("k8cluster3   True", "k8cluster3   Unknown"),
        NODES_OK.replace("k8cluster1   True", "k8cluster1   False"),
        NODES_OK.replace("k8cluster3   True   <none>", "k8cluster3   True   true"),
        NODES_OK.replace("k8cluster2   True   <none>", "k8cluster2   True   true"),
        "\n".join(NODES_OK.splitlines()[:2]),
        NODES_OK + "\nk8cluster4   False   <none>   0",
        NODES_OK.replace(BOOT, "00000000-0000-0000-0000-000000000000"),
        "",
    ],
    ids=["unknown", "not-ready", "other-cordoned", "self-cordoned", "missing", "extra", "status-from-old-boot", "empty"],
)
def test_node_gate_stops(bad):
    assert not node_gate(bad)


def test_node_gate_stops_when_kubectl_fails():
    assert not node_gate(NODES_OK, rc=1)


def test_after_the_reboot_only_this_node_may_be_cordoned():
    cordoned = NODES_OK.replace("k8cluster2   True   <none>", "k8cluster2   True   true")
    assert node_gate(cordoned, k8s_gate_cordoned=[HERE])
    both = cordoned.replace("k8cluster3   True   <none>", "k8cluster3   True   true")
    assert not node_gate(both, k8s_gate_cordoned=[HERE])


# --- static pods -------------------------------------------------------------

PODS_OK = """\
k8cluster1   etcd             true   2026-12-12T20:40:29Z
k8cluster2   etcd             true   2026-12-12T20:51:10Z
k8cluster3   etcd             true   2026-12-12T20:51:29Z
k8cluster1   kube-apiserver   true   2026-12-12T20:52:01Z
k8cluster2   kube-apiserver   true   2026-12-12T20:51:10Z
k8cluster3   kube-apiserver   true   2026-12-12T20:51:29Z"""


def pod_gate(stdout: str, since: int = REBOOT_STARTED) -> bool:
    return gate("Gate on the etcd and kube-apiserver", stdout, k8s_gate_since=since)


def test_pod_gate_passes_and_ignores_the_age_of_other_nodes_pods():
    assert pod_gate(PODS_OK)  # k8cluster1's etcd predates the reboot
    assert pod_gate(PODS_OK, since=0)


@pytest.mark.parametrize(
    "bad",
    [
        PODS_OK.replace("k8cluster3   etcd             true", "k8cluster3   etcd             false"),
        PODS_OK.replace("k8cluster2   kube-apiserver   true", "k8cluster2   kube-apiserver   false"),
        PODS_OK.replace("k8cluster2   kube-apiserver   true   2026-12-12T20:51", "k8cluster2   kube-apiserver   true   2026-12-12T20:49"),
        "\n".join(PODS_OK.splitlines()[:-1]),
        "",
    ],
    ids=["other-etcd-down", "own-apiserver-down", "started-before-reboot", "missing", "empty"],
)
def test_pod_gate_stops(bad):
    assert not pod_gate(bad)


# --- API server and etcd -----------------------------------------------------


def test_api_gate_asks_this_node_and_not_the_vip():
    item = task("Gate on this node's own API server")
    argv = render(item["ansible.builtin.command"]["argv"], item)
    assert "--server=https://192.168.1.89:6443" in argv
    assert gate(item["name"], "ok")
    assert not gate(item["name"], "", rc=1)


def members(*names, **learner) -> str:
    rows = [{"ID": 1, "name": n, "clientURLs": ["https://x:2379"]} for n in names]
    if learner:
        rows[-1].update(learner)
    return json.dumps({"header": {}, "members": rows})


def test_member_gate():
    name = "Gate on the etcd member list"
    assert gate(name, members(*NODES))
    assert not gate(name, members(*NODES[:2]))
    assert not gate(name, members(*NODES, isLearner=True))
    assert not gate(name, members(*NODES, "stranger"))
    assert not gate(name, "", rc=1)


def test_etcd_health_gate():
    name = "Gate on every etcd member healthy"
    good = [{"endpoint": f"https://{n}:2379", "health": True, "took": "2ms"} for n in NODES]
    bad = good[:2] + [{"endpoint": "x", "health": False, "error": "context deadline exceeded"}]
    assert gate(name, json.dumps(good))
    assert not gate(name, json.dumps(bad), rc=1)
    assert not gate(name, json.dumps(bad))
    assert not gate(name, json.dumps(good[:2]))


def test_etcdctl_runs_in_this_nodes_pod():
    item = task("Gate on every etcd member healthy")
    argv = render(item["ansible.builtin.command"]["argv"], item)
    assert argv[:2] == ["kubectl", "--kubeconfig=/home/ladino/.kube/config"]
    assert f"etcd-{HERE}" in argv and "--cluster" in argv


# --- HAProxy -----------------------------------------------------------------

UP = "Server k8s-api-backend/{} is UP, reason: Layer4 check passed, check duration: 0ms."
DOWN = '[WARNING]  (927) : Server k8s-api-backend/{} is DOWN, reason: Layer4 connection problem, info: "refused"'
LOADED = "[NOTICE]   (899) : Loading success."


def haproxy(tmp_path, log: list[str], since: int = 0, active: bool = True) -> bool:
    item = task("Read the backend state HAProxy reports")
    (tmp_path / "log").write_text("".join(line + "\n" for line in log))
    for stub, body in {"journalctl": f'cat "{tmp_path}/log"', "systemctl": f"exit {0 if active else 3}"}.items():
        (tmp_path / stub).write_text(f"#!/bin/sh\n{body}\n")
        (tmp_path / stub).chmod(0o755)
    run = subprocess.run(
        ["/bin/bash", "-c", render(item["ansible.builtin.shell"], item, k8s_gate_since=since)],
        env={"PATH": f"{tmp_path}:/usr/bin:/bin"},
        capture_output=True,
        text=True,
        timeout=20,
    )
    return gate(item["name"], run.stdout, rc=run.returncode, k8s_gate_since=since)


def test_haproxy_gate_before_the_reboot(tmp_path):
    assert haproxy(tmp_path, [LOADED])
    assert haproxy(tmp_path, [LOADED, DOWN.format("k8cluster1"), UP.format("k8cluster1")])
    assert not haproxy(tmp_path, [LOADED, DOWN.format("k8cluster1")])
    assert not haproxy(tmp_path, [LOADED, UP.format("k8cluster1"), DOWN.format("k8cluster1")])


def test_haproxy_reload_clears_an_old_down(tmp_path):
    assert haproxy(tmp_path, [LOADED, DOWN.format("k8cluster1"), LOADED])


def test_haproxy_gate_after_the_reboot_needs_a_new_up_line(tmp_path):
    down, up = DOWN.format(HERE), UP.format(HERE)
    assert haproxy(tmp_path, [down, up], since=REBOOT_STARTED)
    assert not haproxy(tmp_path, [down], since=REBOOT_STARTED)
    assert not haproxy(tmp_path, [UP.format("k8cluster3")], since=REBOOT_STARTED)
    assert not haproxy(tmp_path, [], since=REBOOT_STARTED)


def test_haproxy_gate_stops_when_haproxy_is_not_running(tmp_path):
    assert not haproxy(tmp_path, [LOADED], active=False)


def test_an_unreachable_load_balancer_is_a_failure():
    assert task("Read the backend state HAProxy reports")["ignore_unreachable"] is True
    item = task("Gate on every load balancer having answered")
    that = item["ansible.builtin.assert"]["that"]
    assert passes(that, item, k8s_haproxy={"results": [{"rc": 0}, {"rc": 0}]})
    assert not passes(that, item, k8s_haproxy={"results": [{"rc": 0}, {"unreachable": True}]})


# --- placement ---------------------------------------------------------------

QM = "      VMID NAME                 STATUS     MEM(MB)    BOOTDISK(GB) PID\n"


def qm(**hosts) -> dict:
    return {
        "results": [
            {
                "item": host,
                "stdout": QM
                + "".join(f"       1{i:02} {vm:<20} {state:<10} 16384  150.00 31{i:02}\n" for i, (vm, state) in enumerate(vms)),
            }
            for host, vms in hosts.items()
        ]
    }


def up(*names):
    return [(name, "running") for name in names]


def placement(listing: dict, ack: str = "") -> tuple[bool, bool]:
    extra = {"k8s_qm_list": listing, "k8s_rolling_reboot_ack_shared_host": ack}
    checks = [task("Check that every control-plane node was found"), task("Check that no Proxmox host runs")]
    return tuple(passes(c["ansible.builtin.assert"]["that"], c, **extra) for c in checks)


TODAY = qm(pve=up("npm", NODES[0]), pve2=up("wazuh", *NODES[1:]))


def test_todays_placement_stops_until_that_host_is_named():
    assert placement(TODAY) == (True, False)
    assert placement(TODAY, ack="pve2") == (True, True)
    assert placement(TODAY, ack="pve") == (True, False)


def test_placement_message_names_the_host_and_its_nodes():
    item = task("Check that no Proxmox host runs")
    text = render(item["ansible.builtin.assert"]["fail_msg"], item, k8s_qm_list=TODAY)
    assert "'pve2': ['k8cluster2', 'k8cluster3']" in text
    assert "-e k8s_rolling_reboot_ack_shared_host=pve2" in text


def test_guests_only_lets_the_k8s_window_past_a_shared_host():
    # The k8s window failed here on 2026-12-16 11:30Z with exactly this placement.
    def shared_host_check(**extra) -> bool:
        item = task("Check that no Proxmox host runs")
        return passes(item["ansible.builtin.assert"]["that"], item, k8s_qm_list=TODAY, **extra)

    assert shared_host_check() is False
    assert shared_host_check(k8s_rolling_reboot_guests_only=True) is True
    assert shared_host_check(k8s_rolling_reboot_guests_only=False) is False


def rolling_reboot_play_vars(playbook: str) -> dict:
    """Load a playbook the way ansible-playbook does and return the rolling reboot play's vars."""
    from ansible.playbook import Playbook
    from ansible.vars.manager import VariableManager

    loader = DataLoader()
    book = Playbook.load(str(REPO / "playbooks" / playbook), variable_manager=VariableManager(loader=loader), loader=loader)
    plays = [p for p in book.get_plays() if p.get_name() == PLAY["name"]]
    assert len(plays) == 1
    return plays[0].vars


def test_the_k8s_window_runs_the_rolling_reboot_guests_only():
    # The import's vars must win over the play's own default of false.
    assert rolling_reboot_play_vars("maintenance-window.yml")["k8s_rolling_reboot_guests_only"] is True


def test_a_hand_run_keeps_the_shared_host_check():
    assert rolling_reboot_play_vars("k8s_rolling_reboot.yml")["k8s_rolling_reboot_guests_only"] is False


def test_spread_placement_passes():
    assert placement(qm(pve=up(NODES[0]), pve2=up(NODES[1]), pve3=up(NODES[2]))) == (True, True)


@pytest.mark.parametrize(
    "listing",
    [
        qm(pve=up(NODES[0]), pve2=up(NODES[1])),
        qm(pve=up(NODES[0]), pve2=up(NODES[1]) + [(NODES[2], "stopped")]),
        qm(pve=[], pve2=[]),
    ],
    ids=["missing", "stopped", "nothing-listed"],
)
def test_unaccounted_placement_stops(listing):
    assert placement(listing)[0] is False


# --- play structure ----------------------------------------------------------


def test_one_node_at_a_time_and_any_failure_stops_the_run():
    assert PLAY["hosts"] == "k8s"
    assert PLAY["serial"] == 1
    assert PLAY["any_errors_fatal"] is True
    for item in PLAY["tasks"] + GATES + BLOCK["block"]:
        assert "ignore_errors" not in item, item["name"]
        assert "failed_when" not in item, item["name"]


def test_sequence():
    names = [t["name"] for t in PLAY["tasks"]]
    assert names.index("Gate the cluster before touching this node") < names.index(BLOCK["name"])
    assert [t["name"] for t in BLOCK["block"]] == [
        "Cordon the node",
        "Stop the SQLite apps on this node",
        "Drain the node",
        "Start the SQLite apps on another node",
        "Record when the reboot starts",
        "Reboot the node and wait for SSH",
        "Gate the cluster after the reboot",
        "Uncordon the node",
        "Let the cluster settle before the next node",
    ]


@pytest.mark.parametrize(
    "required, force, check, acts",
    [(True, False, False, True), (False, True, False, True), (False, "false", False, False), (True, True, True, False)],
)
def test_node_is_only_touched_when_needed_and_never_in_check_mode(required, force, check, acts):
    extra = {
        "k8s_reboot_required": {"stat": {"exists": required}},
        "k8s_rolling_reboot_force": force,
        "ansible_check_mode": check,
    }
    assert passes(BLOCK["when"], BLOCK, **extra) is acts


def test_changes_only_happen_inside_the_guarded_block():
    outside = [t["name"] for t in PLAY["tasks"] + GATES if t["name"] in MUTATORS]
    assert outside == []
    assert MUTATORS <= {t["name"] for t in BLOCK["block"]}
    for item in PLAY["tasks"] + GATES:
        if {"ansible.builtin.command", "ansible.builtin.shell"} & item.keys():
            # Without check_mode: false a gate is skipped under --check.
            assert item["check_mode"] is False, item["name"]
            assert item["changed_when"] is False, item["name"]


def test_drain_command():
    item = task("Drain the node")
    assert render(item["ansible.builtin.command"]["argv"], item)[2:] == [
        "drain",
        HERE,
        "--ignore-daemonsets",
        "--delete-emptydir-data",
        "--timeout=600s",
    ]


def test_kubectl_runs_on_the_control_node():
    for item in GATES + BLOCK["block"]:
        if "k8s_kubectl" in str(item.get("ansible.builtin.command", "")):
            assert item["delegate_to"] == "localhost", item["name"]


@pytest.mark.parametrize("cordoned", [True, False])
def test_failure_message_says_whether_the_node_is_left_cordoned(cordoned):
    item = BLOCK["rescue"][-1]
    text = render(
        item["ansible.builtin.fail"]["msg"],
        item,
        ansible_failed_task={"name": "Drain the node"},
        k8s_cordon={"failed": not cordoned, "rc": int(not cordoned)},
    )
    assert 'Stopped at "Drain the node" on k8cluster2' in text
    assert (f"{HERE} IS LEFT CORDONED" in text) is cordoned
    assert (f"kubectl uncordon {HERE}" in text) is cordoned
