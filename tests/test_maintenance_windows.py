"""Maintenance windows: the schedule, the units, the silences and the lock.

The operator asked for patching windows with alerts muted, in which servers do
not all restart at once, above all the members of a cluster. On 2026-12-10 all
three control-plane nodes rebooted themselves at 03:00 and etcd lost quorum,
and on 2026-12-12 both Proxmox hosts were rebooted ten minutes apart.

No playbook is run. The schedule is checked with systemd's own calendar parser,
the templates are rendered, the silence expression goes through Ansible's
templating, and the shell library runs against a temporary directory.

Run from the repo root:
    uv run --with pytest --with pyyaml --with jinja2 --with "ansible-core==2.16.3" \\
        pytest -rs tests/test_maintenance_windows.py
"""

from __future__ import annotations

import itertools
import json
import re
import shutil
import subprocess
from datetime import datetime, timedelta, timezone
from pathlib import Path

import jinja2
import pytest
import yaml

REPO = Path(__file__).resolve().parents[1]
SCHEDULE = yaml.safe_load((REPO / "group_vars/all/maintenance_windows.yml").read_text())
WINDOWS = SCHEDULE["maintenance_windows"]
CLUSTERS = SCHEDULE["maintenance_clusters"]
PLAYBOOK = yaml.safe_load((REPO / "playbooks/maintenance-window.yml").read_text())
TEMPLATES = REPO / "roles/cmd_center/templates"
LIB = REPO / "scripts/lib/maintenance-window.sh"
UU = REPO / "roles/unattended_upgrades"

needs_systemd_analyze = pytest.mark.skipif(
    shutil.which("systemd-analyze") is None, reason="systemd-analyze not installed")
needs_flock = pytest.mark.skipif(shutil.which("flock") is None, reason="flock not installed")


def occurrences(on_calendar: str, count: int = 120) -> list[datetime]:
    """The next `count` start times, from systemd itself, from a fixed base."""
    result = subprocess.run(
        ["systemd-analyze", "calendar", f"--iterations={count}",
         "--base-time=2027-01-01 00:00:00 UTC", on_calendar],
        capture_output=True, text=True, timeout=30, env={"TZ": "UTC", "PATH": "/usr/bin:/bin"},
    )
    assert result.returncode == 0, result.stderr
    # TZ=UTC above, so systemd prints the times once, in UTC.
    stamps = re.findall(r"(?:Next elapse|Iteration #\d+):\s+\w+ (\d{4}-\d\d-\d\d \d\d:\d\d:\d\d) UTC",
                        result.stdout)
    assert len(stamps) == count, result.stdout
    return [datetime.strptime(s, "%Y-%m-%d %H:%M:%S").replace(tzinfo=timezone.utc) for s in stamps]


def spans(window: dict) -> list[tuple[datetime, datetime]]:
    duration = timedelta(minutes=window["duration_minutes"])
    return [(start, start + duration) for start in occurrences(window["on_calendar"])]


def window_of(host: str) -> list[str]:
    return [w["name"] for w in WINDOWS if host in w["hosts"]]


# --- the schedule -------------------------------------------------------------

def test_no_window_holds_two_members_of_one_cluster():
    for window in WINDOWS:
        for cluster, members in CLUSTERS.items():
            assert len(set(window["hosts"]) & set(members)) <= 1 or window["class"] == "k8s", (
                f"{window['name']} has {set(window['hosts']) & set(members)} of {cluster}")


def test_the_k8s_window_is_the_one_exception_and_reboots_one_node_at_a_time():
    # Its hosts are all three control-plane nodes, but k8s_rolling_reboot.yml
    # runs serial: 1 with gates, so only one is ever down.
    window = next(w for w in WINDOWS if w["class"] == "k8s")
    assert set(window["hosts"]) == set(CLUSTERS["k8s_control_plane"])
    rolling = yaml.safe_load((REPO / "playbooks/k8s_rolling_reboot.yml").read_text())
    assert rolling[0]["serial"] == 1
    imported = [p for p in PLAYBOOK if "ansible.builtin.import_playbook" in p]
    assert [p["ansible.builtin.import_playbook"] for p in imported] == [
        "k8s_rolling_reboot.yml", "k8s_serving_certs.yml"]
    # Every other window skips both.
    assert {p["when"] for p in imported} == {"groups['mw_k8s'] | default([]) | length > 0"}


