#!/usr/bin/env python3
"""Mark a commit on main as ready to deploy. Run by the deploy-ready workflow.

A commit is ready when the required checks passed on it, or on a pull request
head with exactly the same files, which saves waiting for the same tests twice.
Ready means one GitHub deployment record. command-center1 polls for it; this
job has no way into the lab.
"""

from __future__ import annotations

import json
import os
import re
import sys
import time
import urllib.request
from typing import Any

# The required checks of the ruleset on main.
REQUIRED = {"pytest", "ansible-lint", "syntax-check", "secrets"}
ACTIONS_APP = "github-actions"
WAIT_SECONDS = 40 * 60
POLL_SECONDS = 20


class Api:
    def __init__(self, repository: str, token: str):
        self.base = f"https://api.github.com/repos/{repository}/"
        self.token = token

    def __call__(self, path: str, body: dict[str, Any] | None = None) -> Any:
        request = urllib.request.Request(
            self.base + path,
            data=json.dumps(body).encode() if body is not None else None,
            headers={"Accept": "application/vnd.github+json", "Authorization": f"Bearer {self.token}"},
        )
        # The scheme and host are fixed above, so this can only reach GitHub.
        with urllib.request.urlopen(request, timeout=30) as response:  # nosemgrep: python.lang.security.audit.dynamic-urllib-use-detected.dynamic-urllib-use-detected
            return json.load(response)


def checks(api: Any, sha: str) -> str:
    """passed, failed or waiting, from the newest run of every required check."""
    runs = api(f"commits/{sha}/check-runs?per_page=100&filter=latest")["check_runs"]
    results: dict[str, str | None] = {}
    for run in runs:
        if run["name"] in REQUIRED and run["app"]["slug"] == ACTIONS_APP:
            results[run["name"]] = run["conclusion"] if run["status"] == "completed" else None
    if any(result not in (None, "success") for result in results.values()):
        return "failed"
    return "passed" if len(results) == len(REQUIRED) and all(results.values()) else "waiting"


def tested_as_pull_request(api: Any, sha: str) -> bool:
    tree = api(f"git/commits/{sha}")["tree"]["sha"]
    for pull in api(f"commits/{sha}/pulls"):
        head = pull["head"]["sha"]
        if pull.get("merge_commit_sha") != sha or not pull.get("merged_at"):
            continue
        if api(f"git/commits/{head}")["tree"]["sha"] == tree and checks(api, head) == "passed":
            return True
    return False


def ready(api: Any, sha: str) -> bool:
    if tested_as_pull_request(api, sha):
        print("The same files passed on the pull request.")
        return True
    deadline = time.monotonic() + WAIT_SECONDS
    while True:
        result = checks(api, sha)
        if result != "waiting":
            print(f"Checks on main: {result}.")
            return result == "passed"
        if time.monotonic() >= deadline:
            print("The checks on main did not finish in time.")
            return False
        time.sleep(POLL_SECONDS)


def main() -> int:
    sha = os.environ["GITHUB_SHA"]
    if not re.fullmatch(r"[0-9a-f]{40}", sha):
        print("GITHUB_SHA is not a commit", file=sys.stderr)
        return 2
    api = Api(os.environ["GITHUB_REPOSITORY"], os.environ["GH_TOKEN"])
    if not ready(api, sha):
        return 1
    api("deployments", {
        "ref": sha,
        "environment": os.environ["DEPLOY_ENVIRONMENT"],
        "auto_merge": False,
        "required_contexts": [],  # checked above, also on the pull request head
        "description": "Checks passed, ready to deploy",
    })
    print("Marked as ready to deploy.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
