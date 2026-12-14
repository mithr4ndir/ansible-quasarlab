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


def test_apply_replaces_objects_from_the_verified_file():
    args = one("kubernetes.core.k8s")
    assert args["src"] == one("ansible.builtin.get_url")["dest"]
    assert args.get("force") is True
    # apply or server_side_apply would bring back the stale-field problem.
    assert "apply" not in args
    assert "server_side_apply" not in args


def test_apply_waits_for_the_rollout():
    args = one("kubernetes.core.k8s")
    assert args.get("wait") is True
    assert int(args.get("wait_timeout", 0)) >= 600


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
