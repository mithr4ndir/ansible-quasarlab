# cmd_center role

Provisions the command center host (the Ansible controller + Kubernetes
management + spec-workflow dashboard workstation). Applied by
`playbooks/cmd_center.yml`.

## What this role installs

| Area | Details |
|------|---------|
| Apt packages | curl, python3-pip, python3-kubernetes, python3-openshift, python3-yaml, python3-httpx |
| Ansible collections | kubernetes.core |
| CLI tools | jq (apt), gh (cli.github.com apt repo), terraform (hashicorp apt repo, signing key pinned by fingerprint in `defaults/main.yml`), helm (pinned binary), yq (pinned binary) |
| Kubeconfig | Fetched from first k8s control plane, installed at `~/.kube/config` |
| Systemd timers (system) | `ansible-proxmox.timer`, `ansible-security.timer` with their service units. Both run `TimeoutStartSec` bounded, from the automation checkout. Also `ansible-maintenance@.service` and one timer per maintenance window (`docs/maintenance-windows.md`). |
| Automation checkouts | `/var/lib/ansible-quasarlab/{repo,observability}`, cloned here and force-synced to `origin/main` / `origin/master` by the runners on every run. Never edit these by hand. |
| Systemd linger | Enabled for `ansible_user` so user services survive logout |
| Git repos | All lab repos cloned under `~/code/`. This is the **operator** tree: humans edit it, timers do not read it. |
| Claude Code | `claude-config/bin/bootstrap.sh` run to set up `~/.claude` symlinks |
| Node runtime | Standalone Node 22 at `~/.local/lib/nodejs/current/` (isolated from system apt node) |
| Spec-workflow dashboard | systemd user service on port 5000, bound to 0.0.0.0 for LAN reach |
| Herdr server | Pinned, checksum-verified herdr binary at `~/.local/bin/herdr`, symlinked from `/usr/local/bin/herdr` so `herdr --remote` finds it over a non-login SSH shell (whose PATH lacks `~/.local/bin`; without it the client silently falls back to a local session), plus the `herdr.service` systemd user unit, enabled (not started). Only when `cmd_center_herdr_enabled` is true, which only command-center1 sets. |
| Lab changelog | `/usr/local/bin/lab-changelog` plus the `lab-changelog.timer` system timer (daily 23:55 UTC, as `ansible_user`). Posts merged PRs and opened or closed issues from `cmd_center_changelog_repos` to Discord, with optional claude-generated highlights from those titles and bodies only. The daily window starts one hour before the end of the last successful daily run (24 hours back on the first run, capped at 7 days), so missed or failed runs lose nothing. The webhook URL comes from the 1Password secret cache at run time, under the slug `discord_changelog_webhook_url.<16 hex chars of sha256 over the reference>`, so a changed `cmd_center_changelog_op_reference` never reuses the old channel's cached URL; nothing is posted without it. Seeding and refreshing the slug is described in `defaults/main.yml`. Also the target of the Claude Code SessionEnd hook (`lab-changelog session-end`, registered in claude-config). Only when `cmd_center_changelog_enabled` is true, which only command-center1 sets. |
| Agent command audit | `/usr/local/bin/agent-cmd-audit` plus `agent-cmd-audit.timer` (every 30s, as `ansible_user`) and `agent-cmd-audit-canary.timer` (hourly). Every Bash command a Claude Code session runs on this host is spooled by a PostToolUse / PostToolUseFailure hook (registered in claude-config, not here) and posted to the Discord #cmds channel in batches, grouped by session. Command text is untrusted, so it is redacted and then re-checked: anything still matching a secret pattern is withheld rather than posted, and the arguments of `op`, `gpg`, `vault` and friends are dropped wholesale. The webhook URL comes from the 1Password secret cache at run time, under the slug `discord_cmds_webhook_url.<16 hex chars of sha256 over the reference>`; nothing is posted without it. This is telemetry, not a tamper-proof audit log: the spool and the agent's own settings belong to the user being audited. It also cannot see commands that were blocked before running, the outcome of backgrounded commands, or shell run outside the Bash tool. Only when `cmd_center_cmd_audit_enabled` is true. |
| Herdr health | `herdr-health-collector.timer` user timer writing `herdr.service` state to the node_exporter textfile `herdr.prom` every minute |
| Docker image cleanup | `docker-image-prune.timer` system timer (Sundays 11:30 UTC): removes untagged images unused for 7 days and re-downloadable tagged ones unused for 30. Images whose only copy is here, volumes and containers are never touched. Preview: `sudo docker-image-prune --state /var/lib/docker-image-prune/state.json --dry-run` |
| Memory write-back | `memory-sync.timer` user timer (every 6h) running `/usr/local/bin/memory-sync.sh`: commits `~/code/claude-config/memory` through a gitleaks-scanned, squash-merged PR, then pulls whatever else was merged. It leaves the checkout alone when a merged file also has uncommitted edits there, and names the file in its log; heartbeat in `memory_sync.prom` |
| Linode GPU jobs | `~/linode-gpu/linode_gpu_job.py` runs one job on a throwaway Linode and deletes it. The `linode-gpu-watch.service` user unit writes `linode_gpu.prom` every 5 minutes so a VM left running alerts; it only reads from Linode. The token is read from 1Password once per start and kept in memory. Only when `cmd_center_linode_gpu_enabled` is true. |
| Public DNS names | `public-dns-update.timer` checks every 5 minutes that the names in `cmd_center_public_dns_names` point at the home internet address, and corrects them. It writes `public_dns.prom`. It never creates or deletes a record |

