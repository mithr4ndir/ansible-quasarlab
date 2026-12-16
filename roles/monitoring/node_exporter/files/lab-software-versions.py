#!/usr/bin/env python3
"""Write the versions of the software installed on this host for node_exporter.

Every host runs this from a systemd timer every 30 minutes and it writes one
textfile, lab_software_version.prom:

    lab_software_version{software="<name>",version="<ver>"} 1
    lab_software_version{software="<repo>",version="<tag>",image="<ref>"} 1
    lab_software_held{software="<name>"} 0|1      (dpkg software only)
    lab_software_latest_check_timestamp_seconds <unix time>

The host is NOT a label. Prometheus attaches it as `instance` at scrape time,
and a second copy would only drift from it. The one exception is a remote
appliance read from somewhere else (pfSense, read from the command center),
which carries host="<name>" because its instance is the reader's.

WHAT IS DETECTED, AND HOW
Detection is by what is installed, never by a host list, so a new VM reports
whatever it runs without anyone editing this file:

  - dpkg packages that matter (jellyfin-server, wazuh-*, nginx, haproxy,
    keepalived, kubeadm, kubelet, kubectl, containerd, ansible, proxmox-ve,
    vector, loki, alertmanager, freenas-proxmox), reported as their upstream
    version (no epoch, no Debian revision). The revision is packaging noise
    for a fleet view; the apt upgrade metrics already cover pending patches.
    Each of these also gets lab_software_held{software} 1 or 0, its apt hold
    state. An apt preference pin (how vector is pinned) is not a hold.
  - Proxmox: pveversion (pve-manager) and the running kernel.
  - PBS: proxmox-backup-manager version, the RUNNING version, which differs
    from the installed package until the daemon restarts.
  - TrueNAS: midclt call system.version, falling back to /etc/version.
  - Docker: server version, compose version, and one series per running
    container image with its tag and digest.
  - PostgreSQL: the running server's own SHOW server_version, falling back to
    the newest installed postgresql-NN package.
  - python3 (the interpreter running this), ansible-core, node_exporter.

Each probe is independent and fails on its own: a wedged docker daemon costs
the docker series and nothing else. Probes run with a timeout because a hung
command would otherwise hold the oneshot, and systemd does not re-trigger a
timer whose service is still activating.

SECURITY
Every label value comes from command output, so it is matched against a
strict allowlist and dropped if it does not fit, then escaped anyway. The
pfSense mode reads the API response from a file or stdin; the key never
reaches this program.
"""

from __future__ import annotations

import argparse
import json
import os
import platform
import re
import shutil
import subprocess
import sys
import tempfile
import time
from typing import Iterable, NamedTuple

VERSION_METRIC = "lab_software_version"
TIMESTAMP_METRIC = "lab_software_latest_check_timestamp_seconds"
REMOTE_SUCCESS_METRIC = "lab_software_remote_check_success"
HELD_METRIC = "lab_software_held"

# Shared by both output files. node_exporter merges a metric family across
# textfiles, and two files that disagree on HELP for one family is an error.
HELP = {
    VERSION_METRIC: "Software installed on the host, one series per software and version. Always 1.",
    TIMESTAMP_METRIC: "Unix time the software version collector last ran.",
    REMOTE_SUCCESS_METRIC: "1 if the last read of a remote appliance's version succeeded, else 0.",
    HELD_METRIC: "1 if the dpkg package behind this software is on apt hold, else 0.",
}

DEFAULT_OUTPUT = "/var/lib/node_exporter/textfiles/lab_software_version.prom"
DEFAULT_NODE_EXPORTER = "/usr/local/bin/node_exporter"
COMMAND_TIMEOUT_SECS = 20

# Label values. Versions and image references use a small, fixed alphabet;
# anything else (spaces, quotes, control characters, very long strings) means
# the parser read something it did not expect, and the series is dropped.
_SOFTWARE_RE = re.compile(r"^[a-z0-9][a-z0-9._/-]{0,127}$")
_VERSION_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9.+~_-]{0,127}$")
_IMAGE_RE = re.compile(r"^[a-z0-9][A-Za-z0-9._/:-]{0,255}(@sha256:[a-f0-9]{64})?$")
_HOST_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9.-]{0,252}$")

