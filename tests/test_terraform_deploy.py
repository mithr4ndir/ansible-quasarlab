"""Planning merged Terraform changes, and applying only what was approved.

The service runs against real git repositories with a fake GitHub and a fake
terraform that plans whatever plan.json says. Nothing here reaches the lab. The
last test uses the real terraform, without any provider, where it is installed.
"""

from __future__ import annotations

import fcntl
import json
import os
import shutil
import subprocess
import sys
import time
from pathlib import Path

import jinja2
import pytest
import yaml

REPO = Path(__file__).resolve().parents[1]
ROLE = REPO / "roles" / "deploy_on_merge"
sys.path.insert(0, str(ROLE / "files"))

import terraform_deploy as tfd  # noqa: E402

DEFAULTS = yaml.safe_load((ROLE / "defaults" / "main.yml").read_text())

# Plans what world.json says is still missing; an apply makes it so.
FAKE_WRAPPER = """#!/usr/bin/env python3
import json, os, sys
from pathlib import Path
stack = Path(sys.argv[1].split("=", 1)[1]); command, rest = sys.argv[2], sys.argv[3:]
world = Path(os.environ["FAKE_WORLD"]) / f"{stack.name}.json"
data = json.loads(world.read_text()) if world.exists() else {"changes": []}
with open(os.environ["FAKE_LOG"], "a") as log:
    print(stack.name, command, file=log)
Path(os.environ["FAKE_LOG"] + ".env").write_text(json.dumps(dict(os.environ)))
if command in data.get("fail", []):
    sys.exit("boom password=hunter2")
if command == "plan":
    out = next(a for a in rest if a.startswith("-out="))[5:]
    Path(out).write_text(json.dumps({"resource_changes": data["changes"]}))
if command == "apply":
    assert json.loads(Path(rest[-1]).read_text())["resource_changes"] == data["changes"]
    world.write_text(json.dumps({"changes": data.get("left", [])}))
"""
FAKE_TERRAFORM = "#!/bin/sh\ncat \"$4\"\n"
CHECKER = """import json, sys
plan = json.load(open(sys.argv[1]))
print("  checked")
sys.exit(any(c["change"]["after"].get("memory") == 1 for c in plan["resource_changes"] if c["change"]["after"]))
"""


def change(actions=("update",), address="vm.a", before=None, after=None, **more):
    before = {"memory": 2, "cipassword": "old-secret"} if before is None else before
    after = {**before, "memory": 4} if after is None else after
    return {"address": address, "change": {"actions": list(actions), "before": before, "after": after, **more}}


class FakeGitHub:
    token = ""

    def __init__(self):
        self.newest = None

    def newest_deployment(self):
        return self.newest


class Lab:
    def __init__(self, tmp: Path, monkeypatch, mode: str = "apply"):
        self.tmp = tmp
        self.origin = tmp / "origin"
        self.world = tmp / "world"
        self.world.mkdir()
        self.log = tmp / "log"
        monkeypatch.setenv("FAKE_WORLD", str(self.world))
        monkeypatch.setenv("FAKE_LOG", str(self.log))
        monkeypatch.setenv("OP_SERVICE_ACCOUNT_TOKEN", "must-not-leak")
        fake_bin = tmp / "bin"
        fake_bin.mkdir()
        (fake_bin / "terraform").write_text(FAKE_TERRAFORM)
        (fake_bin / "terraform").chmod(0o755)
        monkeypatch.setenv("PATH", f"{fake_bin}{os.pathsep}{os.environ['PATH']}")
        subprocess.run(["git", "init", "-q", "-b", "main", str(self.origin)], check=True)
        for stack in ("web", "db", "self"):
            self.write(f"proxmox/{stack}/backend.tf", "terraform {}\n")
        self.write("scripts/check-plan.py", CHECKER)
        self.write("scripts/tf-cached-secrets.sh", FAKE_WRAPPER)
        (self.origin / "scripts/tf-cached-secrets.sh").chmod(0o755)
        self.first = self.commit()
        self.config = tmp / "config.json"
        self.config.write_text(json.dumps({
            "mode": mode, "repository": "o/r", "remote": str(self.origin), "environment": "lab",
            "root": str(tmp / "root"), "runtime": str(tmp / "run"),
            "stacks": {"web": "approve", "db": "approve", "self": "plan"}, "ignored": [],
            "maintenance_lock": str(tmp / "window.lock"), "prom_file": str(tmp / "tf.prom"),
        }))
        self.github = FakeGitHub()
        self.start()

    def start(self):
        self.deployer = tfd.TerraformDeployer(tfd.Config(self.config), self.github)
        self.deployer.prepare()

    def git(self, *args):
        ident = ["-c", "user.name=t", "-c", "user.email=t@example.invalid"]
        return subprocess.run(["git", "-C", str(self.origin), *ident, *args], check=True, capture_output=True, text=True).stdout.strip()

    def write(self, rel, text):
        path = self.origin / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)

    def commit(self):
        self.git("add", "-A")
        self.git("commit", "-q", "--allow-empty", "-m", "c")
        return self.git("rev-parse", "HEAD")

    def merge(self, *paths):
        for path in paths:
            self.write(path, f"# {time.time_ns()}\n")
        return self.ready(self.commit())

    def ready(self, sha):
        self.github.newest = ((self.github.newest or (0,))[0] + 1, sha)
        self.round()
        return sha

    def round(self):
        self.deployer.main_checked = 0
        self.deployer.check_github()
        self.deployer.work()

    def wants(self, stack, *changes, **more):
        (self.world / f"{stack}.json").write_text(json.dumps({"changes": list(changes), **more}))

    def calls(self, command=""):
        lines = self.log.read_text().splitlines() if self.log.exists() else []
        self.log.unlink(missing_ok=True)
        return sorted(line for line in lines if command in line)

    def approve(self, stack, ident=None):
        ident = ident or self.stacks[stack]["id"]
        (self.deployer.cfg.requests / f"approve-{stack}.{ident}").touch()
        self.deployer.work()

    @property
    def stacks(self):
        return self.deployer.state["stacks"]

    @property
    def metrics(self):
        return (self.tmp / "tf.prom").read_text()


