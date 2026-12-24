"""Guard the Calico install task: pinned manifest, verified download, replace.

Run from the repo root with the pinned runner:
    uv run --with pytest --with pyyaml --with "ansible-core==2.16.3" \
        pytest tests/test_calico_install.py

Calico was installed in 2025-07 with a kubectl client-side apply. A strategic
merge patch (what this task did before) or a server-side apply of a newer
manifest keeps list entries the new manifest drops, because the old field
manager still owns them: a server-side dry-run of the 3.32.4 DaemonSet against
the live cluster on 2026-12-13 kept the renamed mount-bpffs init container on
the 3.30.2 image. Replacing each object leaves exactly the manifest. These
tests fail if the task stops replacing, stops verifying the download, or if the
version stops being a pinned release tag.
"""

import re
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[1]
TASKS = ROOT / "roles/k8s/cni/tasks/main.yml"
GROUP_VARS = ROOT / "group_vars/all/main.yml"
PLAYBOOK = ROOT / "playbooks/cmd_center.yml"


def tasks():
    return yaml.safe_load(TASKS.read_text())


def one(module):
    matches = [t for t in tasks() if module in t]
    assert len(matches) == 1, f"expected exactly one {module} task"
    return matches[0][module]


def group_vars():
    return yaml.safe_load(GROUP_VARS.read_text())


def test_version_is_a_pinned_v3_release_tag():
    version = group_vars()["calico_version"]
    # A branch name such as master would make the install move on its own.
    assert re.fullmatch(r"v3\.\d+\.\d+", version), version


def test_version_is_tested_on_kubernetes_1_36():
    # 1.36 needs Calico 3.32 or later; 3.30 and 3.31 stop at 1.35.
    major, minor, _ = (int(x) for x in group_vars()["calico_version"][1:].split("."))
    assert (major, minor) >= (3, 32)


def test_version_is_tested_on_kubernetes_1_37():
    # Kubernetes 1.37 needs Calico 3.33 or later (tested on 1.35 to 1.37);
    # 3.32 stops at 1.36. The cluster goes to 1.37.4 next.
    major, minor, _ = (int(x) for x in group_vars()["calico_version"][1:].split("."))
    assert (major, minor) >= (3, 33)


def test_pin_is_the_manifest_that_was_verified():
    # sha256 of manifests/calico.yaml at v3.33.1, downloaded 2026-12-15.
    assert group_vars()["calico_version"] == "v3.33.1"
    assert group_vars()["calico_manifest_sha256"] == (
        "3368e62807b949438842e31f46c9b6df741731b4c755d0a622dd062b2cb20495")


def test_manifest_checksum_is_a_sha256():
    assert re.fullmatch(r"[0-9a-f]{64}", group_vars()["calico_manifest_sha256"])


def test_download_is_the_versioned_manifest_with_its_checksum():
    args = one("ansible.builtin.get_url")
    assert args["url"] == (
        "https://raw.githubusercontent.com/projectcalico/calico/"
        "{{ calico_version }}/manifests/calico.yaml"
    )
    assert args["checksum"] == "sha256:{{ calico_manifest_sha256 }}"
    # A versioned path means an old download can never stand in for a new one.
    assert "{{ calico_version }}" in args["dest"]


def test_download_also_runs_in_check_mode():
    # Without it, --check skips the download and the apply fails on a missing file.
    task = [t for t in tasks() if "ansible.builtin.get_url" in t][0]
    assert task.get("check_mode") is False


def apply_block():
    blocks = [t for t in tasks() if "block" in t]
    assert len(blocks) == 1
    return blocks[0]


def block_task(name):
    matches = [t for t in apply_block()["block"] if t["name"] == name]
    assert len(matches) == 1, name
    return matches[0]


def kubectl_tasks():
    return [
        t for t in apply_block()["block"]
        if "ansible.builtin.command" in t
        and t["ansible.builtin.command"]["argv"][0] == "kubectl"
    ]


def render(expr, variables):
    from ansible.parsing.dataloader import DataLoader
    from ansible.template import Templar

    return Templar(loader=DataLoader(), variables=variables).template(expr)


def test_no_kubernetes_core_k8s_put():
    # kubernetes.core.k8s force: true PUTs without the live resourceVersion,
    # and the PDB and every CRD answer 422 (the 2026-12-14 run failed on the
    # first object). Only kubectl replace, which reads it first, may write.
    names = [list(t) for t in apply_block()["block"]] + [list(t) for t in tasks()]
    assert not any("kubernetes.core.k8s" in keys for keys in names)


def test_writes_are_kubectl_replace_and_create_only():
    verbs = [t["ansible.builtin.command"]["argv"][3:5] for t in kubectl_tasks()]
    for argv in (t["ansible.builtin.command"]["argv"] for t in kubectl_tasks()):
        # apply or server-side apply would bring back the stale-field problem.
        assert "apply" not in argv and "--server-side" not in argv, argv
    assert ["replace", "--dry-run=server"] in verbs
    assert ["create", "--dry-run=server"] in verbs
    assert ["replace", "-f"] in verbs
    assert ["create", "-f"] in verbs