# software label -> dpkg packages, first installed one wins.
DPKG_SOFTWARE = {
    "jellyfin-server": ("jellyfin-server",),
    "wazuh-manager": ("wazuh-manager",),
    "wazuh-agent": ("wazuh-agent",),
    "wazuh-indexer": ("wazuh-indexer",),
    "wazuh-dashboard": ("wazuh-dashboard",),
    "nginx": ("nginx", "nginx-core", "nginx-full", "nginx-light"),
    "haproxy": ("haproxy",),
    "keepalived": ("keepalived",),
    "kubeadm": ("kubeadm",),
    "kubelet": ("kubelet",),
    "kubectl": ("kubectl",),
    "containerd": ("containerd", "containerd.io"),
    "ansible": ("ansible",),
    "proxmox-ve": ("proxmox-ve",),
    # Pinned by roles/monitoring/vector through an apt preference, not a hold,
    # so it reports held 0; the pin shows as the version itself. A wrong pin
    # broke the fleet's log shipping on 2026-12-13, which is why it is here.
    "vector": ("vector",),
    "loki": ("loki",),
    "alertmanager": ("prometheus-alertmanager", "alertmanager"),
    # Held on pve and pve2; it is the ZFS-over-iSCSI plugin that blocks PVE 9.
    "freenas-proxmox": ("freenas-proxmox",),
}


class Series(NamedTuple):
    software: str
    version: str
    image: str = ""


# ---------------------------------------------------------------------------
# Parsers. Pure functions over captured command output, tested with fixtures.
# ---------------------------------------------------------------------------


def upstream_version(debian_version: str) -> str:
    """'1:2.2.8-1build2' -> '2.2.8'. Drop the epoch, the Debian revision and
    a Debian repack marker."""
    version = debian_version.strip()
    if ":" in version:
        version = version.split(":", 1)[1]
    if "-" in version:
        version = version.rsplit("-", 1)[0]
    # Debian repack markers ('9.2.0+dfsg', '2.40.3+ds1') are not upstream.
    return re.sub(r"\+(dfsg|ds)\d*$", "", version)


DPKG_FORMAT = "${Package}\t${Version}\t${db:Status-Status}\t${db:Status-Want}\n"


def _dpkg_rows(text: str) -> Iterable[tuple[str, str, str]]:
    """(package, version, want) for every installed package.

    Accepts the current four-field format (DPKG_FORMAT) and the older three
    fields without Status-Want. Only packages in state 'installed' count. A
    removed package whose config files remain ('config-files') still has a
    version in the database, and reporting it would claim software that is
    not there.
    """
    for line in text.splitlines():
        fields = line.split("\t")
        if len(fields) not in (3, 4):
            continue
        name, version, status = fields[:3]
        want = fields[3].strip() if len(fields) == 4 else ""
        if status.strip() == "installed" and version:
            yield name.split(":", 1)[0], version, want


def parse_dpkg(text: str) -> dict[str, str]:
    """Installed packages and their versions, from `dpkg-query -W -f DPKG_FORMAT`."""
    return {name: version for name, version, _want in _dpkg_rows(text)}


def parse_dpkg_held(text: str) -> set[str]:
    """Installed packages on hold. `apt-mark hold` sets the dpkg selection
    (Status-Want) to 'hold', so this is what `apt-mark showhold` lists."""
    return {name for name, _version, want in _dpkg_rows(text) if want == "hold"}


def dpkg_held(packages: dict[str, str], held: set[str]) -> dict[str, int]:
    """software -> 1 if its package is held, 0 if installed and not held.

    Only software that is installed gets a series, so absence still means
    'not installed', and 0 says 'installed, free to upgrade' rather than
    leaving it to be guessed from a missing series.
    """
    out = {}
    for software, candidates in DPKG_SOFTWARE.items():
        for package in candidates:
            if package in packages:
                out[software] = 1 if package in held else 0
                break
    return out


def dpkg_series(packages: dict[str, str]) -> list[Series]:
    out = []
    for software, candidates in DPKG_SOFTWARE.items():
        for package in candidates:
            if package in packages:
                out.append(Series(software, upstream_version(packages[package])))
                break
    return out


