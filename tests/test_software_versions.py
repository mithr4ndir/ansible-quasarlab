"""lab_software_version: the parsers, the probes, the output, the role wiring.

Fixtures under tests/fixtures/software_versions are real command output
captured read-only from the lab on 2026-12-13 (pve, pbs1, truenas, npm,
authentik, wazuh, postgresql, nginx1, k8cluster1, jellyfin, command-center1)
and one real pfSense /api/v2/system/version response. Every expected version
below was read off those hosts by hand, not from the parser.

The dashboard (Operations / Software inventory) is built against the exact
metric and label names, so those are pinned here too.
"""

from __future__ import annotations

import importlib.util
import os
import re
import shutil
import stat
import subprocess
import sys
from pathlib import Path

import pytest
import yaml
from jinja2 import Environment, FileSystemLoader, StrictUndefined

REPO = Path(__file__).resolve().parents[1]
ROLE = REPO / "roles" / "monitoring" / "node_exporter"
SCRIPT = ROLE / "files" / "lab-software-versions.py"
WRAPPER = ROLE / "files" / "lab-software-versions-pfsense.sh"
FIX = REPO / "tests" / "fixtures" / "software_versions"


def _load():
    spec = importlib.util.spec_from_file_location("lab_software_versions", SCRIPT)
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


sv = _load()


def fx(name: str) -> str:
    return (FIX / name).read_text()


def dpkg(host: str) -> dict[str, str]:
    return sv.parse_dpkg(fx(f"{host}-dpkg.tsv"))


# ---------------------------------------------------------------------------
# dpkg
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("1:2.2.8-1build2", "2.2.8"),
        ("5:29.10.2-1~ubuntu.24.04~noble", "29.10.2"),
        ("2.8.30-0ubuntu0.24.04.2", "2.8.30"),
        ("1.34.13-1.1", "1.34.13"),
        ("9.2.0+dfsg-0ubuntu5", "9.2.0"),
        ("8.4.21", "8.4.21"),
        ("12.4+ubu2404", "12.4+ubu2404"),
    ],
)
def test_upstream_version(raw, expected):
    assert sv.upstream_version(raw) == expected


def test_removed_package_with_config_files_is_not_installed():
    # wazuh runs the manager; the agent was removed and left its config, which
    # dpkg still lists with a version. Reporting it would claim an agent.
    text = fx("wazuh-dpkg.tsv")
    assert "wazuh-agent\t4.14.4-1\tconfig-files" in text
    packages = sv.parse_dpkg(text)
    assert "wazuh-agent" not in packages
    software = {s.software: s.version for s in sv.dpkg_series(packages)}
    assert software == {
        "wazuh-manager": "4.14.11",
        "wazuh-indexer": "4.14.11",
        "wazuh-dashboard": "4.14.11",
        "vector": "0.56.0",
    }


# These fixtures were captured on the morning of 2026-12-13, when every host
# ran vector 0.56.0. The first version of the collector missed vector
# entirely, which is the gap the second version closes.
@pytest.mark.parametrize(
    ("host", "expected"),
    [
        ("pve", {"proxmox-ve": "8.4.0", "wazuh-agent": "4.14.11", "vector": "0.56.0", "freenas-proxmox": "2.4.0"}),
        ("pbs1", {"wazuh-agent": "4.14.11", "vector": "0.56.0"}),
        ("nginx1", {"haproxy": "2.8.30", "keepalived": "2.2.8", "wazuh-agent": "4.14.11", "vector": "0.56.0"}),
        (
            "k8cluster1",
            {
                "kubeadm": "1.34.13",
                "kubelet": "1.34.13",
                "kubectl": "1.34.13",
                "containerd": "2.2.1",
                "wazuh-agent": "4.14.11",
                "vector": "0.56.0",
            },
        ),
        ("jellyfin", {"jellyfin-server": "12.4+ubu2404", "containerd": "2.4.3", "wazuh-agent": "4.14.11", "vector": "0.56.0"}),
        ("postgresql", {"wazuh-agent": "4.14.11", "vector": "0.56.0"}),
    ],
)
def test_dpkg_series_per_host(host, expected):
    assert {s.software: s.version for s in sv.dpkg_series(dpkg(host))} == expected


def test_containerd_io_counts_as_containerd():
    # Docker's own repo ships containerd.io (jellyfin), Ubuntu ships containerd
    # (k8cluster1). Both are the same software on the dashboard.
    assert "containerd.io" in dpkg("jellyfin")
    assert "containerd" in dpkg("k8cluster1")


def test_postgresql_package_fallback_picks_newest_major():
    assert sv.postgresql_package_version(dpkg("postgresql")) == "16.16"
    assert sv.postgresql_package_version({"postgresql-15": "15.9-1", "postgresql-16": "16.4-1"}) == "16.4"
    assert sv.postgresql_package_version({"postgresql-common": "262"}) is None
    assert sv.postgresql_package_version(dpkg("nginx1")) is None


# --- vector, loki, alertmanager and apt holds (four-field dpkg output) -------
# *-dpkg-want.tsv: `dpkg-query -W -f DPKG_FORMAT` captured on the evening of
# 2026-12-13, after vector was repinned to 0.61.0-1 (#297).


def want(host: str) -> str:
    return fx(f"{host}-dpkg-want.tsv")


def test_collector_asks_dpkg_for_the_hold_state():
    assert sv.DPKG_FORMAT == "${Package}\t${Version}\t${db:Status-Status}\t${db:Status-Want}\n"


@pytest.mark.parametrize("host", ["pve", "k8cluster1", "nginx1"])
def test_vector_is_reported_on_every_captured_host(host):
    software = {s.software: s.version for s in sv.dpkg_series(sv.parse_dpkg(want(host)))}
    assert software["vector"] == "0.61.0"


