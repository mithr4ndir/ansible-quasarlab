"""SQLite apps on NFS are scaled to 0 before a drain, never evicted (issue #293).

On 2026-12-13 a drain evicted sonarr, the replacement started on another node
while the old pod was still terminating on the same NFS SQLite file, and
Sonarr hit SQLITE_PROTOCOL and a "malformed" read. These tests evaluate the
playbook's own expressions with ansible-core's templar and conditional
against output in the shape the real commands print:

- tests/fixtures/k8s-media-pods-20261213.json is `kubectl -n media get pods
  -o json` from the live cluster on 2026-12-13, cut down to names, owner
  references, the pod-template-hash label and the node.
- The /ping bodies are what the API server's service proxy returned for
  sonarr and bazarr that day, including bazarr's web UI for /ping.

Nothing here talks to a cluster.
"""

from __future__ import annotations

import json
import re
from pathlib import Path

import pytest
import yaml

pytest.importorskip("ansible")
from ansible.parsing.dataloader import DataLoader  # noqa: E402
from ansible.playbook.conditional import Conditional  # noqa: E402
from ansible.plugins.loader import init_plugin_loader  # noqa: E402
from ansible.template import Templar  # noqa: E402

REPO = Path(__file__).resolve().parent.parent
PLAY = yaml.safe_load((REPO / "playbooks/k8s_rolling_reboot.yml").read_text())[0]
BLOCK = next(t for t in PLAY["tasks"] if "block" in t)
STOP = yaml.safe_load((REPO / "playbooks/tasks/k8s_sqlite_apps_stop.yml").read_text())
STOP_BLOCK = next(t for t in STOP if "block" in t)
START = yaml.safe_load((REPO / "playbooks/tasks/k8s_sqlite_apps_start.yml").read_text())
GROUP = yaml.safe_load((REPO / "group_vars/k8s.yml").read_text())
PODS_LISTING = json.loads((REPO / "tests/fixtures/k8s-media-pods-20261213.json").read_text())
for _pod in PODS_LISTING["items"]:  # taken with -n media, which the cut dropped
    _pod["metadata"]["namespace"] = "media"
PODS = json.dumps(PODS_LISTING)

SONARR_PING = '{\n  "status": "OK"\n}'
BAZARR_PING_OK = '{"status": "OK"}'
BAZARR_WEB_UI = '<!doctype html>\n<html lang="en">\n  <head>\n    <title>Bazarr</title>'
CLOCK = 1797188580  # 2026-12-13T19:03:00Z, when sonarr was evicted

init_plugin_loader([])

ALL_TASKS = PLAY["tasks"] + BLOCK["block"] + BLOCK["rescue"] + STOP + STOP_BLOCK["block"] + START


def task(name: str) -> dict:
    return next(t for t in ALL_TASKS if t["name"] == name)


def variables(task_: dict | None = None, **extra) -> dict:
    return {
        "inventory_hostname": "k8cluster3",
        "kubeconfig_path": "/home/ladino/.kube/config",
        "ansible_check_mode": False,
        **GROUP,
        **PLAY["vars"],
        **((task_ or {}).get("vars", {})),
        **extra,
    }


def render(value, task_: dict | None = None, **extra):
    return Templar(loader=DataLoader(), variables=variables(task_, **extra)).template(value)


def passes(conditions, task_: dict | None = None, **extra) -> bool:
    values = variables(task_, **extra)
    conditional = Conditional(loader=DataLoader())
    conditional.when = conditions if isinstance(conditions, list) else [conditions]
    return conditional.evaluate_conditional(Templar(loader=DataLoader(), variables=values), values)


def pods(*names_nodes: tuple[str, str], namespace: str = "media") -> str:
    """A pods listing, each pod owned by <deployment>-<hash>."""
    items = []
    for deployment, node in names_nodes:
        items.append(
            {
                "metadata": {
                    "name": f"{deployment}-5cfd9fb6f-abcde",
                    "namespace": namespace,
                    "uid": f"uid-{deployment}-{node}",
                    "labels": {"pod-template-hash": "5cfd9fb6f"},
                    "ownerReferences": [{"kind": "ReplicaSet", "name": f"{deployment}-5cfd9fb6f"}],
                },
                "spec": {"nodeName": node},
            }
        )
    return json.dumps({"items": items})


