# SSO: how it works and how to get back in

Grafana (`https://graphy.herro.me`) logs in through authentik (`https://auth.herro.me`)
with a password and a second factor. The configuration is code:
`roles/authentik/templates/quasarlab-sso.yaml.j2` here, and `grafana.ini` in
k8s-argocd `infrastructure/monitoring/kube-prometheus-stack/values.yaml`.

Proxmox, pfSense and SSH do not use authentik and must not: Proxmox hosts its VM.

## Getting back in

Work down the list. Everything here needs the LAN or the VPN.

| Problem | Way in |
|---|---|
| authentik, NPM, DNS or the certificate is down | `http://192.168.1.229/login`, local user `admin`, 1Password item `Grafana Admin` |
| That password is wrong too | `kubectl -n monitoring exec -it deploy/kube-prometheus-stack-grafana -c grafana -- grafana cli admin reset-admin-password <new>` |
| Lost phone or passkey | `ssh ladino@192.168.1.50 sudo authentik-breakglass reset-2fa <user>`, then log in and enrol again |
| Forgotten authentik password, or a broken login flow | `ssh ladino@192.168.1.50 sudo authentik-breakglass link <user>`, open the printed link within 10 minutes |
| "Too many failed logins from this address" | `ssh ladino@192.168.1.50 sudo authentik-breakglass unblock` |
| `auth.herro.me` unreachable, authentik itself fine | `http://192.168.1.50:9000`. Passkeys do not work there, app and recovery codes do |

A breakglass link skips the second factor, so it opens authentik but not Grafana.
Grafana only accepts logins that used a second factor (`amr` contains `mfa`).

From outside, Grafana refuses local passwords (403), on the form and on the API.
To allow them again: empty `npm_access_log_password_lan_only_hosts` in
`roles/npm_access_log/defaults/main.yml`.

## New accounts

Use an invite, see [sso-invites.md](sso-invites.md).

An account without a second factor can log in only from the LAN or the VPN.

After `reset-2fa` the next login must therefore come from the LAN or the VPN. It
also deletes recovery codes and ends every login in progress.

Away from home without VPN only a second device or a recovery code helps. Create
the codes beforehand: user settings, MFA devices, enroll, static tokens.

## Turning SSO off

Set `auth.generic_oauth.enabled: false` in the Grafana values. Local logins keep working.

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