def postgresql_package_version(packages: dict[str, str]) -> str | None:
    """Newest installed postgresql-NN server package, upstream version."""
    best: tuple[int, str] | None = None
    for name, version in packages.items():
        match = re.fullmatch(r"postgresql-(\d+)", name)
        if match:
            major = int(match.group(1))
            if best is None or major > best[0]:
                best = (major, upstream_version(version))
    return best[1] if best else None


def parse_pveversion(text: str) -> tuple[str | None, str | None]:
    """'pve-manager/8.4.21/2606ac850d46da29 (running kernel: 6.8.12-43-pve)'."""
    manager = re.search(r"pve-manager/([^/\s]+)", text)
    kernel = re.search(r"running kernel:\s*([^\s)]+)", text)
    return (manager.group(1) if manager else None, kernel.group(1) if kernel else None)


def parse_pbs_version(text: str) -> str | None:
    """'proxmox-backup-server 3.4.9-2 running version: 3.4.9' -> '3.4.9'."""
    running = re.search(r"running version:\s*(\S+)", text)
    if running:
        return running.group(1)
    installed = re.search(r"proxmox-backup-server\s+(\S+)", text)
    return upstream_version(installed.group(1)) if installed else None


def parse_truenas_version(midclt: str | None, etc_version: str | None) -> str | None:
    """midclt 'TrueNAS-SCALE-24.10.2.4' (or a JSON string), else /etc/version."""
    for raw in (midclt, etc_version):
        if not raw:
            continue
        text = raw.strip()
        if text.startswith('"'):
            try:
                text = json.loads(text)
            except ValueError:
                continue
        match = re.search(r"(\d+(?:\.\d+)+(?:-[A-Za-z0-9.]+)?)\s*$", text)
        if match:
            return match.group(1)
    return None


def parse_docker_version(text: str) -> str | None:
    """`docker version --format '{{json .}}'`: the server (engine) version.

    The client version is the CLI package, which can differ from the daemon
    actually running containers, so it is only a fallback.
    """
    try:
        data = json.loads(text)
    except ValueError:
        return None
    server = data.get("Server") or {}
    client = data.get("Client") or {}
    return server.get("Version") or client.get("Version") or None


def parse_leading_version(text: str) -> str | None:
    """First dotted version in the text, without a leading 'v' or a packaging
    suffix: 'v2.29.7' -> '2.29.7', '2.40.3+ds1-0ubuntu1~24.04.1' -> '2.40.3'."""
    match = re.search(r"v?(\d+(?:\.\d+)+)", text)
    return match.group(1) if match else None


def parse_node_exporter_version(text: str) -> str | None:
    """'node_exporter, version 1.12.1 (branch: HEAD, ...)' -> '1.12.1'."""
    match = re.search(r"version\s+(\S+)", text)
    return match.group(1) if match else None


def parse_postgres_server_version(text: str) -> str | None:
    """'16.16 (Ubuntu 16.16-1.pgdg24.04+1)' -> '16.16'."""
    match = re.match(r"\s*(\d+(?:\.\d+)*)", text)
    return match.group(1) if match else None


def parse_ansible_core_version(text: str) -> str | None:
    """'ansible [core 2.16.3]' -> '2.16.3'."""
    match = re.search(r"\[core\s+([^\]\s]+)\]", text)
    return match.group(1) if match else None


def normalize_repository(repository: str) -> str:
    """Drop the implicit Docker Hub registry and library/ namespace so that
    'docker.io/library/postgres' and 'postgres' are the same software."""
    for prefix in ("docker.io/", "index.docker.io/", "registry-1.docker.io/"):
        if repository.startswith(prefix):
            repository = repository[len(prefix):]
            break
    if repository.startswith("library/"):
        repository = repository[len("library/"):]
    return repository


def split_image_reference(reference: str) -> tuple[str, str, str]:
    """'repo:tag@sha256:x' -> (repo, tag, 'sha256:x'). A tag is only a ':'
    after the last '/', so a registry port is not mistaken for one."""
    digest = ""
    if "@" in reference:
        reference, digest = reference.split("@", 1)
    repository, tag = reference, ""
    last_slash = reference.rfind("/")
    colon = reference.rfind(":")
    if colon > last_slash:
        repository, tag = reference[:colon], reference[colon + 1:]
    return normalize_repository(repository), tag, digest


