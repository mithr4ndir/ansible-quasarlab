#!/usr/bin/env python3
"""Plan merged Terraform changes on command-center1, and apply approved plans.

Works like deploy_on_merge.py, on terraform-quasarlab, with one difference: a
merge only ever leads to a plan. A person reads it and approves it.

    terraform_deploy.py run               the service
    terraform_deploy.py status            what waits, failed or is planned next
    terraform_deploy.py show STACK        the waiting plan
    terraform_deploy.py approve STACK     show it, ask, and have it applied
    terraform_deploy.py plan STACK        plan again now
    terraform_deploy.py resume            accept a rewritten main and go on

SECURITY: an approval holds the fingerprint of the changes that were shown. The
service plans again right before the apply and stops if the fingerprint differs.
A plan that deletes or replaces anything is never applied from here. Plan files
contain credentials: they live in a private directory in memory and are removed
after each use.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import logging
import os
import re
import shutil
import signal
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

import deploy_on_merge as dom

STACK = re.compile(r"[a-z0-9][a-z0-9-]*")
APPROVAL = re.compile(r"approve-([a-z0-9][a-z0-9-]*)\.([0-9a-f]{64})")
SECRET = re.compile(r"password|secret|token|sshkeys", re.I)
UNIT = "terraform-deploy.service"
POLL_SECONDS = 300  # without a token GitHub allows 60 calls an hour, shared with deploy-on-merge
RETRY_DELAY = 120
SLOW_RETRY_DELAY = 3600
REPLAN_WAITING = 3600  # so a plan that was applied by hand closes itself
APPROVAL_VALID = 600
PLAN_TIMEOUT = 600
APPLY_TIMEOUT = 3600

log = dom.log


class TerraformError(RuntimeError):
    pass


class Config:
    def __init__(self, path: Path):
        data = json.loads(path.read_text())
        self.live: bool = data["mode"] == "apply"
        self.repository: str = data["repository"]
        self.environment: str = data["environment"]
        self.remote: str = data["remote"]
        self.root = Path(data["root"])
        self.source = self.root / "source"
        self.requests = self.root / "requests"
        self.state_file = self.root / "state.json"
        self.runtime = Path(data["runtime"])
        self.stacks: dict[str, str] = data["stacks"]  # name -> "approve" or "plan"
        self.ignored: list[str] = data["ignored"]
        self.maintenance_lock = Path(data["maintenance_lock"])
        self.prom_file = Path(data["prom_file"])
        self.token_file = Path("/dev/null")
        for name, policy in self.stacks.items():
            if not STACK.fullmatch(name) or policy not in ("approve", "plan"):
                raise ValueError(f"not a stack and its policy: {name}: {policy}")


def changes_of(plan: dict[str, Any]) -> list[dict[str, Any]]:
    """Every resource the plan would touch, with only the attributes that change."""
    found = []
    for resource in plan.get("resource_changes", []):
        change = resource["change"]
        if set(change["actions"]) <= {"no-op", "read"}:
            continue
        before, after = change.get("before") or {}, change.get("after") or {}
        unknown = change.get("after_unknown") or {}
        hidden = [change.get("before_sensitive"), change.get("after_sensitive")]
        fields = {}
        for key in sorted({*before, *after, *unknown}):
            old, new = before.get(key), "(known after apply)" if unknown.get(key) is True else after.get(key)
            if old != new or unknown.get(key):
                secret = SECRET.search(key) or any(h is True or (isinstance(h, dict) and h.get(key)) for h in hidden)
                fields[key] = {"old": old, "new": new, "unknown": unknown.get(key), "secret": bool(secret)}
        found.append({"address": resource["address"], "actions": change["actions"], "fields": fields})
    return found


def fingerprint(changes: list[dict[str, Any]]) -> str:
    return hashlib.sha256(json.dumps(changes, sort_keys=True).encode()).hexdigest()


def must_be_manual(changes: list[dict[str, Any]]) -> bool:
    """Anything but creating or updating, for example a delete or a replace."""
    return any(set(c["actions"]) - {"create", "update"} for c in changes)


def describe(changes: list[dict[str, Any]]) -> list[str]:
    lines = []
    for change in changes:
        lines.append(f"{change['address']}: {' and '.join(change['actions'])}")
        for key, field in change["fields"].items():
            if field["secret"]:
                lines.append(f"    {key}: (hidden)")
            elif change["actions"] != ["create"] or field["new"] not in (None, "", [], {}):
                lines.append(f"    {key}: {json.dumps(field['old'])} -> {json.dumps(field['new'])}")
    return lines


class TerraformDeployer(dom.Deployer):
    command = "terraform-deploy"

    def __init__(self, cfg: Config, github: Any):
        super().__init__(cfg, github)
        self.state.setdefault("stacks", {})
        self.state.setdefault("planned", "")

    def save(self) -> None:
        tmp = self.cfg.state_file.with_suffix(".tmp")
        with os.fdopen(os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), "w") as out:
            json.dump(self.state, out, indent=2)
        tmp.replace(self.cfg.state_file)

    def prepare(self) -> None:
        for path in (self.cfg.requests, self.cfg.root / "plugins", self.cfg.root / "data"):
            path.mkdir(parents=True, exist_ok=True)
        if not (self.cfg.source / ".git").is_dir():
            subprocess.run(["git", "clone", "--quiet", self.cfg.remote, str(self.cfg.source)], check=True, timeout=300)

    def report(self, deployment: int, state: str, description: str) -> None:
        """Results are never published. The alerts tell the operator."""

    # --- deciding ----------------------------------------------------------------
    def plan(self, sha: str) -> None:
        """Called for a new ready commit: note which stacks have to be planned."""
        self.git("checkout", "--quiet", "--force", "--detach", sha)
        again = sha == self.state["planned"]  # "Run workflow" on the same commit
        stacks = self.state["stacks"]
        for name in [n for n in stacks if n not in self.cfg.stacks]:
            del stacks[name]
        on_disk = {p.parent.name for p in (self.cfg.source / "proxmox").glob("*/backend.tf")}
        for name in sorted(on_disk - set(self.cfg.stacks) - set(self.cfg.ignored)):
            log.warning("%s is a new stack that is not in deploy_on_merge_terraform_stacks", name)
            stacks[name] = self.entry(status="unlisted")
        for name in self.cfg.stacks:
            base = self.state["base"].get(name)
            if again or name in stacks or not base or self.touched(name, base, sha):
                stacks[name] = self.entry(stacks.get(name), status="planning")
            else:
                self.state["base"][name] = sha
        self.state["planned"] = sha
        log.info("%s: to plan: %s", sha[:8], ", ".join(n for n, s in stacks.items() if s["status"] == "planning") or "nothing")

    @staticmethod
    def entry(old: dict[str, Any] | None = None, **values: Any) -> dict[str, Any]:
        fresh = {"since": int(time.time()), "attempts": 0, "next": 0, "apply_failed": False}
        return {**fresh, **(old or {}), "attempts": 0, "next": 0, **values}

    def touched(self, name: str, base: str, sha: str) -> bool:
        if self.git("cat-file", "-e", f"{base}^{{commit}}", check=False).returncode != 0:
            return True
        changed = self.git("diff", "--name-only", "--no-renames", "-z", base, sha).stdout.split("\0")
        return any(
            path.startswith((f"proxmox/{name}/", "modules/")) and not path.endswith((".md", ".gitignore", ".gitkeep"))
            for path in changed
        )

    # --- terraform ---------------------------------------------------------------
    def terraform(self, name: str, *args: str, timeout: int, wrapper: bool = True) -> str:
        program = str(self.cfg.source / "scripts" / "tf-cached-secrets.sh") if wrapper else "terraform"
        env = {
            **{k: v for k, v in os.environ.items() if not k.startswith(("OP_", "TF_"))},
            "TF_DATA_DIR": str(self.cfg.root / "data" / name),
            "TF_PLUGIN_CACHE_DIR": str(self.cfg.root / "plugins"),
            "TF_IN_AUTOMATION": "1", "TF_INPUT": "0", "CHECKPOINT_DISABLE": "1",
        }
        try:
            done = subprocess.run(
                [program, f"-chdir={self.cfg.source / 'proxmox' / name}", *args], env=env,
                capture_output=True, text=True, errors="replace", timeout=timeout, check=False,
            )
        except (OSError, subprocess.TimeoutExpired) as err:
            raise TerraformError(f"{args[0]}: {type(err).__name__}") from err
        if done.returncode != 0:
            # For the operator only. Kept in the 0600 state file, not in the journal.
            raise TerraformError(f"{args[0]} failed:\n{(done.stderr or done.stdout).strip()[-1500:]}")
        return done.stdout

    def make_plan(self, name: str, work: Path) -> dict[str, Any]:
        plan_file = work / "plan"
        self.terraform(name, "init", "-reconfigure", "-lockfile=readonly", "-no-color", timeout=PLAN_TIMEOUT)
        self.terraform(name, "plan", "-no-color", "-lock-timeout=60s", f"-out={plan_file}", timeout=PLAN_TIMEOUT)
        text = self.terraform(name, "show", "-json", str(plan_file), timeout=60, wrapper=False)
        (work / "plan.json").write_text(text)
        changes = changes_of(json.loads(text))
        # Exit status 0 is the only thing that means "nothing risky".
        checker = subprocess.run(
            [sys.executable, str(self.cfg.source / "scripts" / "check-plan.py"), str(work / "plan.json")],
            capture_output=True, text=True, timeout=60, check=False,
        )
        return {
            "changes": changes, "id": fingerprint(changes), "manual": must_be_manual(changes),
            "risky": checker.returncode != 0,
            "lines": [*describe(changes), "", "Plan checker:", *(checker.stdout.splitlines() or ["  it failed to run"])],
        }

    def private_dir(self) -> Path:
        work = self.cfg.runtime / "work"
        shutil.rmtree(work, ignore_errors=True)
        work.mkdir(mode=0o700, parents=True)
        return work

    def run_plan(self, name: str) -> None:
        work = self.private_dir()
        try:
            self.record(name, self.make_plan(name, work))
        except (TerraformError, ValueError, KeyError, subprocess.SubprocessError) as err:
            self.failed(name, str(err))
        finally:
            shutil.rmtree(work, ignore_errors=True)
        self.save()

    def failed(self, name: str, reason: str) -> None:
        item = self.state["stacks"][name]
        item["attempts"] += 1
        item.update(
            status="failed", error=reason,
            next=time.time() + (RETRY_DELAY if item["attempts"] < 2 else SLOW_RETRY_DELAY),
        )
        log.error("%s: could not be planned (attempt %d), see: terraform-deploy show %s", name, item["attempts"], name)

    def record(self, name: str, plan: dict[str, Any]) -> None:
        item = self.state["stacks"][name]
        self.state["base"][name] = self.state["target"]
        if not plan["changes"]:
            del self.state["stacks"][name]
            log.info("%s: no changes", name)
            return
        if item.get("id") != plan["id"]:
            log.warning("%s: %d change(s) wait for approval%s", name, len(plan["changes"]), self.warning(plan))
            item["since"] = int(time.time())
        item.update(
            status="waiting", id=plan["id"], risky=plan["risky"], manual=plan["manual"], lines=plan["lines"],
            attempts=0, error="", next=time.time() + REPLAN_WAITING,
        )

    @staticmethod
    def warning(plan: dict[str, Any]) -> str:
        return ", deletes or replaces" if plan["manual"] else ", RISKY" if plan["risky"] else ""

    def approve(self, name: str, approved: str) -> None:
        item = self.state["stacks"].get(name)
        if not item or item["status"] != "waiting" or item["id"] != approved:
            log.warning("%s: approval ignored, that plan is not waiting any more", name)
        elif refusal(self.cfg, self.state, name):
            log.warning("%s: approval ignored: %s", name, refusal(self.cfg, self.state, name))
        elif self.maintenance_active():
            log.warning("%s: approval ignored, a maintenance window is active", name)
        else:
            self.apply(name, approved)

    def apply(self, name: str, approved: str) -> None:
        work = self.private_dir()
        item = self.state["stacks"][name]
        applying = False
        try:
            plan = self.make_plan(name, work)
            if plan["id"] != approved or plan["manual"]:
                log.warning("%s: the plan changed since it was approved, nothing was applied", name)
                self.record(name, plan)
                return
            applying = True
            item["apply_failed"] = True  # until it is known to have worked
            self.save()
            log.info("%s: applying the approved plan %s", name, approved[:8])
            self.terraform(name, "apply", "-no-color", "-lock-timeout=60s", str(work / "plan"), timeout=APPLY_TIMEOUT)
            item["apply_failed"] = False
            log.info("%s: applied", name)
            item.update(status="planning", next=0, id="")  # the next plan has to be empty
        except (TerraformError, ValueError, KeyError, subprocess.SubprocessError) as err:
            if applying:
                log.error("%s: the apply failed, see: terraform-deploy show %s", name, name)
                item.update(status="failed", error=str(err), next=time.time() + SLOW_RETRY_DELAY, id="")
            else:
                self.failed(name, str(err))
        finally:
            shutil.rmtree(work, ignore_errors=True)
            self.save()

    # --- the loop ------------------------------------------------------------------
    def handle_requests(self) -> None:
        for path in sorted(self.cfg.requests.glob("*")):
            approval = APPROVAL.fullmatch(path.name)
            age = time.time() - path.stat().st_mtime
            path.unlink()  # first, so that a crash can never apply twice
            if path.name == "resume" and self.state["halted"]:
                log.info("resumed after a rewritten main")
                self.state.update(halted="", target="", planned="", deployment=0)
            elif path.name.startswith("plan-") and path.name[5:] in self.cfg.stacks and self.state["target"]:
                name = path.name[5:]
                self.state["stacks"][name] = self.entry(self.state["stacks"].get(name), status="planning")
            elif approval and age <= APPROVAL_VALID:
                self.approve(*approval.groups())
            elif approval:
                log.warning("%s: approval ignored, it is too old", approval[1])
            self.save()

    def due(self) -> str | None:
        if self.state["halted"] or not self.state["target"] or self.maintenance_active():
            return None
        for name, item in self.state["stacks"].items():
            if item["status"] != "unlisted" and item["next"] <= time.time():
                return name
        return None

    def check_github(self) -> None:
        try:
            self.poll()
        except (OSError, ValueError, KeyError, dom.GitError, subprocess.SubprocessError) as err:
            log.warning("could not check GitHub: %s", err)

    def work(self) -> None:
        self.handle_requests()
        while (name := self.due()) is not None:
            self.run_plan(name)
        self.write_metrics()

    def write_metrics(self) -> None:
        stacks = self.state["stacks"]

        def kind(name: str, item: dict[str, Any]) -> str:
            if item["manual"] or self.cfg.stacks.get(name) == "plan" or not self.cfg.live:
                return "manual"
            return "risky" if item["risky"] else "ordinary"

        rows = [
            ("apply_enabled", "1 when approved plans are applied.", [("", int(self.cfg.live))]),
            ("last_poll_timestamp_seconds", "Last time GitHub was asked successfully.", [("", self.last_poll)]),
            ("halted", "1 when main was rewritten and a person must decide.", [("", int(bool(self.state["halted"])))]),
            ("unmarked_since_timestamp_seconds", "Since when main has a commit not marked ready, or 0.",
             [("", self.unmarked_since)]),
            ("waiting_since_timestamp_seconds", "Plans that wait for a person.",
             [(f'{{stack="{n}",kind="{kind(n, i)}"}}', i["since"]) for n, i in stacks.items() if i["status"] == "waiting"]),
            ("failed", "1 for a stack whose plan or apply failed.",
             [(f'{{stack="{n}",step="{"apply" if i["apply_failed"] else "plan"}"}}', 1) for n, i in stacks.items()
              if i["apply_failed"] or (i["status"] == "failed" and i["attempts"] >= 2)]),
            ("unlisted", "1 for a new stack this service was not told about.",
             [(f'{{stack="{n}"}}', 1) for n, i in stacks.items() if i["status"] == "unlisted"]),
        ]
        lines = []
        for name, text, values in rows:
            lines += [f"# HELP terraform_deploy_{name} {text}", f"# TYPE terraform_deploy_{name} gauge"]
            lines += [f"terraform_deploy_{name}{labels} {value}" for labels, value in values]
        tmp = self.cfg.prom_file.with_suffix(".tmp")
        tmp.write_text("\n".join(lines) + "\n")
        tmp.chmod(0o644)
        tmp.replace(self.cfg.prom_file)


def refusal(cfg: Config, state: dict[str, Any], name: str) -> str:
    """Why this waiting plan cannot be applied from here, or nothing."""
    if state["halted"]:
        return state["halted"]
    if not cfg.live:
        return "deploy_on_merge_terraform_mode is plan, so nothing is applied"
    if cfg.stacks.get(name) != "approve":
        return "this stack is only planned here, apply it by hand"
    if state["stacks"][name]["manual"]:
        return "it deletes or replaces something, apply it by hand"
    return ""


def serve(config: Path) -> int:
    cfg = Config(config)
    stopping = []
    signal.signal(signal.SIGTERM, lambda *_: stopping.append(True))
    started_with = dom.watched_files(config, UNIT)
    deployer = TerraformDeployer(cfg, dom.GitHub(cfg))
    deployer.prepare()
    log.info("started, mode %s", "apply after approval" if cfg.live else "plan only")
    next_poll = 0.0
    while not stopping:
        if dom.watched_files(config, UNIT) != started_with:
            log.info("new version installed, restarting")
            return 0
        if time.time() >= next_poll:
            deployer.check_github()
            next_poll = time.time() + POLL_SECONDS
        deployer.work()
        time.sleep(2)
    return 0


def show(cfg: Config, state: dict[str, Any], name: str) -> None:
    item = state["stacks"].get(name)
    if not item:
        print(f"{name}: nothing is waiting")
        return
    print(f"{name}: {item['status']}, main at {state['target'][:8]}")
    if item["apply_failed"]:
        print("The last apply FAILED. Some changes may have been made.")
    if item.get("error"):
        print(item["error"])
    if item["status"] == "waiting":
        print("\n".join(item["lines"]))
        print(f"\nRisk: {'RISKY, read every line' if item['risky'] else 'nothing risky found'}")


def approve(cfg: Config, state: dict[str, Any], name: str) -> int:
    show(cfg, state, name)
    item = state["stacks"].get(name)
    if not item or item["status"] != "waiting":
        return 1
    if reason := refusal(cfg, state, name):
        print(f"\nCannot be approved: {reason}")
        return 1
    if not sys.stdin.isatty():
        print("\nAn approval has to be typed by a person at a terminal.")
        return 1
    if input(f"\nType {name} to apply exactly this: ").strip() != name:
        print("Not approved.")
        return 1
    (cfg.requests / f"approve-{name}.{item['id']}").touch(mode=0o600)
    print("Approved. Follow it with: journalctl -fu terraform-deploy")
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description="Plan merged Terraform changes and apply approved ones")
    parser.add_argument("--config", type=Path, default=Path("/etc/terraform-deploy.json"))
    commands = parser.add_subparsers(dest="command", required=True)
    for name in ("run", "status", "resume"):
        commands.add_parser(name)
    for name in ("show", "approve", "plan"):
        commands.add_parser(name).add_argument("stack")
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s", stream=sys.stdout)
    if args.command == "run":
        return serve(args.config)
    cfg = Config(args.config)
    if "stack" in args and args.stack not in cfg.stacks:
        parser.error(f"not a stack: choose from {', '.join(cfg.stacks)}")
    if args.command in ("resume", "plan"):
        (cfg.requests / ("resume" if args.command == "resume" else f"plan-{args.stack}")).touch()
        print("noted, takes effect within seconds")
        return 0
    if not cfg.state_file.exists():
        print("nothing planned yet")
        return 0
    state = json.loads(cfg.state_file.read_text())
    if args.command == "approve":
        return approve(cfg, state, args.stack)
    if args.command == "show":
        show(cfg, state, args.stack)
        return 0
    print(f"main at {state['target'][:8] or 'unknown'}, {'applies approved plans' if cfg.live else 'plan only'}")
    if state["halted"]:
        print(f"STOPPED: {state['halted']}")
    for name, item in state["stacks"].items():
        print(f"  {name}: {item['status']}{' (last apply FAILED)' if item['apply_failed'] else ''}")
    if not state["stacks"]:
        print("  nothing is waiting")
    return 0


if __name__ == "__main__":
    sys.exit(main())
