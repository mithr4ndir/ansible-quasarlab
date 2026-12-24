"""Every PVE daemon that loads a storage plugin is restarted after a plugin change.

Run from the repo root with the pinned runner:
    uv run --with pytest --with pyyaml --with "ansible-core==2.16.3" \
        pytest tests/test_pve_plugin_daemon_restarts.py -rs

On 2026-12-14 FreeNAS.pm was hot patched at 02:30Z. pvedaemon, pveproxy and
pvestatd were restarted at 02:59Z, but pvescheduler (up since 02:17Z) was not.
Scheduled vzdump runs in a pvescheduler fork, so the 12-14 and 12-15 10:00Z
backups ran the pre-patch plugin. NAS nginx logged
"GET /api/v1.0/system/version/ 404 14", and every truenas-iscsi guest failed
with "Could not find lu_name".
"""

from __future__ import annotations

from pathlib import Path

import yaml

REPO = Path(__file__).resolve().parents[1]
FREENAS_HANDLERS = REPO / "roles" / "pve" / "freenas_iscsi" / "handlers" / "main.yml"
SWAP_INSTALL = REPO / "roles" / "pve" / "truenas_plugin" / "tasks" / "install.yml"

PLUGIN_LOADERS = {"pvedaemon", "pvestatd", "pvescheduler", "pveproxy"}


def _restart_handler() -> dict:
    handlers = yaml.safe_load(FREENAS_HANDLERS.read_text())
    return next(h for h in handlers if h["name"] == "Restart PVE services")


def _restarted() -> list[str]:
    handler = _restart_handler()
    assert "ansible.builtin.systemd" in handler, "use the systemd module, not shell"
    assert handler["ansible.builtin.systemd"]["state"] == "restarted"
    return list(handler["loop"])


def test_freenas_handler_restarts_pvescheduler():
    """The daemon whose omission broke two nights of backups."""
    assert "pvescheduler" in _restarted()


def test_freenas_handler_restarts_every_plugin_loader():
    assert PLUGIN_LOADERS <= set(_restarted())


def test_freenas_handler_restarts_ha_lrm_before_crm():
    restarted = _restarted()
    assert "pve-ha-lrm" in restarted and "pve-ha-crm" in restarted
    assert restarted.index("pve-ha-lrm") < restarted.index("pve-ha-crm")
    # HA last, after the API and scheduler daemons are back.
    assert max(restarted.index(d) for d in PLUGIN_LOADERS) < restarted.index("pve-ha-lrm")


def test_swap_role_restarts_the_same_plugin_loaders():
    """Both plugin roles must agree on which daemons load a storage plugin."""
    tasks = yaml.safe_load(SWAP_INSTALL.read_text())
    loop = next(
        t["loop"] for t in tasks
        if isinstance(t.get("ansible.builtin.systemd"), dict)
        and t["ansible.builtin.systemd"].get("state") == "restarted"
        and "pvescheduler" in t.get("loop", [])
    )
    assert set(loop) == PLUGIN_LOADERS