def parse_containers(container_lines: str, image_lines: str) -> list[Series]:
    """One series per distinct running image.

    container_lines: `docker inspect --format '{{.Id}} {{.Image}} {{.Config.Image}}'`
        over the running containers. Config.Image is the reference the
        container was started from, so it carries the tag that was asked for.
    image_lines: `docker image inspect --format '{{.Id}} {{json .RepoTags}}
        {{json .RepoDigests}}'` over those images' IDs. RepoTags is no use for
        the tag (a later pull moves 'latest' onto it, the crowdsec image on npm
        reads 'latest' while its container asked for v1.7.6), but RepoDigests is
        where a digest comes from when the reference had none.
    """
    digests: dict[str, list[str]] = {}
    for line in image_lines.splitlines():
        parts = line.split(" ", 2)
        if len(parts) != 3:
            continue
        image_id, _tags, repo_digests = parts
        try:
            digests[image_id] = [d for d in json.loads(repo_digests) if isinstance(d, str)]
        except ValueError:
            continue

    seen: set[Series] = set()
    out = []
    for line in container_lines.splitlines():
        parts = line.split()
        if len(parts) != 3:
            continue
        _container_id, image_id, config_image = parts
        repository, tag, digest = split_image_reference(config_image)
        if not digest:
            for repo_digest in digests.get(image_id, []):
                digest_repo, _, candidate = split_image_reference(repo_digest)
                if digest_repo == repository and candidate:
                    digest = candidate
                    break
        version = tag or "latest"
        image = f"{repository}:{version}" + (f"@{digest}" if digest else "")
        series = Series(repository, version, image)
        if series not in seen:
            seen.add(series)
            out.append(series)
    return out


def parse_pfsense_version(text: str) -> str | None:
    """pfSense REST API v2 GET /api/v2/system/version.

    {"code":200,"data":{"version":"2.8.1-RELEASE","base":"2.8.1","patch":"0"}}
    A patch release keeps the same version string and bumps 'patch', so a
    non-zero patch is appended as -pN, the way pfSense names it in the GUI.
    """
    try:
        payload = json.loads(text)
    except ValueError:
        return None
    if not isinstance(payload, dict) or payload.get("code") != 200:
        return None
    data = payload.get("data")
    if not isinstance(data, dict) or not isinstance(data.get("version"), str):
        return None
    version = data["version"]
    patch = str(data.get("patch") or "0")
    if patch not in ("", "0") and patch.isdigit():
        version = f"{version}-p{patch}"
    return version


def parse_opnsense_version(text: str) -> str | None:
    """OPNsense GET /api/core/firmware/status: {"product": {"product_version":
    "26.7.11_1", ...}, ...}. The version string already carries the patch
    level the way OPNsense names it."""
    try:
        payload = json.loads(text)
    except ValueError:
        return None
    product = payload.get("product") if isinstance(payload, dict) else None
    version = product.get("product_version") if isinstance(product, dict) else None
    if not isinstance(version, str) or not re.fullmatch(r"[0-9][0-9A-Za-z._-]{0,31}", version):
        return None
    return version


# ---------------------------------------------------------------------------
# Output.
# ---------------------------------------------------------------------------


def _escape(value: str) -> str:
    return value.replace("\\", "\\\\").replace('"', '\\"').replace("\n", "\\n")


def valid(series: Series) -> bool:
    if not _SOFTWARE_RE.match(series.software) or not _VERSION_RE.match(series.version):
        return False
    return not series.image or bool(_IMAGE_RE.match(series.image))