`op` (1Password CLI) is installed by the separate `onepassword_cli` role,
which is already listed in `playbooks/cmd_center.yml`.

## Manual prereqs before first run

1. Fresh Ubuntu 24.04 host with network access
2. User `ladino` with passwordless sudo (adjust `ansible_user` in inventory if using a different account)
3. SSH key on the Ansible runner that can reach the new host
4. Ansible vault password (see Vault section below)
5. 1Password service account token for the Infrastructure vault, placed by hand at `~/.config/op/service-account-token` (step 4a of `docs/disaster-recovery.md`). No task in this role installs it, and it is not a vault variable.

## Running

```bash
ansible-playbook -i inventory.static.ini playbooks/cmd_center.yml --ask-vault-pass
```

Selective runs with tags:

```bash
# Only reinstall CLI tools
ansible-playbook playbooks/cmd_center.yml --tags cli_tools

# Only redeploy the dashboard unit and restart it
ansible-playbook playbooks/cmd_center.yml --tags spec_workflow

# Only refresh the kubeconfig
ansible-playbook playbooks/cmd_center.yml --tags kubeconfig

# Only the herdr binary, unit, and health timer (never restarts a running server)
ansible-playbook playbooks/cmd_center.yml --tags herdr
```

Available tags per task file:

- `hashicorp_apt` (also runs under `packages` and `cli_tools`, and always first)
- `shell_env`
- `packages`
- `cli_tools`
- `kubeconfig`
- `ansible_timers`
- `linger`
- `task_limits`
- `git_repos`
- `claude_bootstrap`
- `node`
- `spec_workflow`
- `ce_review_viewer`
- `herdr`
- `changelog`
- `cmd_audit`
- `docker_prune`
- `memory_sync`
- `linode_gpu`
- `public_dns`

## Idempotency

Every task is designed to be re-runnable without side effects:

- apt modules use their native state tracking
- Git clones use `update: false` so local commits are never clobbered
- Binary installs (helm, yq, Node) use pinned versioned paths. Node uses `creates:`, yq uses `get_url` comparison, and helm gates its download, extract, and copy on one stat of the versioned binary, extracting into a root-only temp directory that is removed afterwards, so a reboot that clears `/tmp` or a `--check` run cannot break it
- Symlinks use `force: true` to repoint without leaving duplicates
- systemd linger uses a stat check on the marker file
- `claude-config/bin/bootstrap.sh` is idempotent by design (checks for symlinks before writing)

## Vault

The vault password comes from `scripts/vault-pass.sh`, wired up in `ansible.cfg`
under `vault_password_file`. It reads the 1Password cache first and falls back
to a `.vault_pass` file at the repo root.