def project(windows: list | None, version: str = "1548061") -> dict:
    spec = {"sourceRepos": ["*"]}
    if windows is not None:
        spec["syncWindows"] = windows
    return {"stdout": json.dumps({"metadata": {"resourceVersion": version}, "spec": spec}), "rc": 0}


def on_node(listing: str, node: str = "k8cluster3") -> list:
    item = task("Work out which SQLite apps run on this node")
    pods_on_node = {"items": [p for p in json.loads(listing)["items"] if p["spec"]["nodeName"] == node]}
    return render(
        item["ansible.builtin.set_fact"]["k8s_sqlite_on_node"],
        item,
        inventory_hostname=node,
        k8s_sqlite_pods={"stdout": json.dumps(pods_on_node)},
    )


# --- the list -----------------------------------------------------------------


def test_the_sqlite_apps_are_a_variable_with_the_issue_list():
    media = ["sonarr", "radarr", "prowlarr", "bazarr", "jellyseerr", "qbittorrent"]
    assert GROUP["k8s_sqlite_apps"] == {**dict.fromkeys(media, "media"), "goatcounter": "dashboard"}
    assert set(GROUP["k8s_sqlite_apps_health"]) == {"sonarr", "radarr", "prowlarr", "bazarr"}
    for name in GROUP["k8s_sqlite_apps"]:
        assert name not in (REPO / "playbooks/tasks/k8s_sqlite_apps_stop.yml").read_text()
        assert name not in (REPO / "playbooks/tasks/k8s_sqlite_apps_start.yml").read_text()


# --- which apps are on the node ------------------------------------------------


def test_live_placement_k8cluster3_stops_five_and_drains_the_exporter():
    assert on_node(PODS, "k8cluster3") == ["bazarr", "jellyseerr", "prowlarr", "qbittorrent", "sonarr"]


def test_live_placement_k8cluster1_stops_radarr_but_not_nzbget():
    assert on_node(PODS, "k8cluster1") == ["radarr"]


def test_node_with_no_sqlite_app():
    assert on_node(PODS, "k8cluster2") == []


def test_owner_without_the_hash_suffix_is_not_guessed():
    listing = json.dumps(
        {
            "items": [
                {
                    "metadata": {
                        "namespace": "media",
                        "labels": {"pod-template-hash": "aaaa"},
                        "ownerReferences": [{"kind": "ReplicaSet", "name": "sonarr-bbbb"}],
                    },
                    "spec": {"nodeName": "k8cluster3"},
                },
                {"metadata": {"namespace": "media", "ownerReferences": [{"kind": "StatefulSet", "name": "sonarr"}]}, "spec": {"nodeName": "k8cluster3"}},
            ]
        }
    )
    assert on_node(listing) == []


def test_goatcounter_is_found_in_its_own_namespace_only():
    assert on_node(pods(("goatcounter", "k8cluster3"), namespace="dashboard")) == ["goatcounter"]
    assert on_node(pods(("goatcounter", "k8cluster3"), namespace="media")) == []
    assert on_node(pods(("sonarr", "k8cluster3"), namespace="dashboard")) == []


def deployments(*rows: tuple[str, str, int]) -> str:
    return json.dumps(
        {"items": [{"metadata": {"name": n, "namespace": ns}, "spec": {"replicas": r}} for n, ns, r in rows]}
    )


def test_deployment_already_at_zero_is_left_alone():
    item = task("Record what will be stopped")
    listing = deployments(("sonarr", "media", 1), ("radarr", "media", 0))
    stopped = render(
        item["ansible.builtin.set_fact"]["k8s_sqlite_stopped"],
        item,
        k8s_sqlite_on_node=["radarr", "sonarr"],
        k8s_sqlite_deployments={"stdout": listing},
    )
    assert stopped == {"sonarr": 1}


def test_only_the_listed_apps_in_their_namespace_are_recorded():
    # The listing covers every namespace.
    item = task("Record what will be stopped")
    stopped = render(
        item["ansible.builtin.set_fact"]["k8s_sqlite_stopped"],
        item,
        k8s_sqlite_on_node=["sonarr"],
        k8s_sqlite_deployments={
            "stdout": deployments(("sonarr", "other", 3), ("sonarr", "media", 1), ("homepage", "dashboard", 1))
        },
    )
    assert stopped == {"sonarr": 1}


# --- Argo CD ----------------------------------------------------------------