def render(
    series: Iterable[Series],
    now: float,
    host: str = "",
    success: int | None = None,
    held: dict[str, int] | None = None,
) -> str:
    """Prometheus text format. Duplicate label sets are collapsed, because a
    duplicate makes node_exporter reject the whole file."""
    host_label = ""
    if host:
        if not _HOST_RE.match(host):
            raise ValueError(f"invalid host label {host!r}")
        host_label = f'host="{_escape(host)}"'

    lines = [
        f"# HELP {VERSION_METRIC} {HELP[VERSION_METRIC]}",
        f"# TYPE {VERSION_METRIC} gauge",
    ]
    seen: set[Series] = set()
    for item in sorted(set(series)):
        if item in seen or not valid(item):
            continue
        seen.add(item)
        labels = [f'software="{_escape(item.software)}"', f'version="{_escape(item.version)}"']
        if item.image:
            labels.append(f'image="{_escape(item.image)}"')
        if host_label:
            labels.append(host_label)
        lines.append(f"{VERSION_METRIC}{{{','.join(labels)}}} 1")

    if held:
        lines += [f"# HELP {HELD_METRIC} {HELP[HELD_METRIC]}", f"# TYPE {HELD_METRIC} gauge"]
        for software, value in sorted(held.items()):
            if _SOFTWARE_RE.match(software) and value in (0, 1):
                lines.append(f'{HELD_METRIC}{{software="{_escape(software)}"}} {value}')

    ts_labels = f"{{{host_label}}}" if host_label else ""
    lines += [
        f"# HELP {TIMESTAMP_METRIC} {HELP[TIMESTAMP_METRIC]}",
        f"# TYPE {TIMESTAMP_METRIC} gauge",
        f"{TIMESTAMP_METRIC}{ts_labels} {int(now)}",
    ]
    if success is not None:
        lines += [
            f"# HELP {REMOTE_SUCCESS_METRIC} {HELP[REMOTE_SUCCESS_METRIC]}",
            f"# TYPE {REMOTE_SUCCESS_METRIC} gauge",
            f"{REMOTE_SUCCESS_METRIC}{ts_labels} {success}",
        ]
    return "\n".join(lines) + "\n"


def write_atomically(path: str, content: str) -> None:
    """Temp file in the same directory, then rename, so node_exporter never
    reads a half-written file. A failed write leaves the last good file."""
    directory = os.path.dirname(path) or "."
    fd, tmp = tempfile.mkstemp(prefix=".lab_software_version.", dir=directory)
    try:
        with os.fdopen(fd, "w") as handle:
            handle.write(content)
        os.chmod(tmp, 0o644)
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except FileNotFoundError:
            pass
        raise


# ---------------------------------------------------------------------------
# Probes. Each runs commands and hands their output to a parser.
# ---------------------------------------------------------------------------


