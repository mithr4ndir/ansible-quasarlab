"""Tests for the Linode GPU reaper. Run like the other tests in this role."""

from __future__ import annotations

import os
import re
import subprocess
from pathlib import Path

import pytest
import yaml

ROLE = Path(__file__).resolve().parents[1]
SCRIPT = ROLE.parent / "cmd_center" / "files" / "linode_gpu" / "linode_gpu_job.py"
CREDENTIAL = yaml.safe_load((ROLE / "defaults" / "main.yml").read_text())["uptime_kuma_linode_reaper_credential"]


def unit() -> str:
    text = (ROLE / "templates" / "linode-gpu-reaper.service.j2").read_text()
    return text.replace("{{ uptime_kuma_linode_reaper_credential }}", CREDENTIAL)


def tasks() -> list[dict]:
    return yaml.safe_load((ROLE / "tasks" / "linode_reaper.yml").read_text())


def test_script_source_exists() -> None:
    [copy] = [t for t in tasks() if "ansible.builtin.copy" in t]
    src = copy["ansible.builtin.copy"]["src"].replace("{{ role_path }}", str(ROLE))
    assert Path(src).resolve() == SCRIPT and SCRIPT.is_file()


def test_only_expired_vms_are_reaped() -> None:
    assert "linode_gpu_job.py reap'" in unit()
    assert "--all" not in unit()


def test_token_comes_only_from_the_encrypted_credential() -> None:
    assert re.search(rf"^LoadCredentialEncrypted=linode_token:{re.escape(CREDENTIAL)}$", unit(), re.M)
    assert not re.search(r"^(Environment|EnvironmentFile|LoadCredential|SetCredential)=", unit(), re.M)


def test_timer_waits_for_the_token() -> None:
    enable = tasks()[-1]
    assert enable["ansible.builtin.systemd"]["name"] == "linode-gpu-reaper.timer"
    assert enable["when"] == "uptime_kuma_reaper_credential.stat.exists"


def test_command_passes_the_credential_as_the_token(tmp_path: Path) -> None:
    """Run the real ExecStart shell line, with a stand-in for python3."""
    line = re.search(r"^ExecStart=/bin/sh -c '(.*)'$", unit(), re.M).group(1).replace("$$", "$")
    fake = tmp_path / "python3"
    fake.write_text('#!/bin/sh\necho "$LINODE_TOKEN|$*"\n')
    fake.chmod(0o755)
    (tmp_path / "linode_token").write_text("not-a-real-token")
    out = subprocess.run(["/bin/sh", "-c", line.replace("/usr/bin/python3", str(fake))],
                         env={**os.environ, "CREDENTIALS_DIRECTORY": str(tmp_path)},
                         capture_output=True, text=True, check=True).stdout.strip()
    assert out == "not-a-real-token|-I /usr/local/lib/linode-gpu-reaper/linode_gpu_job.py reap"


def test_only_a_linode_outage_is_not_a_failure() -> None:
    [code] = re.findall(r"^API_DOWN = (\d+)$", SCRIPT.read_text(), re.M)
    assert re.findall(r"^SuccessExitStatus=(.*)$", unit(), re.M) == [code]


def test_run_ends_before_the_next_timer_tick() -> None:
    limit = int(re.search(r"^TimeoutStartSec=(\d+)$", unit(), re.M).group(1))
    timer = (ROLE / "templates" / "linode-gpu-reaper.timer.j2").read_text()
    assert "OnCalendar=*:0/10" in timer and limit < 600


if __name__ == "__main__":
    raise SystemExit(pytest.main([__file__]))