**This role has no vault file of its own.** There is no `group_vars/cmd_center/`
directory, and `playbooks/cmd_center.yml` declares no `vars_files`, so the only
encrypted variables in scope are the ones Ansible auto-loads from
`group_vars/all/vault.yml`.

Earlier versions of this section described a `group_vars/cmd_center/vault.yml`
holding `op_service_account_token`, "once `onepassword_token.yml` lands". None
of those three things exist: not the directory, not the variable anywhere in the
repo, and not the task file. The 1Password service account token is a manual
prerequisite on disk, as described under "Manual prereqs" above. `onepassword_token.yml`
remains a planned task file, listed as such at the top of `tasks/main.yml`.

## Variables (defaults)

See `defaults/main.yml` for the full list. Key ones to override in inventory:

- `helm_version`, `yq_version`, `node_version` bump when upstream releases a new pinnable version
- `spec_workflow_bind_address` set to `127.0.0.1` for localhost-only
- `spec_workflow_cors_enabled` set to `true` and configure allowed origins if exposing beyond LAN
- `lab_repos` add or remove repos cloned onto the host
- `cmd_center_herdr_enabled` set to `true` in host_vars to install herdr, its `/usr/local/bin/herdr` link, its user unit, and its health timer (command-center1 only today). Setting it back to `false` removes the link if it still points at the managed binary.
- `cmd_center_changelog_enabled` set to `true` in host_vars to install the lab changelog script, its settings file and its daily timer. `cmd_center_changelog_repos`, `cmd_center_changelog_op_reference`, `cmd_center_changelog_on_calendar` and `cmd_center_changelog_session_min_secs` tune it. Setting it back to `false` stops managing it but does not remove an installed timer; disable that by hand with `systemctl disable --now lab-changelog.timer`.
- `cmd_center_cmd_audit_enabled` set to `true` in host_vars to install the agent command audit script, its settings file and its two timers. `cmd_center_cmd_audit_op_reference` must name a 1Password item whose cache slug has been seeded first, or the flusher resolves no webhook and posts nothing. `cmd_center_cmd_audit_recording_enabled` stops new commands being recorded while the flusher keeps draining what is already spooled; `touch ~/.local/state/agent-cmd-audit/OFF` does the same immediately, with no deploy. Setting `cmd_center_cmd_audit_enabled` back to `false` stops managing it but does not remove installed timers; disable those by hand with `systemctl disable --now agent-cmd-audit.timer agent-cmd-audit-canary.timer`.
- `cmd_center_herdr_version`, `cmd_center_herdr_sha256` bump together to upgrade herdr (see below)

## Herdr binary: pinning and upgrades

The role installs herdr when it is missing, and otherwise leaves it alone.
If the installed binary's SHA-256 does not match `cmd_center_herdr_sha256`,
the play **fails** instead of replacing it, because a running server with
live agent panes may be using it. That also catches an interactive
`herdr update` that was never recorded here.

Checksum source: herdr publishes a SHA-256 per asset in
`https://herdr.dev/latest.json` (the `sha256` map, which its own installer
verifies against). There is no separate checksums file on the GitHub
release. Because that manifest only ever describes the latest release, the
checksum is recorded in `defaults/main.yml` at pin time rather than fetched
at run time, so a later change on herdr.dev cannot alter what gets installed.

To upgrade:

1. Read the new `version` and `sha256.linux-x86_64` from
   `https://herdr.dev/latest.json`. Cross-check by downloading
   `https://github.com/herdrdev/herdr/releases/download/v<version>/herdr-linux-x86_64`
   and running `sha256sum` on it.
2. Bump `cmd_center_herdr_version` and `cmd_center_herdr_sha256` together in a PR.
3. After merge: `ansible-playbook playbooks/cmd_center.yml --tags herdr -e cmd_center_herdr_upgrade=true`.

The new file replaces the old one by atomic rename, so the running server
keeps executing the binary it already loaded. Moving the server onto the new
version is a separate, deliberate step. Per herdr's docs, compatible
(endpoint generation 1 or later) servers keep running across client
updates, so a restart is not required just to use the new client.

