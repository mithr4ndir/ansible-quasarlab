"""NPM access logs and CrowdSec metrics reach Loki and Prometheus, secrets do not.

Run from the repo root with the pinned runner:
    uv run --with pytest --with pyyaml --with jinja2 --with "ansible-core==2.16.3" \
        pytest -rs tests/test_npm_traffic_pipeline.py

The Vector tests render roles/monitoring/vector/templates/vector.yaml.j2 with
the real host_vars/npm values and run `vector test`, so the VRL is compiled by
the engine that ships the logs. `vector validate` accepted a version of this
config that did not compile. They skip when vector is not on PATH.

The log lines were captured on 2026-12-12 from NPM (the image production runs),
with client addresses replaced by documentation ones.
"""

from __future__ import annotations

import json
import re
import shutil
import subprocess
import sys
from pathlib import Path

import jinja2
import pytest
import yaml

REPO = Path(__file__).resolve().parent.parent
VECTOR = REPO / "roles" / "monitoring" / "vector"
CROWDSEC = REPO / "roles" / "crowdsec"
NPM_LOG = REPO / "roles" / "npm_access_log"
BOUNCER_FIXTURE = REPO / "tests" / "fixtures" / "crowdsec-firewall-bouncer-0.0.38.yaml"
SECRET = "dummy-not-a-real-token"

JSON_LINE = (
    '{"time":"1797127157.484","site":"jelly.herro.me","requested_host":"jelly.herro.me",'
    '"client":"203.0.113.7","method":"GET","scheme":"https","protocol":"HTTP/2.0",'
    '"path":"/Items/1","status":502,"bytes":5765,"request_bytes":106,"request_time":0.157,'
    '"upstream":"192.0.2.1:8096, 192.0.2.2:8096","upstream_status":"502, 502",'
    '"upstream_header_time":"0.010, 0.140","user_agent":"we\\"ird\\\\agent"}'
)
FALLBACK_LINE = (
    '[13/Dec/2026:01:54:14 +0000] 404 - GET http 198.51.100.1 '
    f'"/manager?token={SECRET}" [Client 192.168.1.20] [Length 150] [Gzip -] "masscan-fp/1.0" "-"'
)
FALLBACK_GARBAGE = (
    '[13/Dec/2026:01:54:15 +0000] 400 - - http localhost-nginx-proxy-manager "-" '
    '[Client 203.0.113.7] [Length 154] [Gzip -] "-" "-"'
)
ERROR_LINE = (
    '2026/12/13 01:45:25 [warn] 183#183: *6237 an upstream response is buffered to a temporary '
    'file /var/cache/nginx/proxy_temp/7/23/0000002237 while reading upstream, client: 203.0.113.7, '
    f'server: graphy.herro.me, request: "POST /api/ds/query?k={SECRET} HTTP/1.1", '
    f'upstream: "http://192.0.2.1:80/api/ds/query?k={SECRET}", host: "graphy.herro.me", '
    f'referrer: "https://graphy.herro.me/d/x?k={SECRET}"'
)


def render(groups: list[str], **overrides) -> str:
    defaults = yaml.safe_load((VECTOR / "defaults" / "main.yml").read_text())
    env = jinja2.Environment(trim_blocks=True, undefined=jinja2.StrictUndefined)
    env.filters["to_json"] = json.dumps
    template = env.from_string((VECTOR / "templates" / "vector.yaml.j2").read_text())
    return template.render(
        inventory_hostname="npm", group_names=groups, **{**defaults, **overrides})


def npm_vars() -> dict:
    host_vars = yaml.safe_load((REPO / "host_vars" / "npm" / "vars.yml").read_text())
    return {k: v for k, v in host_vars.items() if k.startswith("vector_")}


def log_case(name: str, transform: str, message: str, *checks: str) -> dict:
    return {
        "name": name,
        "inputs": [{"insert_at": transform, "type": "log", "log_fields": {"message": message}}],
        "outputs": [{
            "extract_from": transform,
            "conditions": [{"type": "vrl", "source": check} for check in checks],
        }],
    }


