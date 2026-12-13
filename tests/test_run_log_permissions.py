"""Run logs must not be readable by every local user (#262).

They hold full --diff output, so a task that forgets no_log prints its secret
there. Vector still has to read them, through the adm group.
"""

from __future__ import annotations

import grp
import os
import re
import stat
import subprocess
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]
LIB = REPO / "scripts" / "lib" / "run-log.sh"
WRAPPERS = sorted((REPO / "scripts").glob("run-*.sh"))


def prepare(directory: Path, log: Path, then: str = "true") -> subprocess.CompletedProcess:
    return subprocess.run(
        ["bash", "-c", f'umask 0002; source "$1"; prepare_run_log "$2" "$3" && {then}',
         "bash", str(LIB), str(directory), str(log)],
        capture_output=True, text=True, timeout=30, check=False)


def mode(path: Path) -> int:
    return stat.S_IMODE(path.stat().st_mode)


@pytest.mark.parametrize("existing", [False, True])
def test_only_owner_and_group_can_read(tmp_path, existing):
    directory, log = tmp_path / "logs", tmp_path / "logs" / "security-1.log"
    if existing:  # what is on command-center1 today
        directory.mkdir()
        directory.chmod(0o755)
        log.write_text("earlier line\n")
        log.chmod(0o644)
    proc = prepare(directory, log, 'echo "run output" >> "$3"')
    assert proc.returncode == 0, proc.stderr
    assert mode(directory) & 0o777 == 0o750
    assert mode(log) == 0o640
    assert log.read_text() == ("earlier line\n" if existing else "") + "run output\n"


def test_log_belongs_to_adm_so_vector_can_read_it(tmp_path):
    adm = grp.getgrnam("adm").gr_gid
    if adm not in os.getgroups():
        pytest.skip("this user is not in adm, so it cannot hand files to adm")
    directory, log = tmp_path / "logs", tmp_path / "logs" / "security-1.log"
    assert prepare(directory, log).returncode == 0
    assert directory.stat().st_gid == adm
    assert log.stat().st_gid == adm


def test_umask_does_not_leak_into_the_playbook_run(tmp_path):
    proc = prepare(tmp_path / "logs", tmp_path / "logs" / "a.log", "umask")
    assert proc.stdout.strip() == "0002"


def test_failure_to_create_the_log_is_reported(tmp_path):
    blocker = tmp_path / "file"
    blocker.write_text("")
    assert prepare(blocker / "logs", blocker / "logs" / "a.log").returncode != 0


@pytest.mark.parametrize("wrapper", WRAPPERS, ids=lambda p: p.name)
def test_every_wrapper_secures_its_log_before_writing_to_it(wrapper):
    text = wrapper.read_text()
    secured = text.index('prepare_run_log "$LOG_DIR" "$LOGFILE"')
    first_write = re.search(r'(?:>>|tee -a) "\$LOGFILE"', text)
    assert first_write and secured < first_write.start()
