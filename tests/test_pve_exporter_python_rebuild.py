"""roles/monitoring/pve_exporter: rebuild the pipx venv when python3 moves.

On 2026-12-16 pve2 went Debian 12 -> 13 (python 3.11 -> 3.13). The exporter's
pipx venv still held its packages in lib/python3.11, the service died with
"No module named 'pve_exporter'", and the install task never reran because of
`creates:`. These tests drive the role's own expressions through ansible-core's
templar, with register results shaped like the real stat, slurp and command
modules return, and pyvenv.cfg text as venv writes it.
"""
from __future__ import annotations

import base64
import shlex
import subprocess
import sys
from pathlib import Path

import yaml
from ansible.parsing.dataloader import DataLoader
from ansible.template import Templar

REPO = Path(__file__).resolve().parents[1]
ROLE = REPO / "roles" / "monitoring" / "pve_exporter"

# What `python3 -m venv` wrote on Debian 12 for the venv now on pve2.
PYVENV_311 = (
    "home = /usr/bin\n"
    "include-system-site-packages = false\n"
    "version = 3.11.2\n"
    "executable = /usr/bin/python3.11\n"
    "command = /usr/bin/python3 -m venv /opt/pipx/venvs/prometheus-pve-exporter\n"
)
PYVENV_313 = PYVENV_311.replace("3.11.2", "3.13.5").replace("python3.11", "python3.13")


def tasks() -> list[dict]:
    return yaml.safe_load((ROLE / "tasks" / "main.yml").read_text())


def task(name: str) -> dict:
    hits = [t for t in tasks() if t["name"] == name]
    assert len(hits) == 1, f"expected exactly one task named {name!r}, found {len(hits)}"
    return hits[0]


def slurped(text: str) -> dict:
    return {"content": base64.b64encode(text.encode()).decode(), "encoding": "base64",
            "source": "/opt/pipx/venvs/prometheus-pve-exporter/pyvenv.cfg"}


def decide(system: str, venv_exists: bool, cfg: dict | None) -> tuple[str, str]:
    """Return (venv python, action) the way the role's two set_fact tasks compute them."""
    variables = {
        "pve_exporter_system_python": {"stdout": system + "\n", "rc": 0, "changed": False},
        "pve_exporter_venv_dir": {"stat": {"exists": venv_exists}},
        # A skipped slurp registers no content; that is the venv-missing case.
        "pve_exporter_venv_cfg": cfg if cfg is not None else {"skipped": True, "changed": False},
    }
    templar = Templar(loader=DataLoader(), variables=variables)
    venv_expr = task("Work out the python minor the exporter venv was built with")[
        "ansible.builtin.set_fact"]["pve_exporter_venv_python"]
    venv_python = templar.template(venv_expr)
    templar.available_variables = {**variables, "pve_exporter_venv_python": venv_python}
    action_expr = task("Decide whether the exporter venv needs building")[
        "ansible.builtin.set_fact"]["pve_exporter_pipx_action"]
    return venv_python, templar.template(action_expr)


def test_matching_minor_does_nothing():
    # pve today: Debian 12, venv and system both 3.11.
    assert decide("3.11", True, slurped(PYVENV_311)) == ("3.11", "none")


def test_pve2_after_the_upgrade_rebuilds():
    # pve2 today: venv built on 3.11, system python 3.13.
    assert decide("3.13", True, slurped(PYVENV_311)) == ("3.11", "reinstall")


def test_after_the_rebuild_the_next_run_does_nothing():
    assert decide("3.13", True, slurped(PYVENV_313)) == ("3.13", "none")


def test_missing_venv_installs():
    assert decide("3.13", False, None) == ("", "install")


def test_patch_releases_do_not_rebuild():
    assert decide("3.11", True, slurped(PYVENV_311.replace("3.11.2", "3.11.9"))) == ("3.11", "none")


