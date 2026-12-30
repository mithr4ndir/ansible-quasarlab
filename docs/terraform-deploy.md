# Terraform: plan on merge, apply after approval

A merge to `main` of terraform-quasarlab is planned by command-center1 within minutes. Nothing is
applied until a person has read that plan and approved it.

Ansible deploys by itself because its tasks can run again. A Terraform plan depends on the lab at
that moment: the same merge can be harmless today and move or replace a VM tomorrow.

## How it works

1. `deploy-ready` in terraform-quasarlab marks a commit on `main` whose checks passed.
2. `terraform-deploy.service` (`roles/deploy_on_merge/files/terraform_deploy.py`) asks for new
   records every five minutes, and plans the stacks the change touches. A change under `modules/`
   plans all of them.
3. A plan without changes to a resource closes itself. Any other plan waits, and an alert says so.
4. `terraform-deploy approve STACK` shows the plan and asks for the stack name.
5. The service plans again. If the changes are exactly the ones that were shown, it applies them,
   and plans once more to check that nothing is left.

Waiting plans are refreshed every hour, so one that was applied by hand closes itself.

## Commands on command-center1

```
terraform-deploy status           # what waits or failed
terraform-deploy show nginx       # the waiting plan, or the error
terraform-deploy approve nginx    # show it, ask, and have it applied
terraform-deploy plan nginx       # plan again now
journalctl -u terraform-deploy    # what happened
```

## What it never does

- Apply a plan that deletes or replaces anything. Do that by hand.
- Apply the stacks marked `plan` in `deploy_on_merge_terraform_stacks`: command-center1 would be changing
  the machine the service runs on.
- Apply twice. An approval is used up before the apply starts, and is valid for ten minutes.
- Read 1Password. It uses the credentials that `tf-cached-secrets.sh` has already cached, even
  when they are old. After a password change, run any plan by hand with that script to refresh them.

## When something goes wrong

| Case | What happens |
|---|---|
| A plan fails | One retry after two minutes, then an alert, then a retry every hour. |
| An apply fails | It is never repeated. The next plan shows what is left and waits for approval. The alert stays until a later apply works or nothing is left. |
| The plan changed after the approval | Nothing is applied. The new plan waits. |
| Maintenance window | Plans wait until it ends. An approval given meanwhile is dropped. |
| `main` rewritten | Everything stops. Look, then `terraform-deploy resume`. |
| A new stack | An alert asks for it to be added to `deploy_on_merge_terraform_stacks` or `deploy_on_merge_terraform_ignored`. |

## Settings

`deploy_on_merge_terraform_mode`: with `plan`, approvals are refused and every plan is applied by hand.
With `apply`, approved plans are applied.

Anyone who can log in to command-center1 as the operator can approve. The typed name guards against
mistakes, not against somebody with that access.
