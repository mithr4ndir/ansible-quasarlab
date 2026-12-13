"""Task output must not carry secrets (#262).

The crowdsec role printed the bouncer's API key into the run log every 30
minutes. Vector shipped it to Loki, and ARA recorded it from four tasks, only
one of which showed it on screen: ARA stores the whole result, including the
base64 slurp returns and the full file lineinfile returns as its diff.

So these tests check what Ansible hands to callbacks, not only that a keyword is
present. Nothing here runs a playbook: modules run against temporary files, and
the results go through the same cleaning Ansible applies before any callback.
"""

from __future__ import annotations

import base64
import json
import re
import shutil
import subprocess
import sys
from pathlib import Path

import pytest
import yaml

REPO = Path(__file__).resolve().parents[1]
CROWDSEC = REPO / "roles" / "crowdsec" / "tasks" / "main.yml"
FIXTURE = REPO / "tests" / "fixtures" / "crowdsec-firewall-bouncer-0.0.38.yaml"
BOUNCER_CONF = "/etc/crowdsec/bouncers/crowdsec-firewall-bouncer.yaml"
KEY = "dummy-bouncer-key-not-a-real-secret"

# Reading one of these yields the key. `bouncer_key is changed` does not.
KEY_EXPR = re.compile(
    r"\bbouncer_key\.stdout|\bexisting_bouncer_key\.content|\bcrowdsec_bouncer_api_key\b")
KEY_REGISTERS = {"bouncer_key", "existing_bouncer_key"}


def load(path: Path) -> list:
    return yaml.load(path.read_text(), Loader=_VaultSafeLoader) or []


class _VaultSafeLoader(yaml.SafeLoader):
    pass


_VaultSafeLoader.add_constructor("!vault", lambda loader, node: "vaulted")

TASKS = load(CROWDSEC)


def handles_key(task: dict) -> bool:
    return bool(KEY_EXPR.search(json.dumps(task))) or task.get("register") in KEY_REGISTERS


def edits_bouncer_conf(task: dict) -> bool:
    return any(isinstance(v, dict) and BOUNCER_CONF in (v.get("path"), v.get("dest"))
               for v in task.values())


def run_lineinfile(task: dict, conf: Path) -> dict:
    """Run the role's real edit through the real module, as a --diff run would."""
    args = dict(task["ansible.builtin.lineinfile"])
    args.pop("validate", None)  # needs the bouncer binary, which only npm has
    args["path"] = str(conf)
    args["line"] = args["line"].replace("{{ crowdsec_bouncer_api_key }}", KEY)
    args["_ansible_diff"] = task.get("diff", True)
    proc = subprocess.run(
        [sys.executable, "-m", "ansible.modules.lineinfile"],
        input=json.dumps({"ANSIBLE_MODULE_ARGS": args}),
        capture_output=True, text=True, timeout=60, check=False,
    )
    assert proc.returncode == 0, proc.stdout + proc.stderr
    return json.loads(proc.stdout)


def seen_by_callbacks(task: dict, result: dict) -> str:
    """What the log and ARA get: Ansible cleans every result before a callback."""
    from ansible.executor.task_result import TaskResult
    from ansible.playbook.task import Task

    cleaned = Task()
    cleaned.name = task["name"]
    cleaned.action = next(k for k in task if "." in k)
    cleaned.no_log = task.get("no_log", False)
    return json.dumps(TaskResult("npm", cleaned, dict(result), {}).clean_copy()._result)


def test_every_task_handling_the_bouncer_key_is_hidden():
    found = [t for t in TASKS if handles_key(t)]
    # Register, save, read, set fact, configure. Fewer means the match broke.
    assert len(found) == 5, [t["name"] for t in found]
    assert [t["name"] for t in found if t.get("no_log") is not True] == []


def test_no_edit_of_the_bouncer_config_exposes_the_key(tmp_path):
    edits = [t for t in TASKS if edits_bouncer_conf(t)]
    assert len(edits) == 4, [t["name"] for t in edits]
    conf = tmp_path / "bouncer.yaml"
    for task in edits:
        shutil.copy(FIXTURE, conf)
        conf.write_text(re.sub(r"(?m)^api_key:.*$", f"api_key: {KEY}", conf.read_text()))
        assert KEY in conf.read_text(), "fixture has no api_key line"
        # First pass changes the file, second is the usual run that changes nothing.
        for _ in range(2):
            assert KEY not in seen_by_callbacks(task, run_lineinfile(task, conf)), task["name"]


def test_the_key_would_show_without_the_masking(tmp_path):
    """Guards the test above: proves it can see a leak."""
    conf = tmp_path / "bouncer.yaml"
    conf.write_text(f"api_key: {KEY}\niptables_chains:\n  - INPUT\n")
    hook = next(t for t in TASKS if t["name"] == "Hook the bouncer into DOCKER-USER")
    hook = {k: v for k, v in hook.items() if k not in ("diff", "no_log")}
    assert KEY in seen_by_callbacks(hook, run_lineinfile(hook, conf))


@pytest.mark.parametrize("name, result", [
    ("Register firewall bouncer", {"stdout": KEY}),
    ("Read existing bouncer API key", {"content": base64.b64encode(KEY.encode()).decode()}),
    ("Set bouncer API key fact", {"ansible_facts": {"crowdsec_bouncer_api_key": KEY}}),
])
def test_results_that_carry_the_key_are_censored(name, result):
    task = next(t for t in TASKS if t["name"] == name)
    seen = seen_by_callbacks(task, result)
    assert "censored" in seen
    assert KEY not in seen
    assert base64.b64encode(KEY.encode()).decode() not in seen


def test_the_key_is_still_written(tmp_path):
    conf = tmp_path / "bouncer.yaml"
    shutil.copy(FIXTURE, conf)
    for task in TASKS:
        if edits_bouncer_conf(task):
            run_lineinfile(task, conf)
    written = yaml.safe_load(conf.read_text())
    assert written["api_key"] == KEY
    assert written["api_url"] == "http://127.0.0.1:8080/"


# --- every other role ---

SECRET_VAR = re.compile(r"(?:password|secret_key|api_key|token_value|webhook_url|admin_token)\b")


def flat_tasks(tasks, inherited=False):
    for task in tasks or []:
        no_log = task.get("no_log", inherited)
        for section in ("block", "rescue", "always"):
            yield from flat_tasks(task.get(section), no_log)
        if "block" not in task:
            yield task, no_log


def files_with_secret_content():
    """(role, task, no_log) for each template or copy that writes a secret."""
    for path in sorted((REPO / "roles").glob("**/tasks/*.yml")):
        role = path.parent.parent
        for task, no_log in flat_tasks(load(path)):
            template = task.get("ansible.builtin.template") or task.get("template")
            copy = task.get("ansible.builtin.copy") or task.get("copy")
            text = ""
            if isinstance(template, dict):
                source = role / "templates" / str(template.get("src"))
                text = source.read_text() if source.is_file() else ""
            elif isinstance(copy, dict):
                text = str(copy.get("content", ""))
            if any(SECRET_VAR.search(e) for e in re.findall(r"\{\{(.*?)\}\}", text, re.S)):
                yield role.relative_to(REPO / "roles").as_posix(), task["name"], no_log


def test_files_holding_secrets_are_written_without_output():
    """--diff prints such a file when it changes, which is when it is rotated."""
    found = list(files_with_secret_content())
    roles = {role for role, _, _ in found}
    assert {"authentik", "jellyfin", "monitoring/pve_exporter", "nut_client"} <= roles, roles
    assert [(role, name) for role, name, no_log in found if no_log is not True] == []
