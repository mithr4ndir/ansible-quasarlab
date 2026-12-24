"""Keep .github/renovate.json5 in step with the pins it tracks.

Run from the repo root with the pinned runner:
    uv run --with pytest --with pyyaml --with "ansible-core==2.16.3" \
        pytest tests/test_renovate_config.py

Renovate itself is validated with renovate-config-validator and a local
dry-run lookup (see the PR that added this file). These tests guard the parts
that silently go stale: the Kubernetes minor cap, which is a literal in the
config, and the `# renovate:` annotations, which only work directly above the
line they describe.
"""

import re
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[1]
CONFIG = ROOT / ".github/renovate.json5"
GROUP_VARS = ROOT / "group_vars/all/main.yml"

ANNOTATION = re.compile(r"^# renovate: datasource=\S+ depName=\S+")


def kube_minor():
    version = yaml.safe_load(GROUP_VARS.read_text())["kube_version"]
    match = re.fullmatch(r"1\.(\d+)\.\d+-[0-9.]+", version)
    assert match, f"kube_version {version!r} lost the <x.y.z>-<revision> shape Renovate matches"
    return int(match.group(1))


def kube_rule_text():
    text = CONFIG.read_text()
    start = text.index("matchDepNames: ['kubernetes/kubernetes'],\n      allowedVersions:")
    return text[start:start + 200]


def test_kubernetes_cap_is_the_next_minor_exactly():
    # kubeadm upgrades one minor at a time. A cap left behind after an upgrade
    # would hide the next minor; a cap two ahead would propose a double jump.
    cap = re.search(r"allowedVersions: '<1\.(\d+)\.0'", kube_rule_text())
    assert cap, "the kubernetes rule must cap versions as '<1.N.0'"
    assert int(cap.group(1)) == kube_minor() + 2, (
        f"kube_version is 1.{kube_minor()}, so the cap must be '<1.{kube_minor() + 2}.0'"
    )


def test_kubernetes_major_is_never_proposed():
    text = CONFIG.read_text()
    assert re.search(
        r"matchDepNames: \['kubernetes/kubernetes'\],\s*matchUpdateTypes: \['major'\],\s*enabled: false",
        text,
    )


def annotated(path):
    """Map each annotated variable to its annotation line."""
    lines = (ROOT / path).read_text().splitlines()
    found = {}
    for above, line in zip(lines, lines[1:]):
        if ANNOTATION.match(above):
            name = line.split(":", 1)[0]
            assert name.endswith("_version") or name.endswith("_image"), (
                f"{path}: annotation above {line!r} is not above a *_version or *_image line"
            )
            found[name] = above
    return found


def test_tracked_pins_are_annotated_directly_above():
    group_vars = annotated("group_vars/all/main.yml")
    assert "argoproj/argo-cd" in group_vars["argocd_version"]
    assert "projectcalico/calico" in group_vars["calico_version"]
    node_exporter = annotated("roles/monitoring/node_exporter/defaults/main.yml")
    # The release tags are v1.2.3 and the pin is 1.2.3, used in a download URL.
    assert "extractVersion=^v(?<version>.+)$" in node_exporter["node_exporter_version"]
    freenas = annotated("roles/pve/freenas_iscsi/defaults/main.yml")
    assert "datasource=deb depName=freenas-proxmox versioning=deb registryUrl=" in (
        freenas["freenas_proxmox_version"]
    )


def test_opnsense_firmware_is_not_tracked():
    assert annotated("roles/opnsense/defaults/main.yml") == {}
