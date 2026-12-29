# SSO: how it works and how to get back in

Grafana (`https://graphy.herro.me`) logs in through authentik (`https://auth.herro.me`)
with a password and a second factor. The configuration is code:
`roles/authentik/templates/quasarlab-sso.yaml.j2` here, and `grafana.ini` in
k8s-argocd `infrastructure/monitoring/kube-prometheus-stack/values.yaml`.

Wazuh (`https://wazuh.herro.me`, LAN and VPN only) offers the same login next to
its local accounts. Members of the authentik group `wazuh-admins` are full Wazuh
administrators, nobody else gets in. Settings: `roles/wazuh_manager/tasks/sso.yml`.

Argo CD (`https://argocd.herro.me`, LAN and VPN only) works the same way with the
group `argocd-admins`. Settings: `roles/k8s/argocd/tasks/sso.yml`. The authentik
button works only under that name, not under the address. No timer applies this
role: `scripts/run-cmd-center.sh --tags argocd`.

Proxmox, the router and SSH do not use authentik and must not: Proxmox hosts its VM.

## Getting back in

Work down the list. Everything here needs the LAN or the VPN.

| Problem | Way in |
|---|---|
| authentik, NPM, DNS or the certificate is down | `http://192.168.1.229/login`, local user `admin`, 1Password item `Grafana Admin` |
| That password is wrong too | `kubectl -n monitoring exec -it deploy/kube-prometheus-stack-grafana -c grafana -- grafana cli admin reset-admin-password <new>` |
| authentik, NPM or DNS is down and you need Wazuh | `http://192.168.1.171:5601`, local user `admin`, 1Password item `Wazuh SIEM` |
| authentik, NPM or DNS is down and you need Argo CD | `https://192.168.1.225`, local user `admin`, 1Password item `argoCD UI` |
| That password is wrong too | See [Argo CD admin password](#argo-cd-admin-password) |
| Lost phone or passkey | `ssh ladino@192.168.1.50 sudo authentik-breakglass reset-2fa <user>`, then log in and enrol again |
| Forgotten authentik password, or a broken login flow | `ssh ladino@192.168.1.50 sudo authentik-breakglass link <user>`, open the printed link within 10 minutes |
| "Too many failed logins from this address" | `ssh ladino@192.168.1.50 sudo authentik-breakglass unblock` |
| `auth.herro.me` unreachable, authentik itself fine | `http://192.168.1.50:9000`. Passkeys do not work there, app and recovery codes do |

A breakglass link skips the second factor, so it opens authentik but not Grafana,
Wazuh or Argo CD. authentik itself refuses the last two to a login without a second factor.
Grafana only accepts logins that used a second factor (`amr` contains `mfa`).

From outside, Grafana refuses local passwords (403), on the form and on the API.
To allow them again: empty `npm_access_log_password_lan_only_hosts` in
`roles/npm_access_log/defaults/main.yml`.

Removing somebody from `argocd-admins` stops the next login. A session that is
already open lasts until its 8 hours are over, unless the login is turned off.

### Argo CD admin password

Prints a new hash, then stores it. Works without the old password:

```
H=$(kubectl -n argocd exec deploy/argocd-server -c argocd-server -- argocd account bcrypt --password '<new>')
kubectl -n argocd patch secret argocd-secret --type merge \
  -p "{\"stringData\":{\"admin.password\":\"$H\",\"admin.passwordMtime\":\"$(date -u +%FT%TZ)\"}}"
```

## New accounts

Use an invite, see [sso-invites.md](sso-invites.md). Invites never give access to
Wazuh or Argo CD. For that, add the account to `wazuh-admins` or `argocd-admins` in
the authentik admin page.

An account without a second factor can log in only from the LAN or the VPN.

After `reset-2fa` the next login must therefore come from the LAN or the VPN. It
also deletes recovery codes and ends every login in progress.

Away from home without VPN only a second device or a recovery code helps. Create
the codes beforehand: user settings, MFA devices, enroll, static tokens.

## Turning SSO off

Set `auth.generic_oauth.enabled: false` in the Grafana values. Local logins keep working.

Argo CD: set `argocd_sso_enabled: false` in `group_vars/all/main.yml`, merge,
and run `scripts/run-cmd-center.sh --tags argocd`. That runs the whole install. To
turn it off at once, which also ends every session made through authentik:

```
kubectl -n argocd patch cm argocd-cm --type merge -p '{"data":{"oidc.config":null}}'
```

Merge the switch as well, or the next run turns the login on again.

If the Argo CD login goes round in circles, argocd-server does not trust the
certificate of authentik (`unknown authority` in its log). Restart it:
`kubectl -n argocd rollout restart deploy/argocd-server`.

Wazuh: set `wazuh_sso_enabled: false` in `roles/wazuh_manager/defaults/main.yml`.
That removes the button. The indexer keeps the setting until an older one is
loaded. The role saves the settings to `/var/backups/wazuh-security/<time>/` before
each change, and puts them back itself if the local admin login stops working.
To load a saved one by hand, first merge that switch, or the next run applies SSO
again. Then on 192.168.1.171:

```
sudo env JAVA_HOME=/usr/share/wazuh-indexer/jdk bash \
  /usr/share/wazuh-indexer/plugins/opensearch-security/tools/securityadmin.sh \
  -f /var/backups/wazuh-security/<time>/config.yml -t config -icl -nhnv -h 127.0.0.1 \
  -cacert /etc/wazuh-indexer/certs/root-ca.pem \
  -cert /etc/wazuh-indexer/certs/admin.pem -key /etc/wazuh-indexer/certs/admin-key.pem
```

## Upgrading authentik

authentik cannot be downgraded and must pass through every release series in
order. The role refuses to change series on its own. For each series, newest
patch release first:

```
playbooks/authentik.yml -e authentik_allow_series_change=true -e authentik_image=ghcr.io/goauthentik/server:<version>
```

Before any image change the role writes `/opt/authentik/backups/<old image>.dump`.
To go back: stop `server` and `worker`, recreate the database, `pg_restore` that
dump, set the old image, start.