def window(clock: int = CLOCK) -> dict:
    item = task("Build the sync window")
    return render(item["ansible.builtin.set_fact"]["k8s_sqlite_window"], item, k8s_sqlite_clock={"stdout": str(clock)})


def test_window_denies_automated_sync_of_the_app_for_an_hour_from_now():
    assert window() == {
        "kind": "deny",
        "schedule": "3 19 13 12 *",
        "duration": "60m",
        "applications": ["dev"],
        "manualSync": True,
        "timeZone": "UTC",
    }


def test_window_is_in_utc_whatever_the_control_node_timezone(monkeypatch):
    # The window carries timeZone: UTC, so the cron fields must be UTC too.
    # In local time on a Pacific control node it would start 8 hours off and
    # pause nothing while the apps are down.
    import time

    monkeypatch.setenv("TZ", "America/Los_Angeles")
    time.tzset()
    try:
        assert window()["schedule"] == "3 19 13 12 *"
    finally:
        monkeypatch.undo()
        time.tzset()


def test_window_schedule_has_no_leading_zeros():
    assert window(1798761660)["schedule"] == "1 0 1 1 *"  # 2027-01-01T00:01:00Z


def test_the_app_that_owns_the_media_deployments_has_self_heal():
    # Checked against k8s-argocd on 2026-12-13: bootstrap/applicationset.yaml
    # makes one Application per environments/* directory with automated
    # prune and selfHeal, and environments/dev includes apps/media.
    assert GROUP["k8s_sqlite_apps_argocd_app"] == "dev"
    assert GROUP["k8s_sqlite_apps_argocd_project"] == "default"


def test_add_patch_tests_the_resource_version_and_keeps_other_windows():
    item = task("Add the deny sync window")
    theirs = {"kind": "allow", "schedule": "0 22 * * *", "duration": "1h", "applications": ["*"]}
    stale = {**window(CLOCK - 86400)}
    other_vars = {
        "k8s_sqlite_project": project([theirs, stale]),
        "k8s_sqlite_window": window(),
    }
    other_vars["k8s_sqlite_other_windows"] = render(GROUP["k8s_sqlite_windows_without_ours"], **other_vars)
    argv = render(item["ansible.builtin.command"]["argv"], item, **other_vars)
    assert argv[2:9] == ["patch", "appproject", "default", "--namespace", "argocd", "--type", "json"]
    patch = json.loads(argv[argv.index("--patch") + 1])
    assert patch[0] == {"op": "test", "path": "/metadata/resourceVersion", "value": "1548061"}
    assert patch[1] == {"op": "add", "path": "/spec/syncWindows", "value": [theirs, window()]}


def test_project_without_windows_today():
    assert render(GROUP["k8s_sqlite_windows_without_ours"], k8s_sqlite_project=project(None)) == []


@pytest.mark.parametrize(
    "change",
    [
        {"applications": ["dev", "prod"]},
        {"applications": ["prod"]},
        {"kind": "allow"},
        {"manualSync": False},
        {"timeZone": "America/Los_Angeles"},
        {"duration": "2h"},
    ],
)
def test_someone_elses_deny_window_is_never_removed(change):
    theirs = {**window(), **change}
    kept = render(GROUP["k8s_sqlite_windows_without_ours"], k8s_sqlite_project=project([theirs, window()]))
    assert kept == [theirs]


def test_remove_patch_drops_only_ours():
    item = task("Remove the deny sync window")
    theirs = {"kind": "deny", "schedule": "0 0 * * *", "duration": "1h", "applications": ["prod"]}
    argv = render(item["ansible.builtin.command"]["argv"], item, k8s_sqlite_project=project([theirs, window()], "1548999"))
    patch = json.loads(argv[argv.index("--patch") + 1])
    assert patch == [
        {"op": "test", "path": "/metadata/resourceVersion", "value": "1548999"},
        {"op": "add", "path": "/spec/syncWindows", "value": [theirs]},
    ]


# --- scale and wait -----------------------------------------------------------


def test_scale_to_zero_names_exactly_the_stopped_apps():
    item = task("Scale the SQLite apps to 0")
    loop = render(item["loop"], item, k8s_sqlite_stopped={"sonarr": 1, "goatcounter": 1})
    argvs = [render(item["ansible.builtin.command"]["argv"], item, item=i) for i in loop]
    assert [a[2:] for a in argvs] == [
        ["scale", "deployment", "goatcounter", "--namespace", "dashboard", "--replicas=0"],
        ["scale", "deployment", "sonarr", "--namespace", "media", "--replicas=0"],
    ]


