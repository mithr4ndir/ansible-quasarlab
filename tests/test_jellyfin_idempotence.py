"""The hourly run must leave a healthy Jellyfin host alone.

Jellyfin rewrites encoding.xml at startup. When 12.4 added an option that the
template lacked, every run removed it, restarted Jellyfin, and Jellyfin added
it back. The fixture is the file exactly as Jellyfin 12.4 writes it.

Run with the pinned runner:
    uv run --python 3.12 --with pytest==8.4.2 --with ansible-core==2.16.3 \
        pytest tests/test_jellyfin_idempotence.py -rs
"""

from __future__ import annotations

from pathlib import Path

import jinja2
import yaml

REPO = Path(__file__).resolve().parents[1]
ROLE = REPO / "roles" / "jellyfin"
WRITTEN_BY_JELLYFIN = REPO / "tests" / "fixtures" / "jellyfin" / "encoding.xml"


class VarsLoader(yaml.SafeLoader):
    """Read host_vars without decrypting; encoding.xml uses no vaulted value."""


VarsLoader.add_constructor("!vault", lambda loader, node: None)


def test_encoding_template_matches_what_jellyfin_writes():
    defaults = yaml.safe_load((ROLE / "defaults/main.yml").read_text())
    host_vars = yaml.load((REPO / "host_vars/jellyfin/vars.yml").read_text(), Loader=VarsLoader)
    env = jinja2.Environment(undefined=jinja2.StrictUndefined, keep_trailing_newline=True)
    template = env.from_string((ROLE / "templates/encoding.xml.j2").read_text())

    rendered = template.render({**defaults, **host_vars})

    assert rendered.splitlines() == WRITTEN_BY_JELLYFIN.read_text().splitlines()
    assert rendered.encode() == WRITTEN_BY_JELLYFIN.read_bytes()


def test_role_leaves_system_logs_to_logrotate():
    """A size-gated cleanup here deleted ordinary weeks of syslog."""
    sources = [*ROLE.glob("tasks/*.yml"), *ROLE.glob("defaults/*.yml")]
    assert sources
    for path in sources:
        assert "/var/log" not in yaml.safe_dump(yaml.safe_load(path.read_text())), path
