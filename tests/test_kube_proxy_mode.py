"""Drive playbooks/k8s_kube_proxy_mode.yml's own expressions through Ansible.

Run from the repo root with the pinned runner:
    uv run --with pytest --with pyyaml --with "ansible-core==2.16.3" \
        pytest tests/test_kube_proxy_mode.py

The play vars and the `when:` / `assert` conditions are rendered with
Ansible's Templar and Conditional, against the registered results a real run
would produce. tests/fixtures/kube_proxy/config.conf is the live kube-proxy
config.conf from 2026-12-13 (mode: ipvs).

What must hold:
- nftables is refused while calico-node runs anything older than 3.32, because
  Calico before 3.32 does not follow kube-proxy into nftables mode.
- the ConfigMap rewrite changes the mode and nothing else.
- a run that finds the mode already set changes nothing.
"""

from __future__ import annotations

from pathlib import Path

import pytest
import yaml

ansible = pytest.importorskip("ansible")
from ansible.parsing.dataloader import DataLoader  # noqa: E402
from ansible.playbook.conditional import Conditional  # noqa: E402
from ansible.plugins.loader import init_plugin_loader  # noqa: E402
from ansible.template import Templar  # noqa: E402

init_plugin_loader()

ROOT = Path(__file__).resolve().parents[1]
PLAYBOOK = ROOT / "playbooks/k8s_kube_proxy_mode.yml"
LIVE_CONFIG = (ROOT / "tests/fixtures/kube_proxy/config.conf").read_text()


def plays():
    return yaml.safe_load(PLAYBOOK.read_text())


def first_play():
    return plays()[0]


def task(play, name):
    matches = [t for t in play["tasks"] if t.get("name") == name]
    assert len(matches) == 1, name
    return matches[0]


def calico_result(image):
    return {"resources": [{"spec": {"template": {"spec": {"containers": [
        {"name": "calico-node", "image": image}]}}}}]}


def variables(mode="nftables", calico="quay.io/calico/node:v3.32.4", config=LIVE_CONFIG):
    v = dict(first_play()["vars"])
    v.update(
        k8s_kube_proxy_mode=mode,
        k8s_kube_proxy_calico=calico_result(calico),
        k8s_kube_proxy_cm={"resources": [{"data": {"config.conf": config}}]},
        ansible_check_mode=False,
    )
    return v


def render(expr, v):
    return Templar(loader=DataLoader(), variables=v).template(expr)


def holds(conditions, v):
    c = Conditional(loader=DataLoader())
    c.when = conditions if isinstance(conditions, list) else [conditions]
    return c.evaluate_conditional(Templar(loader=DataLoader(), variables=v), v)


def calico_gate(v):
    return holds(task(first_play(), "Refuse nftables mode before Calico 3.32")
                 ["ansible.builtin.assert"]["that"], v)


@pytest.mark.parametrize("image,ok", [
    ("docker.io/calico/node:v3.30.2", False),   # live today
    ("docker.io/calico/node:v3.31.7", False),
    ("quay.io/calico/node:v3.32.0", True),
    ("quay.io/calico/node:v3.32.4", True),     # ansible-quasarlab#302
    ("quay.io/calico/node:v3.33.1", True),
    ("quay.io/calico/node:v3.4.0", False),     # 3.4 < 3.32, not a string compare
])
def test_nftables_needs_calico_3_32(image, ok):
    assert calico_gate(variables(calico=image)) is ok


def test_rollback_to_ipvs_is_not_gated_on_calico():
    assert calico_gate(variables(mode="ipvs", calico="docker.io/calico/node:v3.30.2"))


@pytest.mark.parametrize("mode", ["nftables", "iptables", "ipvs"])
def test_rewrite_changes_only_the_mode(mode):
    v = variables(mode=mode)
    new = yaml.safe_load(render("{{ k8s_kube_proxy_new_config }}", v))
    old = yaml.safe_load(LIVE_CONFIG)
    assert new["mode"] == mode
    assert {k: x for k, x in new.items() if k != "mode"} == \
        {k: x for k, x in old.items() if k != "mode"}
    # strictARP stays, and the IPVS block is untouched.
    assert new["ipvs"]["strictARP"] is True


def test_rewrite_is_a_single_line_edit():
    new = render("{{ k8s_kube_proxy_new_config }}", variables())
    diff = [(a, b) for a, b in zip(LIVE_CONFIG.splitlines(), new.splitlines()) if a != b]
    assert diff == [("mode: ipvs", "mode: nftables")]
    assert len(new.splitlines()) == len(LIVE_CONFIG.splitlines())


def test_mode_line_guard_passes_on_the_live_config():
    guard = task(first_play(), "Check the ConfigMap has exactly one mode line")
    assert holds(guard["ansible.builtin.assert"]["that"], variables())


def test_mode_line_guard_refuses_a_config_without_one():
    guard = task(first_play(), "Check the ConfigMap has exactly one mode line")
    broken = LIVE_CONFIG.replace("mode: ipvs\n", "")
    with pytest.raises(Exception):
        # The from_yaml(...).mode lookup fails, or the count check is false.
        assert holds(guard["ansible.builtin.assert"]["that"], variables(config=broken))


def test_patch_and_restart_only_when_the_mode_differs():
    play = first_play()
    patch = task(play, "Set the mode in the kube-proxy ConfigMap")
    assert holds(patch["when"], variables(mode="nftables"))
    assert not holds(patch["when"], variables(mode="ipvs"))
    # The restart is a handler notified by the patch, so an unchanged ConfigMap
    # never restarts kube-proxy, and it is flushed before the node checks.
    handlers = [h for h in play["handlers"] if h["name"] == patch["notify"]]
    assert len(handlers) == 1
    assert handlers[0]["kubernetes.core.k8s"]["wait"] is True
    assert play["tasks"][-1].get("ansible.builtin.meta") == "flush_handlers"


def test_default_mode_is_nftables_in_both_plays():
    for play in plays():
        assert play["vars"]["k8s_kube_proxy_mode"] == "nftables"


def test_node_checks_cover_both_directions():
    node_play = plays()[1]
    assert node_play["hosts"] == "k8s"
    names = [t["name"] for t in node_play["tasks"]]
    assert "Check the node left IPVS for nftables" in names
    assert "Check the node is back in IPVS mode" in names
    for t in node_play["tasks"]:
        if "ansible.builtin.command" in t:
            assert t.get("changed_when") is False
            assert t.get("check_mode") is False


def test_not_wired_into_any_routine_playbook():
    # Switching the data path must stay an operator action, never a side effect
    # of cmd_center.yml or site.yml.
    for path in [ROOT / "site.yml", *sorted((ROOT / "playbooks").glob("*.yml"))]:
        if path.name == PLAYBOOK.name:
            continue
        assert "k8s_kube_proxy_mode" not in path.read_text(), path
