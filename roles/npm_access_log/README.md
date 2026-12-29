# NPM Access Log Role

Adds a JSON access log to Nginx Proxy Manager so Loki can answer who asked for
what, how fast it was and what it returned.

It writes two files that NPM includes by itself:

- `/opt/npm/data/nginx/custom/http_top.conf`: the `ql_json` log format
- `/opt/npm/data/nginx/custom/server_proxy.conf`: a second `access_log` in every
  proxy host, at `/opt/npm/data/logs/json/access.log`

The text logs NPM writes are unchanged. CrowdSec parses those.

The same two files also make some proxy hosts LAN-only: `npm_access_log_lan_only_hosts`
answer 403 to any client outside `npm_access_log_lan_only_sources` (LAN, OpenVPN,
WireGuard), except on `/.well-known/acme-challenge/` so certificates still
renew. This is the code equivalent of an NPM access list, which would otherwise
live only in NPM's database. `wazuh.herro.me` is the first (issue #243).
`npm_access_log_lan_only_public_paths` lists exact paths of such a host that stay
open to everyone, for example the counting endpoint of GoatCounter.

`npm_access_log_no_metrics_hosts` answer 403 on `/metrics` to everyone, and
`npm_access_log_https_only_hosts` redirect HTTP to HTTPS and send HSTS. Do not
also switch on HSTS for those hosts in NPM.

Query strings are never written to the JSON log, because some of them carry API
keys. The vector role strips them from the text and error logs it ships as well.

## Where the logs go

The vector role ships them on hosts that set `vector_npm_log_dir`:

```logql
{app="npm", log_type="access", site="jelly.herro.me"} | json | status >= 500
{app="npm", log_type="error"}
```

Requests that match no proxy host (scanners hitting the bare IP) have
`site="unmatched"`. NPM logs those without timings.

## Verify

```bash
docker exec npm nginx -t
tail -1 /opt/npm/data/logs/json/access.log | python3 -m json.tool
# from outside the LAN and VPN (phone on mobile data): expect 403
curl -s -o /dev/null -w '%{http_code}\n' https://wazuh.herro.me/
```

## Remove

Delete the two files in `/opt/npm/data/nginx/custom/` and run
`docker exec npm nginx -s reload`.
