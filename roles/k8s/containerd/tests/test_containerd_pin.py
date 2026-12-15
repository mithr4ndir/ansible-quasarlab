"""Tests for the pinned upstream containerd and runc in roles/k8s/containerd.

Run with the pinned runner from the repo root (AGENTS.md, "Validation").
Nothing here runs Ansible or touches a node: task conditions and expressions
are rendered with Ansible's own Templar, the way a play evaluates them.
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest
import yaml

ROLE = Path(__file__).resolve().parent.parent
REPO = ROLE.parents[2]
DEFAULTS = yaml.safe_load((ROLE / "defaults" / "main.yml").read_text())
INSTALL = yaml.safe_load((ROLE / "tasks" / "install.yml").read_text())
MAIN = yaml.safe_load((ROLE / "tasks" / "main.yml").read_text())
PLAYBOOK = yaml.safe_load((REPO / "playbooks" / "k8s_containerd.yml").read_text())

# `ctr version` on k8cluster1, 2026-12-15, Ubuntu's 2.2.1 (no leading v).
CTR_UBUNTU = """Client:
  Version:  2.2.1
  Revision: 
  Go version: go1.24.13

Server:
  Version:  2.2.1
  Revision: 
  UUID: 773574e7-1448-4fd9-8c0d-c03e4e4efdae
