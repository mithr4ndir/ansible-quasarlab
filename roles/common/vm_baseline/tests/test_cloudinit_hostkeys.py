"""cloud-init must not replace the SSH host keys of a VM that already has them.

On 2026-12-12 a pve2 reboot gave command-center1 and k8cluster2 new cloud-init
instance-ids. cloud-init's ssh module treated that as a first boot, deleted the
host keys and generated new ones, and the Ansible timers then failed host key
verification.

cloud-init reads `ssh_deletekeys` with a default of true, so a file that is
missing, misnamed or misspelled fails silently: nothing errors until the next
reboot that changes an instance-id. These tests pin the rendered content, the
path cloud-init reads it from, and the hosts it must not touch.
"""

import pathlib

import pytest
import yaml

ROLE = pathlib.Path(__file__).resolve().parents[1]
REPO = ROLE.parents[2]
TASKS = yaml.safe_load((ROLE / "tasks" / "main.yml").read_text())

STAT_TASK = "Check whether this VM uses cloud-init"
COPY_TASK = "Stop cloud-init replacing existing SSH host keys"


def _index(name):
    found = [i for i, t in enumerate(TASKS) if t.get("name") == name]
    assert len(found) == 1, f"expected one task named {name!r}, got {len(found)}"
    return found[0]


def _copy():
    return TASKS[_index(COPY_TASK)]["ansible.builtin.copy"]


def _would_run(stat):
    """Evaluate the task's real `when:` the way Ansible does."""
    from ansible.parsing.dataloader import DataLoader
    from ansible.playbook.conditional import Conditional
    from ansible.template import Templar

    stat_task = TASKS[_index(STAT_TASK)]
    variables = {stat_task["register"]: {"stat": stat}}
    loader = DataLoader()
    cond = Conditional(loader=loader)
    cond.when = [TASKS[_index(COPY_TASK)]["when"]]
    return cond.evaluate_conditional(Templar(loader=loader, variables=variables), variables)


def test_the_only_setting_is_ssh_deletekeys_false():
    # `is False` on purpose: cloud-init tests truthiness, so a quoted "false"
    # would be a non-empty string and the keys would still be deleted.
    parsed = yaml.safe_load(_copy()["content"])
    assert list(parsed) == ["ssh_deletekeys"]
    assert parsed["ssh_deletekeys"] is False


def test_file_lands_where_cloud_init_reads_it():
    dest = pathlib.PurePosixPath(_copy()["dest"])
    assert str(dest.parent) == "/etc/cloud/cloud.cfg.d"
    # cloud-init ignores anything in that directory without this suffix.
    assert dest.suffix == ".cfg"
    # Files are merged in name order and the last one wins.
    assert dest.name > "90_dpkg.cfg"


@pytest.mark.parametrize(
    ("stat", "expected"),
    [
        ({"exists": True, "isdir": True}, True),
        # musicbot: no cloud-init, so no directory. copy would fail the play.
        ({"exists": False}, False),
        ({"exists": True, "isdir": False}, False),
    ],
)
def test_only_runs_on_cloud_init_vms(stat, expected):
    assert _would_run(stat) is expected


def test_directory_is_checked_before_it_is_used():
    stat_task = TASKS[_index(STAT_TASK)]["ansible.builtin.stat"]
    assert stat_task["path"] == str(pathlib.PurePosixPath(_copy()["dest"]).parent)
    assert _index(STAT_TASK) < _index(COPY_TASK)


def test_hypervisors_and_nas_are_never_targeted():
    plays = [
        play
        for path in sorted((REPO / "playbooks").glob("*.yml"))
        for play in yaml.safe_load(path.read_text()) or []
        if any(
            (r if isinstance(r, str) else r.get("role")) == "common/vm_baseline"
            for r in play.get("roles") or []
        )
    ]
    assert plays, "no playbook applies common/vm_baseline"
    for play in plays:
        patterns = play["hosts"].split(":")
        assert "!proxmox" in patterns
        assert "!nas" in patterns