## Herdr health metrics

node_exporter's systemd collector only reads the system manager, so it
cannot see `herdr.service`. `herdr-health-collector.timer` (a user timer)
runs `/usr/local/bin/herdr-health-collector.sh`, which writes:

- `herdr_systemd_unit_state{name="herdr.service",state=...}`, same shape as `node_systemd_unit_state`
- `herdr_health_collector_success`, 0 when the user manager did not return a recognised state
- `herdr_health_collector_timestamp_seconds`, for staleness

If the user manager itself dies, the timer dies with it. That shows up as a
stale timestamp, and directly as `user@1000.service` in node_exporter's
systemd allowlist for command-center1.

Tests: `uv run --with pytest --with pyyaml --with "ansible-core==2.16.3" pytest roles/cmd_center/tests`.

Use pytest, not `python3 -m unittest discover`. Several test modules are
pytest-style functions and some drive real Ansible modules, so plain unittest
imports them as a single failed test and skips every case inside, while still
reporting the rest of the suite.

Keep `ansible-core` pinned to the version the automation host runs
(`ansible --version` on command-center1). Some tests drive Ansible's own
conditional and templating code to evaluate `when:` and check mode exactly as
production would, and those internals change between releases: an unpinned
install picked up 2.21.4, which removed `Conditional.evaluate_conditional`.
A missing or unusable ansible-core fails these tests loudly rather than
skipping them.

## Task and process ceilings

`tasks/task_limits.yml`. This host runs the agent fleet, so it is the only one
that gets near a thread ceiling, and on 2026-09-21 18:53:54 UTC it hit one:

```
herdr[1235]: panicked at library/std/src/thread/functions.rs:131:29:
failed to spawn thread: Os { code: 11, kind: WouldBlock }
```

EAGAIN from `clone()`, not memory pressure: no OOM kill, 6.6 GiB peak on a
16 GiB host. `herdr.service` had `TasksMax=1027`, which is systemd's
`DefaultTasksMax=15%` resolved against `kernel.threads-max`. That was 6847,
because Proxmox memory hotplug boots this VM with 1 GiB of static RAM and
hot-adds the rest, and the kernel sizes the thread ceiling once, at boot, from
what it saw then. A host that boots with all of its RAM gets about 130000; pbs1
has a quarter of the RAM and no memory hotplug, and gets 31240.

The ceilings are layered and the lowest binds. Measured with a thread probe in a
transient scope on 2026-09-22, before anything here was applied:

| unit TasksMax | user slice TasksMax | RLIMIT_NPROC | threads spawned |
|---|---|---|---|
| 1027 | 2259 | 3424 | died at 1026 |
| 4096 | 2259 | 3424 | died at 1969 |
| 4096 | 8192 | 3424 | died at 2971 |

So `task_limits.yml` raises all of them, and asserts the ordering rather than
trusting it. The values are stated absolutely, never as percentages:
`systemd-sysctl.service` runs after PID 1 has already resolved its percentages,
so a raised `kernel.threads-max` does not reach them until something reloads
the manager, and at the next boot they would be wrong again.

`kernel.threads-max` itself is fleet-wide and lives in
`roles/common/vm_baseline` (`vm_baseline_threads_max`), because every VM with
`memory` in its Proxmox hotplug string has the same undersized ceiling. This role
writes it too, because `playbooks/cmd_center.yml` can run without `vm_baseline`,
which the disaster-recovery path below does deliberately, and the systemd ceilings
here are only deliverable if the kernel ceiling is above them.

Both write `max(computed, in force)` and write it on every run, for two reasons
that are easy to get wrong:

- Skipping the write when the live value is already high enough passes a live
  check and regresses at the next boot, because a ceiling raised with `sysctl -w`
  and never written to a file does not survive one.
- Writing the computed value blindly would lower a working ceiling if the
  computed target were ever smaller, through an override or a host whose reported
  memory shrank. Taking the higher of the two makes "only ever raises" a
  mechanism rather than an intention. The ordering assert is what rejects a bad
  configuration, and it must get the chance to run before anything is written.

