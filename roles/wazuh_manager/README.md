# Wazuh Manager Role

Deploys Wazuh all-in-one (Manager + Indexer + Dashboard) as a single-node
SIEM with file integrity monitoring, vulnerability detection, CIS benchmarks,
and software inventory.

## What This Role Does
1. **Wazuh Indexer** — OpenSearch-based backend for alert storage and search
2. **Wazuh Manager** — OSSEC-based HIDS: log analysis, FIM, rootcheck, SCA, vulnerability detection
3. **Wazuh Dashboard** — OpenSearch Dashboards UI for alert visualization
4. **Filebeat** — ships manager alerts to the indexer
5. **Certificate generation** — self-signed TLS certs for all components
6. **Credential rotation** — admin/API passwords pulled from 1Password

## Enabled Modules
- **File Integrity Monitoring (FIM)** — monitors /etc, /usr/bin, /usr/sbin, /bin, /sbin, /boot
- **Rootcheck** — rootkit, trojan, and system anomaly detection
- **Vulnerability Detection**: CVE matching against the Wazuh CTI feed, refreshed hourly; state goes to the `wazuh-states-vulnerabilities-*` index
- **Security Configuration Assessment (SCA)** — CIS benchmark scanning every 12h
- **Syscollector** — hardware, OS, network, package, port, and process inventory every 1h

## Alert forwarding
Alerts at `wazuh_alertmanager_min_level` (12) and above go to Alertmanager at
`wazuh_alertmanager_url`, which routes `source="wazuh"` to Discord. Lower levels
are only in the dashboard. Measure the volume before lowering the level.

## Access
- **Dashboard**: https://192.168.1.171:5601
- **API**: https://192.168.1.171:55000
- **Agent registration**: 192.168.1.171:1515
- **Agent communication**: 192.168.1.171:1514

## Login through authentik
`tasks/sso.yml` adds a SAML login next to the local accounts. See
`docs/sso-breakglass.md` for who gets in and how to get back in without it.

## Credentials
All credentials are stored in the `Wazuh SIEM` item in the 1Password `Infrastructure` vault.

## Version pin
`wazuh_package_version` (this role) pins wazuh-indexer, wazuh-manager and
wazuh-dashboard to one exact apt version and holds them.
`wazuh_agent_package_version` (wazuh_agent role) does the same for every
agent. Nothing else upgrades Wazuh: unattended-upgrades skips the packages, and
the hold stops a hand `apt upgrade`. Running versions: indexer, manager and
dashboard `4.14.11-1` on 192.168.1.171, all 18 agents `4.14.11`.

## Upgrading Wazuh
Read the release notes and the security advisories for every version in
between (`gh api repos/wazuh/wazuh/security-advisories`) first.

1. **Back up the VM.** Run a PBS backup of VM 116 (wazuh) and confirm it
   finished. This is the rollback for the central components.
2. **PR 1: central components.** Bump `wazuh_package_version`. After merge the
   30-minute security timer (`playbooks/wazuh.yml`) upgrades, in task order:
   indexer, then manager, then dashboard. That is the order the Wazuh upgrade
   guide requires; the 2026-12-12 hand upgrade to 4.14.11 followed it too.
3. **Verify** before going on: `dpkg-query -W 'wazuh-*'` on 192.168.1.171 shows
   the new version for all three, `curl -k https://127.0.0.1:9200` answers,
   the dashboard logs in, and new alerts land in `wazuh-alerts-*`.
4. **PR 2: agents.** Bump `wazuh_agent_package_version` to the same value. The
   hourly vm_baseline run and the security timer both apply it. Never merge
   this before step 3: an agent newer than the manager cannot connect, and
   vm_baseline can run before the security timer does.
   `tests/test_wazuh_version_pin.py` fails if the agent pin is ahead.
5. **Verify agents:** `/var/ossec/bin/agent_control -l` on the manager lists
   every agent Active on the new version.

### Rollback
- **Agents:** set `wazuh_agent_package_version` back. The role has no
  `allow_downgrade`, so the run fails loudly rather than downgrading; downgrade
  by hand with `apt-get install --allow-downgrades --allow-change-held-packages
  wazuh-agent=<old>` on each host, then merge the revert.
- **Indexer, manager, dashboard:** restore the step 1 PBS backup of VM 116 and
  revert PR 1 before the next security run (it would otherwise fail on the
  downgrade, which is the intended guard). An apt downgrade of wazuh-indexer is
  not a supported path, because the upgraded indexer may already have
  rewritten its data. Alerts generated between the backup and the restore are
  lost.

## Deploy
```bash
ansible-playbook playbooks/wazuh.yml
```