def test_old_three_field_output_still_parses():
    assert sv.parse_dpkg(fx("nginx1-dpkg.tsv"))["vector"] == "0.56.0-1"
    assert sv.parse_dpkg_held(fx("nginx1-dpkg.tsv")) == set()


@pytest.mark.parametrize(
    ("host", "held"),
    [
        ("pve", {"freenas-proxmox"}),
        ("k8cluster1", {"kubeadm", "kubectl", "kubelet"}),
        ("nginx1", set()),
    ],
)
def test_held_packages_match_apt_mark_showhold(host, held):
    # `apt-mark showhold` on each host printed exactly these that evening.
    assert sv.parse_dpkg_held(want(host)) == held


def test_held_metric_per_host():
    k8s = want("k8cluster1")
    assert sv.dpkg_held(sv.parse_dpkg(k8s), sv.parse_dpkg_held(k8s)) == {
        "kubeadm": 1,
        "kubelet": 1,
        "kubectl": 1,
        "containerd": 0,
        "wazuh-agent": 0,
        "vector": 0,
    }
    pve = want("pve")
    held = sv.dpkg_held(sv.parse_dpkg(pve), sv.parse_dpkg_held(pve))
    assert held["freenas-proxmox"] == 1
    # vector is pinned by an apt preference (roles/monitoring/vector), not held.
    assert held["vector"] == 0


def test_a_held_but_removed_package_is_neither_installed_nor_held():
    text = "vector\t0.61.0-1\tconfig-files\thold\nkubelet\t1.35.12-1.1\tinstalled\thold\n"
    packages = sv.parse_dpkg(text)
    assert packages == {"kubelet": "1.35.12-1.1"}
    assert sv.dpkg_held(packages, sv.parse_dpkg_held(text)) == {"kubelet": 1}


@pytest.mark.parametrize(
    ("package", "software"),
    [("loki", "loki"), ("prometheus-alertmanager", "alertmanager"), ("alertmanager", "alertmanager")],
)
def test_loki_and_alertmanager_host_packages(package, software):
    # Neither runs as a host package in this lab today (both are in the
    # cluster); a host that installs one reports it without a code change.
    text = f"{package}\t1.2.3-1\tinstalled\tinstall\n"
    assert sv.dpkg_series(sv.parse_dpkg(text)) == [sv.Series(software, "1.2.3")]


def test_held_series_render():
    text = sv.render([sv.Series("kubelet", "1.35.12")], 1, held={"kubelet": 1, "vector": 0, "Bad": 1, "x": 2})
    _assert_valid_exposition(text)
    samples = [line for line in text.splitlines() if line.startswith("lab_software_held")]
    assert samples == ['lab_software_held{software="kubelet"} 1', 'lab_software_held{software="vector"} 0']
    assert f"# HELP {sv.HELD_METRIC} {sv.HELP[sv.HELD_METRIC]}" in text


def test_no_held_family_without_dpkg():
    assert "lab_software_held" not in sv.render([sv.Series("truenas", "24.10.2.4")], 1, held={})


def test_main_writes_the_held_series(monkeypatch, tmp_path):
    k8s = want("k8cluster1")
    monkeypatch.setattr(sv, "run", lambda argv, merge_stderr=False: k8s if argv[0] == "dpkg-query" else None)
    monkeypatch.setattr(sv.shutil, "which", lambda name: None)
    monkeypatch.setattr(sv, "read_file", lambda path: None)
    out = tmp_path / "v.prom"
    assert sv.main(["--output", str(out)]) == 0
    text = out.read_text()
    assert 'lab_software_version{software="vector",version="0.61.0"} 1' in text
    assert 'lab_software_held{software="kubelet"} 1' in text
    assert 'lab_software_held{software="vector"} 0' in text


def test_held_does_not_touch_the_version_label_set():
    # The dashboard is built on lab_software_version{software, version[, image]}.
    text = sv.render([sv.Series("vector", "0.61.0")], 1, held={"vector": 0})
    assert 'lab_software_version{software="vector",version="0.61.0"} 1' in text


# ---------------------------------------------------------------------------
# Single-command parsers
# ---------------------------------------------------------------------------


def test_pveversion():
    assert sv.parse_pveversion(fx("pve-pveversion.txt")) == ("8.4.21", "6.8.12-43-pve")
    assert sv.parse_pveversion("garbage") == (None, None)


def test_pbs_reports_the_running_version_not_the_package():
    assert sv.parse_pbs_version(fx("pbs1-proxmox-backup-manager-version.txt")) == "3.4.9"
    # Upgraded but not restarted: the running daemon is what matters.
    assert sv.parse_pbs_version("proxmox-backup-server 3.4.10-1 running version: 3.4.9") == "3.4.9"
    assert sv.parse_pbs_version("proxmox-backup-server 3.4.10-1") == "3.4.10"
    assert sv.parse_pbs_version("") is None


def test_truenas():
    midclt = fx("truenas-midclt-system-version.txt")
    etc = fx("truenas-etc-version.txt")
    assert midclt.strip() == "TrueNAS-SCALE-24.10.2.4"
    assert sv.parse_truenas_version(midclt, etc) == "24.10.2.4"
    assert sv.parse_truenas_version(None, etc) == "24.10.2.4"
    assert sv.parse_truenas_version('"TrueNAS-SCALE-25.04.2.1"', None) == "25.04.2.1"
    assert sv.parse_truenas_version("TrueNAS-25.10.0-RC.1", None) == "25.10.0-RC.1"
    assert sv.parse_truenas_version(None, None) is None
    assert sv.parse_truenas_version("not a version", "") is None