def test_every_cluster_member_has_a_window_and_only_one():
    for members in CLUSTERS.values():
        for host in members:
            assert len(window_of(host)) == 1, f"{host} is in {window_of(host)}"


def test_every_host_is_in_at_most_one_window():
    hosts = [h for w in WINDOWS for h in w["hosts"]]
    assert len(hosts) == len(set(hosts))


def test_the_control_node_and_the_nas_are_in_no_window():
    assert window_of("command-center1") == []
    assert window_of("truenas") == []


def test_window_names_are_unique_and_safe_for_a_unit_name():
    names = [w["name"] for w in WINDOWS]
    assert len(names) == len(set(names))
    for name in names:
        assert re.fullmatch(r"[a-z0-9][a-z0-9-]*", name), name


def test_every_class_is_one_the_playbook_handles():
    handled = {"standalone", "k8s", "lb", "pbs", "proxmox"}
    assert {w["class"] for w in WINDOWS} <= handled
    groups = " ".join(str(p.get("hosts", "")) for p in PLAYBOOK)
    for cls in handled:
        assert f"mw_{cls}" in groups, cls


@needs_systemd_analyze
def test_no_two_windows_ever_overlap():
    timeline = sorted((s, e, w["name"]) for w in WINDOWS for s, e in spans(w))
    for (s1, e1, n1), (s2, e2, n2) in itertools.pairwise(timeline):
        assert e1 <= s2, f"{n1} {s1:%F %R}-{e1:%R} overlaps {n2} {s2:%F %R}"


@needs_systemd_analyze
def test_members_of_one_cluster_are_never_patched_on_the_same_day():
    # Stronger than not overlapping: a member that came back unwell has a day
    # to be noticed before its partner goes down.
    for cluster, members in CLUSTERS.items():
        days: dict[str, set] = {}
        for host in members:
            for name in window_of(host):
                window = next(w for w in WINDOWS if w["name"] == name)
                if window["class"] == "k8s":
                    continue
                days[host] = {s.date() for s, _ in spans(window)}
        for a, b in itertools.combinations(days, 2):
            if cluster == "haproxy":
                continue  # same day, 90 minutes apart, see the next test
            assert not days[a] & days[b], f"{a} and {b} share {sorted(days[a] & days[b])[:3]}"


@needs_systemd_analyze
def test_the_load_balancers_are_far_enough_apart_for_the_first_to_be_gated():
    nginx1, nginx2 = (next(w for w in WINDOWS if w["hosts"] == [h]) for h in ("nginx1", "nginx2"))
    for (_, end1), (start2, _) in zip(spans(nginx1), spans(nginx2)):
        assert start2 - end1 >= timedelta(minutes=30)


@needs_systemd_analyze
def test_the_proxmox_hosts_are_never_patched_in_the_same_week():
    weeks = {h: {s.isocalendar()[:2] for s, _ in spans(next(w for w in WINDOWS if w["hosts"] == [h]))}
             for h in CLUSTERS["proxmox"]}
    assert not weeks["pve"] & weeks["pve2"]


@needs_systemd_analyze
def test_windows_stay_clear_of_the_daily_backups():
    # PBS backups start at 10:10 UTC (pbs_backup_schedule in roles/pve/pbs_storage). A window opening
    # while vzdump runs would stop a guest mid-backup.
    for window in WINDOWS:
        for start, _ in spans(window):
            assert not (9 <= start.hour < 11), f"{window['name']} starts at {start:%R}"


def test_the_backup_schedule_is_the_one_the_previous_test_assumes():
    defaults = yaml.safe_load((REPO / "roles/pve/pbs_storage/defaults/main.yml").read_text())
    assert defaults["pbs_backup_schedule"] == "10:10 UTC"


@needs_systemd_analyze
def test_every_window_opens_at_least_once_a_month():
    for window in WINDOWS:
        starts = [s for s, _ in spans(window)]
        gaps = [b - a for a, b in itertools.pairwise(starts)]
        assert max(gaps) <= timedelta(days=35), window["name"]


# --- the units --------------------------------------------------------------