def wait_done(listing: str, stopped: dict, rc: int = 0) -> bool:
    item = task("Wait until their pods are gone")
    return passes(item["until"], item, k8s_sqlite_left={"rc": rc, "stdout": listing}, k8s_sqlite_stopped=stopped)


def test_wait_holds_while_any_pod_of_a_stopped_app_remains_on_any_node():
    stopped = {"sonarr": 1, "bazarr": 1}
    # The 2026-12-13 shape: the old sonarr pod still terminating elsewhere.
    assert not wait_done(pods(("sonarr", "k8cluster2")), stopped)
    assert not wait_done(pods(("bazarr", "k8cluster3")), stopped)
    assert wait_done(pods(("nzbget", "k8cluster3"), ("radarr", "k8cluster1")), stopped)
    assert wait_done(json.dumps({"items": []}), stopped)


def test_wait_does_not_pass_when_kubectl_fails():
    assert not wait_done("", {"sonarr": 1}, rc=1)


def test_wait_matches_by_owner_not_by_label():
    # A pod with no app.kubernetes.io/name label still holds the wait.
    listing = json.loads(pods(("sonarr", "k8cluster2")))
    assert "app.kubernetes.io/name" not in listing["items"][0]["metadata"]["labels"]
    assert not wait_done(json.dumps(listing), {"sonarr": 1})


def test_wait_is_bounded_by_the_timeout():
    item = task("Wait until their pods are gone")
    assert int(render(item["retries"], item)) * item["delay"] >= GROUP["k8s_sqlite_apps_timeout_seconds"]


@pytest.mark.parametrize(
    "rc, stdout, ok",
    [(0, "0", True), (0, "1", False), (0, "", False), (1, "", False)],
)
def test_self_heal_check_fails_if_argo_scaled_one_back(rc, stdout, ok):
    item = task("Check that nothing scaled them back up")
    assert render(item["loop"], item, k8s_sqlite_stopped={"sonarr": 1, "bazarr": 1}) == ["bazarr", "sonarr"]
    assert passes(item["failed_when"], item, k8s_sqlite_replicas={"rc": rc, "stdout": stdout}) is not ok


def pod_uids(listing: str) -> list:
    item = task("Record what will be stopped")
    return render(item["ansible.builtin.set_fact"]["k8s_sqlite_pod_uids"], item, k8s_sqlite_pods={"stdout": listing})


def mount(uid: str, volume: str = "kubernetes.io~nfs/pvc-1") -> str:
    return f"192.168.1.15:/mnt/flash/k8s/x /var/lib/kubelet/pods/{uid}/volumes/{volume} nfs4 rw 0 0\n"


def test_uids_are_those_of_the_sqlite_pods_only():
    listing = json.loads(pods(("sonarr", "n1"), ("nzbget", "n1")))
    listing["items"] += json.loads(pods(("goatcounter", "n1"), namespace="dashboard"))["items"]
    assert pod_uids(json.dumps(listing)) == ["uid-sonarr-n1", "uid-goatcounter-n1"]


@pytest.mark.parametrize(
    "rc, stdout, ok",
    [
        (0, mount("uid-nzbget-n1"), True),
        # A volume of a stopped app is still mounted: its database may be open.
        (0, mount("uid-nzbget-n1") + mount("uid-sonarr-n1"), False),
        # No kubelet mount at all: the paths changed, so nothing was checked.
        (0, "/dev/sda1 / ext4 rw 0 0\n", False),
        (0, "", False),
        (1, mount("uid-nzbget-n1"), False),
    ],
)
def test_unmount_gate(rc, stdout, ok):
    item = task("Wait until the node has unmounted their volumes")
    assert passes(item["until"], item, k8s_sqlite_mounts={"rc": rc, "stdout": stdout}, k8s_sqlite_pod_uids=["uid-sonarr-n1"]) is ok


def test_unmount_gate_reads_the_node_itself_before_the_apps_count_as_stopped():
    item = task("Wait until the node has unmounted their volumes")
    assert "delegate_to" not in item
    names = [t["name"] for t in STOP_BLOCK["block"]]
    assert names.index("Wait until their pods are gone") < names.index(item["name"]) < names.index("Mark the SQLite apps as stopped")