def run(argv: list[str], merge_stderr: bool = False) -> str | None:
    """stdout of a command that exited 0, else None. Never raises."""
    if shutil.which(argv[0]) is None and not os.path.isfile(argv[0]):
        return None
    try:
        result = subprocess.run(
            argv,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT if merge_stderr else subprocess.DEVNULL,
            text=True,
            timeout=COMMAND_TIMEOUT_SECS,
            check=False,
            # C.UTF-8, not C: ansible-core refuses to start under a non-UTF-8
            # locale, which silently cost the ansible-core series.
            env={**os.environ, "LC_ALL": "C.UTF-8"},
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        print(f"probe {argv[0]} failed: {exc.__class__.__name__}", file=sys.stderr)
        return None
    return result.stdout if result.returncode == 0 else None


def read_file(path: str) -> str | None:
    try:
        with open(path, encoding="utf-8", errors="replace") as handle:
            return handle.read()
    except OSError:
        return None


def probe_proxmox() -> list[Series]:
    output = run(["pveversion"])
    if not output:
        return []
    manager, kernel = parse_pveversion(output)
    out = []
    if manager:
        out.append(Series("pve-manager", manager))
    if kernel:
        out.append(Series("kernel", kernel))
    return out


def probe_pbs() -> list[Series]:
    output = run(["proxmox-backup-manager", "version"])
    version = parse_pbs_version(output) if output else None
    return [Series("proxmox-backup-server", version)] if version else []


def probe_truenas() -> list[Series]:
    etc_version = read_file("/etc/version")
    midclt = run(["midclt", "call", "system.version"]) if shutil.which("midclt") else None
    if etc_version is None and midclt is None:
        return []
    version = parse_truenas_version(midclt, etc_version)
    return [Series("truenas", version)] if version else []


def probe_docker() -> list[Series]:
    if shutil.which("docker") is None:
        return []
    out = []
    output = run(["docker", "version", "--format", "{{json .}}"])
    version = parse_docker_version(output) if output else None
    if version:
        out.append(Series("docker", version))
    compose = run(["docker", "compose", "version", "--short"])
    compose_version = parse_leading_version(compose) if compose else None
    if compose_version:
        out.append(Series("docker-compose", compose_version))

    ids = run(["docker", "ps", "--quiet", "--no-trunc"])
    if ids is None or not ids.split():
        return out
    containers = run(["docker", "inspect", "--format", "{{.Id}} {{.Image}} {{.Config.Image}}", *ids.split()])
    if not containers:
        return out
    image_ids = sorted({line.split()[1] for line in containers.splitlines() if len(line.split()) == 3})
    images = run(
        ["docker", "image", "inspect", "--format", "{{.Id}} {{json .RepoTags}} {{json .RepoDigests}}", *image_ids]
    ) if image_ids else ""
    out.extend(parse_containers(containers, images or ""))
    return out


def probe_postgresql(packages: dict[str, str]) -> list[Series]:
    package_version = postgresql_package_version(packages)
    if package_version is None:
        return []
    output = None
    if shutil.which("runuser") and shutil.which("psql"):
        output = run(["runuser", "-u", "postgres", "--", "psql", "-XAtc", "SHOW server_version"])
    version = parse_postgres_server_version(output) if output else None
    return [Series("postgresql", version or package_version)]


def probe_ansible() -> list[Series]:
    output = run(["ansible", "--version"])
    version = parse_ansible_core_version(output) if output else None
    return [Series("ansible-core", version)] if version else []


def probe_node_exporter(binary: str) -> list[Series]:
    # Older releases print --version to stderr, newer ones to stdout.
    output = run([binary, "--version"], merge_stderr=True)
    version = parse_node_exporter_version(output) if output else None
    return [Series("node_exporter", version)] if version else []


def collect(node_exporter: str) -> tuple[list[Series], dict[str, int]]:
    """Every local series, and the apt hold state of the dpkg software."""
    dpkg = run(["dpkg-query", "-W", "-f", DPKG_FORMAT])
    packages = parse_dpkg(dpkg) if dpkg else {}
    held = dpkg_held(packages, parse_dpkg_held(dpkg)) if dpkg else {}
    series = [Series("python3", platform.python_version())]
    series += dpkg_series(packages)
    for probe in (probe_proxmox, probe_pbs, probe_truenas, probe_docker, probe_ansible):
        series += probe()
    series += probe_postgresql(packages)
    series += probe_node_exporter(node_exporter)
    return series, held


def collect_local(node_exporter: str) -> list[Series]:
    return collect(node_exporter)[0]


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--output", default=DEFAULT_OUTPUT, help="textfile to write; '-' for stdout")
    parser.add_argument("--node-exporter", default=DEFAULT_NODE_EXPORTER, help="node_exporter binary to ask for its version")
    parser.add_argument("--pfsense-json", help="read a pfSense /api/v2/system/version response from this file ('-' for stdin) instead of probing the local host")
    parser.add_argument("--opnsense-json", help="read an OPNsense /api/core/firmware/status response from this file ('-' for stdin)")
    parser.add_argument("--remote-host", default="core.home.arpa", help="host label for --pfsense-json and --opnsense-json")
    args = parser.parse_args(argv)

    now = time.time()
    if args.pfsense_json is not None and args.opnsense_json is not None:
        parser.error("--pfsense-json and --opnsense-json are exclusive")
    remote = args.pfsense_json if args.pfsense_json is not None else args.opnsense_json
    if remote is not None:
        text = sys.stdin.read() if remote == "-" else (read_file(remote) or "")
        name = "pfsense" if args.pfsense_json is not None else "opnsense"
        version = (parse_pfsense_version if name == "pfsense" else parse_opnsense_version)(text)
        series = [Series(name, version)] if version else []
        content = render(series, now, host=args.remote_host, success=1 if version else 0)
        status = 0 if version else 1
    else:
        series, held = collect(args.node_exporter)
        content = render(series, now, held=held)
        status = 0

    if args.output == "-":
        sys.stdout.write(content)
    else:
        write_atomically(args.output, content)
    return status


if __name__ == "__main__":
    sys.exit(main())
