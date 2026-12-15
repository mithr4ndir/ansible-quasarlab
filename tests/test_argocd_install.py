"""Guard the Argo CD install task against falling back to client-side apply.

Run from the repo root with the pinned runner:
    uv run --with pytest --with pyyaml --with "ansible-core==2.16.3" \
        pytest tests/test_argocd_install.py

From Argo CD 3.3 the ApplicationSet CRD is larger than the 262144 byte limit on
annotations (340601 bytes as compact JSON in v3.3.19, 387270 in v3.6.6), so a
client-side apply, which stores the whole object in the last-applied
annotation, fails on it. Upstream requires server-side apply with conflicts
forced for every upgrade from 3.3 on. These tests fail if the task loses either
setting, or if the version stops being a pinned v3 tag.
"""

import re
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[1]
TASKS = ROOT / "roles/k8s/argocd/tasks/main.yml"
GROUP_VARS = ROOT / "group_vars/all/main.yml"
PLAYBOOK = ROOT / "playbooks/cmd_center.yml"


def install_task():
    tasks = yaml.safe_load(TASKS.read_text())
    matches = [t for t in tasks if t.get("name") == "Install Argo CD HA manifests"]
    assert len(matches) == 1, "expected exactly one install task"
    return matches[0]["kubernetes.core.k8s"]


def test_install_uses_server_side_apply_with_forced_conflicts():
    args = install_task()
    assert args.get("apply") is True
    ssa = args.get("server_side_apply") or {}
    assert ssa.get("force_conflicts") is True
    assert ssa.get("field_manager"), "a named field manager keeps ownership readable"


def test_install_source_is_the_pinned_ha_manifest():
    src = install_task()["src"]
    assert src == (
        "https://raw.githubusercontent.com/argoproj/argo-cd/"
        "{{ argocd_version }}/manifests/ha/install.yaml"
    )


def test_version_is_a_pinned_v3_release_tag():
    version = yaml.safe_load(GROUP_VARS.read_text())["argocd_version"]
    # A branch name or "stable" would make the install move on its own.
    assert re.fullmatch(r"v3\.\d+\.\d+", version), version


def test_role_can_run_alone_with_its_tag():
    plays = yaml.safe_load(PLAYBOOK.read_text())
    entries = [
        r for p in plays for r in (p.get("roles") or [])
        if isinstance(r, dict) and r.get("role") == "k8s/argocd"
    ]
    assert len(entries) == 1
    assert "argocd" in entries[0].get("tags", [])


def test_haproxy_rolls_without_a_surge_pod_after_the_install():
    # 3 haproxy replicas, required anti-affinity per hostname, 3 nodes: a surge
    # pod can never schedule, and with the default 25% strategy maxUnavailable
    # rounds to 0, so the 3.1.16 rollout deadlocked on 2026-12-13.
    tasks = yaml.safe_load(TASKS.read_text())
    names = [t.get("name") for t in tasks]
    matches = [
        (i, t["kubernetes.core.k8s"]) for i, t in enumerate(tasks)
        if (t.get("kubernetes.core.k8s") or {}).get("name") == "argocd-redis-ha-haproxy"
    ]
    assert len(matches) == 1, "expected exactly one haproxy strategy task"
    index, args = matches[0]
    assert index > names.index("Install Argo CD HA manifests"), (
        "must run after the install so a rollout already stuck also resumes"
    )
    assert args["kind"] == "Deployment"
    rolling = args["definition"]["spec"]["strategy"]["rollingUpdate"]
    assert rolling["maxSurge"] == 0
    assert rolling["maxUnavailable"] == 1


def _k8s_task(tasks, name):
    matches = [t for t in tasks if t.get("name") == name]
    assert len(matches) == 1, f"expected exactly one task named {name!r}"
    return tasks.index(matches[0]), matches[0]["kubernetes.core.k8s"]


def test_custom_stylesheet_is_wired_end_to_end():
    # argocd-server serves /shared/app, so ui.cssurl ./custom/<key> only
    # resolves if the ConfigMap key, the mount path and the URL all agree.
    # A mismatch on any one gives a 404 for the CSS and a silently unstyled UI.
    tasks = yaml.safe_load(TASKS.read_text())
    names = [t.get("name") for t in tasks]
    install = names.index("Install Argo CD HA manifests")

    i_cm, cm = _k8s_task(tasks, "Publish the Argo CD UI custom stylesheet")
    i_url, url = _k8s_task(tasks, "Point the Argo CD UI at the custom stylesheet")
    i_mnt, mnt = _k8s_task(tasks, "Mount the custom stylesheet into argocd-server")
    for index in (i_cm, i_url, i_mnt):
        assert index > install, "must run after the install, which would otherwise own nothing to merge into"

    configmap = cm["definition"]
    (key,) = configmap["data"].keys()
    assert "files/argocd-custom-styles.css" in configmap["data"][key]

    assert url["name"] == "argocd-cm" and url["state"] == "patched"
    assert url["definition"]["data"]["ui.cssurl"] == f"./custom/{key}"

    assert mnt["name"] == "argocd-server" and mnt["state"] == "patched"
    pod = mnt["definition"]["spec"]["template"]["spec"]
    (container,) = pod["containers"]
    assert container["name"] == "argocd-server"
    (mount,) = container["volumeMounts"]
    assert mount["mountPath"] == "/shared/app/custom"
    assert "subPath" not in mount, "a subPath mount never sees ConfigMap updates"
    (volume,) = pod["volumes"]
    assert volume["name"] == mount["name"]
    assert volume["configMap"]["name"] == configmap["metadata"]["name"]


def test_custom_stylesheet_is_well_formed():
    css = (ROOT / "roles/k8s/argocd/files/argocd-custom-styles.css").read_text()
    body = re.sub(r"/\*.*?\*/", "", css, flags=re.S)
    assert "/*" not in body and "*/" not in body, "unterminated comment"
    depth = 0
    for ch in body:
        depth += {"{": 1, "}": -1}.get(ch, 0)
        assert 0 <= depth <= 1, "unbalanced or nested braces"
    assert depth == 0
    assert "sliding-panel__wrapper" in body
    assert "application-operation-state__message" in body
