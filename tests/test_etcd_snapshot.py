"""The daily etcd snapshot must leave an encrypted, restorable file off the node,
and must say when it did not.

These tests render the real templates and run the script against a stub `ctr`
that stands in for the etcd tools. openssl is the real one. A run against a live
etcd member is not covered here.
"""

from __future__ import annotations

import os
import re
import shutil
import subprocess
import time
from pathlib import Path

import jinja2
import pytest
import yaml

REPO = Path(__file__).resolve().parents[1]
ROLE = REPO / "roles" / "k8s" / "etcd_snapshot"
DEFAULTS = yaml.safe_load((ROLE / "defaults" / "main.yml").read_text())
NODES = ["k8cluster3", "k8cluster1", "k8cluster2"]
SECRET = b"kubernetes secret in clear text"
IMAGE = "registry.k8s.io/etcd:3.5.24-0"

# Records every call, then plays etcdctl or etcdutl on the mounted work dir.
CTR = r"""
echo "$*" >> "$STUB_LOG"
[ "$3" = run ] || exit 0
for a in "$@"; do case "$a" in *dst=/work,*) work="${a#type=bind,src=}"; work="${work%%,*}";; esac; done
case " $* " in
  *" etcdctl "*)
    [ -z "${STUB_EMPTY:-}" ] || exit 0
    printf '%s' "$STUB_SECRET" > "$work/snapshot.db"
    exit "${STUB_SAVE_RC:-0}" ;;
  *" etcdutl "*)
    printf '{"hash":1,"revision":2,"totalKey":%s,"totalSize":4}\n' "${STUB_KEYS:-1500}"
    exit "${STUB_STATUS_RC:-0}" ;;
esac
"""


def _render(name: str, **variables) -> str:
    env = jinja2.Environment(undefined=jinja2.StrictUndefined, keep_trailing_newline=True)
    env.filters["basename"] = os.path.basename  # an Ansible filter, not a Jinja one
    return env.from_string((ROLE / "templates" / name).read_text()).render(
        **{"ansible_managed": "managed", **DEFAULTS, **variables}
    )


@pytest.fixture(scope="session")
def keypair(tmp_path_factory) -> tuple[Path, Path]:
    root = tmp_path_factory.mktemp("recipient")
    cert, key = root / "cert.pem", root / "key.pem"
    subprocess.run(
        ["openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "2",
         "-subj", "/CN=etcd-snapshot", "-keyout", str(key), "-out", str(cert)],
        check=True, capture_output=True,
    )  # fmt: skip
    return cert, key


class Snapshot:
    def __init__(self, root: Path, cert: Path):
        self.target = root / "target"
        self.target.mkdir()
        self.dir = self.target / "etcd" / "testhost"
        self.work = root / "work"
        (root / "textfiles").mkdir()
        self.prom = root / "textfiles" / "etcd_snapshot.prom"
        self.log = root / "ctr.log"
        self.log.touch()
        self.cert = root / "cert.pem"
        shutil.copy(cert, self.cert)
        manifest = root / "etcd.yaml"
        manifest.write_text(f"spec:\n  containers:\n  - command:\n    - etcd\n    image: {IMAGE}\n    name: etcd\n")
        self.bin = root / "bin"
        self.bin.mkdir()
        self.stub("ctr", CTR)
        self.stub("mountpoint", "exit ${STUB_NOT_MOUNTED:-0}")
        self.stub("hostname", "echo testhost")
        self.script = root / "etcd-snapshot.sh"
        self.script.write_text(
            _render(
                "etcd-snapshot.sh.j2",
                k8s_etcd_snapshot_mount_point=str(self.target),
                k8s_etcd_snapshot_work_dir=str(self.work),
                k8s_etcd_snapshot_manifest=str(manifest),
                k8s_etcd_snapshot_cert_file=str(self.cert),
                k8s_etcd_snapshot_metrics_file=str(self.prom),
            )
        )

    def stub(self, name: str, body: str) -> None:
        path = self.bin / name
        path.write_text(f"#!/usr/bin/env bash\n{body}\n")
        path.chmod(0o755)

    def run(self, **env: str):
        return subprocess.run(
            ["bash", str(self.script)],
            env={
                "PATH": f"{self.bin}:{os.environ['PATH']}",
                "STUB_LOG": str(self.log),
                "STUB_SECRET": SECRET.decode(),
                **env,
            },
            capture_output=True, text=True, timeout=60, check=False,
        )  # fmt: skip

    def metric(self, name: str) -> int:
        match = re.search(rf"^{name} (\d+)$", self.prom.read_text(), re.M)
        assert match, f"{name} missing from:\n{self.prom.read_text()}"
        return int(match.group(1))

    def stored(self) -> list[Path]:
        return sorted(self.dir.iterdir()) if self.dir.exists() else []

    def old_file(self, name: str, days: int) -> Path:
        self.dir.mkdir(parents=True, exist_ok=True)
        path = self.dir / name
        path.write_text("old")
        stamp = time.time() - days * 86400
        os.utime(path, (stamp, stamp))
        return path


