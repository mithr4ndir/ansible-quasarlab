"""LAN-only NPM proxy hosts (issue #243).

wazuh.herro.me published the Wazuh dashboard to the internet with no access
list: 138 external IPs in 21 days, probing known exploit paths. The
npm_access_log role's two include files now answer 403 to anyone outside the
LAN and VPN for the hosts in npm_access_log_lan_only_hosts, except on the ACME path.

Behaviour was rehearsed separately on openresty 1.25.3.2 (NPM 2.12.3's nginx)
with a copy of proxy host 8's server block: LAN 200; outside 403 on every path,
upper-case Host and ACME traversal attempts; ACME 200; other hosts untouched.
These tests pin the rendered configuration that behaviour depends on.
"""

from __future__ import annotations

import ipaddress
import re
from pathlib import Path

import jinja2
import yaml

REPO = Path(__file__).resolve().parents[1]
ROLE = REPO / "roles" / "npm_access_log"


def defaults() -> dict:
    return yaml.safe_load((ROLE / "defaults" / "main.yml").read_text())


def render(name: str, **overrides) -> str:
    # trim_blocks matches Ansible's template module default.
    env = jinja2.Environment(trim_blocks=True, undefined=jinja2.StrictUndefined)
    src = (ROLE / "templates" / f"{name}.j2").read_text()
    return env.from_string(src).render(**{**defaults(), **overrides})


def block(text: str, header: str) -> list[str]:
    body = text.split(header + " {", 1)[1].split("}", 1)[0]
    return [line.strip() for line in body.strip().splitlines() if line.strip()]


def test_wazuh_dashboard_is_lan_only():
    assert "wazuh.herro.me" in defaults()["npm_access_log_lan_only_hosts"]


def test_sources_are_exactly_lan_openvpn_wireguard():
    assert defaults()["npm_access_log_lan_only_sources"] == [
        "192.168.1.0/24",
        "192.168.2.0/24",
        "192.168.3.0/24",
    ]


def test_sources_are_private_networks_only():
    """A public range here would reopen the host to that range."""
    for src in defaults()["npm_access_log_lan_only_sources"]:
        net = ipaddress.ip_network(src)
        assert net.is_private and net.prefixlen >= 16, src


def test_hostnames_are_lowercase():
    """nginx lowercases $host, so an upper-case entry would never match."""
    for host in defaults()["npm_access_log_lan_only_hosts"]:
        assert host == host.lower(), host


def test_geo_and_host_maps_render_every_entry():
    text = render("http_top.conf")
    assert block(text, "geo $ql_from_lan") == [
        "default 0;",
        "192.168.1.0/24 1;",
        "192.168.2.0/24 1;",
        "192.168.3.0/24 1;",
    ]
    assert block(text, "map $host $ql_lan_only_host") == [
        "default 0;", "wazuh.herro.me 1;", "argocd.herro.me 1;", "gc.herro.me 1;"]


def test_deny_only_lan_only_host_from_outside_and_not_acme():
    text = render("http_top.conf")
    assert block(text, 'map "$ql_lan_only_host$ql_from_lan$ql_acme_challenge$ql_lan_only_public" $ql_lan_only_deny') == [
        "default 0;",
        '"1000" 1;',
    ]
    assert block(text, "map $uri $ql_acme_challenge") == [
        "default 0;",
        '"~^/\\.well-known/acme-challenge/" 1;',
    ]


def test_only_the_counting_paths_of_goatcounter_are_public():
    paths = defaults()["npm_access_log_lan_only_public_paths"]
    assert paths == ["gc.herro.me/count", "gc.herro.me/count.js"]
    # Quoted literals: nginx treats a leading ~ as a pattern.
    assert block(render("http_top.conf"), 'map "$host$uri" $ql_lan_only_public') == [
        "default 0;", '"gc.herro.me/count" 1;', '"gc.herro.me/count.js" 1;']
    assert {path.split("/")[0] for path in paths} <= set(defaults()["npm_access_log_lan_only_hosts"])


def test_empty_host_list_denies_nothing():
    text = render("http_top.conf", npm_access_log_lan_only_hosts=[])
    assert block(text, "map $host $ql_lan_only_host") == ["default 0;"]


