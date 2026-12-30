#!/usr/bin/env python3
"""Deploy merged code from command-center1.

The deploy-ready workflow creates a GitHub deployment record once a commit on
main has passed its checks. This service polls for that record, works out which
playbooks the change affects and runs only those, through the same run-*.sh
wrappers the timers use.

    deploy_on_merge.py run                 the service
    deploy_on_merge.py status              what is deployed, pending or waiting
    deploy_on_merge.py ack PLAYBOOK        a waiting manual playbook was run
    deploy_on_merge.py resume              accept a rewritten main and go on

SECURITY: the record is a hint, not an order. Only a commit that is on
origin/main is ever deployed, only playbooks on the allowlist run by
themselves, and nothing from the API reaches a shell.
"""

from __future__ import annotations

import argparse
import fcntl
import json
import logging
import os
import re
import signal
import subprocess
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any

import impact

SHA = re.compile(r"[0-9a-f]{40}")
PLAYBOOK = re.compile(r"[a-z0-9][a-z0-9_-]*\.yml")
PART = re.compile(r"[a-z0-9][a-z0-9_-]*")
MAX_ATTEMPTS = 2
RETRY_DELAY = 120
SKIPPED_DELAY = 600
RUN_TIMEOUT = 3600
MAIN_CHECK_INTERVAL = 300

log = logging.getLogger("deploy-on-merge")


class GitError(RuntimeError):
    pass


class Config:
    def __init__(self, path: Path):
        data = json.loads(path.read_text())
        self.live: bool = data["mode"] == "live"
        self.repository: str = data["repository"]
        self.environment: str = data["environment"]
        self.root = Path(data["root"])
        self.source = self.root / "source"  # impact is read here; its main is the ready commit
        self.checkout = self.root / "checkout"  # the wrappers run and sync this one
        self.scratch = self.root / "metrics"
        self.requests = self.root / "requests"
        self.state_file = self.root / "state.json"
        self.remote: str = data["remote"]
        self.automatic: dict[str, str] = data["automatic"]  # playbook -> wrapper, in run order
        # Parts of an automatic playbook that only a person runs, and the
        # arguments that keep its wrapper from running them.
        self.manual_parts: dict[str, dict[str, Any]] = data["manual_parts"]
        self.inventories = [Path(p) for p in data["inventories"]]
        self.vault_pass = Path(data["vault_pass"])
        self.maintenance_lock = Path(data["maintenance_lock"])
        self.prom_file = Path(data["prom_file"])
        self.token_file = Path(data["token_file"])
        for name in self.automatic:
            if not PLAYBOOK.fullmatch(name):
                raise ValueError(f"not a playbook name: {name}")
        for part in self.manual_parts.values():
            if not PART.fullmatch(part["name"]) or not part["roles"] or not part["args"]:
                raise ValueError("a manual part needs a name, roles and args")


class GitHub:
    def __init__(self, cfg: Config):
        self.cfg = cfg
        self.etag = ""
        self.cached: list[dict[str, Any]] = []

    @property
    def token(self) -> str:
        try:
            return self.cfg.token_file.read_text().strip()
        except OSError:
            return ""

    def _call(self, path: str, body: dict[str, Any] | None = None, etag: str = "") -> tuple[Any, str]:
        request = urllib.request.Request(
            f"https://api.github.com/repos/{self.cfg.repository}/{path}",
            data=json.dumps(body).encode() if body is not None else None,
            headers={"Accept": "application/vnd.github+json", "User-Agent": "deploy-on-merge"},
        )
        if self.token:
            request.add_header("Authorization", f"Bearer {self.token}")
        if etag:
            request.add_header("If-None-Match", etag)
        # The scheme and host are fixed above, so this can only reach GitHub.
        with urllib.request.urlopen(request, timeout=15) as response:  # nosemgrep: python.lang.security.audit.dynamic-urllib-use-detected.dynamic-urllib-use-detected
            return json.load(response), response.headers.get("ETag", "")

    def newest_deployment(self) -> tuple[int, str] | None:
        """Id and commit of the newest record. An unchanged list costs no quota."""
        try:
            self.cached, self.etag = self._call(
                f"deployments?environment={self.cfg.environment}&per_page=1", etag=self.etag
            )
        except urllib.error.HTTPError as err:
            if err.code != 304:
                raise
        if not self.cached:
            return None
        record = self.cached[0]
        sha = str(record.get("sha", ""))
        if not SHA.fullmatch(sha):
            raise ValueError("deployment record without a commit")
        return int(record["id"]), sha

    def report(self, deployment: int, state: str, description: str) -> None:
        """Public: say how it went, never which machine or why."""
        self._call(f"deployments/{deployment}/statuses", {"state": state, "description": description})