@pytest.fixture
def snapshot(tmp_path: Path, keypair) -> Snapshot:
    return Snapshot(tmp_path, keypair[0])


def test_good_run_stores_one_restorable_encrypted_file(snapshot: Snapshot, keypair, tmp_path: Path):
    result = snapshot.run()
    assert result.returncode == 0, result.stderr
    (stored,) = snapshot.stored()
    assert re.fullmatch(r"etcd_\d{8}_\d{6}\.db\.cms", stored.name)
    assert SECRET not in stored.read_bytes()
    restored = tmp_path / "restored.db"
    subprocess.run(
        ["openssl", "cms", "-decrypt", "-binary", "-inform", "DER",
         "-in", str(stored), "-inkey", str(keypair[1]), "-out", str(restored)],
        check=True, capture_output=True,
    )  # fmt: skip
    assert restored.read_bytes() == SECRET
    assert snapshot.metric("etcd_snapshot_last_run_success") == 1
    assert snapshot.metric("etcd_snapshot_size_bytes") == len(SECRET)
    assert snapshot.metric("etcd_snapshot_files") == 1
    assert abs(snapshot.metric("etcd_snapshot_last_success_timestamp_seconds") - time.time()) < 60
    assert snapshot.prom.stat().st_mode & 0o777 == 0o644
    assert [p.name for p in snapshot.prom.parent.iterdir()] == ["etcd_snapshot.prom"]


def test_tools_come_from_the_running_image_and_certs_are_read_only(snapshot: Snapshot):
    snapshot.run()
    runs = [line for line in snapshot.log.read_text().splitlines() if " run " in line]
    assert len(runs) == 2
    for line in runs:
        assert f" {IMAGE} etcd-snapshot etcd" in line
        assert "src=/etc/kubernetes/pki/etcd,dst=/pki,options=rbind:ro" in line
    assert "snapshot save" in runs[0] and "etcdutl snapshot status" in runs[1]


FAILURES = [
    {"STUB_NOT_MOUNTED": "1"},
    {"STUB_SAVE_RC": "1"},
    {"STUB_EMPTY": "1"},
    {"STUB_STATUS_RC": "1"},
    {"STUB_KEYS": "0"},
]


@pytest.mark.parametrize("env", FAILURES, ids=lambda env: next(iter(env)))
def test_failed_run_stores_nothing_prunes_nothing_and_ages(snapshot: Snapshot, env: dict[str, str]):
    expired = snapshot.old_file("etcd_20200101_000000.db.cms", 400)
    snapshot.prom.write_text("etcd_snapshot_last_success_timestamp_seconds 1700000000\n")
    result = snapshot.run(**env)
    assert result.returncode == 1
    assert "ERROR" in result.stderr
    assert snapshot.stored() == [expired]
    assert snapshot.metric("etcd_snapshot_last_run_success") == 0
    assert snapshot.metric("etcd_snapshot_last_success_timestamp_seconds") == 1700000000