"""
# Upstream builds print a leading v. Mid-upgrade the client is already new
# while the server still runs the old binary: the server line must win.
CTR_MIXED = CTR_UBUNTU.replace("Client:\n  Version:  2.2.1", "Client:\n  Version:  v2.3.8")
CTR_UPSTREAM = CTR_UBUNTU.replace("2.2.1", "v2.3.8")


def render(expr, variables: dict):
    from ansible.parsing.dataloader import DataLoader
    from ansible.template import Templar

    return Templar(loader=DataLoader(), variables=variables).template(expr)


def task(name: str) -> dict:
    found = [t for t in INSTALL if t["name"] == name]
    assert len(found) == 1, name
    return found[0]


def when_holds(t: dict, variables: dict) -> bool:
    when = t.get("when", [])
    conds = when if isinstance(when, list) else [when]
    return all(render("{{ %s }}" % c, variables) is True for c in conds)


def running_from(stdout: str) -> str:
    expr = task("Work out whether the running daemon is the pinned version")[
        "ansible.builtin.set_fact"]["k8s_containerd_running"]
    return render(expr, {"k8s_containerd_ctr_version": {"stdout": stdout}}).strip()


def test_pins_match_the_release_that_was_verified() -> None:
    # v2.3.8 is the newest 2.3 (LTS) patch on 2026-12-15 and is tested with
    # runc v1.5.3 (script/setup/runc-version at v2.3.8). The hashes are the
    # release's own .sha256sum files, rechecked against the downloaded files.
    assert DEFAULTS["k8s_containerd_version"] == "2.3.8"
    assert DEFAULTS["k8s_containerd_sha256"] == (
        "71ff9e76ddf3091f3e8a19dac67a13ebdaa2c3c6d1202b582d30321208fe6597")
    assert DEFAULTS["k8s_containerd_runc_version"] == "1.5.3"
    assert DEFAULTS["k8s_containerd_runc_sha256"] == (
        "50dcc0b257d724fe07f3852c2dda52340223f038227c7572644eec870741223e")


def test_urls_follow_the_version() -> None:
    assert render(DEFAULTS["k8s_containerd_url"], DEFAULTS) == (
        "https://github.com/containerd/containerd/releases/download/v2.3.8/"
        "containerd-2.3.8-linux-amd64.tar.gz")
    assert render(DEFAULTS["k8s_containerd_runc_url"], DEFAULTS) == (
        "https://github.com/opencontainers/runc/releases/download/v1.5.3/runc.amd64")


def test_every_download_is_checksummed() -> None:
    downloads = [t["ansible.builtin.get_url"] for t in INSTALL if "ansible.builtin.get_url" in t]
    assert len(downloads) == 2
    for d in downloads:
        assert re.fullmatch(r"sha256:\{\{ k8s_containerd_(runc_)?sha256 \}\}", d["checksum"])


@pytest.mark.parametrize(("stdout", "expected"), [
    (CTR_UBUNTU, "2.2.1"),
    (CTR_MIXED, "2.2.1"),
    (CTR_UPSTREAM, "2.3.8"),
    ("", ""),
])
def test_running_version_is_read_from_the_server(stdout: str, expected: str) -> None:
    assert running_from(stdout) == expected


def guard_vars(running: str, cordoned: str | None, check: bool) -> dict:
    v = dict(DEFAULTS)
    v.update(ansible_check_mode=check, k8s_containerd_running=running)
    v["k8s_containerd_cordoned"] = ({"skipped": True} if cordoned is None
                                    else {"stdout": cordoned, "changed": False})
    return v


def guard_fails(variables: dict) -> bool:
    t = task("Refuse to restart containerd under pods that are still scheduled here")
    if not when_holds(t, variables):
        return False
    return not all(render("{{ %s }}" % c, variables) is True
                   for c in t["ansible.builtin.assert"]["that"])


def test_cordon_is_read_only_when_a_change_is_due_on_a_joined_node() -> None:
    t = task("Read whether this node is cordoned")
    base = {"k8s_containerd_version": "2.3.8",
            "k8s_containerd_kubelet_conf": {"stat": {"exists": True}}}
    assert when_holds(t, {**base, "k8s_containerd_running": "2.2.1"})
    assert not when_holds(t, {**base, "k8s_containerd_running": "2.3.8"})
    assert not when_holds(t, {**base, "k8s_containerd_running": "2.2.1",
                              "k8s_containerd_kubelet_conf": {"stat": {"exists": False}}})
    assert t["check_mode"] is False


def test_guard_refuses_a_serving_node_and_passes_a_cordoned_one() -> None:
    assert guard_fails(guard_vars("2.2.1", "", check=False))
    assert guard_fails(guard_vars("2.2.1", "false", check=False))
    assert not guard_fails(guard_vars("2.2.1", "true", check=False))
    # Nothing to change, or not a joined node: the read was skipped.
    assert not guard_fails(guard_vars("2.3.8", None, check=False))


def test_check_mode_reports_instead_of_failing() -> None:
    assert not guard_fails(guard_vars("2.2.1", "", check=True))
    note = task("Note what a real run would refuse")
    assert when_holds(note, guard_vars("2.2.1", "", check=True))
    assert not when_holds(note, guard_vars("2.2.1", "true", check=True))
    assert not when_holds(note, guard_vars("2.2.1", "", check=False))


def test_unpack_skips_only_in_check_mode_before_the_download() -> None:
    t = task("Unpack containerd into its version directory")
    # The download is skipped (not changed) in check mode when the directory
    # is new, so the directory has to count too (k8cluster1, 2026-12-15:
    # "dest '/opt/containerd/2.3.8' must be an existing dir").
    for check, dirs, tarball, runs in (
            (True, True, False, False), (True, False, True, False),
            (True, False, False, True), (False, True, True, True),
            (False, False, False, True)):
        v = {"ansible_check_mode": check, "k8s_containerd_dirs": {"changed": dirs},
             "k8s_containerd_tarball": {"changed": tarball}}
        assert when_holds(t, v) is runs, (check, dirs, tarball)


def restart_vars(running: str, **changed: bool) -> dict:
    v = {"k8s_containerd_version": "2.3.8", "k8s_containerd_running": running}
    for reg in ("links", "runc_link", "dropin"):
        v[f"k8s_containerd_{reg}"] = {"changed": changed.get(reg, False)}
    return v


def test_restart_happens_when_the_daemon_or_its_files_change() -> None:
    t = task("Restart containerd onto the pinned version")
    assert render("{{ %s }}" % t["when"], restart_vars("2.2.1")) is True
    assert render("{{ %s }}" % t["when"], restart_vars("2.3.8")) is False
    for reg in ("links", "runc_link", "dropin"):
        assert render("{{ %s }}" % t["when"], restart_vars("2.3.8", **{reg: True})) is True


def test_kubelet_restarts_only_after_containerd_did() -> None:
    t = task("Restart kubelet so it reconnects to the new runtime")
    joined = {"k8s_containerd_kubelet_conf": {"stat": {"exists": True}}}
    assert when_holds(t, {**joined, "k8s_containerd_restarted": {"changed": True}})
    assert not when_holds(t, {**joined, "k8s_containerd_restarted": {"changed": False}})
    assert not when_holds(t, {**joined, "k8s_containerd_restarted": {"skipped": True, "changed": False}})


def test_links_point_into_the_version_directories() -> None:
    bins = task("Point /usr/local/bin at the pinned containerd")["ansible.builtin.file"]
    assert render(bins["src"], {**DEFAULTS, "item": "ctr"}) == "/opt/k8s-containerd/2.3.8/bin/ctr"
    assert bins["force"] is True and bins["state"] == "link"
    runc = task("Point /usr/local/sbin/runc at the pinned runc")["ansible.builtin.file"]
    assert render(runc["src"], DEFAULTS) == "/opt/k8s-runc/1.5.3/runc"
    assert runc["dest"] == "/usr/local/sbin/runc"


def test_dropin_only_replaces_execstart() -> None:
    text = (ROLE / "templates" / "10-upstream.conf.j2").read_text()
    lines = [l for l in text.splitlines() if l and not l.startswith("#")]
    assert lines == ["[Service]", "ExecStart=", "ExecStart=/usr/local/bin/containerd"]


def test_ubuntu_packages_are_held_not_removed() -> None:
    # docker.io depends on containerd, and removing the package would stop the
    # service from its prerm.
    assert DEFAULTS["k8s_containerd_held_packages"] == ["containerd", "runc"]
    hold = task("Hold Ubuntu's containerd and runc packages")["ansible.builtin.dpkg_selections"]
    assert hold["selection"] == "hold"
    assert not [t for t in INSTALL if t.get("ansible.builtin.apt", {}).get("state") == "absent"]


def test_install_runs_before_the_config_tasks() -> None:
    assert MAIN[0]["ansible.builtin.import_tasks"] == "install.yml"


def test_playbook_goes_one_node_at_a_time_and_stops_on_failure() -> None:
    (play,) = PLAYBOOK
    assert play["hosts"] == "k8s"
    assert play["serial"] == 1
    assert play["any_errors_fatal"] is True
    assert play["roles"] == ["k8s/containerd"]


def test_packaged_unit_is_installed_before_the_restart() -> None:
    names = [t["name"] for t in INSTALL]
    pkg = names.index("Keep Ubuntu's containerd and runc installed for the unit file")
    assert pkg < names.index("Restart containerd onto the pinned version")
    apt = INSTALL[pkg]["ansible.builtin.apt"]
    assert apt["state"] == "present"


def test_downloads_skip_only_in_check_mode_before_their_directory_exists() -> None:
    # --check on k8cluster1 (2026-12-15) failed with "Destination
    # /var/cache/k8s-containerd does not exist": the directory task only
    # reported a change.
    for name in ("Download the containerd release", "Download runc"):
        t = task(name)
        for check, changed, runs in ((True, True, False), (True, False, True),
                                     (False, True, True), (False, False, True)):
            v = {"ansible_check_mode": check, "k8s_containerd_dirs": {"changed": changed}}
            assert when_holds(t, v) is runs, (name, check, changed)
