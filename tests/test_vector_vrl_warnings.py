"""Every rendered Vector config compiles its VRL without warnings.

Vector 0.63 printed four `warning[E620]: can't abort infallible function` blocks
from the host `remap` transform at every start (once from the unit's
ExecStartPre `vector validate`, once from the service): `split!` on a value
already known to be a string, and `match!` on `unit`, which the `??` chain
before it makes a string. The `!` there aborts nothing; it only adds noise to
the journal and hides a warning that would matter.

Run from the repo root with the pinned runner and the pinned Vector on PATH:
    uv run --with pytest --with pyyaml --with jinja2 --with "ansible-core==2.16.3" \
        pytest -rs tests/test_vector_vrl_warnings.py

It skips when vector is not on PATH, like test_vector_full_validate.py.
"""

from __future__ import annotations

import shutil
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent))

import test_npm_traffic_pipeline as npm  # noqa: E402
import test_vector_full_validate as full  # noqa: E402
import test_vector_noise_filter as noise  # noqa: E402

pytestmark = pytest.mark.skipif(
    shutil.which("vector") is None, reason="vector binary not on PATH")


def assert_no_vrl_warnings(proc) -> None:
    out = proc.stdout + proc.stderr
    assert proc.returncode == 0, out
    assert "VRL compilation warning" not in out, out
    assert "warning[E" not in out, out


@pytest.mark.parametrize(("host", "groups"), full.HOSTS, ids=[h for h, _ in full.HOSTS])
def test_host_vrl_compiles_without_warnings(tmp_path, host, groups):
    assert_no_vrl_warnings(full.validate(noise.render(tmp_path, host, groups), tmp_path))


def test_npm_vrl_compiles_without_warnings(tmp_path):
    config = tmp_path / "npm.yaml"
    config.write_text(npm.render(["linux"], **npm.npm_vars()))
    assert_no_vrl_warnings(full.validate(config, tmp_path))