NO_SECRET = f'!contains(encode_json(.), "{SECRET}")'

CASES = [
    log_case(
        "json line", "npm_access", JSON_LINE,
        '.site == "jelly.herro.me" && .status == 502 && .status_class == "5xx"',
        '.path == "/Items/1" && .client == "203.0.113.7" && .client_net == "internet"',
        # Two upstreams tried: the last one is the answer the client got.
        ".ttfb == 0.140 && .request_time == 0.157 && .bytes == 5765",
        '.app == "npm" && .log_type == "access" && .host == "npm" && .job == "varlogs"',
        "!exists(.message) && !exists(.parse_error) && is_timestamp(.timestamp)",
    ),
    log_case(
        "json line answered by nginx itself has no ttfb", "npm_access",
        JSON_LINE.replace('"0.010, 0.140"', '""'),
        '!exists(.ttfb) && .site == "jelly.herro.me"',
    ),
    log_case(
        "fallback line loses its query string", "npm_access", FALLBACK_LINE,
        '.site == "unmatched" && .path == "/manager" && .status == 404 && .bytes == 150',
        '.requested_host == "198.51.100.1" && .client_net == "internal"',
        '.user_agent == "masscan-fp/1.0"',
        NO_SECRET,
    ),
    log_case(
        "fallback line without a request", "npm_access", FALLBACK_GARBAGE,
        '.status_class == "4xx" && .method == "-" && !exists(.parse_error)',
    ),
    log_case(
        "line that does not parse is marked, not shipped", "npm_access",
        f"GET /x?token={SECRET}",
        ".parse_error == true && !exists(.message)",
        NO_SECRET,
    ),
    log_case(
        "error line loses every query string", "npm_error", ERROR_LINE,
        '.site == "graphy.herro.me" && .level == "warn" && .client == "203.0.113.7"',
        '.log_type == "error" && contains(string!(.message), "/api/ds/query?redacted HTTP/1.1")',
        NO_SECRET,
    ),
] + [
    {
        "name": f"metric {name} {'kept' if kept else 'dropped'}",
        "inputs": [{
            "insert_at": "crowdsec_metrics_filter", "type": "metric",
            "metric": {"name": name, "kind": "absolute", "gauge": {"value": 1}},
        }],
        **({"outputs": [{"extract_from": "crowdsec_metrics_filter",
                         "conditions": [{"type": "vrl", "source": f'.name == "{name}"'}]}]}
           if kept else {"no_outputs_from": ["crowdsec_metrics_filter"]}),
    }
    for name, kept in {
        "cs_active_decisions": True,
        "fw_bouncer_dropped_packets": True,
        "go_goroutines": False,
        "cs_bucket_pour_seconds": False,
    }.items()
]


@pytest.mark.skipif(shutil.which("vector") is None, reason="vector binary not on PATH")
def test_vrl_on_captured_lines(tmp_path):
    config = yaml.safe_load(render([], **npm_vars()))
    config["tests"] = CASES
    config["data_dir"] = str(tmp_path)
    path = tmp_path / "npm.yaml"
    path.write_text(yaml.safe_dump(config, sort_keys=False))
    proc = subprocess.run(
        ["vector", "test", str(path)], capture_output=True, text=True, timeout=120, check=False)
    out = proc.stdout + proc.stderr
    assert proc.returncode == 0, out
    assert out.count("... passed") == len(CASES), out