def new_state() -> dict[str, Any]:
    return {"deployment": 0, "target": "", "halted": "", "base": {}, "pending": {}, "waiting": {}, "reported": None}


class Deployer:
    command = "deploy-on-merge"

    def __init__(self, cfg: Config, github: GitHub):
        self.cfg = cfg
        self.github = github
        self.state = new_state()
        if cfg.state_file.exists():
            self.state.update(json.loads(cfg.state_file.read_text()))
        self.last_poll = 0
        self.main_checked = 0.0
        self.unmarked_since = 0

    # --- plumbing ----------------------------------------------------------------
    def save(self) -> None:
        tmp = self.cfg.state_file.with_suffix(".tmp")
        tmp.write_text(json.dumps(self.state, indent=2))
        tmp.replace(self.cfg.state_file)

    def git(self, *args: str, check: bool = True) -> subprocess.CompletedProcess[str]:
        done = subprocess.run(
            ["git", "-C", str(self.cfg.source), *args],
            capture_output=True, text=True, errors="replace", timeout=120, check=False,
        )
        if check and done.returncode != 0:
            raise GitError(f"git {args[0]} failed: {done.stderr.strip()[-300:]}")
        return done

    def is_ancestor(self, older: str, newer: str) -> bool:
        done = self.git("merge-base", "--is-ancestor", older, newer, check=False)
        if done.returncode not in (0, 1):
            return False  # the commit is gone, which is what a rewritten main looks like
        return done.returncode == 0

    def prepare(self) -> None:
        for path in (self.cfg.scratch, self.cfg.requests):
            path.mkdir(parents=True, exist_ok=True)
        for path, origin in ((self.cfg.source, self.cfg.remote), (self.cfg.checkout, str(self.cfg.source))):
            if not (path / ".git").is_dir():
                subprocess.run(["git", "clone", "--quiet", origin, str(path)], check=True, timeout=300)
        for item in self.state["pending"].values():
            if item["attempts"] >= MAX_ATTEMPTS and not item["next"]:
                item["next"] = time.time()  # interrupted during its last attempt
        # Same fallback the timers' checkout has when 1Password is unavailable.
        if self.cfg.vault_pass.is_file():
            target = self.cfg.checkout / ".vault_pass"
            fd = os.open(target, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
            with os.fdopen(fd, "wb") as out:
                out.write(self.cfg.vault_pass.read_bytes())

    # --- deciding ----------------------------------------------------------------
    def poll(self) -> None:
        newest = self.github.newest_deployment()
        if newest and newest[0] != self.state["deployment"] and not self.state["halted"]:
            self.accept(*newest)
        self.check_main(newest[1] if newest else "")
        self.last_poll = int(time.time())

    def check_main(self, ready: str) -> None:
        """Notice commits the workflow never marked, for example when Actions is down."""
        if time.time() - self.main_checked < MAIN_CHECK_INTERVAL:
            return
        self.main_checked = time.time()
        tip = self.git("ls-remote", "origin", "refs/heads/main").stdout.split()
        if tip and tip[0] != ready:
            self.unmarked_since = self.unmarked_since or int(time.time())
        else:
            self.unmarked_since = 0

    def accept(self, deployment: int, sha: str) -> None:
        self.git("fetch", "--quiet", "--prune", "origin")
        target = self.state["target"]
        if target and not self.is_ancestor(target, "origin/main"):
            self.state["halted"] = "main was rewritten: the deployed commit is no longer on it"
            log.error("%s. Run '%s resume' to go on.", self.state["halted"], self.command)
            self.save()
            return
        previous = self.state["deployment"]
        if not self.is_ancestor(sha, "origin/main"):
            log.warning("deployment %s ignored: %s is not on main", deployment, sha[:8])
        elif target and sha != target and self.is_ancestor(sha, target):
            log.info("deployment %s ignored: %s is older than what is deployed", deployment, sha[:8])
        else:
            if previous and self.state["pending"]:
                self.report(previous, "inactive", "Replaced by a newer commit")
            self.state.update(target=sha, reported=None)
            self.plan(sha)
        self.state["deployment"] = deployment
        self.save()

    def plan(self, sha: str) -> None:
        self.git("checkout", "--quiet", "--force", "--detach", sha)
        # The wrappers sync to origin/main of this repository. Moving its main
        # by hand is what keeps them on checked commits only.
        self.git("update-ref", "refs/heads/main", sha)
        texts = [p.read_text() for p in self.cfg.inventories if p.is_file()]
        static = self.cfg.source / "inventory.static.ini"
        if static.is_file():
            texts.append(static.read_text())
        repo = impact.Repo(self.cfg.source, impact.parse_inventory(texts), self.cfg.manual_parts)
        first = self.git("rev-parse", f"{sha}^1").stdout.strip()
        by_base: dict[str, dict[str, impact.Match]] = {}
        pending: dict[str, Any] = {}
        for name in repo.playbooks:
            base = self.state["base"].get(name) or first
            if self.git("cat-file", "-e", f"{base}^{{commit}}", check=False).returncode != 0:
                base = first  # only after a rewritten main
            if base not in by_base:
                by_base[base] = self.affected(repo, base, sha)
            match = by_base[base].get(name)
            old = self.state["pending"].get(name)
            if name in self.cfg.automatic and (match or old):
                reason = match.reason if match else old["reason"]
                since = old["since"] if old else int(time.time())
                pending[name] = {"reason": reason, "since": since, "attempts": 0, "next": 0}
                self.state["base"][name] = base
                continue
            if match and match.certain and name not in self.cfg.automatic:
                self.state["waiting"].setdefault(name, {"since": int(time.time()), "reason": match.reason})
                log.warning("%s needs a manual run (%s)", name, match.reason)
            self.state["base"][name] = sha
        for gone in set(self.state["waiting"]) - set(repo.playbooks):
            del self.state["waiting"][gone]
        self.state["pending"] = pending
        log.info("%s: %s", sha[:8], ", ".join(f"{n} ({p['reason']})" for n, p in pending.items()) or "nothing to run")
        if not self.cfg.live:
            for name in pending:
                log.info("report only: would run %s", name)
                self.state["base"][name] = sha
            self.state["pending"] = {}

    def affected(self, repo: impact.Repo, base: str, sha: str) -> dict[str, impact.Match]:
        changed = self.git("diff", "--name-only", "--no-renames", "-z", base, sha).stdout.split("\0")

        def show(rev: str, path: str) -> str | None:
            done = self.git("show", f"{rev}:{path}", check=False)
            return done.stdout if done.returncode == 0 else None

        return repo.affected(filter(None, changed), lambda p: impact.changed_keys(show(base, p), show(sha, p)))

    # --- running -----------------------------------------------------------------
    def maintenance_active(self) -> bool:
        try:
            with open(self.cfg.maintenance_lock) as lock:
                fcntl.flock(lock, fcntl.LOCK_SH | fcntl.LOCK_NB)
        except BlockingIOError:
            return True
        except FileNotFoundError:
            return False
        return False

    def next_playbook(self) -> str | None:
        now = time.time()
        for name in self.cfg.automatic:
            item = self.state["pending"].get(name)
            if item and item["attempts"] < MAX_ATTEMPTS and item["next"] <= now:
                return name
        return None

    def run_next(self) -> bool:
        """Run one pending playbook. False when there is nothing to do now."""
        if self.state["halted"] or not self.cfg.live:
            return False
        name = self.next_playbook()
        if name is None:
            return False
        if self.maintenance_active():
            log.info("maintenance window active: %s waits", name)
            return False
        item = self.state["pending"][name]
        item["attempts"] += 1  # saved first, so a crash counts as an attempt
        item["next"] = 0
        self.save()
        self.report_progress()
        log.info("running %s for %s (attempt %d)", name, self.state["target"][:8], item["attempts"])
        outcome = self.run_wrapper(name)
        if outcome == "ok":
            self.state["base"][name] = self.state["target"]
            del self.state["pending"][name]
        elif outcome == "skipped":
            item["attempts"] -= 1
            item["next"] = time.time() + SKIPPED_DELAY
        else:
            item["next"] = time.time() + RETRY_DELAY
        log.log(logging.ERROR if outcome == "failed" else logging.INFO, "%s: %s", name, outcome)
        self.save()
        return True

    def run_wrapper(self, name: str) -> str:
        for old in self.cfg.scratch.glob("*.prom"):
            old.unlink()
        wrapper = self.cfg.automatic[name]
        env = {
            **os.environ,
            "ANSIBLE_AUTOMATION_REPO_DIR": str(self.cfg.checkout),
            "ANSIBLE_CONFIG": str(self.cfg.checkout / "ansible.cfg"),
            "ANSIBLE_TEXTFILE_DIR": str(self.cfg.scratch),
            "ANSIBLE_RUN_PLAYBOOKS": name,
        }
        try:
            done = subprocess.run(
                [str(self.cfg.source / "scripts" / wrapper), *self.cfg.manual_parts.get(name, {}).get("args", [])],
                env=env, cwd=self.cfg.source,
                capture_output=True, text=True, errors="replace", timeout=RUN_TIMEOUT, check=False,
            )
        except (OSError, subprocess.TimeoutExpired) as err:
            log.error("%s: %s", wrapper, type(err).__name__)
            return "failed"
        if done.returncode != 0:
            return "failed"
        # Exit 0 is not proof: the wrappers also exit 0 when the 1Password kill
        # switch or the quota check made them skip the run.
        metrics = "".join(p.read_text() for p in self.cfg.scratch.glob("*.prom"))
        ran = re.search(rf'^ansible_playbook_success{{playbook="{re.escape(name)}",[^}}]*}} 1$', metrics, re.M)
        said = f"=== {name} succeeded" in done.stdout
        return "ok" if ran or said else "skipped"

    # --- telling people ------------------------------------------------------------
    def report(self, deployment: int, state: str, description: str) -> None:
        if not self.cfg.live or not self.github.token:
            return
        try:
            self.github.report(deployment, state, description)
        except (OSError, ValueError) as err:
            log.warning("could not report %s to GitHub: %s", state, err)

    def report_progress(self) -> None:
        if not self.state["deployment"] or self.state["halted"]:
            return
        pending = self.state["pending"].values()
        if not pending:
            result = ("success", "Deployed")
        elif all(p["attempts"] >= MAX_ATTEMPTS and p["next"] for p in pending):
            result = ("failure", "Deploy failed")
        else:
            result = ("in_progress", "Deploying")
        if self.state["reported"] != result[0]:
            self.report(self.state["deployment"], *result)
            self.state["reported"] = result[0]
            self.save()

    def write_metrics(self) -> None:
        state = self.state
        pending = state["pending"]
        failed = {n for n, p in pending.items() if p["attempts"] >= MAX_ATTEMPTS}
        rows = [
            ("live", "1 when merges are deployed, 0 when only reported.", [("", int(self.cfg.live))]),
            ("last_poll_timestamp_seconds", "Last time GitHub was asked successfully.", [("", self.last_poll)]),
            ("halted", "1 when main was rewritten and a person must decide.", [("", int(bool(state["halted"])))]),
            ("unmarked_since_timestamp_seconds", "Since when main has a commit not marked ready, or 0.",
             [("", self.unmarked_since)]),
            ("pending_since_timestamp_seconds", "Merged but not deployed, by playbook.",
             [(n, p["since"]) for n, p in pending.items()]),
            ("failed", "1 for every playbook whose deploy failed.", [(n, 1) for n in sorted(failed)]),
            ("manual_since_timestamp_seconds", "Merged, and waiting for a manual run, by playbook.",
             [(n, w["since"]) for n, w in state["waiting"].items()]),
        ]
        lines = []
        for name, text, values in rows:
            lines += [f"# HELP deploy_on_merge_{name} {text}", f"# TYPE deploy_on_merge_{name} gauge"]
            lines += [f"deploy_on_merge_{name}" + (f'{{playbook="{p}"}}' if p else "") + f" {v}" for p, v in values]
        tmp = self.cfg.prom_file.with_suffix(".tmp")
        tmp.write_text("\n".join(lines) + "\n")
        tmp.chmod(0o644)
        tmp.replace(self.cfg.prom_file)

    def handle_requests(self) -> None:
        """Commands arrive as files, so only this process ever writes the state."""
        for path in sorted(self.cfg.requests.glob("*")):
            if path.name == "resume" and self.state["halted"]:
                log.info("resumed after a rewritten main")
                self.state.update(halted="", target="", reported=None)
            elif path.name.startswith("ack-"):
                self.state["waiting"].pop(path.name[4:], None)
            path.unlink()
            self.save()

    def tick(self) -> bool:
        """One round. True when more work is ready right now."""
        self.handle_requests()
        try:
            self.poll()
        except (OSError, ValueError, KeyError, GitError, subprocess.SubprocessError) as err:
            log.warning("could not check GitHub: %s", err)
        ran = self.run_next()
        self.report_progress()
        self.write_metrics()
        return ran and self.next_playbook() is not None


def watched_files(config: Path, unit: str = "deploy-on-merge.service") -> dict[str, float]:
    """This program, its settings and its unit. A change means: start again."""
    here = Path(__file__).resolve().parent
    files = [*here.glob("*.py"), config, Path("/etc/systemd/system") / unit]
    return {str(p): p.stat().st_mtime for p in files if p.exists()}


def serve(config: Path) -> int:
    cfg = Config(config)
    stopping = []
    signal.signal(signal.SIGTERM, lambda *_: stopping.append(True))
    started_with = watched_files(config)
    deployer = Deployer(cfg, GitHub(cfg))
    deployer.prepare()
    log.info("started, mode %s", "live" if cfg.live else "report only")
    while not stopping:
        # A cmd_center deploy replaces these files while this process runs it.
        # Leaving between two playbooks lets systemd start the new version
        # without cutting a deploy in half.
        if watched_files(config) != started_with:
            log.info("new version installed, restarting")
            return 0
        if deployer.tick():
            continue
        # Without a token GitHub allows 60 calls an hour.
        until = time.time() + (30 if deployer.github.token else 90)
        while time.time() < until and not stopping:
            time.sleep(1)
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description="Deploy merged code")
    parser.add_argument("--config", type=Path, default=Path("/etc/deploy-on-merge.json"))
    commands = parser.add_subparsers(dest="command", required=True)
    for name in ("run", "status", "resume"):
        commands.add_parser(name)
    commands.add_parser("ack").add_argument("playbook")
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s", stream=sys.stdout)
    if args.command == "run":
        return serve(args.config)
    cfg = Config(args.config)
    if args.command == "status":
        print(cfg.state_file.read_text() if cfg.state_file.exists() else "no deployment seen yet")
        return 0
    if args.command == "ack" and not (PLAYBOOK.fullmatch(args.playbook) or PART.fullmatch(args.playbook)):
        parser.error("give the name the alert shows, for example llm.yml")
    (cfg.requests / ("resume" if args.command == "resume" else f"ack-{args.playbook}")).touch()
    print("noted, takes effect within two minutes")
    return 0


if __name__ == "__main__":
    sys.exit(main())