@pytest.fixture
def lab(tmp_path, monkeypatch) -> Lab:
    made = Lab(tmp_path, monkeypatch)
    made.ready(made.first)  # the first commit plans everything
    assert made.calls("plan") == ["db plan", "self plan", "web plan"] and made.stacks == {}
    return made


# --- which stacks are planned -------------------------------------------------------
@pytest.mark.parametrize("path, planned", [
    ("proxmox/web/main.tf", ["web plan"]),
    ("modules/vm/main.tf", ["db plan", "self plan", "web plan"]),
    ("proxmox/web/README.md", []), ("README.md", []), ("proxmox/website/main.tf", []),
])
def test_a_merge_plans_only_the_stacks_it_touches(lab, path, planned):
    lab.merge(path)
    assert lab.calls("plan") == planned


def test_a_plan_without_changes_closes_itself(lab):
    lab.wants("web", change(["no-op"]))
    lab.merge("proxmox/web/main.tf")
    assert lab.stacks == {} and "waiting_since_timestamp_seconds{" not in lab.metrics


def test_the_same_commit_marked_again_plans_everything(lab):
    lab.ready(lab.first)
    assert len(lab.calls("plan")) == 3


def test_a_new_stack_that_is_not_listed_is_reported_and_never_planned(lab):
    lab.merge("proxmox/extra/backend.tf")
    assert lab.calls() == [] and 'terraform_deploy_unlisted{stack="extra"} 1' in lab.metrics


# --- approval ----------------------------------------------------------------------
def test_nothing_is_applied_without_approval_and_an_approval_applies_once(lab):
    lab.wants("web", change())
    lab.merge("proxmox/web/main.tf")
    lab.round()
    assert lab.calls("apply") == []
    assert 'waiting_since_timestamp_seconds{stack="web",kind="ordinary"}' in lab.metrics
    ident = lab.stacks["web"]["id"]
    lab.approve("web")
    assert lab.calls("apply") == ["web apply"] and lab.stacks == {}
    lab.approve("web", ident)
    assert lab.calls("apply") == []


def test_a_plan_that_changed_after_the_approval_is_not_applied(lab):
    lab.wants("web", change())
    lab.merge("proxmox/web/main.tf")
    shown = lab.stacks["web"]["id"]
    lab.wants("web", change(after={"memory": 8}))
    lab.approve("web", shown)
    assert lab.calls("apply") == []
    assert lab.stacks["web"]["status"] == "waiting" and lab.stacks["web"]["id"] != shown


def test_a_secret_or_nested_change_changes_the_fingerprint():
    def ident(**values):
        return tfd.fingerprint(tfd.changes_of({"resource_changes": [change(after=values)]}))
    one = ident(memory=4, cipassword="a", disks=[{"size": 1}])
    assert len({one, ident(memory=4, cipassword="b", disks=[{"size": 1}]), ident(memory=4, cipassword="a", disks=[{"size": 2}])}) == 3


