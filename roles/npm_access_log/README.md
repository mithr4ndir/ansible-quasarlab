# NPM Access Log Role

Adds a JSON access log to Nginx Proxy Manager so Loki can answer who asked for
what, how fast it was and what it returned.

It writes two files that NPM includes by itself:

- `/opt/npm/data/nginx/custom/http_top.conf`: the `ql_json` log format
- `/opt/npm/data/nginx/custom/server_proxy.conf`: a second `access_log` in every
  proxy host, at `/opt/npm/data/logs/json/access.log`

The text logs NPM writes are unchanged. CrowdSec parses those.

Query strings are never written to the JSON log, because some of them carry API
keys. The vector role strips them from the text and error logs it ships as well.

## Where the logs go

The vector role ships them on hosts that set `vector_npm_log_dir`:

```logql
{app="npm", log_type="access"} | json | site="jelly.herro.me" | status >= 500
{app="npm", log_type="error"}
```

Requests that match no proxy host (scanners hitting the bare IP) have
`site="unmatched"`. NPM logs those without timings.

## Verify

```bash
docker exec npm nginx -t
tail -1 /opt/npm/data/logs/json/access.log | python3 -m json.tool
```

## Remove

Delete the two files in `/opt/npm/data/nginx/custom/` and run
`docker exec npm nginx -s reload`.