def test_every_write_comes_after_the_dry_run_gate():
    names = [t["name"] for t in apply_block()["block"]]
    gate = names.index("Check the dry-run accepted every object")
    for t in kubectl_tasks():
        argv = t["ansible.builtin.command"]["argv"]
        if "--dry-run=server" in argv:
            assert names.index(t["name"]) < gate
            # The gate also runs under --check, so a check run proves the apply.
            assert t.get("check_mode") is False
            assert t.get("changed_when") is False
        elif argv[3] in ("replace", "create"):
            assert names.index(t["name"]) > gate
            assert "check_mode" not in t, "a real write must skip under --check"


def test_create_runs_before_replace():
    names = [t["name"] for t in apply_block()["block"]]
    assert names.index("Create the Calico objects that do not exist yet") < names.index(
        "Replace the existing Calico objects"
    )


def test_split_sends_live_objects_to_replace_and_new_ones_to_create():
    split = block_task("Split the Calico objects into ones to replace and ones to create")
    facts = split["ansible.builtin.set_fact"]
    a, b, c = ({"kind": "X", "metadata": {"name": n}} for n in "abc")
    live = {"results": [
        {"item": a, "resources": [{"metadata": {"name": "a"}}]},
        {"item": b, "resources": []},
        {"item": c, "resources": [{"metadata": {"name": "c"}}]},
    ]}
    variables = {"calico_live": live}
    assert render(facts["calico_to_replace"], variables) == [a, c]
    assert render(facts["calico_to_create"], variables) == [b]


def gate_ok(replace_lines, create_lines, n_replace, n_create):
    gate = block_task("Check the dry-run accepted every object")
    variables = {
        "calico_dry_replace": {"stdout_lines": replace_lines},
        "calico_dry_create": {"stdout_lines": create_lines},
        "calico_to_replace": [{}] * n_replace,
        "calico_to_create": [{}] * n_create,
    }
    return all(
        render("{{ %s }}" % c, variables) is True
        for c in gate["ansible.builtin.assert"]["that"]
    )


def test_gate_passes_only_when_every_object_is_accepted():
    ok = [
        "poddisruptionbudget.policy/calico-kube-controllers replaced (server dry run)",
        "daemonset.apps/calico-node replaced (server dry run)",
    ]
    new = ["customresourcedefinition.apiextensions.k8s.io/x created (server dry run)"]
    assert gate_ok(ok, new, 2, 1)
    # One object short, on either side, fails the gate.
    assert not gate_ok(ok[:1], new, 2, 1)
    assert not gate_ok(ok, [], 2, 1)
    # A plain (not dry-run) answer is not acceptance.
    assert not gate_ok([ok[0], "daemonset.apps/calico-node replaced"], new, 2, 1)


def test_gate_tolerates_nothing_to_create():
    # The create dry-run is skipped when there is nothing new, so its register
    # has no stdout_lines.
    ok = ["configmap/calico-config replaced (server dry run)"]
    assert gate_ok(ok, [], 1, 0)


def test_dry_runs_read_the_files_the_writes_use():
    argvs = [t["ansible.builtin.command"]["argv"] for t in kubectl_tasks()]
    for verb, f in (("replace", "replace.json"), ("create", "create.json")):
        files = {a[-1] for a in argvs if a[3] == verb}
        assert files == {"{{ calico_tmp.path }}/" + f}, files


def test_apply_waits_for_the_rollout():
    wait = block_task("Wait for the Calico rollout")
    argv = wait["ansible.builtin.command"]["argv"]
    assert "rollout" in argv and "status" in argv
    assert set(wait["loop"]) == {"daemonset/calico-node", "deployment/calico-kube-controllers"}
    timeout = [a for a in argv if a.startswith("--timeout=")]
    assert timeout and int(timeout[0].split("=")[1].rstrip("s")) >= 600


def test_temporary_manifests_are_private_and_removed():
    write = block_task("Write the objects to replace and to create")
    assert write["ansible.builtin.copy"]["mode"] == "0600"
    always = apply_block()["always"]
    assert any(t.get("ansible.builtin.file", {}).get("state") == "absent" for t in always)


def test_tasks_run_once_for_the_cluster():
    for t in tasks():
        assert t.get("run_once") is True, t.get("name")


def test_role_can_run_alone_with_its_tag():
    plays = yaml.safe_load(PLAYBOOK.read_text())
    entries = [
        r for p in plays for r in (p.get("roles") or [])
        if isinstance(r, dict) and r.get("role") == "k8s/cni"
    ]
    assert len(entries) == 1
    assert "calico" in entries[0].get("tags", [])
    bare = [
        r for p in plays for r in (p.get("roles") or []) if r == "k8s/cni"
    ]
    assert not bare, "the untagged entry would run the role twice"