def render(name: str, **variables) -> str:
    env = jinja2.Environment(loader=jinja2.FileSystemLoader(TEMPLATES), undefined=jinja2.StrictUndefined,
                             keep_trailing_newline=True)
    return env.get_template(name).render(ansible_user="ladino",
                                         ansible_automation_repo_path="/var/lib/ansible-quasarlab/repo",
                                         maintenance_windows=WINDOWS, **variables)


def test_the_service_runs_the_window_named_by_the_instance():
    unit = render("ansible-maintenance@.service.j2")
    assert "ExecStart=/var/lib/ansible-quasarlab/repo/scripts/run-maintenance-window.sh %i\n" in unit
    assert "RuntimeDirectory=ansible-cp-maintenance-%i\n" in unit
    assert "Environment=ANSIBLE_SSH_CONTROL_PATH_DIR=/run/ansible-cp-maintenance-%i\n" in unit


def test_the_service_timeout_covers_the_longest_window():
    unit = render("ansible-maintenance@.service.j2")
    timeout = int(re.search(r"^TimeoutStartSec=(\d+)$", unit, re.M).group(1))
    assert timeout >= max(w["duration_minutes"] for w in WINDOWS) * 60
    assert timeout <= 4 * 3600, "an unbounded oneshot ends every later run of its timer"


@pytest.mark.parametrize("window", WINDOWS, ids=lambda w: w["name"])
def test_each_timer_starts_its_own_window(window):
    unit = render("ansible-maintenance.timer.j2", item=window)
    assert f"OnCalendar={window['on_calendar']}\n" in unit
    assert f"Unit=ansible-maintenance@{window['name']}.service\n" in unit
    assert "Persistent=true" not in unit


@needs_systemd_analyze
@pytest.mark.parametrize("window", WINDOWS, ids=lambda w: w["name"])
def test_each_calendar_parses_and_is_utc(window):
    assert window["on_calendar"].endswith(" UTC")
    occurrences(window["on_calendar"], count=2)


def test_the_timers_are_on_after_the_first_by_hand_runs():
    assert SCHEDULE["maintenance_windows_timers_enabled"] is True
    tasks = yaml.safe_load((REPO / "roles/cmd_center/tasks/ansible_timers.yml").read_text())
    switch = next(t for t in tasks if t.get("name") == "Enable or disable the maintenance window timers")
    assert switch["ansible.builtin.systemd"]["enabled"] == "{{ maintenance_windows_timers_enabled | bool }}"


# --- no automatic reboots ---------------------------------------------------

def merged(group_files: list[Path], host: str | None) -> dict:
    variables = yaml.safe_load((UU / "defaults/main.yml").read_text())
    for path in group_files:
        variables |= yaml.safe_load(path.read_text()) or {}
    if host:
        path = REPO / "host_vars" / host / "vars.yml"
        if path.exists():
            text = path.read_text()
            if not text.startswith("$ANSIBLE_VAULT"):
                variables |= yaml.load(text, Loader=_VaultTolerantLoader) or {}
    return variables


class _VaultTolerantLoader(yaml.SafeLoader):
    pass


_VaultTolerantLoader.add_constructor("!vault", lambda loader, node: "<vaulted>")


GROUP_FILES = [p for p in sorted((REPO / "group_vars").rglob("*.yml"))
               if not p.read_text().startswith("$ANSIBLE_VAULT")]


@pytest.mark.parametrize("host", sorted(p.name for p in (REPO / "host_vars").iterdir()) + [None])
def test_no_host_reboots_itself_from_unattended_upgrades(host):
    # Every group file at once, so a group that turned it back on is caught.
    for group_file in [None, *GROUP_FILES]:
        variables = merged([group_file] if group_file else [], host)
        assert variables["unattended_upgrades_auto_reboot"] is False, (host, group_file)


def test_the_rendered_config_says_no_reboot():
    env = jinja2.Environment(loader=jinja2.FileSystemLoader(UU / "templates"))
    variables = yaml.safe_load((UU / "defaults/main.yml").read_text())
    variables["unattended_upgrades_origins_pattern"] = []
    text = env.get_template("50unattended-upgrades.j2").render(**variables)
    assert 'Unattended-Upgrade::Automatic-Reboot "false";' in text
    assert "Automatic-Reboot-Time" not in text