# --- bring them back ---------------------------------------------------------


def test_scale_back_restores_each_apps_own_replicas():
    item = task("Scale the SQLite apps back")
    loop = render(item["loop"], item, k8s_sqlite_stopped={"sonarr": 1, "bazarr": 2})
    argvs = [render(item["ansible.builtin.command"]["argv"], item, item=i) for i in loop]
    assert [a[2:] for a in argvs] == [
        ["scale", "deployment", "bazarr", "--namespace", "media", "--replicas=2"],
        ["scale", "deployment", "sonarr", "--namespace", "media", "--replicas=1"],
    ]


def test_health_paths_and_bazarr_needs_its_api_path():
    item = task("Wait for their health endpoints")
    loop = render(item["loop"], item, k8s_sqlite_stopped={"sonarr": 1, "bazarr": 1, "jellyseerr": 1})
    assert loop == ["bazarr", "sonarr"]
    paths = [render(item["ansible.builtin.command"]["argv"], item, item=i)[-1] for i in loop]
    assert paths == [
        "/api/v1/namespaces/media/services/bazarr:6767/proxy/api/system/ping",
        "/api/v1/namespaces/media/services/sonarr:8989/proxy/ping",
    ]


@pytest.mark.parametrize(
    "rc, stdout, ok",
    [(0, SONARR_PING, True), (0, BAZARR_PING_OK, True), (0, BAZARR_WEB_UI, False), (1, "", False), (0, '{"status": "Starting"}', False)],
)
def test_health_needs_ok_in_the_body_not_just_200(rc, stdout, ok):
    item = task("Wait for their health endpoints")
    assert passes(item["until"], item, k8s_sqlite_health={"rc": rc, "stdout": stdout}) is ok


# --- sequence and safety ----------------------------------------------------


def test_sequence_cordon_stop_drain_start_reboot():
    names = [t["name"] for t in BLOCK["block"]]
    assert names[:5] == [
        "Cordon the node",
        "Stop the SQLite apps on this node",
        "Drain the node",
        "Start the SQLite apps on another node",
        "Record when the reboot starts",
    ]
    stop = next(t for t in BLOCK["block"] if t["name"] == "Stop the SQLite apps on this node")
    start = next(t for t in BLOCK["block"] if t["name"] == "Start the SQLite apps on another node")
    assert stop["ansible.builtin.import_tasks"] == "tasks/k8s_sqlite_apps_stop.yml"
    assert start["ansible.builtin.import_tasks"] == "tasks/k8s_sqlite_apps_start.yml"
    assert passes(start["when"], start, k8s_sqlite_stopped={}) is False
    assert passes(start["when"], start, k8s_sqlite_stopped={"sonarr": 1}) is True


def test_argo_is_paused_before_the_scale_and_checked_after():
    names = [t["name"] for t in STOP_BLOCK["block"]]
    assert names.index("Add the deny sync window") < names.index("Let Argo CD see the window")
    assert names.index("Let Argo CD see the window") < names.index("Scale the SQLite apps to 0")
    assert names.index("Scale the SQLite apps to 0") < names.index("Wait until their pods are gone")
    assert names.index("Wait until their pods are gone") < names.index("Check that nothing scaled them back up")
    assert names[-1] == "Mark the SQLite apps as stopped"


def test_window_is_removed_only_after_they_are_healthy():
    names = [t["name"] for t in START]
    assert names.index("Wait for their health endpoints") < names.index("Remove the deny sync window")


def test_stop_block_never_runs_in_check_mode_or_with_nothing_to_stop():
    assert passes(STOP_BLOCK["when"], STOP_BLOCK, k8s_sqlite_stopped={"sonarr": 1}) is True
    assert passes(STOP_BLOCK["when"], STOP_BLOCK, k8s_sqlite_stopped={}) is False
    assert passes(STOP_BLOCK["when"], STOP_BLOCK, k8s_sqlite_stopped={"sonarr": 1}, ansible_check_mode=True) is False


def test_reads_outside_the_block_are_read_only():
    for item in STOP:
        command = item.get("ansible.builtin.command")
        if command:
            assert item["changed_when"] is False, item["name"]
            assert item["check_mode"] is False, item["name"]
            assert render(command["argv"], item, k8s_sqlite_on_node=["sonarr"], k8s_sqlite_pods={"stdout": "{}"})[2] == "get"