@pytest.mark.parametrize("actions", [["delete"], ["delete", "create"], ["create", "delete"], ["forget"]])
def test_deletes_and_replaces_are_never_applied(lab, actions):
    lab.wants("web", change(actions))
    lab.merge("proxmox/web/main.tf")
    lab.approve("web")
    assert lab.calls("apply") == [] and 'stack="web",kind="manual"' in lab.metrics


def test_a_plan_only_stack_and_plan_mode_are_never_applied(lab, tmp_path_factory, monkeypatch):
    lab.wants("self", change())
    lab.merge("proxmox/self/main.tf")
    lab.approve("self")
    assert lab.calls("apply") == [] and lab.stacks["self"]["status"] == "waiting"
    other = Lab(tmp_path_factory.mktemp("plan"), monkeypatch, mode="plan")
    other.wants("web", change())
    other.ready(other.first)
    other.approve("web")
    assert other.calls("apply") == [] and "terraform_deploy_apply_enabled 0" in other.metrics


def test_an_old_approval_and_one_during_maintenance_are_dropped(lab):
    lab.wants("web", change())
    lab.merge("proxmox/web/main.tf")
    request = lab.deployer.cfg.requests / f"approve-web.{lab.stacks['web']['id']}"
    request.touch()
    os.utime(request, (time.time() - 3600,) * 2)
    lab.deployer.work()
    with open(lab.tmp / "window.lock", "w") as window:
        fcntl.flock(window, fcntl.LOCK_EX)
        lab.approve("web")
        lab.merge("proxmox/db/main.tf")
        assert lab.calls("db") == []
    lab.round()
    assert lab.calls("apply") == [] and not list(lab.deployer.cfg.requests.iterdir())


def test_a_person_has_to_type_the_name(lab, monkeypatch, capsys):
    lab.wants("web", change())
    lab.merge("proxmox/web/main.tf")
    cfg, state = lab.deployer.cfg, lab.deployer.state
    monkeypatch.setattr(sys, "stdin", open(os.devnull))
    assert tfd.approve(cfg, state, "web") == 1

    class Terminal:
        isatty = staticmethod(lambda: True)
    monkeypatch.setattr(sys, "stdin", Terminal())
    monkeypatch.setattr("builtins.input", lambda _prompt: "yes")
    assert tfd.approve(cfg, state, "web") == 1 and not list(cfg.requests.iterdir())
    monkeypatch.setattr("builtins.input", lambda _prompt: "web")
    assert tfd.approve(cfg, state, "web") == 0
    assert [p.name for p in cfg.requests.iterdir()] == [f"approve-web.{state['stacks']['web']['id']}"]
    assert "memory: 2 -> 4" in capsys.readouterr().out


# --- failures ----------------------------------------------------------------------
def test_a_failed_plan_is_retried_then_reported_and_recovers(lab):
    lab.wants("web", change(), fail=["plan"])
    lab.merge("proxmox/web/main.tf")
    assert "terraform_deploy_failed{" not in lab.metrics
    lab.stacks["web"]["next"] = 0
    lab.deployer.work()
    assert 'terraform_deploy_failed{stack="web",step="plan"} 1' in lab.metrics
    lab.wants("web")
    lab.stacks["web"]["next"] = 0
    lab.deployer.work()
    assert lab.stacks == {} and "terraform_deploy_failed{" not in lab.metrics


def test_a_failed_apply_is_not_repeated_and_stays_reported_until_it_is_resolved(lab):
    lab.wants("web", change(), fail=["apply"])
    lab.merge("proxmox/web/main.tf")
    lab.approve("web")
    lab.start()
    lab.stacks["web"]["next"] = 0
    lab.deployer.work()
    assert lab.calls("apply") == ["web apply"] and lab.stacks["web"]["status"] == "waiting"
    assert 'terraform_deploy_failed{stack="web",step="apply"} 1' in lab.metrics
    lab.wants("web")
    lab.stacks["web"]["next"] = 0
    lab.deployer.work()
    assert lab.stacks == {} and "terraform_deploy_failed{" not in lab.metrics


def test_a_change_that_is_left_after_an_apply_waits_again(lab):
    lab.wants("web", change(), left=[change(after={"memory": 9})])
    lab.merge("proxmox/web/main.tf")
    lab.approve("web")
    assert lab.calls("apply") == ["web apply"] and lab.stacks["web"]["status"] == "waiting"


def test_a_risky_or_unchecked_plan_is_marked(lab):
    lab.wants("web", change(after={"memory": 1}))
    lab.merge("proxmox/web/main.tf")
    assert 'stack="web",kind="risky"' in lab.metrics