# --- the silences -------------------------------------------------------------

ansible = pytest.importorskip("ansible")
from ansible.parsing.dataloader import DataLoader  # noqa: E402
from ansible.playbook.conditional import Conditional  # noqa: E402
from ansible.template import Templar  # noqa: E402

OPEN = PLAYBOOK[0]["tasks"]
CLOSE = PLAYBOOK[-1]["tasks"]


def open_task(name: str) -> dict:
    return next(t for t in OPEN if t["name"] == name)


def template(expression: str, variables: dict):
    return Templar(loader=DataLoader(), variables=variables).template(expression)


def silences(window_class: str, hosts: list[str], guests: list[str]) -> list[list[dict]]:
    expression = open_task("Build the silences")["ansible.builtin.set_fact"]["mw_silences"]
    return template(expression, {
        "mw": {"class": window_class}, "mw_hosts": hosts, "mw_affected": hosts + guests,
        "hostvars": {"pve": {"ansible_host": "192.168.1.10"}},
    })


def matches(matcher: dict, value: str) -> bool:
    if matcher["isRegex"]:
        return re.fullmatch(matcher["value"], value) is not None  # Alertmanager anchors regexes
    return matcher["value"] == value


def silenced(rules: list[list[dict]], labels: dict) -> bool:
    return any(all(m["name"] in labels and matches(m, labels[m["name"]]) for m in rule) for rule in rules)


def test_a_host_silence_covers_the_labels_its_alerts_carry():
    rules = silences("lb", ["nginx1"], [])
    assert silenced(rules, {"alertname": "NodeDown", "instance": "nginx1"})
    assert silenced(rules, {"alertname": "ServiceDown", "instance": "nginx1", "name": "haproxy.service"})
    assert silenced(rules, {"alertname": "Whatever", "instance": "nginx1:9101"})
    assert silenced(rules, {"alertname": "PveGuestDown", "name": "nginx1", "node": "pve"})


def test_a_host_silence_does_not_cover_its_partner_or_a_lookalike():
    rules = silences("lb", ["nginx1"], [])
    assert not silenced(rules, {"alertname": "NodeDown", "instance": "nginx2"})
    assert not silenced(rules, {"alertname": "NodeDown", "instance": "nginx10"})
    assert not silenced(rules, {"alertname": "PveGuestDown", "name": "nginx2", "node": "pve"})
    # A guest's name label is only silenced for PveGuestDown, so a systemd unit
    # that happens to share the name is not.
    assert not silenced(rules, {"alertname": "ServiceDown", "instance": "pbs1", "name": "nginx1"})


def test_a_kubernetes_node_silence_covers_its_node_label():
    rules = silences("k8s", ["k8cluster2"], [])
    assert silenced(rules, {"alertname": "KubeNodeNotReady", "node": "k8cluster2"})
    assert not silenced(rules, {"alertname": "KubeNodeNotReady", "node": "k8cluster3"})


def test_a_proxmox_silence_covers_the_host_its_guests_and_its_exporter():
    rules = silences("proxmox", ["pve"], ["k8cluster1", "nginx1"])
    assert silenced(rules, {"alertname": "NodeDown", "instance": "pve"})
    assert silenced(rules, {"alertname": "PveGuestDown", "node": "pve", "name": "jellyfin"})
    assert silenced(rules, {"alertname": "PveExporterDown", "instance": "192.168.1.10:9221"})
    assert silenced(rules, {"alertname": "NodeDown", "instance": "k8cluster1"})
    assert not silenced(rules, {"alertname": "NodeDown", "instance": "k8cluster2"})
    assert not silenced(rules, {"alertname": "PveExporterDown", "instance": "192.168.1.11:9221"})
    assert not silenced(rules, {"alertname": "PveExporterDown", "instance": "192.168.1.100:9221"})


def test_the_silence_lasts_exactly_the_window():
    body = open_task("Create the silences")["ansible.builtin.uri"]["body"]
    start = template(body["startsAt"], {"mw_clock": {"stdout": "1800000000"}, "mw": {"duration_minutes": 90}})
    end = template(body["endsAt"], {"mw_clock": {"stdout": "1800000000"}, "mw": {"duration_minutes": 90}})
    assert start == "2027-01-15T08:00:00Z"
    assert end == "2027-01-15T09:30:00Z"


