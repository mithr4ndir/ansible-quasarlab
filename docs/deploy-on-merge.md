# Deploy on merge

A merge to `main` is deployed by command-center1 within minutes, and only the playbooks it
affects run. The timers stay as a safety net: they also undo changes made by hand on a
machine, which a merge cannot see.

## How it works

1. `.github/workflows/deploy-ready.yml` runs on every push to `main`. When the required
   checks passed, on that commit or on a pull request head with exactly the same files, it
   creates a GitHub deployment record. It has no secret and no way into the lab.
2. `deploy-on-merge.service` on command-center1 (`roles/deploy_on_merge`) polls for a new
   record, every 30 seconds with a token and every 90 without.
3. It checks that the commit is on `origin/main`, compares it with what each playbook last
   deployed, and works out which playbooks use the changed files (`impact.py`).
4. It runs those through the same `scripts/run-*.sh` wrappers as the timers, so the 1Password
   kill switch, quota check, inventory fallback and ARA records all apply.

The wrappers sync to `main` of a local copy that only ever points at a ready commit.

## What runs by itself

Only the playbooks in `deploy_on_merge_automatic` (`roles/deploy_on_merge/defaults/main.yml`).
A merge that affects any other playbook is reported as waiting for a manual run. Do not add a
playbook that can reboot, reformat or cut the network.

`cmd_center` runs without its Calico and Argo CD parts, which replace every object of the cluster
network and of Argo CD on each run. A change to those roles is reported as `cmd_center-cluster`.
Run the changed part yourself, `scripts/run-cmd-center.sh --tags calico` or `--tags argocd`, then
`deploy-on-merge ack cmd_center-cluster`.

A change that can only be guessed at, such as an encrypted vault file or a new inventory host,
runs the automatic playbooks it might affect. It does not flag manual ones: check those yourself.

## When something goes wrong

| Case | What happens |
|---|---|
| A playbook fails | One retry after two minutes, then `deploy_on_merge_failed`. The next merge, or "Run workflow" on `deploy-ready`, tries again. |
| Several merges at once | The newest ready commit wins and covers the older ones. |
| Interrupted halfway | The playbook runs again after the restart. |
| Kill switch or quota | Nothing is counted as deployed. It tries again every ten minutes. |
| Maintenance window | Deploys wait until the window ends. |
| `main` rewritten | Everything stops, `deploy_on_merge_halted` is 1. Look, then `deploy-on-merge resume`. |
| GitHub Actions down | `deploy_on_merge_unmarked_since_timestamp_seconds` is set. The timers still deploy their own playbooks. |
| A new version of the service | It restarts itself between two playbooks. Nothing else may restart it. |

## Commands on command-center1

```
deploy-on-merge status            # what is deployed, pending and waiting
deploy-on-merge ack llm.yml       # a waiting manual playbook was run
journalctl -u deploy-on-merge     # what ran and why
```

Do not run `sudo systemctl restart deploy-on-merge` during a deploy: it waits up to ten minutes
for the running playbook.

## Settings

- `deploy_on_merge_mode`: `live` runs what a merge affects. `report` only logs what would run.
  Going back to `report` takes a merge too. To stop sooner, run
  `sudo systemctl stop deploy-on-merge` on command-center1. It lets a running playbook finish.
- `deploy_on_merge_token_op_reference`: optional, to show results on GitHub. A fine-grained
  token for this repository only, with "Deployments: read and write" and nothing else. It is
  read at service start through the shared secret cache, so at most once per 48 hours.
  Deployment records are public: they say deployed or failed, never which machine or why.
