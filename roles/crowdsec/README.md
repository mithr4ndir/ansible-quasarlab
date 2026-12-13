# CrowdSec Role

Deploys CrowdSec collaborative IPS on the NPM (Nginx Proxy Manager) host to
detect and automatically block malicious IPs at the firewall level.

## Architecture
CrowdSec runs as a Docker container on the NPM VM, sharing access to NPM's
proxy-host logs and the host's syslog/auth.log. A host-level firewall bouncer
(iptables) enforces ban decisions.

## What This Role Does
1. **CrowdSec container** — log analysis engine reading NPM + syslog
2. **Collections** — nginx-proxy-manager, http-cve, linux, whitelist-good-actors
3. **Whitelist** — internal CIDRs (192.168.1.0/24, K8s pod CIDR) are never banned
4. **Firewall bouncer** — iptables-based bouncer auto-blocks banned IPs on the host
   (`INPUT`) and in front of its containers (`DOCKER-USER`). NPM is a container,
   so without `DOCKER-USER` bans never reach web traffic

## Images
Both containers on the host run images pinned by tag and digest in
`defaults/main.yml`: `crowdsec_image` and `npm_image`. Nginx Proxy Manager's
compose file (`/opt/npm/docker-compose.yml`) is templated by this role too. It was
hand-written until 2026-12-13. Runs use `pull: missing`, so nothing is upgraded
until a pin changes. Renovate proposes those changes through the
`# renovate:` comment above each pin. Changing `npm_image` recreates the NPM
container on the next `ansible-security` run, a few seconds without the reverse proxy.

## Collections Installed
- `crowdsecurity/nginx-proxy-manager` — NPM access log parsing + scenarios
- `crowdsecurity/http-cve` — common CVE exploit patterns (PHP probes, Log4Shell, etc.)
- `crowdsecurity/linux` — SSH brute force, syslog analysis
- `crowdsecurity/whitelist-good-actors` — excludes known good bots (Googlebot, etc.)

## Verify
```bash
ansible-playbook playbooks/crowdsec.yml

# Then on the NPM host:
docker exec crowdsec cscli metrics
systemctl status crowdsec-firewall-bouncer
iptables -S DOCKER-USER   # expect: -A DOCKER-USER -j CROWDSEC_CHAIN
```

## Metrics
The agent (`127.0.0.1:6060`) and the bouncer (`127.0.0.1:60601`) serve Prometheus
metrics on loopback only, because the agent's port also serves Go pprof. Vector on
the NPM host re-exports the `cs_*` and `fw_bouncer_*` series on port 9598.

When CrowdSec stops, Vector keeps serving the last values it scraped, so `up`
stays 1 and the series do not go away. The k8s-argocd `crowdsec-alerts` rules
therefore alert on LAPI counters that stop moving (the bouncer pulls every 10s,
the agent heartbeats about once a minute).

## Rotating the bouncer key
The role creates the key itself. It is not in 1Password. On the NPM host:

```bash
docker exec crowdsec cscli bouncers delete firewall-bouncer
```

The next `crowdsec.yml` run registers the bouncer again, saves the new key to
`/opt/crowdsec/config/.bouncer_key` and restarts the bouncer. Do not run
`cscli bouncers add` by hand: the role skips registration when the name exists
and would put the old saved key back. Until that run finishes the bouncer cannot
fetch new bans. Afterwards `docker exec crowdsec cscli bouncers list` should show
a recent API pull.

Tasks that touch the key, or any line of the bouncer config, must not print their
output. `tests/test_secret_output_masking.py` enforces that.

## Safety
Internal CIDRs are whitelisted before the bouncer is enabled. Verify
with `docker exec crowdsec cscli parsers list | grep whitelist`.