def test_silences_are_created_before_any_host_is_touched_and_expired_last():
    names = [p.get("name") for p in PLAYBOOK]
    assert names[0] == "Open the maintenance window"
    assert names[-1] == "Close the maintenance window"
    expire = next(t for t in CLOSE if t["name"] == "Expire the silences")["ansible.builtin.uri"]
    assert expire["method"] == "DELETE"
    assert "/api/v2/silence/" in expire["url"]


def evaluate(condition: str, variables: dict) -> bool:
    loader = DataLoader()
    conditional = Conditional(loader=loader)
    conditional.when = [condition]
    return conditional.evaluate_conditional(Templar(loader=loader, variables=variables), variables)


def test_a_proxmox_window_refuses_while_the_host_runs_two_members_of_a_cluster():
    assert_task = open_task("Refuse while the host runs two members of one cluster")
    condition = assert_task["ansible.builtin.assert"]["that"]
    # pve2 today: k8cluster2 and k8cluster3.
    pve2 = ["k8cluster2", "k8cluster3", "nginx2", "pbs2"]
    results = {key: evaluate(condition, {"item": {"key": key, "value": value}, "mw_guests": pve2})
               for key, value in CLUSTERS.items()}
    assert results == {"k8s_control_plane": False, "haproxy": True, "pbs": True, "proxmox": True}
    pve = ["k8cluster1", "nginx1", "pbs1", "jellyfin"]
    assert all(evaluate(condition, {"item": {"key": k, "value": v}, "mw_guests": pve})
               for k, v in CLUSTERS.items())


def test_a_proxmox_window_refuses_while_the_host_runs_the_control_node():
    condition = open_task("Refuse while the Proxmox host runs the control node")["ansible.builtin.assert"]["that"]
    control = {"maintenance_control_node": SCHEDULE["maintenance_control_node"]}
    # pve2 on 2026-12-13, read with qm list.
    assert not evaluate(condition, {**control, "mw_guests": ["command-center1", "k8cluster2", "nginx2"]})
    assert evaluate(condition, {**control, "mw_guests": ["k8cluster1", "nginx1", "pbs1"]})
    assert SCHEDULE["maintenance_control_node"] == "command-center1"


def test_guests_are_read_from_qm_list():
    expression = open_task("Work out which guests the host reboot takes down")["ansible.builtin.set_fact"]["mw_guests"]
    qm = ("      VMID NAME                 STATUS     MEM(MB)    BOOTDISK(GB) PID\n"
          "       109 k8cluster2           running    16384             64.00 1234\n"
          "       111 k8cluster3           running    16384             64.00 1235\n"
          "       116 windows-2022         stopped    4096             100.00 0\n"
          "       118 not-in-inventory     running    2048              10.00 1236\n")
    guests = template(expression, {"mw_qm_list": {"results": [{"stdout": qm}]},
                                   "groups": {"all": ["k8cluster2", "k8cluster3", "windows-2022"]}})
    assert guests == ["k8cluster2", "k8cluster3"]


# --- check mode changes nothing ------------------------------------------------

def all_tasks(tasks: list[dict]):
    for task in tasks:
        yield task
        for key in ("block", "rescue", "always"):
            yield from all_tasks(task.get(key, []))


WRITES = ("ansible.builtin.reboot", "ansible.builtin.copy")


def guarded(task: dict, parents: list[dict]) -> bool:
    conditions = []
    for t in [task, *parents]:
        when = t.get("when", [])
        conditions += when if isinstance(when, list) else [when]
    return "not ansible_check_mode" in conditions


def walk(tasks: list[dict], parents: list[dict] | None = None, base: Path = REPO / "playbooks"):
    """Every task with the tasks and blocks around it, following import_tasks
    into playbooks/tasks/ with the import as a parent, so a guard on the import
    site counts and a write in an imported file cannot hide from the test."""
    parents = parents or []
    for task in tasks:
        yield task, parents
        for key in ("block", "rescue", "always"):
            yield from walk(task.get(key, []), [*parents, task], base)
        imported = task.get("ansible.builtin.import_tasks")
        if imported:
            path = base / imported
            yield from walk(yaml.safe_load(path.read_text()), [*parents, task], path.parent)


