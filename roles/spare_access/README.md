# spare_access

A small container that gives one more way into the lab when the VPN on the router
is down. It connects outward to Tailscale, so no port is open for it.

- It runs on its own node and local disk, so it needs neither the NAS nor the other nodes.
- Its firewall lets signed-in devices reach only `spare_access_targets`. The list is
  encrypted in `host_vars`. The policy at Tailscale says the same, but does not have to be trusted.
- `spare_access_connected` is 1 when it is signed in, online and its routes are approved.
- Updates install themselves.

Run it by hand: `ansible-playbook -i inventory.static.ini playbooks/spare_access.yml`.
The first time it prints the command for signing in. No key is stored in this repository.

If the home internet connection itself is down, this does not help either.
