# Inviting people to Grafana

Everyone gets their own authentik account with their own second factor. Nobody
gets a password from you, and nobody gets a local Grafana account.

Commands run on the authentik host, from the LAN or the VPN:

```
ssh ladino@192.168.1.50
```

## Invite someone

```
sudo authentik-invite create <username> <email>
```

It prints a link that works once and for 3 days. Send it privately: whoever opens
it first gets the account. The person chooses a password (12 characters or more),
adds a passkey or an authenticator app, and lands in Grafana as a Viewer. This works from anywhere, no VPN needed.

Lost or expired link, or the person stopped halfway: run the same command again.
The old link stops working.

## See who has access

```
sudo authentik-invite list
```

## Withdraw an invite that was not used

```
sudo authentik-invite cancel <username>
```

## Remove someone

Do both steps. The first stops new logins, but a Grafana session that is already
open lives on until the second.

1. `sudo authentik-invite revoke <username>`
2. In Grafana as an admin: Administration, Users and access, Users, pick the
   person, then "Force logout from all devices".

Grafana refuses "Disable user" for accounts that log in through SSO ("Could not
disable external user"). Step 1 is what keeps them out.

## Let someone back in

**Removed with `revoke`:** as `akadmin` in `https://auth.herro.me/if/admin/`, open
Directory, Users, the person, and activate the account. Password and second factor
are still there. No new invite.

**Had a local Grafana account:** those were disabled and lost server admin on
2026-12-24. A disabled Grafana account stays disabled, also through SSO, so:

1. In Grafana, open the user and "Enable user". If it says "Could not enable
   external user", delete that Grafana user instead. The next login makes a new one.
2. Invite them with **the same email as their Grafana account**, so SSO links to it
   and they keep their settings. With a different email they also need a different
   username, or Grafana refuses the login.

## More than Viewer

Invites always give Viewer. For a Grafana admin, add the account to the group
`grafana-admins` in the authentik admin page. That is full Grafana server admin.

## Rules behind this

- An account without a second factor can log in only from the LAN or the VPN.
  Otherwise whoever guesses its password could add their own device.
- The invite fixes username and email, because Grafana links accounts by email.
- Without a valid invite the sign-up page refuses.