def test_minor_is_not_matched_as_a_prefix():
    # 3.1 vs 3.13: a startswith-style comparison would call these equal.
    assert decide("3.1", True, slurped(PYVENV_313))[1] == "reinstall"


def test_unreadable_or_versionless_pyvenv_cfg_rebuilds():
    failed_slurp = {"failed": True, "msg": "file not found"}
    assert decide("3.13", True, failed_slurp) == ("", "reinstall")
    no_version = slurped("home = /usr/bin\ninclude-system-site-packages = false\n")
    assert decide("3.13", True, no_version) == ("", "reinstall")


def test_version_info_spelling_is_read_too():
    # virtualenv and uv write version_info rather than version.
    assert decide("3.13", True, slurped("home = /usr/bin\nversion_info = 3.13.5\n")) == ("3.13", "none")


def test_a_real_venv_on_this_machine_parses_to_this_python(tmp_path):
    subprocess.run([sys.executable, "-m", "venv", "--without-pip", str(tmp_path / "v")], check=True)
    cfg = (tmp_path / "v" / "pyvenv.cfg").read_text()
    here = "%d.%d" % sys.version_info[:2]
    assert decide(here, True, slurped(cfg)) == (here, "none")


def test_the_system_python_command_prints_major_minor(tmp_path):
    t = task("Read the system python3 minor version")
    assert t["changed_when"] is False
    assert t["check_mode"] is False
    argv = shlex.split(t["ansible.builtin.command"]["cmd"])
    assert argv[0] == "/usr/bin/python3"
    out = subprocess.run([sys.executable, *argv[1:]], check=True, capture_output=True, text=True).stdout
    assert out == "%d.%d\n" % sys.version_info[:2]


def test_install_and_reinstall_run_only_on_their_action_and_restart():
    install = task("Install prometheus-pve-exporter via pipx")
    rebuild = task("Rebuild the prometheus-pve-exporter venv on the system python3")
    assert "creates" not in install["ansible.builtin.command"], "creates: is what hid the 3.13 break"
    assert install["when"] == "pve_exporter_pipx_action == 'install'"
    assert rebuild["when"] == "pve_exporter_pipx_action == 'reinstall'"
    assert shlex.split(install["ansible.builtin.command"]["cmd"])[:2] == ["pipx", "install"]
    assert shlex.split(rebuild["ansible.builtin.command"]["cmd"])[:2] == ["pipx", "reinstall"]
    for t in (install, rebuild):
        assert t["changed_when"] is True
        assert t["notify"] == "Restart pve_exporter"
        # Where the service unit's /usr/local/bin/pve_exporter and its venv live.
        assert t["environment"] == {"PIPX_HOME": "/opt/pipx", "PIPX_BIN_DIR": "/usr/local/bin"}
        assert "--python /usr/bin/python3" in t["ansible.builtin.command"]["cmd"]
    handlers = yaml.safe_load((ROLE / "handlers" / "main.yml").read_text())
    assert [h["name"] for h in handlers] == ["Restart pve_exporter"]


def test_the_venv_reads_happen_in_check_mode_and_before_the_decision():
    names = [t["name"] for t in tasks()]
    order = ["Read the system python3 minor version", "Check for the exporter venv",
             "Read the python version the exporter venv was built with",
             "Work out the python minor the exporter venv was built with",
             "Decide whether the exporter venv needs building",
             "Install prometheus-pve-exporter via pipx",
             "Rebuild the prometheus-pve-exporter venv on the system python3"]
    assert [names.index(n) for n in order] == sorted(names.index(n) for n in order)
    slurp = task("Read the python version the exporter venv was built with")
    venv = task("Check for the exporter venv")["ansible.builtin.stat"]["path"]
    assert venv == "/opt/pipx/venvs/prometheus-pve-exporter"
    assert slurp["ansible.builtin.slurp"]["src"] == venv + "/pyvenv.cfg"
    assert slurp["when"] == "pve_exporter_venv_dir.stat.exists"