def test_docker_reports_the_server_version():
    assert sv.parse_docker_version(fx("npm-docker-version.json")) == "29.1.3"
    assert sv.parse_docker_version('{"Client":{"Version":"29.1.3"},"Server":null}') == "29.1.3"
    assert sv.parse_docker_version('{"Client":{"Version":"1"},"Server":{"Version":"2"}}') == "2"
    assert sv.parse_docker_version("Cannot connect to the Docker daemon") is None


def test_leading_version():
    assert sv.parse_leading_version(fx("npm-docker-compose-version.txt")) == "2.40.3"
    assert sv.parse_leading_version("v2.29.7\n") == "2.29.7"
    assert sv.parse_leading_version("5.8.1") == "5.8.1"
    assert sv.parse_leading_version("no") is None


def test_node_exporter_version():
    assert sv.parse_node_exporter_version(fx("node-exporter-version.txt")) == "1.12.1"


def test_postgres_server_version():
    assert sv.parse_postgres_server_version(fx("postgresql-server-version.txt")) == "16.16"
    assert sv.parse_postgres_server_version("17.2") == "17.2"
    assert sv.parse_postgres_server_version("psql: error") is None


def test_ansible_core_version():
    assert sv.parse_ansible_core_version(fx("command-center1-ansible-version.txt")) == "2.16.3"
    assert sv.parse_ansible_core_version("ansible 2.9.6") is None


# ---------------------------------------------------------------------------
# Container images
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("ref", "expected"),
    [
        ("docker.io/library/postgres:16-alpine", ("postgres", "16-alpine", "")),
        ("postgres@sha256:" + "a" * 64, ("postgres", "", "sha256:" + "a" * 64)),
        ("crowdsecurity/crowdsec:v1.7.6@sha256:" + "b" * 64, ("crowdsecurity/crowdsec", "v1.7.6", "sha256:" + "b" * 64)),
        ("ghcr.io/goauthentik/server:2025.10", ("ghcr.io/goauthentik/server", "2025.10", "")),
        # A registry port is not a tag.
        ("registry.local:5000/team/app", ("registry.local:5000/team/app", "", "")),
        ("registry.local:5000/team/app:1.2", ("registry.local:5000/team/app", "1.2", "")),
        ("busybox", ("busybox", "", "")),
    ],
)
def test_split_image_reference(ref, expected):
    assert sv.split_image_reference(ref) == expected


def test_npm_images_keep_the_tag_the_container_asked_for():
    # Both npm images read 'latest' in RepoTags, because a later pull moved the
    # tag. The containers were started from pinned tags, and that is the truth.
    images = fx("npm-docker-images.txt")
    assert '["crowdsecurity/crowdsec:latest"]' in images
    series = sv.parse_containers(fx("npm-docker-containers.txt"), images)
    assert series == [
        sv.Series(
            "crowdsecurity/crowdsec",
            "v1.7.6",
            "crowdsecurity/crowdsec:v1.7.6@sha256:63b595fef92de1778573b375897a45dd226637ee9a3d3db9f57ac7355c369493",
        ),
        sv.Series(
            "jc21/nginx-proxy-manager",
            "2.12.3",
            "jc21/nginx-proxy-manager:2.12.3@sha256:02c15b64d464491d09e6d04959f26689d31aec1e02236a1675c1b85d6942c103",
        ),
    ]


def test_authentik_digest_comes_from_repo_digests_and_shared_image_is_one_series():
    # authentik-server and authentik-worker run the same image: one series.
    containers = fx("authentik-docker-containers.txt")
    assert containers.count("ghcr.io/goauthentik/server:2025.10") == 2
    series = sv.parse_containers(containers, fx("authentik-docker-images.txt"))
    assert series == [
        sv.Series(
            "ghcr.io/goauthentik/server",
            "2025.10",
            "ghcr.io/goauthentik/server:2025.10@sha256:4b4f9ae106dbda902b836aa7a79d2f456b8302f090b862f7ad1bf268402730b2",
        ),
        sv.Series(
            "postgres",
            "16-alpine",
            "postgres:16-alpine@sha256:20edbde7749f822887a1a022ad526fde0a47d6b2be9a8364433605cf65099416",
        ),
        sv.Series(
            "redis",
            "alpine",
            "redis:alpine@sha256:81b6f81d6a6c5b9019231a2e8eb10085e3a139a34f833dcc965a8a959b040b72",
        ),
    ]


def test_locally_built_image_without_digest_or_tag():
    series = sv.parse_containers("c1 sha256:abc myapp\n", "sha256:abc [] []\n")
    assert series == [sv.Series("myapp", "latest", "myapp:latest")]


def test_container_parser_skips_malformed_lines():
    assert sv.parse_containers("only two\n\n", "garbage") == []


# ---------------------------------------------------------------------------
# pfSense
# ---------------------------------------------------------------------------


def test_pfsense_fixture():
    assert sv.parse_pfsense_version(fx("pfsense-system-version.json")) == "2.8.1-RELEASE"


@pytest.mark.parametrize(
    ("body", "expected"),
    [
        ('{"code":200,"data":{"version":"2.8.1-RELEASE","patch":"1"}}', "2.8.1-RELEASE-p1"),
        ('{"code":200,"data":{"version":"2.8.1-RELEASE","patch":"0"}}', "2.8.1-RELEASE"),
        ('{"code":401,"status":"unauthorized","data":[]}', None),
        ('{"code":200,"data":[]}', None),
        ("", None),
        ("<html>502</html>", None),
        ("[1,2]", None),
    ],
)
def test_pfsense_responses(body, expected):
    assert sv.parse_pfsense_version(body) == expected


