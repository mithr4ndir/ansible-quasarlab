"""The cluster backup job is declared in full, not just its storage and schedule.

Run from the repo root with the pinned runner:
    uv run --with pytest --with pyyaml --with "ansible-core==2.16.3" \
        pytest tests/test_pbs_backup_job_spec.py -rs

On 2026-12-15 the job (99a51b34) carried bwlimit, compress and a notes
template that roles/pve/pbs_storage never set, and the operator had moved its
schedule to 10:10 by hand. A role that only compares five fields cannot see
any of that, so a hand edit to those values stayed invisible. These tests
drive Ansible's own templar and conditional, so the drift check and the
rendered argv are evaluated the way a real run evaluates them.

The live job below was read with `cat /etc/pve/jobs.cfg` on pve and pve2 on
2026-12-15 (identical on both nodes).
"""

from __future__ import annotations

from pathlib import Path

import pytest
import yaml

pytest.importorskip("ansible")
from ansible.parsing.dataloader import DataLoader  # noqa: E402
from ansible.playbook.conditional import Conditional  # noqa: E402
from ansible.template import Templar  # noqa: E402
from ansible.utils.unsafe_proxy import wrap_var  # noqa: E402

REPO = Path(__file__).resolve().parents[1]
DEFAULTS = REPO / "roles" / "pve" / "pbs_storage" / "defaults" / "main.yml"
TASKS = REPO / "roles" / "pve" / "pbs_storage" / "tasks" / "main.yml"

# What PVE expands itself when it writes snapshot notes.
NOTES_LITERAL = "{{guestname}} {{node}}"
EXCLUDE = "102,103,120,130,131,9000,9001,9002"

# /etc/pve/jobs.cfg, 2026-12-15, as `pvesh get /cluster/backup` returns it.
LIVE_2026_12_15 = {
    "id": "99a51b34-59e4-4fde-aab1-912f7c309112",
    "type": "vzdump",
    "schedule": "10:10",
    "all": 1,
    "bwlimit": 409600,
    "compress": "zstd",
    "enabled": 1,
    "exclude": EXCLUDE,
    "mode": "snapshot",
    "notes-template": NOTES_LITERAL,
    "storage": "pbs-lab",
}


def _defaults() -> dict:
    return yaml.safe_load(DEFAULTS.read_text())


def _tasks() -> list[dict]:
    return yaml.safe_load(TASKS.read_text())


def _job_task() -> dict:
    for t in _tasks():
        cmd = t.get("ansible.builtin.command")
        if isinstance(cmd, dict) and [str(a) for a in cmd.get("argv", [])][:2] == ["pvesh", "set"]:
            return t
    pytest.fail("no `pvesh set` task for the backup job")


def _assert_task() -> dict:
    for t in _tasks():
        a = t.get("ansible.builtin.assert")
        if isinstance(a, dict) and "pbs_job_after" in yaml.safe_dump(a):
            return t
    pytest.fail("no assertion on the backup job end state")


def _variables(live: dict) -> dict:
    variables = dict(_defaults())
    variables["pbs_backup_exclude_computed"] = EXCLUDE
    # Registered command output is unsafe in a real run: Ansible never
    # templates it, so a notes template read back from PVE stays literal.
    variables["pbs_job_live"] = wrap_var(live)
    return variables


def _named(name: str) -> dict:
    for t in _tasks():
        if t.get("name") == name:
            return t
    pytest.fail(f"no task named {name!r}")


DRIFT_FACT = "Decide whether the live backup job has drifted from the role"
REPORT = "Report what --check would change on the backup job"


def _when(task: dict, variables: dict) -> bool:
    """Evaluate a task's `when:` exactly as a play would."""
    loader = DataLoader()
    conditional = Conditional(loader=loader)
    when = task["when"]
    conditional.when = list(when) if isinstance(when, list) else [when]
    return conditional.evaluate_conditional(Templar(loader=loader, variables=variables), variables)


def _drift_value(live: dict):
    """Render the drift set_fact the way set_fact would."""
    variables = _variables(live)
    expr = _named(DRIFT_FACT)["ansible.builtin.set_fact"]["pbs_job_drift"]
    return Templar(loader=DataLoader(), variables=variables).template(expr)


def _drift(live: dict) -> bool:
    """Whether the `pvesh set` task would run for this live job."""
    variables = _variables(live)
    variables["pbs_job_drift"] = _drift_value(live)
    return _when(_job_task(), variables)


def _converged() -> dict:
    """The live job as it looks after this role has applied its defaults."""
    d = _defaults()
    live = dict(LIVE_2026_12_15)
    live["schedule"] = d["pbs_backup_schedule"]
    return live


