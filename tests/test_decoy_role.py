"""The decoy: firewall, settings, and no typed password in the log."""

from __future__ import annotations

import importlib.util
import json
import re
import runpy
import shutil
import subprocess
import sys
from pathlib import Path
from unittest import mock

import jinja2
import pytest
import yaml

REPO = Path(__file__).resolve().parent.parent
ROLE = REPO / "roles/decoy"

SETTINGS = {
    "decoy_user": "decoy",
    "decoy_install_dir": "/opt/decoy",
    "decoy_node_id": "test-node",
    "decoy_services": {"ftp": {"port": 21, "banner": "ready"}, "http": {"port": 80, "skin": "nasLogin"}},
    "decoy_admin_sources": ["192.0.2.1"],
    "decoy_monitoring_sources": ["192.0.2.2", "192.0.2.3"],
    "decoy_ignored_sources": ["192.0.2.4"],
}


def render(name: str, **changes) -> str:
    env = jinja2.Environment(trim_blocks=True, undefined=jinja2.StrictUndefined, keep_trailing_newline=True)
    env.filters["to_nice_json"] = lambda value: json.dumps(value, indent=4, sort_keys=True)
    text = (ROLE / "templates" / name).read_text(encoding="utf-8")
    return env.from_string(text).render({**SETTINGS, **changes})


def rules(text: str) -> list[str]:
    return [line.strip() for line in text.splitlines() if line.strip() and not line.strip().startswith("#")]


def load_log_module():
    spec = importlib.util.spec_from_file_location("decoy_log", ROLE / "files/decoy_log.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_passwords_are_hidden_and_the_rest_is_kept():
    event = {"src_host": "192.0.2.9", "logdata": {"USERNAME": "admin", "PASSWORD": "hunter2", "PATH": "/"}}
    result = load_log_module().hide_passwords(event)
    assert result == {"src_host": "192.0.2.9", "logdata": {"USERNAME": "admin", "PASSWORD": "(hidden)", "PATH": "/"}}
    assert event["logdata"]["PASSWORD"] == "hunter2"


@pytest.mark.parametrize("key", ["PASSWORD", "password", "Passwd", b"PASSWORD"])
def test_every_spelling_of_password_is_hidden(key):
    assert "hunter2" not in repr(load_log_module().hide_passwords({"logdata": {key: "hunter2"}}))


@pytest.mark.parametrize("event", [{}, {"logdata": "text"}, {"logdata": None}])
def test_events_without_details_pass_unchanged(event):
    assert load_log_module().hide_passwords(event) == event


def test_the_launcher_finds_the_log_filter_in_any_install_directory(tmp_path, monkeypatch):
    for name in ("decoy.tac", "decoy_log.py"):
        shutil.copy(ROLE / "files" / name, tmp_path)
    written = []
    logger = mock.Mock(log=lambda data, retry: written.append(data))
    config = mock.MagicMock()
    config.moduleEnabled.return_value = False
    fakes = {
        "twisted": mock.MagicMock(), "twisted.application": mock.MagicMock(),
        "opencanary": mock.MagicMock(), "opencanary.config": mock.Mock(config=config),
        "opencanary.logger": mock.Mock(getLogger=lambda _: logger), "opencanary.modules": mock.MagicMock(),
        "opencanary.modules.ftp": mock.MagicMock(), "opencanary.modules.http": mock.MagicMock(),
    }
    monkeypatch.setattr(sys, "path", list(sys.path))
    with mock.patch.dict(sys.modules, fakes):
        sys.modules.pop("decoy_log", None)
        runpy.run_path(str(tmp_path / "decoy.tac"))
        assert Path(sys.modules["decoy_log"].__file__).parent == tmp_path
    logger.log({"logdata": {"PASSWORD": "hunter2"}})
    assert written == [{"logdata": {"PASSWORD": "(hidden)"}}]


def test_settings_enable_only_the_chosen_services():
    settings = json.loads(render("opencanary.conf.j2"))
    assert sorted(k for k in settings if k.endswith(".enabled")) == ["ftp.enabled", "http.enabled"]
    assert (settings["ftp.port"], settings["http.skin"]) == (21, "nasLogin")
    assert settings["ip.ignorelist"] == ["192.0.2.4"]
    assert settings["device.node_id"] == "test-node"


def test_only_the_admin_reaches_ssh_and_everything_else_is_dropped():
    lines = rules(render("nftables.conf.j2"))
    assert "type filter hook input priority filter; policy drop;" in lines
    assert [line for line in lines if "dport 22" in line] == ["ip saddr { 192.0.2.1 } tcp dport 22 accept"]
    assert [line for line in lines if "dport 9100" in line] == ["ip saddr { 192.0.2.2, 192.0.2.3 } tcp dport 9100 accept"]
    assert "tcp dport { 21, 80 } accept" in lines


def test_the_ignored_scanner_is_dropped_before_the_probe_log():
    lines = rules(render("nftables.conf.j2"))
    probe = next(i for i, line in enumerate(lines) if "decoy-probe" in line)
    assert lines.index("ip saddr { 192.0.2.4 } drop") < probe
    # The alert rule in k8s-argocd looks for exactly this text.
    assert 'log prefix "decoy-probe "' in lines[probe]


def test_the_fake_services_cannot_open_connections():
    assert 'meta skuid "decoy" ct state new drop' in rules(render("nftables.conf.j2"))


@pytest.mark.parametrize("empty", [{}, {"decoy_monitoring_sources": [], "decoy_ignored_sources": []}])
def test_nft_accepts_the_rules(tmp_path, empty):
    if not shutil.which("nft") or not shutil.which("unshare"):
        pytest.skip("nft or unshare not available")
    if subprocess.run(["unshare", "-rn", "true"], capture_output=True).returncode:
        pytest.skip("no unprivileged network namespaces")
    path = tmp_path / "nftables.conf"
    # The account does not exist on the test machine.
    path.write_text(render("nftables.conf.j2", decoy_user="root", **empty), encoding="utf-8")
    result = subprocess.run(["unshare", "-rn", "nft", "-c", "-f", str(path)], capture_output=True, text=True)
    assert result.returncode == 0, result.stderr


def test_every_package_is_pinned_with_a_hash():
    text = (ROLE / "files/requirements.txt").read_text(encoding="utf-8").replace("\\\n", " ")
    packages = [line for line in text.splitlines() if line and not line.lstrip().startswith("#")]
    assert len(packages) > 20
    assert all(re.match(r"[a-z0-9-]+==\S+ .*--hash=sha256:[0-9a-f]{64}", line) for line in packages)


def test_no_value_that_identifies_the_decoy_is_public():
    assert (REPO / "group_vars/decoy/vault.yml").read_text(encoding="utf-8").startswith("$ANSIBLE_VAULT;")
    values = yaml.safe_load((REPO / "group_vars/decoy/vars.yml").read_text(encoding="utf-8"))
    public = {key: value for key, value in values.items() if key.startswith("decoy_")}
    assert values.keys() - public.keys() == {"node_exporter_systemd_enabled", "node_exporter_systemd_units"}
    assert public and all(value == "{{ vault_" + key + " }}" for key, value in public.items())
    defaults = yaml.safe_load((ROLE / "defaults/main.yml").read_text(encoding="utf-8"))
    assert all(not defaults[key] for key in public)