# Commands that change a guest, a host or the cluster.
WRITE_COMMAND = re.compile(
    r"node-maintenance (enable|disable)|ha-manager set |qm', '(migrate|shutdown|start|stop)'|^qm (migrate|shutdown|start|stop) "
    r"|'(cordon|uncordon|drain|scale|patch)'")


def test_every_write_is_skipped_in_check_mode():
    found = 0
    for play in PLAYBOOK:
        for task, parents in walk(play.get("tasks", [])):
            uri = task.get("ansible.builtin.uri", {})
            command = task.get("ansible.builtin.command", "")
            command = command.get("argv", command.get("cmd", "")) if isinstance(command, dict) else command
            if (any(k in task for k in WRITES) or uri.get("method") in ("POST", "DELETE")
                    or WRITE_COMMAND.search(str(command))):
                found += 1
                assert guarded(task, parents), task["name"]
    assert found >= 15


def test_the_write_detector_sees_every_kind_of_write():
    for command in ("qm shutdown 111 --timeout 300", "qm start 121", "ha-manager crm-command node-maintenance enable pve",
                    "ha-manager crm-command node-maintenance disable pve", "ha-manager set vm:115 --state stopped",
                    "{{ ['qm', 'migrate', mw_mig_vmid | string, mw_mig_to] }}",
                    "{{ k8s_kubectl + ['cordon', inventory_hostname] }}",
                    "{{ k8s_kubectl + ['drain', inventory_hostname] }}"):
        assert WRITE_COMMAND.search(command), command
    for command in ("qm list", "ha-manager status", "iscsiadm -m session", "pvesh get /cluster/resources --output-format json", "date +%s"):
        assert not WRITE_COMMAND.search(command), command


# --- HA guests and iSCSI targets across a Proxmox reboot (issues #410, #411) -------

PROXMOX_TASKS = next(p for p in PLAYBOOK if p["name"] == "Patch and reboot a Proxmox host")["tasks"]
REBOOT_BLOCK = next(t for t in PROXMOX_TASKS if t["name"] == "Reboot the host in HA maintenance mode")

# `ha-manager status` on 2026-12-24, before the window, with one service added.
HA_STATUS = """quorum OK
master pve2 (active, Thu Dec 24 20:58:14 2026)
lrm pve (idle, watchdog standby, Thu Dec 24 20:58:14 2026)
lrm pve2 (active, watchdog active, Thu Dec 24 20:58:09 2026)
service vm:115 (pve2, started)
service vm:900 (pve, started)
"""
QM_BEFORE = "      VMID NAME       STATUS\n       109 k8cluster2 running    1\n       115 jellyfin   running    1\n"


def ha_task(name: str) -> dict:
    return next(t for t in all_tasks(PROXMOX_TASKS) if t["name"] == name)


def test_only_the_started_ha_guests_of_this_host_are_stopped():
    expression = ha_task("Record the HA guests that go down with the host")["ansible.builtin.set_fact"]["mw_ha_sids"]
    for host, status, expected in (("pve2", HA_STATUS, ["vm:115"]), ("pve", HA_STATUS, ["vm:900"]),
                                   ("pve2", HA_STATUS.replace("(pve2, started)", "(pve2, stopped)"), []),
                                   ("pve2", "quorum OK\n", [])):
        assert template(expression, {"mw_ha_before": {"stdout": status}, "inventory_hostname": host}) == expected


def test_ha_guests_are_stopped_before_maintenance_mode_and_never_moved():
    names = [t["name"] for t in REBOOT_BLOCK["block"]]
    order = ["Record the guests running now", "Stop the HA guests on the host",
             "Wait for the HA guests to stop on the host", "Put the host in HA maintenance mode",
             "Reboot the host and wait for SSH"]
    assert [n for n in names if n in order] == order
    text = str(PROXMOX_TASKS)
    assert "crm-command migrate" not in text and "crm-command relocate" not in text


@pytest.mark.parametrize("state, done", [
    ("started", False), ("request_stop", False), ("migrate", False), ("error", False), ("stopped", True)])