def test_npm_pipeline_is_wired_to_the_sinks():
    config = yaml.safe_load(render([], **npm_vars()))
    npm_sink, host_sink = config["sinks"]["loki_npm"], config["sinks"]["loki"]
    assert npm_sink["inputs"] == ["npm_access", "npm_error"]
    assert host_sink["inputs"] == ["remap"], "npm events would be shipped twice"
    # Same destination and labels as every other host, plus the site.
    assert npm_sink["endpoint"] == host_sink["endpoint"]
    assert npm_sink["labels"] == {**host_sink["labels"], "site": "{{ site }}"}
    assert config["sinks"]["crowdsec_exporter"]["address"] == "0.0.0.0:9598"
    include = config["sources"]["npm_access_log"]["include"]
    # CrowdSec's text logs must not come in too, or every request counts twice.
    assert include == ["/opt/npm/data/logs/json/access.log",
                       "/opt/npm/data/logs/fallback_access.log"]


@pytest.mark.parametrize("groups", [[], ["proxmox"], ["security"]])
def test_other_hosts_get_none_of_it(groups):
    config = yaml.safe_load(render(groups))
    names = set(config["sources"]) | set(config["transforms"]) | set(config["sinks"])
    assert [n for n in names if "npm" in n or "crowdsec" in n] == []


def test_json_log_never_holds_a_query_string_or_referrer():
    text = (NPM_LOG / "templates" / "http_top.conf.j2").read_text()
    # The format only. Maps after it may read a header without logging it.
    log_format = text[text.index("log_format"):].split("'}';")[0]
    assert '"user_agent"' in log_format
    used = set(re.findall(r"\$(\w+)", log_format))
    leaky = {"request", "request_uri", "args", "query_string", "http_referer",
             "http_cookie", "http_authorization"}
    assert used & leaky == set()
    assert "ql_path" in used


def test_crowdsec_metrics_port_is_loopback_only():
    """The port also serves Go pprof, which can dump process memory."""
    defaults = yaml.safe_load((CROWDSEC / "defaults" / "main.yml").read_text())
    text = (CROWDSEC / "templates" / "docker-compose.yml.j2").read_text()
    ports = yaml.safe_load(jinja2.Template(text).render(**defaults))["services"]["crowdsec"]["ports"]
    assert "127.0.0.1:6060:6060" in ports
    assert all(p.startswith("127.0.0.1:") for p in ports)


def test_bouncer_metrics_edit_changes_only_that_setting(tmp_path):
    tasks = yaml.safe_load((CROWDSEC / "tasks" / "main.yml").read_text())
    task = next(t for t in tasks if t["name"] == "Turn on the bouncer's own metrics")
    args = dict(task["ansible.builtin.lineinfile"])
    # -t wipes the running bouncer's rules, -T only parses the file.
    assert args.pop("validate").split()[-1] == "-T"
    conf = tmp_path / "bouncer.yaml"
    shutil.copy(BOUNCER_FIXTURE, conf)
    args["path"] = str(conf)
    changed = []
    for _ in range(2):
        proc = subprocess.run(
            [sys.executable, "-m", "ansible.modules.lineinfile"],
            input=json.dumps({"ANSIBLE_MODULE_ARGS": args}),
            capture_output=True, text=True, timeout=60, check=False)
        assert proc.returncode == 0, proc.stdout + proc.stderr
        changed.append(json.loads(proc.stdout)["changed"])
    assert changed == [True, False]
    expected = yaml.safe_load(BOUNCER_FIXTURE.read_text())
    assert expected["prometheus"]["enabled"] is False, "fixture no longer has the default"
    expected["prometheus"]["enabled"] = True
    assert yaml.safe_load(conf.read_text()) == expected


def test_rejected_nginx_config_is_removed_again():
    tasks = yaml.safe_load((NPM_LOG / "tasks" / "main.yml").read_text())
    names = [t["name"] for t in tasks]
    block = next(t for t in tasks if "block" in t)
    assert names.index("Create the JSON access log directory") < names.index(block["name"])
    written = block["block"][0]["loop"]
    removed = next(t for t in block["rescue"] if "ansible.builtin.file" in t)
    assert sorted(removed["loop"]) == sorted(written)
    assert "ansible.builtin.fail" in block["rescue"][-1]
