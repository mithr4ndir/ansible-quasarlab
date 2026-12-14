"""node_exporter after a TrueNAS reboot or upgrade.

Found in Window A (24.10.2.4 to 25.04.2.6 to 25.10.8, 2026-12-14). POSTINIT
entry 1, created by hand, ran groupadd/useradd and `systemctl restart
node_exporter`. middlewared logged it as failed on both new boot environments.
Two separate things were wrong:

* The useradd account cannot last. middlewared rewrote /etc/passwd and
  /etc/group 3 s after ix-postinit finished (18:23:40 vs 18:23:43 local), so
  the user was gone again even though useradd itself succeeded (the textfile
  directory was left owned by the orphaned uid 997). The `sss_cache ...
  Unable to open config database` lines in the log are only useradd's stderr.
* The entry's exit status was non-zero because the unit file lives in /etc
  of the old boot environment: "Failed to restart node_exporter.service: Unit
  node_exporter.service not found."

The fix: the account is created through the middleware (user.create), so it is
in the config database; the POSTINIT entry only restarts the unit, and only
when the unit exists.
"""

import json
import os
import subprocess
from pathlib import Path

import pytest
import yaml
from jinja2 import Environment

from test_truenas_upgrade_safety import render, render_template

ROLE = Path(__file__).resolve().parents[1]
REPO = ROLE.parents[1]
TASKS = yaml.safe_load((ROLE / "tasks" / "main.yml").read_text())
DEFAULTS = yaml.safe_load((ROLE / "defaults" / "main.yml").read_text())
NE_ROLE = REPO / "roles" / "monitoring" / "node_exporter"
NE_TASKS = yaml.safe_load((NE_ROLE / "tasks" / "main.yml").read_text())
NE_DEFAULTS = yaml.safe_load((NE_ROLE / "defaults" / "main.yml").read_text())
HOST_VARS = yaml.safe_load((REPO / "host_vars" / "truenas" / "vars.yml").read_text())

# The exact entry 1 command on the NAS, read with initshutdownscript.query on
# 2026-12-14 (TrueNAS 25.10.8).
LEGACY = (
    "getent group node_exporter >/dev/null || groupadd --system node_exporter; "
    "getent passwd node_exporter >/dev/null || useradd --system --gid node_exporter "
    "--no-create-home --home-dir /var/lib/node_exporter --shell /usr/sbin/nologin "
    "node_exporter; mkdir -p /var/lib/node_exporter/textfiles; chown -R "
    "node_exporter:node_exporter /var/lib/node_exporter/textfiles; systemctl "
    "reset-failed node_exporter 2>/dev/null; systemctl restart node_exporter"
)

# user.create on TrueNAS 25.10.8 (core.get_methods), and user.shell_choices.
USER_CREATE_FIELDS = {
    "email", "full_name", "group", "group_create", "groups", "home", "home_create",
    "home_mode", "locked", "password", "password_disabled", "random_password",
    "shell", "smb", "ssh_password_enabled", "sshpubkey", "sudo_commands",
    "sudo_commands_nopasswd", "uid", "username", "userns_idmap",
}
SHELL_CHOICES = {"/usr/sbin/nologin", "/usr/bin/sh", "/usr/bin/bash", "/usr/bin/rbash",
                 "/usr/bin/dash", "/usr/bin/zsh", "/usr/bin/tmux"}
WDT_COMMAND = DEFAULTS["truenas_wdt_postinit_command"]


def task(tasks, name):
    found = [t for t in tasks if t.get("name") == name]
    assert len(found) == 1, f"expected one task named {name!r}, got {len(found)}"
    return found[0]


def block_task(tasks, block_name, name):
    return task(task(tasks, block_name)["block"], name)


def command(unit_path):
    return Environment().from_string(DEFAULTS["truenas_node_exporter_postinit_command"]).render(
        truenas_node_exporter_unit_path=unit_path)


def fake_bin(tmp_path, systemctl_rc):
    """Stubs that log their argv. useradd prints the sss_cache noise the NAS
    printed and still succeeds, as it did there."""
    b = tmp_path / "bin"
    b.mkdir()
    log = tmp_path / "calls"
    stubs = {
        "getent": "exit 2",
        "groupadd": "exit 0",
        "useradd": "echo '[sss_cache] [confdb_init] (0x0010): Unable to open config database' >&2; exit 0",
        "chown": "exit 0",
        "mkdir": "exit 0",
        "systemctl": (
            'case "$*" in *restart*) [ %d -eq 0 ] || { echo "Failed to restart node_exporter.service: '
            'Unit node_exporter.service not found." >&2; exit 5; } ;; esac; exit 0' % systemctl_rc
        ),
    }
    for name, body in stubs.items():
        f = b / name
        f.write_text(f'#!/bin/sh\necho "{name} $*" >> {log}\n{body}\n')
        f.chmod(0o755)
    return b, log