`TasksMax` is a cgroup attribute, so a `daemon-reload` applies it to the running
herdr server without restarting it. That is the directive that fixed the crash,
together with the slice cap above it.

`LimitNPROC` is a different mechanism. The 16384 is enforced since a reboot after
the `limits.d` file below was added (read from the process on 2026-12-29). It is a
per-uid rlimit, and a process without `CAP_SYS_RESOURCE` cannot raise one above
its own hard limit, so before that the user manager clamped the unit's 16384 down
to the 3424 it was itself started with. The clamp is silent, and `systemctl --user show
herdr.service -p LimitNPROC` reports the configured 16384 regardless, so read
the enforced value from the process instead:

```
grep 'Max processes' /proc/$(systemctl --user show herdr.service -p MainPID --value)/limits
```

What delivers the number is `/etc/security/limits.d/50-agent-nproc.conf`, not
systemd. This was wrong here until a reboot proved it: command-center1 rebooted
on 2026-10-02 with `DefaultLimitNPROC=16384` already in
`/etc/systemd/system.conf.d/50-task-limits.conf`, and the user manager still came
up with a hard limit of 3423.

`user@<uid>.service` runs with `PAMName=systemd-user`, whose stack includes
`pam_limits` (`/usr/lib/pam.d/systemd-user`), and `pam_limits` resets
`RLIMIT_NPROC` after systemd has applied the unit's value. Measured:

| | value |
|---|---|
| `systemctl show user@1000.service -p LimitNPROC` | 16384, reported |
| `/proc/<user manager pid>/limits` | 3423, enforced |
| a fresh PAM session, before the limits.d file | 3423 |
| a fresh PAM session, after it | 16384 |

PID 1 *can* grant the higher limit, which is what made the wrong explanation
plausible:

```
$ sudo systemd-run -q --wait --pipe -p LimitNPROC=16384 /bin/cat /proc/self/limits
Max processes             16384                16384                processes
```

It just does not survive PAM for a user manager. The `limits.d` value reaches
the manager only when it starts, so after a reboot; nothing here restarts
`user@<uid>.service`, which would kill every agent pane.

Nothing here restarts herdr.

The durable fix is upstream in terraform-quasarlab: drop `memory` from the
hotplug string so the guest boots with its full RAM. That needs a cold boot per
VM, so these ceilings stay regardless.

## Disaster recovery runbook

Target RTO: under 30 minutes from fresh Ubuntu 24.04 install to fully working
command center.

1. Fresh Ubuntu 24.04 install, user `ladino` with sudo, SSH accessible
2. On the Ansible runner: `ansible-playbook -i inventory.static.ini playbooks/cmd_center.yml --ask-vault-pass`
3. Verify:
   - `curl http://<host>:5000` returns HTTP 200 (dashboard)
   - `kubectl get nodes` works (kubeconfig installed)
   - `ls -la ~/.claude/memory` shows symlink to `~/code/claude-config/memory`
   - `systemctl list-timers` shows both ansible-proxmox and ansible-security timers
   - `systemctl --user is-enabled herdr` returns `enabled` (on command-center1)
   - `~/.local/bin/herdr --version` reports the pinned version (on command-center1)
   - `ssh command-center1 command -v herdr` returns `/usr/local/bin/herdr`, i.e. a non-login shell finds it (on command-center1)
   - `/var/lib/node_exporter/textfiles/herdr.prom` is fresh (on command-center1)
4. Reboot the host and re-verify item 3 to confirm services auto-start via linger. On command-center1, also confirm `systemctl --user is-active herdr` returns `active`.

On a live command center where herdr was already running on demand, the
role only enables the unit. Cut over once, at a quiet moment, since
stopping the server ends every agent pane:
`herdr server stop && systemctl --user start herdr`.

## Related spec

Full design rationale lives in
`.spec-workflow/specs/cmd-center-dr-provisioning/`:

- `requirements.md` what the playbook must achieve
- `design.md` why each architectural decision was made
- `tasks.md` tracked progress per phase