def test_the_host_is_not_touched_until_its_ha_guests_are_stopped(state, done):
    condition = ha_task("Wait for the HA guests to stop on the host")["until"]
    status = HA_STATUS.replace("(pve2, started)", f"(pve2, {state})")
    assert evaluate(condition, {"mw_ha_status": {"stdout": status}, "inventory_hostname": "pve2"}) is done


def test_ha_guests_start_again_even_after_a_failure_and_only_out_of_maintenance():
    always = REBOOT_BLOCK["always"]
    assert [t["name"] for t in always] == [
        "Take the host out of HA maintenance mode", "Wait until the host is out of HA maintenance mode",
        "Start the HA guests again"]
    # From the other host: this one may not have come back.
    assert {t["delegate_to"] for t in always} == {"{{ mw_ha_peer }}"}
    assert template(REBOOT_BLOCK["vars"]["mw_ha_peer"],
                    {"groups": {"proxmox": ["pve", "pve2"]}, "inventory_hostname": "pve2"}) == "pve"
    assert always[1]["ignore_errors"] is True
    assert "when" not in always[2] and always[2]["loop"] == "{{ mw_ha_sids }}"


@pytest.mark.parametrize("after, done", [
    (QM_BEFORE, True), (QM_BEFORE.replace("115 jellyfin   running", "115 jellyfin   stopped"), False),
    ("       109 k8cluster2 running    1\n", False)])
def test_the_wait_for_guests_comes_after_the_ha_guests_start(after, done):
    names = [t["name"] for t in PROXMOX_TASKS]
    wait = ha_task("Wait for the guests that were running to run again")
    assert names.index(wait["name"]) > names.index(REBOOT_BLOCK["name"])
    facts = {"mw_qm_before": {"stdout": QM_BEFORE}, "mw_qm_after": {"stdout": after}}
    values = {k: template(v, facts) for k, v in wait["vars"].items()}
    assert values["before"] == ["109", "115"]
    assert evaluate(wait["until"], values) is done


ISCSI = ("tcp: [1] 10.10.12.2:3260,1 iqn.2005-10.org.freenas.ctl:proxmox-flash (non-flash)\n"
         "tcp: [2] 10.10.12.2:3260,1 iqn.2005-10.org.freenas.ctl:proxmox-plugin (non-flash)\n")


@pytest.mark.parametrize("before, after, done", [
    (ISCSI, ISCSI, True), (ISCSI, ISCSI.splitlines()[0], False), (ISCSI, "", False), ("", "", True)])
def test_every_iscsi_target_must_be_back_after_the_reboot(before, after, done):
    wait = ha_task("Wait for every iSCSI target to be logged in again")
    facts = {"mw_iscsi_before": {"stdout": before}, "mw_iscsi_after": {"stdout": after}}
    values = {k: template(v, facts) for k, v in wait["vars"].items()}
    assert evaluate(wait["until"], values) is done
    assert evaluate(wait["failed_when"], values) is not done


@pytest.mark.parametrize("args", [["pve2", "--check"], ["pve2", "pve"]])
def test_the_runner_refuses_extra_arguments_and_runs_nothing(tmp_path, args):
    env = {"PATH": "/usr/bin:/bin", "HOME": str(tmp_path), "ANSIBLE_AUTOMATION_REPO_DIR": str(tmp_path),
           "ANSIBLE_LOG_DIR": str(tmp_path / "log"), "ANSIBLE_TEXTFILE_DIR": str(tmp_path / "prom")}
    proc = subprocess.run(["bash", str(REPO / "scripts/run-maintenance-window.sh"), *args],
                          capture_output=True, text=True, timeout=30, env=env)
    assert proc.returncode == 2
    assert "Nothing was run" in proc.stderr and "--check" in proc.stderr
    assert list(tmp_path.iterdir()) == []


GATE_FILES = sorted((REPO / "playbooks/tasks").glob("maintenance_gates_*.yml"))