def test_every_proxy_host_enforces_the_deny():
    text = render("server_proxy.conf")
    assert re.search(r"if \(\$ql_lan_only_deny\) \{\s*return 403;\s*\}", text)
    # The JSON access log is still there: this role's original job.
    assert "access_log /data/logs/json/access.log ql_json;" in text


def test_maps_are_in_http_top_which_is_templated_before_server_proxy():
    """server_proxy uses $ql_lan_only_deny, so the file defining it goes first."""
    tasks = yaml.safe_load((ROLE / "tasks" / "main.yml").read_text())
    blk = next(t for t in tasks if "block" in t)
    loop = blk["block"][0]["loop"]
    assert loop == ["http_top.conf", "server_proxy.conf"]


def test_grafana_passwords_are_lan_only():
    assert defaults()["npm_access_log_password_lan_only_hosts"] == ["graphy.herro.me"]
    text = render("http_top.conf")
    assert block(text, "map $host $ql_password_lan_only_host") == ["default 0;", "graphy.herro.me 1;"]
    deny = block(text, 'map "$ql_password_lan_only_host$ql_from_lan$ql_password_form$ql_password_basic" $ql_password_deny')
    # Host, not from the LAN, and at least one kind of password.
    assert deny == ["default 0;", '"1001" 1;', '"1010" 1;', '"1011" 1;']
    assert "if ($ql_password_deny) {\n    return 403;" in render("server_proxy.conf")


def test_password_patterns():
    text = render("http_top.conf")
    form = re.compile(re.search(r'"~\*(\^POST:.*?)" 1;', text)[1], re.I)
    basic = re.compile(re.search(r'"~\*(\^\\s\*basic)" 1;', text)[1], re.I)
    for hit in ("POST:/login", "POST:/login/", "POST://login", "POST:/LOGIN"):
        assert form.search(hit), hit
    # The SSO start and return, the page itself, and data queries must pass.
    for miss in ("GET:/login", "GET:/login/generic_oauth", "POST:/login/x", "POST:/api/ds/query"):
        assert not form.search(miss), miss
    assert basic.search("Basic YTpi") and basic.search("basic YTpi")
    assert not basic.search("Bearer glsa_x")


def test_client_cannot_name_its_own_address():
    text = render("server_proxy.conf")
    assert "more_clear_input_headers X-Forwarded-For;" in text
    # nginx replaces the inherited list only if the server block has its own.
    assert re.findall(r"^\s*set_real_ip_from (.*);$", text, re.M) == ["unix:"]


def test_grafana_metrics_are_closed_to_everyone():
    assert defaults()["npm_access_log_no_metrics_hosts"] == ["graphy.herro.me"]
    text = render("http_top.conf")
    deny = re.compile(re.search(r'"~\*(\^1:.*?)" 1;', text)[1], re.I)
    for hit in ("1:/metrics", "1:/metrics/", "1:/metrics/plugins/x", "1:/METRICS", "1://metrics"):
        assert deny.search(hit), hit
    for miss in ("0:/metrics", "1:/metricsx", "1:/a/metrics", "1:/api/metrics", "1:/explore/metrics"):
        assert not deny.search(miss), miss
    assert "if ($ql_metrics_deny) {\n    return 403;" in render("server_proxy.conf")


def test_https_only_hosts():
    assert defaults()["npm_access_log_https_only_hosts"] == [
        "graphy.herro.me", "jelly.herro.me", "jellysee.herro.me", "wazuh.herro.me"]
    text = render("http_top.conf")
    assert block(text, 'map "$ql_https_only_host:$scheme:$ql_acme_challenge" $ql_https_redirect') == [
        "default 0;", '"1:http:0" 1;']
    # Never over plain HTTP, and empty for every other host.
    assert block(text, 'map "$ql_https_only_host:$scheme" $ql_hsts') == [
        'default "";', '"1:https" "max-age=31536000";']
    server = render("server_proxy.conf")
    assert "if ($ql_https_redirect) {\n    return 301 https://$host$request_uri;" in server
    assert 'more_set_headers "Strict-Transport-Security: $ql_hsts";' in server