# ---------------------------------------------------------------------------
# Output
# ---------------------------------------------------------------------------

LINE = re.compile(
    r'^(# (HELP|TYPE) \w+ .+|[a-z_]+(\{([a-z_]+="([^"\\\n]|\\.)*",?)*\})? -?[0-9.e+]+)$'
)


def _assert_valid_exposition(text: str) -> None:
    assert text.endswith("\n")
    for line in text.rstrip("\n").split("\n"):
        assert LINE.match(line), line


def test_metric_and_label_names_are_the_agreed_contract():
    text = sv.render(
        [sv.Series("docker", "29.1.3"), sv.Series("redis", "alpine", "redis:alpine@sha256:" + "c" * 64)], 1797000000
    )
    _assert_valid_exposition(text)
    samples = [l for l in text.splitlines() if not l.startswith("#")]
    assert samples == [
        'lab_software_version{software="docker",version="29.1.3"} 1',
        'lab_software_version{software="redis",version="alpine",image="redis:alpine@sha256:' + "c" * 64 + '"} 1',
        "lab_software_latest_check_timestamp_seconds 1797000000",
    ]
    # No host label on local series: Prometheus supplies instance.
    assert "host=" not in text


def test_remote_series_carry_host_and_a_success_gauge():
    text = sv.render([sv.Series("pfsense", "2.8.1-RELEASE")], 1797000000, host="core.home.arpa", success=1)
    _assert_valid_exposition(text)
    assert 'lab_software_version{software="pfsense",version="2.8.1-RELEASE",host="core.home.arpa"} 1' in text
    assert 'lab_software_latest_check_timestamp_seconds{host="core.home.arpa"} 1797000000' in text
    assert 'lab_software_remote_check_success{host="core.home.arpa"} 1' in text


def test_help_text_is_identical_in_both_files():
    # node_exporter merges a family across textfiles; HELP must agree.
    local = sv.render([], 1)
    remote = sv.render([], 1, host="core.home.arpa", success=0)
    for metric in (sv.VERSION_METRIC, sv.TIMESTAMP_METRIC):
        help_line = f"# HELP {metric} {sv.HELP[metric]}"
        assert help_line in local and help_line in remote


def test_duplicates_collapse_because_node_exporter_rejects_the_file():
    text = sv.render([sv.Series("python3", "3.12.3")] * 3, 1)
    assert text.count('software="python3"') == 1


@pytest.mark.parametrize(
    "bad",
    [
        sv.Series("docker", 'x"} 1\nevil_metric{a="'),
        sv.Series("docker", "has space"),
        sv.Series("docker", ""),
        sv.Series("Docker", "1.0"),
        sv.Series("docker", "1" * 200),
        sv.Series("img", "1", 'img:1"injected'),
        sv.Series("img", "1", "img:1@sha256:short"),
    ],
)
def test_unexpected_label_values_are_dropped(bad):
    text = sv.render([bad, sv.Series("ok", "1.0")], 1)
    _assert_valid_exposition(text)
    assert 'software="ok"' in text
    assert text.count("lab_software_version{") == 1
    assert "evil_metric" not in text


def test_invalid_host_label_is_refused():
    with pytest.raises(ValueError):
        sv.render([], 1, host='x"y')


def test_atomic_write_leaves_no_temp_files(tmp_path):
    target = tmp_path / "lab_software_version.prom"
    sv.write_atomically(str(target), "a 1\n")
    sv.write_atomically(str(target), "a 2\n")
    assert target.read_text() == "a 2\n"
    assert stat.S_IMODE(target.stat().st_mode) == 0o644
    assert [p.name for p in tmp_path.iterdir()] == [target.name]


# ---------------------------------------------------------------------------
# Probes, wired to captured output through a fake `run`
# ---------------------------------------------------------------------------


class FakeHost:
    """Answers the collector's commands from fixtures, keyed by argv prefix."""

    def __init__(self, answers: dict[tuple[str, ...], str | None], files: dict[str, str] | None = None):
        self.answers = answers
        self.files = files or {}
        self.calls: list[list[str]] = []

    def run(self, argv, merge_stderr=False):
        self.calls.append(list(argv))
        for prefix, answer in self.answers.items():
            if tuple(argv[: len(prefix)]) == prefix:
                return answer
        return None

    def which(self, name):
        return f"/usr/bin/{name}" if any(p[0] == name for p in self.answers) else None

    def read_file(self, path):
        return self.files.get(path)


def _collect(monkeypatch, host: FakeHost) -> dict[str, str]:
    monkeypatch.setattr(sv, "run", host.run)
    monkeypatch.setattr(sv.shutil, "which", host.which)
    monkeypatch.setattr(sv, "read_file", host.read_file)
    series = sv.collect_local("/usr/local/bin/node_exporter")
    text = sv.render(series, 1)
    _assert_valid_exposition(text)
    return {(s.image or s.software): s.version for s in series}


def test_proxmox_host(monkeypatch):
    host = FakeHost(
        {
            ("dpkg-query",): fx("pve-dpkg.tsv"),
            ("pveversion",): fx("pve-pveversion.txt"),
            ("/usr/local/bin/node_exporter",): fx("node-exporter-version.txt"),
        }
    )
    got = _collect(monkeypatch, host)
    assert got["pve-manager"] == "8.4.21"
    assert got["kernel"] == "6.8.12-43-pve"
    assert got["proxmox-ve"] == "8.4.0"
    assert got["node_exporter"] == "1.12.1"
    assert "docker" not in got and "truenas" not in got and "proxmox-backup-server" not in got