@pytest.mark.parametrize("path", GATE_FILES, ids=lambda p: p.stem)
def test_gates_only_read_and_run_in_check_mode(path):
    for task in yaml.safe_load(path.read_text()):
        if any(k in task for k in ("ansible.builtin.command", "ansible.builtin.uri", "ansible.builtin.systemd")):
            if "ansible.builtin.systemd" in task:
                assert set(task["ansible.builtin.systemd"]) == {"name"}, f"{task['name']} must only read the unit"
            assert task.get("check_mode") is False, f"{path.name}: {task['name']} would be skipped by --check"
            assert task.get("changed_when", False) is False or "ansible.builtin.uri" in task, task["name"]
        module = next(k for k in task if k.startswith("ansible.builtin."))
        assert module in {"ansible.builtin.command", "ansible.builtin.uri", "ansible.builtin.assert",
                          "ansible.builtin.systemd",
                          "ansible.builtin.wait_for_connection"}, f"{path.name}: {module}"


def test_there_is_a_gate_file_for_each_class_that_has_one():
    assert {p.stem for p in GATE_FILES} == {
        "maintenance_gates_standalone", "maintenance_gates_lb", "maintenance_gates_pbs", "maintenance_gates_proxmox"}


# --- the lock that keeps the other timers away ------------------------------------

def limit(state: Path, hold: bool, hosts: str) -> str:
    (state / "active-hosts").write_text(hosts)
    lock = state / "window.lock"
    lock.touch()
    script = f'MAINTENANCE_STATE_DIR="{state}"; source "{LIB}"; maintenance_limit_args'
    if hold:
        script = f'exec 9>"{lock}"; flock 9; {script}'
    result = subprocess.run(["bash", "-c", script], capture_output=True, text=True, timeout=30)
    assert result.returncode == 0, result.stderr
    return result.stdout


@needs_flock
def test_the_other_timers_leave_out_the_window_hosts_while_it_runs(tmp_path):
    assert limit(tmp_path, True, "pve\nk8cluster1\n") == "--limit=all:!pve:!k8cluster1\n"


@needs_flock
def test_a_window_that_died_does_not_keep_hosts_out(tmp_path):
    assert limit(tmp_path, False, "pve\n") == ""


@needs_flock
def test_a_name_that_is_not_a_host_name_is_dropped(tmp_path):
    out = limit(tmp_path, True, "nginx1\n--extra-vars=evil\nall:&x\n\nuptime-kuma\n")
    assert out == "--limit=all:!nginx1:!uptime-kuma\n"


@needs_flock
def test_no_lock_file_means_no_window(tmp_path):
    script = f'MAINTENANCE_STATE_DIR="{tmp_path}"; source "{LIB}"; maintenance_limit_args'
    assert subprocess.run(["bash", "-c", script], capture_output=True, text=True).stdout == ""


@pytest.mark.parametrize("runner", ["run-proxmox.sh", "run-security.sh"])
def test_the_timer_runners_pass_the_limit_to_every_playbook(runner):
    text = (REPO / "scripts" / runner).read_text()
    calls = re.findall(r"^\s*(?:with_playbook_lock )?ansible-playbook .*$", text, re.M)
    assert calls and all('${MAINTENANCE_LIMIT:+"$MAINTENANCE_LIMIT"}' in c for c in calls)
    first_call = re.search(r"^\s*(?:with_playbook_lock )?ansible-playbook ", text, re.M).start()
    assert text.index("maintenance_limit_args)") < first_call


def test_proxmox_gate_counts_every_cluster_node():
    """pve3 and pve4 joined the cluster but sit in pve_monitored, so comparing the
    online nodes with `proxmox` alone could never be true and no window could start."""
    from jinja2.nativetypes import NativeEnvironment

    tasks = yaml.safe_load((Path(__file__).resolve().parents[1] / "playbooks/tasks/maintenance_gates_proxmox.yml").read_text())
    gate = next(t for t in tasks if t["name"] == "Gate on every Proxmox node online")
    env = NativeEnvironment()
    env.filters["from_json"] = json.loads
    check = env.compile_expression(gate["until"])
    groups = {"proxmox": ["pve", "pve2"], "pve_monitored": ["pve3", "pve4"]}

    def passes(down=()):
        nodes = [{"node": n, "status": "offline" if n in down else "online"} for n in ("pve4", "pve", "pve3", "pve2")]
        return check(mw_pve_nodes={"rc": 0, "stdout": json.dumps(nodes)}, groups=groups)

    assert passes()
    assert not passes(down=("pve4",))
    assert not passes(down=("pve2",))
