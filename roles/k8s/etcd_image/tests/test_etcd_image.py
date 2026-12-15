"""Tests for roles/k8s/etcd_image: the etcd static pod image bump.

Run with the pinned runner from the repo root (AGENTS.md, "Validation").
Expressions and conditions are rendered with Ansible's own Templar. Fixtures
are real, from k8cluster1 on 2026-12-15: the etcd static pod manifest (paths
to certificates only, no key material), `endpoint health --cluster -w json`
and `endpoint status -w json`.
"""

from __future__ import annotations

import base64
import json
import re
from pathlib import Path

import pytest
import yaml

ROLE = Path(__file__).resolve().parent.parent
REPO = ROLE.parents[2]
FIX = Path(__file__).resolve().parent / "fixtures"
DEFAULTS = yaml.safe_load((ROLE / "defaults" / "main.yml").read_text())
TASKS = yaml.safe_load((ROLE / "tasks" / "main.yml").read_text())
PLAYBOOK = yaml.safe_load((REPO / "playbooks" / "k8s_etcd_image.yml").read_text())
MANIFEST = (FIX / "etcd.yaml.k8cluster1").read_text()
HEALTH = (FIX / "health_k8cluster1.json").read_text()
STATUS = (FIX / "status_k8cluster1.json").read_text()


def render(expr, variables: dict):
    from ansible.parsing.dataloader import DataLoader
    from ansible.template import Templar

    return Templar(loader=DataLoader(), variables=variables).template(expr)


def task(name: str) -> dict:
    found = [t for t in TASKS if t["name"] == name]
    assert len(found) == 1, name
    return found[0]


def names() -> list[str]:
    return [t["name"] for t in TASKS]


def current_from(manifest: str) -> str:
    expr = task("Work out the running etcd image tag")["ansible.builtin.set_fact"]["k8s_etcd_image_current"]
    raw = {"content": base64.b64encode(manifest.encode()).decode()}
    return render(expr, {**DEFAULTS, "k8s_etcd_image_manifest_raw": raw}).strip()


def assert_holds(t: dict, variables: dict) -> bool:
    return all(render("{{ %s }}" % c, variables) is True for c in t["ansible.builtin.assert"]["that"])


def test_target_is_at_least_3_6_11() -> None:
    # kubeadm v1.37.4 moves etcd to 3.7.0-0, and etcd rolls 3.6 to 3.7 only
    # from 3.6.11 on. 3.6.17 is the newest 3.6 patch on 2026-12-15.
    assert DEFAULTS["k8s_etcd_image_tag"] == "3.6.17-0"
    assert DEFAULTS["k8s_etcd_image_repository"] == "registry.k8s.io/etcd"


def test_reads_the_running_tag_from_the_real_manifest() -> None:
    assert current_from(MANIFEST) == "3.6.8-0"


def test_unknown_manifest_reads_as_empty() -> None:
    assert current_from(MANIFEST.replace("registry.k8s.io/etcd", "example.org/etcd")) == ""


@pytest.mark.parametrize(("current", "ok"), [
    ("3.6.8-0", True),     # 8 < 17 as versions, though "3.6.8" > "3.6.17" as strings
    ("3.6.17-0", True),
    ("3.7.0-0", False),    # a downgrade
    ("3.6.20-0", False),
    ("", False),
])
def test_refuses_unknown_or_downgrade(current: str, ok: bool) -> None:
    t = task("Refuse a manifest this role does not understand, or a downgrade")
    assert assert_holds(t, {**DEFAULTS, "k8s_etcd_image_current": current}) is ok


def health_ok(stdout: str) -> bool:
    t = task("Refuse to restart a member unless every member is healthy")
    return assert_holds(t, {"k8s_etcd_image_health_before": {"stdout": stdout}})


def test_health_gate_on_real_output() -> None:
    assert health_ok(HEALTH)
    rows = json.loads(HEALTH)
    rows[1]["health"] = False
    assert not health_ok(json.dumps(rows))
    assert not health_ok(json.dumps(json.loads(HEALTH)[:2]))