def test_pbs_host(monkeypatch):
    host = FakeHost(
        {
            ("dpkg-query",): fx("pbs1-dpkg.tsv"),
            ("proxmox-backup-manager", "version"): fx("pbs1-proxmox-backup-manager-version.txt"),
        }
    )
    got = _collect(monkeypatch, host)
    assert got["proxmox-backup-server"] == "3.4.9"
    assert "pve-manager" not in got


def test_truenas_host_without_midclt_uses_etc_version(monkeypatch):
    host = FakeHost({}, files={"/etc/version": fx("truenas-etc-version.txt")})
    assert _collect(monkeypatch, host)["truenas"] == "24.10.2.4"


def test_docker_host(monkeypatch):
    containers = fx("npm-docker-containers.txt")
    host = FakeHost(
        {
            ("docker", "version"): fx("npm-docker-version.json"),
            ("docker", "compose"): fx("npm-docker-compose-version.txt"),
            ("docker", "ps"): "\n".join(line.split()[0] for line in containers.splitlines()) + "\n",
            ("docker", "inspect"): containers,
            ("docker", "image", "inspect"): fx("npm-docker-images.txt"),
        }
    )
    got = _collect(monkeypatch, host)
    assert got["docker"] == "29.1.3"
    assert got["docker-compose"] == "2.40.3"
    assert any(k.startswith("crowdsecurity/crowdsec:v1.7.6@sha256:") for k in got)
    image_call = next(c for c in host.calls if c[:3] == ["docker", "image", "inspect"])
    assert "sha256:042a240517b7e8a1f8c7b5550204e3056ef6fc9ccd55a6e0a1bdb0e65be56e51" in image_call


def test_wedged_docker_costs_only_the_docker_series(monkeypatch):
    host = FakeHost({("docker", "version"): None, ("dpkg-query",): fx("k8cluster1-dpkg.tsv")})
    got = _collect(monkeypatch, host)
    assert "docker" not in got
    assert got["kubelet"] == "1.34.13"


def test_postgresql_prefers_the_running_server(monkeypatch):
    host = FakeHost(
        {
            ("dpkg-query",): "postgresql-16\t16.15-1.pgdg24.04+1\tinstalled\n",
            ("runuser",): fx("postgresql-server-version.txt"),
            ("psql",): "",
        }
    )
    assert _collect(monkeypatch, host)["postgresql"] == "16.16"
    run_call = next(c for c in host.calls if c[0] == "runuser")
    assert run_call == ["runuser", "-u", "postgres", "--", "psql", "-XAtc", "SHOW server_version"]


def test_postgresql_falls_back_to_the_package(monkeypatch):
    host = FakeHost({("dpkg-query",): "postgresql-16\t16.15-1.pgdg24.04+1\tinstalled\n"})
    assert _collect(monkeypatch, host)["postgresql"] == "16.15"


def test_command_center_ansible(monkeypatch):
    host = FakeHost(
        {
            ("dpkg-query",): "ansible\t9.2.0+dfsg-0ubuntu5\tinstalled\n",
            ("ansible", "--version"): fx("command-center1-ansible-version.txt"),
        }
    )
    got = _collect(monkeypatch, host)
    assert got["ansible-core"] == "2.16.3"
    assert got["ansible"] == "9.2.0"


def test_bare_host_still_reports_python_and_heartbeat(monkeypatch):
    got = _collect(monkeypatch, FakeHost({}))
    assert set(got) == {"python3"}


def test_run_never_raises_on_missing_or_hung_commands(monkeypatch):
    assert sv.run(["definitely-not-a-command-xyz"]) is None
    monkeypatch.setattr(sv, "COMMAND_TIMEOUT_SECS", 0.2)
    assert sv.run(["sleep", "5"]) is None
    assert sv.run(["false"]) is None
    assert sv.run(["echo", "ok"]) == "ok\n"


def test_run_uses_a_utf8_locale():
    # ansible-core refuses to start under LC_ALL=C; that silently dropped the
    # ansible-core series on command-center1 during development.
    assert sv.run([sys.executable, "-c", "import os; print(os.environ['LC_ALL'])"]).strip() == "C.UTF-8"


# ---------------------------------------------------------------------------
# main(), end to end
# ---------------------------------------------------------------------------


def test_main_pfsense_success(tmp_path):
    out = tmp_path / "pf.prom"
    rc = sv.main(["--pfsense-json", str(FIX / "pfsense-system-version.json"), "--output", str(out)])
    assert rc == 0
    text = out.read_text()
    assert 'software="pfsense",version="2.8.1-RELEASE",host="core.home.arpa"' in text
    assert 'lab_software_remote_check_success{host="core.home.arpa"} 1' in text


def test_main_pfsense_failure_reports_zero_and_no_version(tmp_path):
    bad = tmp_path / "resp.json"
    bad.write_text('{"code":401,"status":"unauthorized"}')
    out = tmp_path / "pf.prom"
    rc = sv.main(["--pfsense-json", str(bad), "--output", str(out)])
    assert rc == 1
    text = out.read_text()
    assert "lab_software_version{" not in text
    assert 'lab_software_remote_check_success{host="core.home.arpa"} 0' in text


def test_script_runs_as_a_program(tmp_path):
    out = tmp_path / "local.prom"
    subprocess.run([sys.executable, str(SCRIPT), "--output", str(out), "--node-exporter", "/nonexistent"], check=True, timeout=120)
    text = out.read_text()
    _assert_valid_exposition(text)
    assert 'software="python3"' in text
    assert "lab_software_latest_check_timestamp_seconds " in text


# ---------------------------------------------------------------------------
# pfSense wrapper: the key never reaches a command line, and a missing cache
# makes no API call.
# ---------------------------------------------------------------------------


