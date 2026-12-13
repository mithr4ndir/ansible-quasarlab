"""postgres_exporter must be able to log in without a password.

pg_hba.conf is evaluated top to bottom and the first match wins. If the generic
"local all all scram-sha-256" line comes before the exporter's peer line, the
exporter is asked for a password it does not have and every metric disappears.
"""

from __future__ import annotations

from pathlib import Path

import yaml
from jinja2 import Environment

ROLE = Path(__file__).resolve().parents[1] / "roles" / "postgresql"


def _defaults() -> dict:
    return yaml.safe_load((ROLE / "defaults" / "main.yml").read_text())


def _first_local_match(user: str, database: str) -> dict:
    for entry in _defaults()["postgresql_hba_entries"]:
        if entry["type"] == "local" and entry["user"] in (user, "all") and entry["database"] in (database, "all"):
            return entry
    raise AssertionError(f"no local rule matches {user} on {database}")


def test_exporter_uses_peer_auth_on_the_postgres_database():
    assert _first_local_match("prometheus", "postgres")["method"] == "peer"


def test_peer_rule_does_not_reach_other_databases():
    assert _first_local_match("prometheus", "grafana")["method"] != "peer"


def test_dsn_has_no_password_and_matches_the_role():
    text = Environment().from_string((ROLE / "templates" / "postgres_exporter.default.j2").read_text()).render(
        postgresql_exporter_port=_defaults()["postgresql_exporter_port"]
    )
    dsn = next(line for line in text.splitlines() if line.startswith("DATA_SOURCE_NAME="))
    assert "user=prometheus" in dsn
    assert "host=/var/run/postgresql" in dsn
    assert "password" not in dsn
    assert "--web.listen-address=:9187" in text


def test_role_is_created_before_the_exporter_starts():
    names = [t["name"] for t in yaml.safe_load((ROLE / "tasks" / "exporter.yml").read_text())]
    start = names.index("Ensure postgres_exporter is started and enabled")
    for needed in (
        "Create the exporter database role",
        "Let the exporter role read server statistics",
        "Let the exporter role connect to the postgres database",
        "Configure postgres_exporter",
    ):
        assert names.index(needed) < start