def test_replace_changes_only_the_image_line() -> None:
    r = task("Point the static pod at the new etcd image")["ansible.builtin.replace"]
    v = {**DEFAULTS, "k8s_etcd_image_current": "3.6.8-0"}
    regexp = render(r["regexp"], v)
    new, n = re.subn(regexp, render(r["replace"], v), MANIFEST, flags=re.MULTILINE)
    assert n == 1
    diff = [(a, b) for a, b in zip(MANIFEST.splitlines(), new.splitlines()) if a != b]
    assert diff == [("    image: registry.k8s.io/etcd:3.6.8-0", "    image: registry.k8s.io/etcd:3.6.17-0")]
    # A second run finds nothing to replace.
    v2 = {**DEFAULTS, "k8s_etcd_image_current": "3.6.17-0"}
    assert re.subn(render(r["regexp"], v2), "x", MANIFEST, flags=re.MULTILINE)[1] == 0


def wait_ok(name: str, reg: str, stdout: str, rc: int = 0) -> bool:
    t = task(name)
    return render("{{ %s }}" % t["until"], {**DEFAULTS, reg: {"rc": rc, "stdout": stdout}}) is True


def test_wait_for_version_on_real_output() -> None:
    name = "Wait until this member runs the new version"
    assert not wait_ok(name, "k8s_etcd_image_status", STATUS)
    assert wait_ok(name, "k8s_etcd_image_status", STATUS.replace('"version":"3.6.8"', '"version":"3.6.17"'))
    assert not wait_ok(name, "k8s_etcd_image_status", "", rc=1)


def test_wait_for_health_on_real_output() -> None:
    name = "Wait until every member is healthy again"
    assert wait_ok(name, "k8s_etcd_image_health_after", HEALTH)
    assert not wait_ok(name, "k8s_etcd_image_health_after", HEALTH.replace('"health":true', '"health":false', 1))
    assert not wait_ok(name, "k8s_etcd_image_health_after", "", rc=1)


def test_snapshot_and_pull_come_before_the_edit() -> None:
    n = names()
    edit = n.index("Point the static pod at the new etcd image")
    for before in ("Refuse to restart a member unless every member is healthy",
                   "Take an encrypted etcd snapshot from this member first",
                   "Stop unless the snapshot succeeded",
                   "Pull the new etcd image before the member stops",
                   "Keep the current manifest outside the manifests directory"):
        assert n.index(before) < edit, before


def test_backup_is_outside_the_manifests_directory() -> None:
    dest = render(task("Keep the current manifest outside the manifests directory")["ansible.builtin.copy"]["dest"],
                  {**DEFAULTS, "k8s_etcd_image_current": "3.6.8-0"})
    assert dest == "/root/k8s-upgrade-backup/etcd.yaml.3.6.8-0"
    assert not dest.startswith("/etc/kubernetes/manifests")


def test_check_mode_reads_health_but_not_snapshot_result() -> None:
    assert task("Read the health of every etcd member before touching this one")["check_mode"] is False
    for name in ("Read how the snapshot ended", "Stop unless the snapshot succeeded"):
        assert "not ansible_check_mode" in task(name)["when"]


def test_playbook_one_member_at_a_time() -> None:
    (play,) = PLAYBOOK
    assert (play["hosts"], play["serial"], play["any_errors_fatal"]) == ("k8s", 1, True)
    assert play["roles"] == ["k8s/etcd_image"]


def test_waits_skip_in_check_mode() -> None:
    # --check on k8cluster1 (2026-12-15) failed in the first wait: the edit
    # reports changed, and the skipped kubectl exec has no JSON to parse.
    for name in ("Wait until this member runs the new version", "Wait until every member is healthy again"):
        when = task(name)["when"]
        assert "k8s_etcd_image_edited is changed" in when
        assert "not ansible_check_mode" in when
