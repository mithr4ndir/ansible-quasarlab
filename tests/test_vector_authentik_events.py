"""Only a few fields of authentik's login events reach Loki, and nothing else.

Its log holds one-time login and invite links, which everybody who can query
Loki could use. Runs Vector's own unit tests against the rendered config, and is
skipped when the vector binary is not on PATH, like test_vector_noise_filter.py.
"""

from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path

import jinja2
import pytest
import yaml

REPO = Path(__file__).resolve().parent.parent
ROLE = REPO / "roles" / "monitoring" / "vector"
HOST_VARS = yaml.safe_load((REPO / "host_vars/authentik/vars.yml").read_text())
CONTAINER = "authentik-server"
needs_vector = pytest.mark.skipif(shutil.which("vector") is None, reason="vector binary not on PATH")

EVENT = {
    "action": "login_failed", "logger": "authentik.events.models", "event": "Created Event",
    "client_ip": "203.0.113.9", "user": {"username": "SECRET-user"},
    "context": {"geo": {"country": "US", "city": "SECRET-city"}, "asn": {"as_org": "Example ISP"},
                "username": "SECRET-typed-password", "http_request": {"args": {"itoken": "SECRET-invite"}}},
}
STAY = {
    "breakglass link": {"event": "/recovery/use-token/SECRET/", "logger": "authentik.asgi"},
    "invite used": {**EVENT, "action": "invitation_used"},
    "same words from another logger": {**EVENT, "logger": "authentik.asgi"},
}


def render(**extra) -> str:
    defaults = yaml.safe_load((ROLE / "defaults/main.yml").read_text())
    env = jinja2.Environment(trim_blocks=True, undefined=jinja2.StrictUndefined)
    text = (ROLE / "templates/vector.yaml.j2").read_text()
    return env.from_string(text).render(
        **{**defaults, "inventory_hostname": "authentik", "group_names": ["linux"], **extra})


def line(event, container=CONTAINER, into=("noise_filter", "authentik_events")):
    message = event if isinstance(event, str) else json.dumps(event)
    fields = {"message": message, "CONTAINER_NAME": container, "_SYSTEMD_UNIT": "docker.service"}
    return [{"insert_at": i, "type": "log", "log_fields": fields} for i in into]


def test_the_host_turns_it_on_and_others_do_not():
    assert HOST_VARS["vector_authentik_container"] == CONTAINER
    assert "authentik_events" in yaml.safe_load(render(**HOST_VARS))["sinks"]["loki"]["inputs"]
    assert "authentik_events" not in render()


@needs_vector
def test_vector_ships_the_named_fields_only(tmp_path):
    config = yaml.safe_load(render(**HOST_VARS))
    fields = ["timestamp", "action", "client", "country", "network", "job", "host", "log_type", "app"]
    good = f"""
      assert_eq!(keys(.), {json.dumps(sorted(fields))})
      assert_eq!(.client, "203.0.113.9")
      assert_eq!(.country, "US")
      assert_eq!(.app, "authentik-events")
      assert!(!contains(encode_json(.), "SECRET"))
    """
    both = ["noise_filter", "authentik_events"]
    config["tests"] = [
        {"name": "failed login", "inputs": line(EVENT), "no_outputs_from": ["noise_filter"],
         "outputs": [{"extract_from": "authentik_events", "conditions": [{"type": "vrl", "source": good}]}]},
        {"name": "no location", "inputs": line({**EVENT, "context": {}}, into=["authentik_events"]),
         "outputs": [{"extract_from": "authentik_events",
                      "conditions": [{"type": "vrl", "source": '.country == "unknown" && .client == "203.0.113.9"'}]}]},
        *[{"name": n, "inputs": line(e), "no_outputs_from": both} for n, e in STAY.items()],
        {"name": "not json", "inputs": line("SECRET"), "no_outputs_from": both},
        {"name": "other container", "inputs": line(EVENT, "other"), "no_outputs_from": ["authentik_events"],
         "outputs": [{"extract_from": "noise_filter", "conditions": [{"type": "vrl", "source": "true"}]}]},
    ]
    path = tmp_path / "v.yaml"
    path.write_text(yaml.safe_dump(config, sort_keys=False))
    done = subprocess.run(["vector", "test", str(path)], capture_output=True, text=True, timeout=120, check=False)
    assert done.returncode == 0, done.stdout + done.stderr


@needs_vector
def test_whole_config_builds(tmp_path):
    path = tmp_path / "v.yaml"
    path.write_text(render(**HOST_VARS).replace("data_dir: /var/lib/vector", f"data_dir: {tmp_path}", 1))
    done = subprocess.run(["vector", "validate", "--skip-healthchecks", str(path)],
                          capture_output=True, text=True, timeout=120, check=False)
    assert done.returncode == 0, done.stdout + done.stderr
