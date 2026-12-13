"""Every rendered Vector config passes a full `vector validate`, sinks included.

Run from the repo root with the pinned runner and the pinned Vector on PATH:
    uv run --with pytest --with pyyaml --with jinja2 --with "ansible-core==2.16.3" \
        pytest -rs tests/test_vector_full_validate.py

`vector test` only builds transforms, and `vector validate --no-environment`
skips sink construction, so neither catches a sink the engine refuses to start.
That is how 0.57.0 took command-center1 down: it rejected the Loki label
templates at sink build time (template confinement). This test builds every
component, without healthchecks, for each host shape the role renders, so a
pin bump that breaks startup fails here instead of on the fleet.

It skips when vector is not on PATH. Check `vector --version` matches
vector_version in roles/monitoring/vector/defaults/main.yml before trusting it.
"""

from __future__ import annotations

import shutil
import subprocess
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent))

import test_npm_traffic_pipeline as npm  # noqa: E402
import test_vector_noise_filter as noise  # noqa: E402

pytestmark = pytest.mark.skipif(
    shutil.which("vector") is None, reason="vector binary not on PATH")

HOSTS = [
    ("pve", ["proxmox", "linux"]),
    ("k8cluster1", ["k8s", "linux"]),
    ("wazuh", ["security", "linux"]),
    ("plain", ["linux"]),
]


def validate(config: Path, data_dir: Path) -> subprocess.CompletedProcess:
    text = config.read_text()
    assert "\ndata_dir: /var/lib/vector\n" in "\n" + text, "data_dir line moved; update this test"
    config.write_text(("\n" + text).replace(
        "\ndata_dir: /var/lib/vector\n", f"\ndata_dir: {data_dir}\n", 1).lstrip("\n"))
    return subprocess.run(
        ["vector", "validate", "--skip-healthchecks", str(config)],
        capture_output=True, text=True, timeout=120, check=False)


@pytest.mark.parametrize(("host", "groups"), HOSTS, ids=[h for h, _ in HOSTS])
def test_host_config_builds_every_component(tmp_path, host, groups):
    config = noise.render(tmp_path, host, groups)
    proc = validate(config, tmp_path)
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert "Validated" in proc.stdout


def test_npm_config_builds_every_component(tmp_path):
    config = tmp_path / "npm.yaml"
    config.write_text(npm.render(["linux"], **npm.npm_vars()))
    proc = validate(config, tmp_path)
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert "Validated" in proc.stdout