@pytest.mark.parametrize("cert", ["", "not a certificate\n"])
def test_unusable_certificate_never_stores_clear_text(snapshot: Snapshot, cert: str):
    snapshot.cert.write_text(cert)
    assert snapshot.run().returncode == 1
    assert snapshot.stored() == []
    assert snapshot.metric("etcd_snapshot_last_run_success") == 0


def test_damaged_copy_is_not_kept(snapshot: Snapshot):
    snapshot.stub("cp", 'head -c 10 "$1" > "$2"')
    assert snapshot.run().returncode == 1
    assert snapshot.stored() == []


@pytest.mark.parametrize("env", [{}, *FAILURES], ids=lambda env: next(iter(env), "good"))
def test_clear_text_never_outlives_the_run(snapshot: Snapshot, env: dict[str, str]):
    snapshot.run(**env)
    assert not snapshot.work.exists() or list(snapshot.work.iterdir()) == []


def test_leftover_container_is_removed_before_and_after(snapshot: Snapshot):
    snapshot.run()
    calls = [line.split()[2:4] for line in snapshot.log.read_text().splitlines()]
    assert calls[:2] == calls[-2:] == [["tasks", "rm"], ["containers", "rm"]]


def test_success_prunes_only_own_files_past_retention(snapshot: Snapshot):
    expired = snapshot.old_file("etcd_20200101_000000.db.cms", 16)
    partial = snapshot.old_file("etcd_20200101_000001.db.cms.partial", 16)
    recent = snapshot.old_file("etcd_20200103_000000.db.cms", 13)
    unrelated = snapshot.old_file("notes.txt", 400)
    assert snapshot.run().returncode == 0
    assert not expired.exists() and not partial.exists()
    assert recent.exists() and unrelated.exists()
    assert snapshot.metric("etcd_snapshot_files") == 2


def test_nodes_never_share_a_slot():
    slots = [
        re.search(r"^OnCalendar=(.*)$", _render(
            "etcd-snapshot.timer.j2", groups={"k8s": NODES}, inventory_hostname=node), re.M).group(1)
        for node in sorted(NODES)
    ]  # fmt: skip
    assert slots == ["*-*-* 05:15:00 UTC", "*-*-* 06:15:00 UTC", "*-*-* 07:15:00 UTC"]


def test_service_has_a_timeout_and_survives_a_failed_mount():
    unit = _render("etcd-snapshot.service.j2")
    assert re.search(r"^TimeoutStartSec=\d+$", unit, re.M)
    assert DEFAULTS["k8s_etcd_snapshot_mount_unit"] in re.search(r"^Wants=(.*)$", unit, re.M).group(1)
    assert "Requires" not in re.sub(r"^#.*$", "", unit, flags=re.M)


@pytest.mark.skipif(not shutil.which("systemd-escape"), reason="needs systemd-escape")
def test_mount_unit_matches_the_mount_point():
    escaped = subprocess.run(
        ["systemd-escape", "-p", "--suffix=mount", DEFAULTS["k8s_etcd_snapshot_mount_point"]],
        check=True, capture_output=True, text=True,
    ).stdout.strip()  # fmt: skip
    assert escaped == DEFAULTS["k8s_etcd_snapshot_mount_unit"]


def test_role_is_off_without_a_certificate_and_only_for_etcd_members():
    assert DEFAULTS["k8s_etcd_snapshot_recipient_cert"] == ""
    tasks = yaml.safe_load((ROLE / "tasks" / "main.yml").read_text())
    assert [set(t) & {"block", "ansible.builtin.stat"} for t in tasks] == [{"ansible.builtin.stat"}, {"block"}]
    assert tasks[1]["when"] == [
        "etcd_snapshot_member.stat.exists",
        "k8s_etcd_snapshot_recipient_cert | length > 0",
    ]


def test_vm_baseline_applies_the_role_to_the_k8s_group_only():
    (play,) = yaml.safe_load((REPO / "playbooks" / "vm_baseline.yml").read_text())
    (entry,) = [r for r in play["roles"] if isinstance(r, dict) and r["role"] == "k8s/etcd_snapshot"]
    assert entry["when"] == "'k8s' in group_names"
