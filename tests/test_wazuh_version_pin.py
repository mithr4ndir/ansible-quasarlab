"""Wazuh packages are pinned to exact versions and held (issue #242).

Before this the roles installed with ``state: present`` from the floating 4.x
repo. The version was whatever the last hand apt run left: 4.14.5 for six
months while critical and high advisories fixed in 4.14.8 went unpatched, then
4.14.11 by hand on 2026-12-12. These tests pin the shape that makes an upgrade
a reviewed one-line change.
"""

from __future__ import annotations

import re
from pathlib import Path

import jinja2
import pytest
import yaml

REPO = Path(__file__).resolve().parents[1]
MGR = REPO / "roles" / "wazuh_manager"
AGENT = REPO / "roles" / "wazuh_agent"

VERSION_RE = re.compile(r"^\d+\.\d+\.\d+-\d+$")


def load(path: Path):
    return yaml.safe_load(path.read_text())


def mgr_defaults() -> dict:
    return load(MGR / "defaults" / "main.yml")


def agent_defaults() -> dict:
    return load(AGENT / "defaults" / "main.yml")


def vkey(v: str) -> tuple[int, ...]:
    return tuple(int(x) for x in re.split(r"[.-]", v))


def tasks_named(path: Path) -> dict[str, dict]:
    return {t["name"]: t for t in load(path) if "name" in t}


def test_pins_are_exact_debian_versions():
    assert VERSION_RE.match(mgr_defaults()["wazuh_package_version"])
    assert VERSION_RE.match(agent_defaults()["wazuh_agent_package_version"])


def test_agent_is_never_ahead_of_manager():
    """An agent newer than the manager cannot connect."""
    assert vkey(agent_defaults()["wazuh_agent_package_version"]) <= vkey(
        mgr_defaults()["wazuh_package_version"]
    )


def test_wazuh_version_renders_major_minor_of_pin():
    d = mgr_defaults()
    out = jinja2.Environment().from_string(d["wazuh_version"]).render(
        wazuh_package_version=d["wazuh_package_version"]
    )
    assert out == ".".join(d["wazuh_package_version"].split(".")[:2])
    assert out == "4.14"


@pytest.mark.parametrize("pkg", ["indexer", "manager", "dashboard"])
def test_central_component_installs_the_pin(pkg):
    apt = tasks_named(MGR / "tasks" / "main.yml")[f"Install Wazuh {pkg.capitalize()}"][
        "ansible.builtin.apt"
    ]
    assert apt["name"] == f"wazuh-{pkg}={{{{ wazuh_package_version }}}}"
    assert apt["state"] == "present"
    assert apt["allow_change_held_packages"] is True
    assert not apt.get("allow_downgrade", False)


def test_central_install_order_is_indexer_manager_dashboard():
    names = [t.get("name", "") for t in load(MGR / "tasks" / "main.yml")]
    order = [names.index(f"Install Wazuh {p}") for p in ("Indexer", "Manager", "Dashboard")]
    assert order == sorted(order)


def test_central_components_are_held():
    tasks = tasks_named(MGR / "tasks" / "main.yml")
    hold = tasks["Hold the Wazuh packages at the pinned version"]
    assert hold["ansible.builtin.dpkg_selections"] == {
        "name": "{{ item }}",
        "selection": "hold",
    }
    assert hold["loop"] == "{{ wazuh_held_packages }}"
    assert mgr_defaults()["wazuh_held_packages"] == [
        "wazuh-indexer",
        "wazuh-manager",
        "wazuh-dashboard",
    ]


def test_agent_installs_and_holds_the_pin():
    """Install in block, hold in always: an install by name clears the hold."""
    tasks = tasks_named(AGENT / "tasks" / "main.yml")
    blk = tasks["Install and hold the Wazuh agent at the pinned version"]
    assert [t["name"] for t in blk["block"]] == ["Install Wazuh Agent"]
    install = blk["block"][0]
    apt = install["ansible.builtin.apt"]
    assert apt["name"] == "wazuh-agent={{ wazuh_agent_package_version }}"
    assert apt["allow_change_held_packages"] is True
    assert not apt.get("allow_downgrade", False)
    assert install["environment"]["WAZUH_MANAGER"] == "{{ wazuh_manager_ip }}"
    assert [t["ansible.builtin.dpkg_selections"] for t in blk["always"]] == [
        {"name": "wazuh-agent", "selection": "hold"}
    ]


def test_no_unpinned_wazuh_install_left():
    for path in (MGR / "tasks" / "main.yml", AGENT / "tasks" / "main.yml"):
        flat = []
        for t in load(path):
            flat += [t] + t.get("block", []) + t.get("always", [])
        for t in flat:
            apt = t.get("ansible.builtin.apt") or {}
            name = apt.get("name")
            if isinstance(name, str) and name.startswith("wazuh-"):
                assert "=" in name, (path, t["name"])