def test_kubectl_always_runs_on_the_control_node():
    for item in STOP + STOP_BLOCK["block"] + START + BLOCK["rescue"]:
        if "ansible.builtin.command" in item and "k8s_kubectl" in str(item["ansible.builtin.command"]):
            assert item["delegate_to"] == "localhost", item["name"]


def test_never_rollout_restart():
    # Operator rule for the *arr apps: scale only. No command task in this
    # path may carry a restart, as an argv token or inside a command string.
    for item in ALL_TASKS:
        command = item.get("ansible.builtin.command") or item.get("ansible.builtin.shell")
        if command:
            assert "restart" not in str(command), item["name"]
    for path in [REPO / "playbooks/k8s_rolling_reboot.yml", *(REPO / "playbooks/tasks").glob("k8s_*.yml")]:
        assert "'restart'" not in path.read_text(), path


def test_no_failure_is_ignored_on_the_way_down():
    for item in STOP + STOP_BLOCK["block"] + START:
        assert "ignore_errors" not in item, item["name"]
        if item["name"] != "Check that nothing scaled them back up":
            assert "failed_when" not in item, item["name"]


def test_maintenance_window_k8s_class_goes_through_this_playbook():
    plays = yaml.safe_load((REPO / "playbooks/maintenance-window.yml").read_text())
    imports = [p for p in plays if p.get("ansible.builtin.import_playbook") == "k8s_rolling_reboot.yml"]
    assert len(imports) == 1
    assert "mw_k8s" in imports[0]["when"]
    # No drain anywhere that would bypass the stop. The maintenance window's
    # offline move of a control-plane node (tasks/maintenance_move_k8s.yml)
    # drains too, so the rule is: every file that drains imports the SQLite
    # stop before the drain and the start after it.
    drains = []
    for path in (REPO / "playbooks").rglob("*.yml"):
        text = path.read_text()
        if "'drain'" not in text:
            continue
        drains.append(path.name)
        stop, drain, start = (text.find(m) for m in ("k8s_sqlite_apps_stop.yml", "'drain'", "k8s_sqlite_apps_start.yml"))
        assert -1 < stop < drain < start, f"{path.name} drains without the SQLite stop before and start after"
    assert sorted(drains) == ["k8s_rolling_reboot.yml", "maintenance_move_k8s.yml"]


# --- the rescue ----------------------------------------------------------------


@pytest.mark.parametrize("quiesced, runs", [(True, True), (False, False)])
def test_rescue_brings_them_back_only_if_their_pods_were_gone(quiesced, runs):
    item = task("Bring the SQLite apps back after a failure")
    assert passes(item["when"], item, k8s_sqlite_quiesced=quiesced) is runs


def test_rescue_with_nothing_stopped_does_nothing():
    item = task("Bring the SQLite apps back after a failure")
    assert render(item["loop"], item) == []


def rescue_message(**extra) -> str:
    item = BLOCK["rescue"][-1]
    return render(
        item["ansible.builtin.fail"]["msg"],
        item,
        inventory_hostname="k8cluster3",
        ansible_failed_task={"name": "Drain the node"},
        k8s_cordon={"failed": False, "rc": 0},
        **extra,
    )


def test_rescue_message_when_the_wait_failed():
    text = rescue_message(k8s_sqlite_stopped={"sonarr": 1}, k8s_sqlite_quiesced=False)
    assert "LEFT AT 0" in text and "never rollout restart" in text
    assert "expires by itself within 60 minutes" in text


def test_rescue_message_when_everything_was_undone():
    text = rescue_message(
        k8s_sqlite_stopped={"sonarr": 1}, k8s_sqlite_quiesced=True, k8s_sqlite_rescue_window={"rc": 0}
    )
    assert "were scaled back and the Argo CD window was removed" in text


def test_rescue_message_when_undo_failed():
    text = rescue_message(
        k8s_sqlite_stopped={"sonarr": 1}, k8s_sqlite_quiesced=True, k8s_sqlite_rescue_window={"skipped": True}
    )
    assert "failed" in text and "kubectl get deploy -A" in text


def test_rescue_message_without_sqlite_apps_is_unchanged():
    text = rescue_message()
    assert "SQLite" not in text
    assert "k8cluster3 IS LEFT CORDONED" in text