def run_sh(cmd, tmp_path, systemctl_rc=0):
    b, log = fake_bin(tmp_path, systemctl_rc)
    env = {"PATH": f"{b}:/usr/bin:/bin"}
    # middlewared runs every COMMAND entry as `sh -c <command>`.
    p = subprocess.run(["sh", "-c", cmd], capture_output=True, text=True, env=env)
    calls = log.read_text().splitlines() if log.exists() else []
    return p, calls


# --- the defect, reproduced, and the new command ---------------------------


def test_legacy_entry_fails_on_a_new_boot_environment(tmp_path):
    """Reproduction: no unit file -> non-zero exit, logged as a failed entry,
    although useradd itself returned 0."""
    p, calls = run_sh(LEGACY, tmp_path, systemctl_rc=5)
    assert p.returncode != 0
    assert "sss_cache" in p.stderr and "not found" in p.stderr
    assert any(c.startswith("useradd") for c in calls)


def test_new_entry_succeeds_without_a_unit_and_touches_nothing(tmp_path):
    p, calls = run_sh(command(str(tmp_path / "absent.service")), tmp_path, systemctl_rc=5)
    assert p.returncode == 0, p.stderr
    assert "hourly Ansible run installs it" in p.stdout
    assert calls == []


def test_new_entry_restarts_without_blocking_when_the_unit_exists(tmp_path):
    unit = tmp_path / "node_exporter.service"
    unit.write_text("[Service]\n")
    p, calls = run_sh(command(str(unit)), tmp_path)
    assert p.returncode == 0, p.stderr
    assert calls == ["systemctl reset-failed node_exporter",
                     "systemctl --no-block restart node_exporter"]


def test_new_entry_still_reports_a_failed_restart(tmp_path):
    """Tolerance is only for the missing unit. A real restart failure must
    still show up in middlewared's log."""
    unit = tmp_path / "node_exporter.service"
    unit.write_text("[Service]\n")
    p, _ = run_sh(command(str(unit)), tmp_path, systemctl_rc=5)
    assert p.returncode != 0


def test_new_entry_creates_no_account_and_never_calls_sss_cache():
    cmd = command(DEFAULTS["truenas_node_exporter_unit_path"])
    for word in ("useradd", "groupadd", "sss_cache", "chown"):
        assert word not in cmd
    assert DEFAULTS["truenas_node_exporter_unit_path"] == "/etc/systemd/system/node_exporter.service"


def test_postinit_fields_fit_the_middleware_schema():
    assert len(DEFAULTS["truenas_node_exporter_postinit_comment"]) <= 255
    assert len(command(DEFAULTS["truenas_node_exporter_unit_path"])) <= 300


# --- identification and convergence ---------------------------------------


def _entry(cmd, eid, enabled=True, timeout=30, comment=None):
    return {"id": eid, "type": "COMMAND", "command": cmd, "when": "POSTINIT",
            "enabled": enabled, "timeout": timeout, "script": "",
            "comment": comment if comment is not None else DEFAULTS["truenas_node_exporter_postinit_comment"]}


NEW = command(DEFAULTS["truenas_node_exporter_unit_path"])


def render_with_tests(expr, **variables):
    """render() plus Ansible's Jinja tests (search, match), which it lacks."""
    from ansible.plugins.filter.core import FilterModule
    from ansible.plugins.test.core import TestModule

    env = Environment()
    env.filters.update(FilterModule().filters())
    env.tests.update(TestModule().tests())
    return env.from_string("{{ (" + expr + ") | to_json }}").render(**variables)


def _identified(entries):
    template = task(TASKS, "Identify the POSTINIT entries that restart node_exporter")[
        "ansible.builtin.set_fact"]["truenas_node_exporter_postinit"].strip()
    out = render_with_tests(template[2:-2], truenas_initscripts_raw={"stdout": json.dumps(entries)})
    return [e["id"] for e in json.loads(out)]


def test_the_hand_made_entry_is_found_and_the_watchdog_entry_is_not():
    assert _identified([_entry(LEGACY, 1), _entry(WDT_COMMAND, 2)]) == [1]
    assert _identified([_entry(NEW, 7), _entry(WDT_COMMAND, 2)]) == [7]
    assert _identified([_entry(WDT_COMMAND, 2)]) == []


