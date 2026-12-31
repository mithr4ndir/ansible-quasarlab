# decoy

A machine with fake services ([OpenCanary](https://github.com/thinkst/opencanary)).
Nobody has a reason to use it, so every contact is worth an alert.

- Fake logins never work. Tries go to the journal and from there to Loki, without the
  typed password.
- A try on any other TCP port is logged by the firewall as `decoy-probe`.
- The alerts are Loki rules in k8s-argocd.

## This repository is public

Name, address, services and allowed sources belong in `group_vars/decoy/vault.yml`, see
`docs/vault.md`. Do not add a `host_vars` directory for the machine, or its name to a
document, a test or a commit message. The machine gets the Proxmox tags `decoy` and `linux`.

## Update OpenCanary

Change `files/requirements.in`, then in `files/`:

```
uv pip compile --generate-hashes --only-binary :all: --override overrides.txt \
  --python-version 3.12 --python-platform x86_64-manylinux_2_39 requirements.in -o requirements.txt
```