def test_defaults_carry_the_operator_values_from_the_live_job():
    d = _defaults()
    assert d["pbs_backup_schedule"] == "10:10 UTC"
    assert int(d["pbs_backup_bwlimit"]) == LIVE_2026_12_15["bwlimit"]
    assert d["pbs_backup_compress"] == LIVE_2026_12_15["compress"]


def test_notes_template_renders_to_the_literal_pve_expects():
    """Ansible must hand PVE `{{guestname}} {{node}}`, not try to expand it."""
    argv = _job_task()["ansible.builtin.command"]["argv"]
    i = argv.index("--notes-template")
    templar = Templar(loader=DataLoader(), variables=_variables(_converged()))
    assert templar.template(argv[i + 1]) == NOTES_LITERAL


@pytest.mark.parametrize("flag,expected", [
    ("--bwlimit", "409600"),
    ("--compress", "zstd"),
    ("--schedule", "10:10 UTC"),
])
def test_job_argv_sets_each_field(flag, expected):
    argv = _job_task()["ansible.builtin.command"]["argv"]
    assert flag in argv, f"{flag} is not passed to pvesh set"
    templar = Templar(loader=DataLoader(), variables=_variables(_converged()))
    assert str(templar.template(argv[argv.index(flag) + 1])) == expected


def test_a_converged_job_is_not_drift():
    """No change reported once the job matches, or the role never converges."""
    assert _drift(_converged()) is False


def test_the_live_hand_edited_schedule_is_drift():
    """Today's bare `10:10` must be rewritten to the UTC-pinned form."""
    assert _drift(dict(LIVE_2026_12_15)) is True


@pytest.mark.parametrize("field,value", [
    ("bwlimit", 0),
    ("compress", "lzo"),
    ("notes-template", "{{guestname}}"),
])
def test_each_new_field_is_drift_when_changed(field, value):
    live = _converged()
    live[field] = value
    assert _drift(live) is True, f"a changed {field} is invisible to the role"


@pytest.mark.parametrize("field", ["bwlimit", "compress", "notes-template"])
def test_each_new_field_is_drift_when_missing(field):
    live = _converged()
    del live[field]
    assert _drift(live) is True, f"a job without {field} is invisible to the role"


def test_end_state_assertion_covers_the_new_fields():
    that = "\n".join(_assert_task()["ansible.builtin.assert"]["that"])
    for name in ("pbs_backup_bwlimit", "pbs_backup_compress", "pbs_backup_notes_template"):
        assert name in that, f"{name} is set but never asserted after the update"


# --- check mode -----------------------------------------------------------
# Under --check `pvesh set` does not run, so with drift the re-read shows the
# old job. On 2026-12-15 `playbooks/pbs-storage.yml --check` failed the
# end-state assert on `schedule` for exactly that reason, after #329 merged
# and before it was applied (live "10:10", role "10:10 UTC").


def _guard_vars(check: bool, live: dict) -> dict:
    variables = _variables(live)
    variables["pbs_job_drift"] = _drift_value(live)
    variables["ansible_check_mode"] = check
    return variables


def test_drift_fact_renders_a_real_boolean_decision():
    assert str(_drift_value(_converged())) in ("False", "false")
    assert str(_drift_value(dict(LIVE_2026_12_15))) in ("True", "true")


def test_assert_is_skipped_under_check_mode_when_the_update_would_run():
    """The reproduction: check mode, live job still on the bare 10:10."""
    assert _when(_assert_task(), _guard_vars(True, dict(LIVE_2026_12_15))) is False


@pytest.mark.parametrize("check,live_is_converged", [
    (True, True),     # check run with nothing to change: assert still guards
    (False, True),    # real run, converged
    (False, False),   # real run that just updated the job: must assert
])
def test_assert_runs_everywhere_else(check, live_is_converged):
    live = _converged() if live_is_converged else dict(LIVE_2026_12_15)
    assert _when(_assert_task(), _guard_vars(check, live)) is True


@pytest.mark.parametrize("check,live_is_converged,expected", [
    (True, False, True),
    (True, True, False),
    (False, False, False),
    (False, True, False),
])
def test_check_mode_report_only_when_check_would_change_something(check, live_is_converged, expected):
    live = _converged() if live_is_converged else dict(LIVE_2026_12_15)
    assert _when(_named(REPORT), _guard_vars(check, live)) is expected


def test_check_mode_report_shows_expected_and_live_schedule():
    variables = _guard_vars(True, dict(LIVE_2026_12_15))
    msg = Templar(loader=DataLoader(), variables=variables).template(
        _named(REPORT)["ansible.builtin.debug"]["msg"])
    line = next(m for m in msg if m.startswith("schedule"))
    assert line == "schedule live=10:10 expected=10:10 UTC"