def _wrapper_env(tmp_path: Path, cache_ok: bool, curl_body: str, curl_rc: int = 0) -> dict[str, str]:
    lib = tmp_path / "op-secret-cache.sh"
    if cache_ok:
        lib.write_text(
            'cached_op_read() { [[ -z "${OP_SERVICE_ACCOUNT_TOKEN:-}" ]] || { echo token-leaked >&2; return 9; }; '
            'printf "%s" "SUPERSECRETKEY123"; }\n'
        )
    else:
        lib.write_text("cached_op_read() { return 1; }\n")
    bindir = tmp_path / "bin"
    bindir.mkdir()
    curl = bindir / "curl"
    # Records argv and the header file contents, then answers.
    curl.write_text(
        "#!/bin/bash\n"
        f'printf "%s\\n" "$@" > "{tmp_path}/curl-args"\n'
        'for a in "$@"; do [[ "$a" == @* ]] && cat "${a#@}" > "' + str(tmp_path) + '/curl-header"; done\n'
        f"cat <<'EOF'\n{curl_body}\nEOF\n"
        f"exit {curl_rc}\n"
    )
    curl.chmod(0o755)
    logger = bindir / "logger"
    logger.write_text(f'#!/bin/bash\nprintf "%s\\n" "$*" >> "{tmp_path}/logger"\n')
    logger.chmod(0o755)
    collector = tmp_path / "collector"
    collector.write_text(f'#!/bin/bash\nexec "{sys.executable}" "{SCRIPT}" "$@"\n')
    collector.chmod(0o755)
    return {
        "PATH": f"{bindir}:{os.environ['PATH']}",
        "OP_SERVICE_ACCOUNT_TOKEN": "must-be-unset-by-the-wrapper",
        "LAB_SW_OP_CACHE_LIB": str(lib),
        "LAB_SW_COLLECTOR": str(collector),
        "LAB_SW_PFSENSE_OUTPUT": str(tmp_path / "pf.prom"),
        "LAB_SW_PFSENSE_CA": "/etc/ca.pem",
        "LAB_SW_PFSENSE_API_NAME": "pfSense-6472a30d900a2",
        "LAB_SW_PFSENSE_API_ADDRESS": "192.168.1.1",
    }


def test_wrapper_success_keeps_the_key_off_the_command_line(tmp_path):
    env = _wrapper_env(tmp_path, True, fx("pfsense-system-version.json"))
    result = subprocess.run(["bash", str(WRAPPER)], env=env, capture_output=True, text=True, timeout=60)
    assert result.returncode == 0, result.stderr
    args = (tmp_path / "curl-args").read_text().splitlines()
    assert "SUPERSECRETKEY123" not in "\n".join(args)
    assert "SUPERSECRETKEY123" not in result.stdout + result.stderr
    assert (tmp_path / "curl-header").read_text() == "X-API-Key: SUPERSECRETKEY123\n"
    assert "--cacert" in args and "/etc/ca.pem" in args
    assert "--resolve" in args and "pfSense-6472a30d900a2:443:192.168.1.1" in args
    assert "https://pfSense-6472a30d900a2/api/v2/system/version" in args
    assert not {"-k", "--insecure"} & set(args)
    # The header temp file is gone afterwards.
    header_path = next(a[1:] for a in args if a.startswith("@"))
    assert not Path(header_path).exists()
    text = (tmp_path / "pf.prom").read_text()
    assert 'software="pfsense",version="2.8.1-RELEASE",host="core.home.arpa"' in text


def test_wrapper_without_cache_makes_no_request(tmp_path):
    env = _wrapper_env(tmp_path, False, "unused")
    result = subprocess.run(["bash", str(WRAPPER)], env=env, capture_output=True, text=True, timeout=60)
    assert result.returncode == 1
    assert not (tmp_path / "curl-args").exists()
    assert 'lab_software_remote_check_success{host="core.home.arpa"} 0' in (tmp_path / "pf.prom").read_text()
    assert "pfsense_api_key" in (tmp_path / "logger").read_text()


def test_wrapper_api_failure_reports_zero(tmp_path):
    env = _wrapper_env(tmp_path, True, '{"code":401}', curl_rc=22)
    result = subprocess.run(["bash", str(WRAPPER)], env=env, capture_output=True, text=True, timeout=60)
    assert result.returncode == 1
    assert 'lab_software_remote_check_success{host="core.home.arpa"} 0' in (tmp_path / "pf.prom").read_text()


def test_wrapper_never_enables_xtrace():
    text = WRAPPER.read_text()
    assert not re.search(r"^\s*set\s+-[a-z]*x", text, re.M)
    assert "unset OP_SERVICE_ACCOUNT_TOKEN" in text


# ---------------------------------------------------------------------------
# Role wiring
# ---------------------------------------------------------------------------


def _defaults() -> dict:
    return yaml.safe_load((ROLE / "defaults" / "main.yml").read_text())


def _render(template: str, **extra) -> str:
    env = Environment(loader=FileSystemLoader(str(ROLE / "templates")), undefined=StrictUndefined)
    values = _defaults()
    values.update(extra)
    # Resolve the one default that refers to another.
    values["node_exporter_software_versions_script"] = values["node_exporter_software_versions_script"].replace(
        "{{ node_exporter_install_dir }}", values["node_exporter_install_dir"]
    )
    return env.get_template(template).render(**values)


def test_collector_unit_is_bounded_and_writes_into_the_textfile_dir():
    unit = _render("lab-software-versions.service.j2")
    assert "Type=oneshot" in unit
    assert re.search(r"^TimeoutStartSec=\d+$", unit, re.M)
    assert (
        "ExecStart=/usr/local/bin/lab-software-versions --output "
        "/var/lib/node_exporter/textfiles/lab_software_version.prom --node-exporter /usr/local/bin/node_exporter"
    ) in unit