def _converges(entry):
    t = task(TASKS, "Converge the node_exporter POSTINIT entry")
    variables = dict(
        truenas_node_exporter_postinit_enabled=True,
        truenas_node_exporter_postinit=[entry],
        truenas_node_exporter_postinit_command=NEW,
        truenas_node_exporter_postinit_timeout=DEFAULTS["truenas_node_exporter_postinit_timeout"],
        truenas_node_exporter_postinit_comment=DEFAULTS["truenas_node_exporter_postinit_comment"],
    )
    return all(json.loads(render(str(c), **variables)) for c in t["when"])


@pytest.mark.parametrize(
    "entry,expected",
    [
        (_entry(LEGACY, 1, comment="Recreate node_exporter user (TrueNAS wipes /etc/passwd on boot) and start exporter"), True),
        (_entry(NEW, 1, enabled=False), True),
        (_entry(NEW, 1, timeout=10), True),
        (_entry(NEW, 1, comment="old"), True),
        (_entry(NEW, 1), False),
    ],
    ids=["live-legacy-entry", "disabled", "wrong-timeout", "old-comment", "converged"],
)
def test_entry_converges_and_a_converged_run_changes_nothing(entry, expected):
    assert _converges(entry) is expected


def test_create_payload_carries_the_new_command():
    t = task(TASKS, "Register the node_exporter restart as a TrueNAS POSTINIT command")
    payload = json.loads(render_template(
        t["ansible.builtin.command"]["argv"][3],
        truenas_node_exporter_postinit_command=NEW,
        truenas_node_exporter_postinit_timeout=30,
        truenas_node_exporter_postinit_comment="c"))
    assert payload == {"type": "COMMAND", "command": NEW, "when": "POSTINIT",
                       "enabled": True, "timeout": 30, "comment": "c"}


def test_the_query_runs_when_only_the_node_exporter_entry_is_managed():
    when = task(TASKS, "Read the TrueNAS init and shutdown scripts")["when"]
    assert json.loads(render(when, truenas_wdt_disable_enabled=False,
                             truenas_node_exporter_postinit_enabled=True)) is True


# --- the account, in the config database -----------------------------------


def test_truenas_gets_a_middleware_account_not_useradd():
    assert HOST_VARS["node_exporter_truenas_account"] is True
    assert NE_DEFAULTS["node_exporter_truenas_account"] is False
    useradd = task(NE_TASKS, "Create node_exporter user")
    on = dict(node_exporter_truenas_account=True)
    off = dict(node_exporter_truenas_account=False)
    assert json.loads(render(useradd["when"], **on)) is False
    assert json.loads(render(useradd["when"], **off)) is True
    blk = task(NE_TASKS, "Manage the node_exporter account in the TrueNAS config database")
    assert json.loads(render(blk["when"], **on)) is True
    assert json.loads(render(blk["when"], **off)) is False


def test_account_is_created_before_the_unit_is_started():
    names = [t.get("name") for t in NE_TASKS]
    assert names.index("Manage the node_exporter account in the TrueNAS config database") < names.index(
        "Enable and start node_exporter")


def test_user_create_payload_matches_the_2510_schema():
    user = NE_DEFAULTS["node_exporter_truenas_user"]
    assert set(user) <= USER_CREATE_FIELDS
    assert user["username"] == "node_exporter"
    assert user["group_create"] is True  # the unit runs with Group=node_exporter
    assert user["shell"] in SHELL_CHOICES and user["shell"] == "/usr/sbin/nologin"
    assert user["password_disabled"] is True and user["smb"] is False
    assert "uid" not in user  # the middleware allocates it


@pytest.mark.parametrize("existing,creates", [("[]", True), ('[{"id": 71, "username": "node_exporter"}]', False)])
def test_create_runs_only_when_the_account_is_missing(existing, creates):
    t = block_task(NE_TASKS, "Manage the node_exporter account in the TrueNAS config database",
                   "Create the node_exporter account through the TrueNAS middleware")
    assert json.loads(render(t["when"], node_exporter_truenas_user_query={"stdout": existing})) is creates
    q = block_task(NE_TASKS, "Manage the node_exporter account in the TrueNAS config database",
                   "Look up the node_exporter account in the TrueNAS config database")
    assert json.loads(render_template(q["ansible.builtin.command"]["argv"][3],
                                      node_exporter_truenas_user={"username": "node_exporter"})) == [
        ["username", "=", "node_exporter"]]
    assert q["check_mode"] is False and q["changed_when"] is False
