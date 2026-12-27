"""Keep the CI pins, fixture inventory and workflow in step with the repo.

Run from the repo root with the pinned runner:
    uv run --with pytest --with pyyaml --with "ansible-core==2.16.3" \
        pytest tests/test_ci_config.py
"""

from __future__ import annotations

import configparser
import os
import re
import subprocess
from pathlib import Path

import pytest
import yaml

REPO = Path(__file__).resolve().parents[1]
WORKFLOW = REPO / ".github" / "workflows" / "ci.yml"
INVENTORY = REPO / "tests" / "fixtures" / "ci-inventory.ini"
PLAYBOOKS = sorted((REPO / "playbooks").glob("*.y*ml"))

# k8s_eso_bootstrap.yml targets a host name that no inventory defines: the
# control node is command-center1. Listed so that it stays visible.
UNKNOWN_HOSTS = {"cmd_center1"}


def version(text: str) -> tuple[int, ...]:
    return tuple(int(part) for part in re.findall(r"\d+", text))


def collections(name: str) -> dict[str, str]:
    data = yaml.safe_load((REPO / name).read_text())
    return {c["name"]: c["version"] for c in data["collections"]}


def inventory_names() -> set[str]:
    parser = configparser.ConfigParser(allow_no_value=True, delimiters=("\x00",))
    parser.optionxform = str
    parser.read(INVENTORY)
    names = {section.split(":")[0] for section in parser.sections()}
    for section in parser.sections():
        names |= {line.split()[0] for line in parser.options(section)}
    return names


def play_targets() -> set[str]:
    targets: set[str] = set()
    for playbook in PLAYBOOKS:
        for play in yaml.safe_load(playbook.read_text()):
            if "hosts" in play:
                targets |= {t.lstrip("!&") for t in re.split(r"[:,]", play["hosts"])}
    # Groups that playbooks/maintenance-window.yml builds with add_host at run time.
    return {t for t in targets if not t.startswith("mw_")}


def test_every_declared_collection_is_pinned_for_ci_at_or_above_its_floor():
    pins = collections("requirements-ci.yml")
    for name, floor in collections("requirements.yml").items():
        assert name in pins, f"{name} is in requirements.yml but not pinned for CI"
        assert version(pins[name]) >= version(floor), name


def test_ci_collection_pins_are_exact():
    for name, pin in collections("requirements-ci.yml").items():
        assert re.fullmatch(r"\d+\.\d+\.\d+", pin), f"{name}: {pin}"


def github_collections() -> list[list[str]]:
    lines = (REPO / "requirements-ci-github.txt").read_text().splitlines()
    return [line.split() for line in lines if line and not line.startswith("#")]


def test_the_github_copies_are_the_same_versions_pinned_to_a_commit():
    rows = github_collections()
    assert {name: pin for name, pin, _, _ in rows} == collections("requirements-ci.yml")
    assert len(rows) == len(collections("requirements-ci.yml"))
    for _, _, repo, commit in rows:
        assert re.fullmatch(r"[\w.-]+/[\w.-]+", repo) and re.fullmatch(r"[0-9a-f]{40}", commit)


def install_collections(tmp_path: Path, galaxy_works: bool) -> tuple[int, list[str]]:
    """Run the script with a fake ansible-galaxy and a git that fetches nothing."""
    calls = tmp_path / "calls"
    ok = "true" if galaxy_works else "[[ \"$*\" != *requirements-ci.yml* ]]"
    for name, body in {"ansible-galaxy": f'echo "galaxy $*" >> "{calls}"; {ok}',
                       "git": f'[[ "$*" == *fetch* ]] && echo "git $*" >> "{calls}"; true'}.items():
        (tmp_path / name).write_text(f"#!/usr/bin/env bash\n{body}\n")
        (tmp_path / name).chmod(0o755)
    done = subprocess.run([REPO / "scripts/ci-install-collections.sh", tmp_path / "dest"], check=False,
                          env={**os.environ, "PATH": f"{tmp_path}:{os.environ['PATH']}"}, capture_output=True)
    return done.returncode, calls.read_text().splitlines()


def test_github_is_not_used_while_galaxy_works(tmp_path: Path):
    code, calls = install_collections(tmp_path, galaxy_works=True)
    assert code == 0 and len(calls) == 1 and calls[0].startswith("galaxy")


def test_every_collection_comes_from_its_commit_when_galaxy_is_down(tmp_path: Path):
    code, calls = install_collections(tmp_path, galaxy_works=False)
    assert code == 0
    fetched = [c for c in calls if c.startswith("git")]
    for name, _, repo, commit in github_collections():
        assert sum(c.endswith(f"https://github.com/{repo}.git {commit}") for c in fetched) == 1, name
        assert f"/{name}" in calls[-1]
    assert "--no-deps" in calls[-1]


def test_every_job_installs_the_collections_with_the_script():
    text = WORKFLOW.read_text()
    assert text.count("scripts/ci-install-collections.sh") == 3
    assert "ansible-galaxy" not in text


@pytest.mark.parametrize("filename", ["requirements-ci.in", "requirements-ci.txt"])
def test_ci_ansible_core_matches_the_documented_runner(filename: str):
    documented = set(re.findall(r"ansible-core==([\d.]+)", (REPO / "AGENTS.md").read_text()))
    pinned = re.findall(r"^ansible-core==([\d.]+)", (REPO / filename).read_text(), re.MULTILINE)
    assert documented == set(pinned)


def test_the_fixture_inventory_covers_every_play_target():
    targets = play_targets()
    assert len(targets) >= 10, f"parsed too few play targets: {targets}"
    assert targets - inventory_names() - {"localhost"} == UNKNOWN_HOSTS


def test_the_fixture_inventory_only_uses_documentation_addresses():
    text = INVENTORY.read_text()
    addresses = re.findall(r"ansible_host=(\S+)", text)
    assert addresses
    assert all(a.startswith("192.0.2.") for a in addresses)


def test_every_action_is_pinned_to_a_commit_with_a_version_comment():
    uses = re.findall(r"uses:\s*(.+)$", WORKFLOW.read_text(), re.MULTILINE)
    assert uses
    for line in uses:
        assert re.fullmatch(r"[\w./-]+@[0-9a-f]{40} # v\d+\.\d+\.\d+", line), line


def test_the_workflow_token_is_read_only_and_no_secret_is_used():
    text = WORKFLOW.read_text()
    workflow = yaml.safe_load(text)
    assert workflow["permissions"] == {"contents": "read"}
    assert all("permissions" not in job for job in workflow["jobs"].values())
    assert "secrets." not in text
    assert "pull_request_target" not in text