def test_truenas_install_dir_is_followed():
    # TrueNAS has a read-only /usr; host_vars moves the install dir.
    hv = yaml.safe_load((REPO / "host_vars" / "truenas" / "vars.yml").read_text())
    unit = _render("lab-software-versions.service.j2", node_exporter_install_dir=hv["node_exporter_install_dir"])
    assert "ExecStart=/var/lib/node_exporter/lab-software-versions " in unit


def test_pfsense_unit_runs_as_cache_owner_without_a_token():
    unit = _render("lab-software-versions-pfsense.service.j2")
    assert "User=ladino" in unit
    assert "OP_SERVICE_ACCOUNT_TOKEN" not in unit.replace("No OP_SERVICE_ACCOUNT_TOKEN is set", "")
    assert re.search(r"^TimeoutStartSec=\d+$", unit, re.M)
    assert "LAB_SW_PFSENSE_OUTPUT=/var/lib/node_exporter/textfiles/lab_software_version_pfsense.prom" in unit
    # Every variable the wrapper requires is set by the unit.
    required = set(re.findall(r'\$\{(LAB_SW_[A-Z_]+):\?', WRAPPER.read_text()))
    assert required
    for name in required:
        assert f"Environment={name}=" in unit, name


@pytest.mark.parametrize("name", ["lab-software-versions", "lab-software-versions-pfsense"])
def test_timers_fire_every_30_minutes(name):
    timer = _render(f"{name}.timer.j2")
    assert f"Unit={name}.service" in timer
    calendar = re.search(r"^OnCalendar=(.+)$", timer, re.M).group(1)
    if shutil.which("systemd-analyze") is None:
        pytest.skip("systemd-analyze not available")
    out = subprocess.run(
        ["systemd-analyze", "calendar", "--iterations=3", "--base-time=2026-12-13 10:01:00 UTC", calendar],
        capture_output=True, text=True, check=True, env={**os.environ, "TZ": "UTC"},
    ).stdout
    times = re.findall(r"(\d{2}:\d{2}):00", out)
    assert times[-3:] == ["10:30", "11:00", "11:30"], out


def test_pfsense_reader_only_on_the_command_center():
    assert _defaults()["node_exporter_software_versions_pfsense_enabled"] is False
    enabled = []
    # Text, not YAML: some host_vars hold !vault values safe_load cannot read.
    for vars_file in sorted((REPO / "host_vars").glob("*/*.yml")):
        if re.search(r"^node_exporter_software_versions_pfsense_enabled:\s*true\s*$", vars_file.read_text(), re.M):
            enabled.append(vars_file.parent.name)
    assert enabled == ["command-center1"]


def test_pinned_certificate_matches_the_api_name():
    pem = ROLE / "files" / "pfsense-webconfigurator.pem"
    text = pem.read_text()
    assert text.startswith("-----BEGIN CERTIFICATE-----") and "PRIVATE KEY" not in text
    if shutil.which("openssl") is None:
        pytest.skip("openssl not available")
    san = subprocess.run(
        ["openssl", "x509", "-in", str(pem), "-noout", "-ext", "subjectAltName"],
        capture_output=True, text=True, check=True,
    ).stdout
    assert f"DNS:{_defaults()['node_exporter_software_versions_pfsense_api_name']}" in san


def test_tasks_are_gated_and_every_handler_exists():
    tasks = yaml.safe_load((ROLE / "tasks" / "main.yml").read_text())
    blocks = {t["name"]: t for t in tasks if "block" in t}
    local = blocks["Deploy the software version collector"]
    pfsense = blocks["Deploy the pfSense version reader"]
    assert local["when"] == "node_exporter_software_versions_enabled | bool"
    assert pfsense["when"] == [
        "node_exporter_software_versions_enabled | bool",
        "node_exporter_software_versions_pfsense_enabled | bool",
    ]
    handlers = {h["name"] for h in yaml.safe_load((ROLE / "handlers" / "main.yml").read_text())}
    notified = set()
    for block in (local, pfsense):
        for task in block["block"]:
            note = task.get("notify", [])
            notified |= {note} if isinstance(note, str) else set(note)
    assert {"Run the software version collector", "Run the pfSense version reader"} <= notified
    assert notified <= handlers, notified - handlers


def test_script_uses_only_the_standard_library():
    # It runs on Debian 12, Ubuntu 24.04, PVE, PBS and the TrueNAS appliance,
    # where nothing can be pip-installed. Python 3.11 is the oldest (PVE, PBS).
    imports = set(re.findall(r"^(?:from|import) (\w+)", SCRIPT.read_text(), re.M))
    assert imports <= {"__future__", "argparse", "json", "os", "platform", "re", "shutil", "subprocess", "sys", "tempfile", "time", "typing"}


# --- OPNsense, behind node_exporter_software_versions_router_api (D5) -------

@pytest.mark.parametrize("body,expected", [
    (None, "26.7.11p1"),
    ('{"product":{"product_version":"26.1"}}', "26.1"),
    ('{"product":{}}', None),
    ('{"product":{"product_version":"26.7; rm -rf /"}}', None),
    ('{"product":"26.7"}', None),
    ("not json", None),
    ("[]", None),
])
def test_opnsense_responses(body, expected):
    text = fx("opnsense-firmware-status.json") if body is None else body
    assert sv.parse_opnsense_version(text) == expected


