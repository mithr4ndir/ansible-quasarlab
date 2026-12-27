"""Lets pytest, and so CI, run the shell tests of the KVM check-in."""
import subprocess
from pathlib import Path


def test_oob_heartbeat_shell_tests_pass():
    script = Path(__file__).with_suffix(".sh")
    result = subprocess.run(
        ["sh", script.as_posix()], capture_output=True, text=True, timeout=60, check=False
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert "all passed" in result.stdout