def test_a_rewritten_main_stops_plans_and_approvals_until_resumed(lab):
    lab.wants("web", change())
    lab.merge("proxmox/web/main.tf")
    lab.git("reset", "-q", "--hard", lab.first)
    lab.merge("proxmox/db/main.tf")
    lab.calls()
    lab.approve("web")
    assert lab.calls() == [] and "terraform_deploy_halted 1" in lab.metrics
    (lab.deployer.cfg.requests / "resume").touch()
    lab.deployer.work()
    lab.round()
    assert "terraform_deploy_halted 0" in lab.metrics and "web plan" in lab.calls("plan")


# --- secrets -----------------------------------------------------------------------
def test_no_secret_reaches_the_journal_the_metrics_or_the_disk(lab, caplog):
    caplog.set_level("INFO")
    lab.wants("web", change(after={"memory": 4, "cipassword": "new-secret", "x": "marked"}, after_sensitive={"x": True}))
    lab.merge("proxmox/web/main.tf")
    lab.wants("db", change(), fail=["plan"])
    lab.merge("proxmox/db/main.tf")
    state = lab.deployer.cfg.state_file
    assert "secret" not in caplog.text and "hunter2" not in caplog.text
    assert not any(word in state.read_text() for word in ("new-secret", "old-secret", "marked"))
    assert "secret" not in lab.metrics
    assert state.stat().st_mode & 0o777 == 0o600
    assert not list((lab.tmp / "run").iterdir())  # no plan file is left


def test_terraform_never_gets_the_1password_token(lab):
    lab.merge("proxmox/web/main.tf")
    env = json.loads(Path(f"{lab.log}.env").read_text())
    assert not [name for name in env if name.startswith("OP_")]


# --- installed files ---------------------------------------------------------------
def render(name: str) -> str:
    env = jinja2.Environment(loader=jinja2.FileSystemLoader(ROLE / "templates"), undefined=jinja2.StrictUndefined,
                             trim_blocks=True)
    env.filters["to_json"] = lambda value, **kw: json.dumps(value, indent=kw.get("indent"))
    values = {**DEFAULTS, "ansible_user": "ladino"}
    for _ in range(4):
        values = {k: env.from_string(v).render(values) if isinstance(v, str) else v for k, v in values.items()}
    return env.get_template(name).render(values)


def test_the_rendered_settings_load_and_start_in_plan_mode(tmp_path):
    path = tmp_path / "c.json"
    path.write_text(render("terraform-deploy.json.j2"))
    cfg = tfd.Config(path)
    assert DEFAULTS["deploy_on_merge_terraform_mode"] == "plan" and not cfg.live
    assert cfg.stacks["command-center"] == "plan" and "fleetdm" not in cfg.stacks
    unit = render("terraform-deploy.service.j2")
    assert f"RuntimeDirectory={cfg.runtime.name}\n" in unit and "RuntimeDirectoryMode=0700" in unit


REAL_TERRAFORM = shutil.which("terraform")


@pytest.mark.skipif(not REAL_TERRAFORM, reason="terraform is not installed")
def test_with_the_real_terraform(tmp_path, monkeypatch):
    lab = Lab(tmp_path, monkeypatch)
    (tmp_path / "bin/terraform").unlink()
    lab.write("scripts/tf-cached-secrets.sh", '#!/bin/sh\nexec terraform "$@"\n')
    lab.write("scripts/check-plan.py", "print('fine')\n")
    for stack in ("web", "db", "self"):
        lab.write(f"proxmox/{stack}/backend.tf",
                  f'terraform {{\n  backend "local" {{\n    path = "{tmp_path}/{stack}.tfstate"\n  }}\n}}\n')
    lab.write("proxmox/web/main.tf", 'resource "terraform_data" "a" {\n  input = "one"\n}\n')
    lab.ready(lab.commit())
    assert set(lab.stacks) == {"web"} and lab.stacks["web"]["status"] == "waiting", lab.stacks
    assert not (tmp_path / "web.tfstate").exists()
    lab.approve("web")
    assert lab.stacks == {} and '"one"' in (tmp_path / "web.tfstate").read_text()
    lab.write("proxmox/web/main.tf", 'resource "terraform_data" "a" {\n  input = "two"\n}\n')
    lab.ready(lab.commit())
    assert any('"one" -> "two"' in line for line in lab.stacks["web"]["lines"])
    lab.write("proxmox/web/main.tf", "")
    lab.ready(lab.commit())
    lab.approve("web")
    assert lab.stacks["web"]["manual"] and '"one"' in (tmp_path / "web.tfstate").read_text()