def test_main_opnsense_success_and_failure(tmp_path):
    out = tmp_path / "opn.prom"
    assert sv.main(["--opnsense-json", str(FIX / "opnsense-firmware-status.json"), "--output", str(out)]) == 0
    text = out.read_text()
    _assert_valid_exposition(text)
    assert 'software="opnsense",version="26.7.11p1",host="core.home.arpa"' in text
    assert 'lab_software_remote_check_success{host="core.home.arpa"} 1' in text
    bad = tmp_path / "bad.json"
    bad.write_text('{"status":"unauthorized"}')
    assert sv.main(["--opnsense-json", str(bad), "--output", str(out)]) == 1
    assert 'lab_software_remote_check_success{host="core.home.arpa"} 0' in out.read_text()
    assert "lab_software_version{" not in out.read_text()


def test_main_refuses_both_router_inputs(tmp_path):
    with pytest.raises(SystemExit):
        sv.main(["--pfsense-json", "-", "--opnsense-json", "-", "--output", str(tmp_path / "x")])


def _opnsense_wrapper_env(tmp_path, have_cache=True, curl_rc=0):
    env = _wrapper_env(tmp_path, True, fx("opnsense-firmware-status.json"), curl_rc=curl_rc)
    lib = Path(env["LAB_SW_OP_CACHE_LIB"])
    lib.write_text(
        'cached_op_read() { [[ -z "${OP_SERVICE_ACCOUNT_TOKEN:-}" ]] || return 9; case "$1" in '
        'opnsense_api_key) printf "%s" "KEYOPN123";; '
        'opnsense_api_secret) ' + ('printf "%s" "SECRETOPN456";; ' if have_cache else "return 1;; ")
        + '*) return 1;; esac; }\n'
    )
    curl = tmp_path / "bin" / "curl"
    curl.write_text(
        "#!/bin/bash\n"
        f'printf "%s\\n" "$@" > "{tmp_path}/curl-args"\n'
        'prev=""; for a in "$@"; do [[ "$prev" == --config ]] && cat "$a" > "' + str(tmp_path) + '/curl-config"; prev="$a"; done\n'
        f"cat <<'EOF'\n{fx('opnsense-firmware-status.json')}\nEOF\n"
        f"exit {curl_rc}\n"
    )
    env.update({"LAB_SW_ROUTER_API": "opnsense", "LAB_SW_PFSENSE_API_NAME": "core.home.arpa"})
    return env


def test_wrapper_opnsense_keeps_key_and_secret_off_the_command_line(tmp_path):
    env = _opnsense_wrapper_env(tmp_path)
    result = subprocess.run(["bash", str(WRAPPER)], env=env, capture_output=True, text=True, timeout=60)
    assert result.returncode == 0, result.stderr
    args = (tmp_path / "curl-args").read_text().splitlines()
    joined = "\n".join(args) + result.stdout + result.stderr
    assert "KEYOPN123" not in joined and "SECRETOPN456" not in joined
    assert (tmp_path / "curl-config").read_text() == 'user = "KEYOPN123:SECRETOPN456"\n'
    assert "https://core.home.arpa/api/core/firmware/status" in args
    assert "core.home.arpa:443:192.168.1.1" in args and "/etc/ca.pem" in args
    assert not {"-k", "--insecure"} & set(args)
    assert not Path(args[args.index("--config") + 1]).exists()
    assert 'software="opnsense",version="26.7.11p1"' in (tmp_path / "pf.prom").read_text()


def test_wrapper_opnsense_without_secret_makes_no_request(tmp_path):
    env = _opnsense_wrapper_env(tmp_path, have_cache=False)
    result = subprocess.run(["bash", str(WRAPPER)], env=env, capture_output=True, text=True, timeout=60)
    assert result.returncode == 1
    assert not (tmp_path / "curl-args").exists()
    assert 'lab_software_remote_check_success{host="core.home.arpa"} 0' in (tmp_path / "pf.prom").read_text()


def test_wrapper_rejects_an_unknown_router(tmp_path):
    env = _wrapper_env(tmp_path, True, "unused")
    env["LAB_SW_ROUTER_API"] = "ipfire"
    result = subprocess.run(["bash", str(WRAPPER)], env=env, capture_output=True, text=True, timeout=60)
    assert result.returncode == 2 and not (tmp_path / "curl-args").exists()


@pytest.mark.parametrize("router,ca,name", [
    ("pfsense", "/etc/lab-software-versions/pfsense-webconfigurator.pem", "pfSense-6472a30d900a2"),
    ("opnsense", "/etc/lab-software-versions/opnsense-web-ca.pem", "core.home.arpa"),
])
def test_unit_follows_the_router_flag(router, ca, name):
    unit = _render("lab-software-versions-pfsense.service.j2", node_exporter_software_versions_router_api=router)
    assert f"Environment=LAB_SW_ROUTER_API={router}\n" in unit
    assert f"Environment=LAB_SW_PFSENSE_CA={ca}\n" in unit
    assert f"Environment=LAB_SW_PFSENSE_API_NAME={name}\n" in unit
    assert "{%" not in unit


def test_router_flag_defaults_to_pfsense_until_the_cutover():
    assert _defaults()["node_exporter_software_versions_router_api"] == "pfsense"


def test_opnsense_ca_is_public_and_signs_core_home_arpa():
    pem = ROLE / "files" / "opnsense-web-ca.pem"
    text = pem.read_text()
    assert text.startswith("-----BEGIN CERTIFICATE-----") and text.count("BEGIN") == 1 and "PRIVATE" not in text
    if shutil.which("openssl") is None:
        pytest.skip("openssl not available")
    out = subprocess.run(["openssl", "x509", "-in", str(pem), "-noout", "-ext", "basicConstraints"],
                         capture_output=True, text=True, check=True).stdout
    assert "CA:TRUE" in out
