"""The Kubernetes apt key is fetched again before the copy on disk expires.

On 2026-12-29 the installed copy ended. The vendor had long published the same
key with a later end date, but nothing here ever fetched it again.
"""

from __future__ import annotations

import shutil
import subprocess
import sys
from pathlib import Path

import pytest
import yaml

ROLE = Path(__file__).resolve().parents[1]
REPO = ROLE.parents[1]
SCRIPT = REPO / "roles/cmd_center/files/apt_pinned_key.py"
TASKS = yaml.safe_load((ROLE / "tasks/main.yml").read_text())
DEFAULTS = yaml.safe_load((ROLE / "defaults/main.yml").read_text())

needs_gpg = pytest.mark.skipif(shutil.which("gpg") is None, reason="gpg not installed")


def gpg(home: Path, *args: str) -> bytes:
    return subprocess.run(["gpg", "--homedir", str(home), "--batch", "--quiet", "--pinentry-mode", "loopback",
                           "--passphrase", "", *args], check=True, capture_output=True).stdout


def run(*args: object) -> subprocess.CompletedProcess[str]:
    return subprocess.run([sys.executable, str(SCRIPT), *map(str, args)], capture_output=True, text=True, check=False)


@pytest.fixture
def vendor(tmp_path):
    """One key exported twice: ending in 10 days, then extended by the vendor."""
    home = tmp_path / "vendor"
    home.mkdir(mode=0o700)
    gpg(home, "--quick-generate-key", "test@example.invalid", "ed25519", "sign", "10d")
    listing = gpg(home, "--with-colons", "--list-keys").decode()
    fingerprint = next(line.split(":")[9] for line in listing.splitlines() if line.startswith("fpr"))
    old, new = tmp_path / "old.asc", tmp_path / "new.asc"
    old.write_bytes(gpg(home, "--armor", "--export", fingerprint))
    gpg(home, "--quick-set-expire", fingerprint, "800d")
    new.write_bytes(gpg(home, "--armor", "--export", fingerprint))
    subprocess.run(["gpgconf", "--homedir", str(home), "--kill", "all"], check=False)
    return fingerprint, old, new


@needs_gpg
def test_same_key_is_renewed_before_it_ends(vendor, tmp_path):
    fingerprint, old, new = vendor
    keyring = tmp_path / "keyring.gpg"
    pin = ("--keyring", keyring, "--fingerprint", fingerprint)
    assert run("install", "--source", old, *pin).returncode == 0

    assert run("check", *pin).returncode == 0
    assert run("check", *pin, "--renew-before-days", 5).returncode == 0
    due = run("check", *pin, "--renew-before-days", 30)
    assert due.returncode == 1 and due.stdout.startswith("expiring:")

    # Not extended by the vendor yet: nothing to report as a change.
    before = keyring.stat().st_ino
    assert run("install", "--source", old, *pin).stdout.startswith("unchanged:")
    assert keyring.stat().st_ino == before

    assert "changed:" in run("install", "--source", new, *pin).stdout
    assert run("check", *pin, "--renew-before-days", 30).returncode == 0


@needs_gpg
def test_another_key_is_refused(vendor, tmp_path):
    _, old, _ = vendor
    keyring = tmp_path / "keyring.gpg"
    refused = run("install", "--source", old, "--keyring", keyring, "--fingerprint", "A" * 40)
    assert refused.returncode == 3
    assert not keyring.exists()


def test_role_checks_the_end_date_and_only_then_downloads():
    (check,) = [t for t in TASKS if t.get("register") == "kubernetes_apt_key_check"]
    assert "--renew-before-days" in check["ansible.builtin.script"]["cmd"]
    (renew,) = [t for t in TASKS if "block" in t]
    assert renew["when"] == "kubernetes_apt_key_check.rc == 1"
    assert DEFAULTS["kubernetes_apt_key_renew_before_days"] >= 14
    assert (ROLE / "../cmd_center/files/apt_pinned_key.py").resolve() == SCRIPT


def test_baseline_renews_before_its_first_cache_update():
    tasks = yaml.safe_load((REPO / "roles/common/vm_baseline/tasks/main.yml").read_text())
    renew = [i for i, t in enumerate(tasks)
             if t.get("ansible.builtin.include_role", {}).get("name") == "kubernetes_apt_key"]
    apt = [i for i, t in enumerate(tasks) if "ansible.builtin.apt" in t]
    assert len(renew) == 1 and renew[0] < apt[0]


@pytest.mark.parametrize("path", ["roles/common/apps/kubectl", "roles/k8s/kube_pkg"])
def test_no_role_downloads_the_key_by_itself(path):
    text = (REPO / path / "tasks/main.yml").read_text()
    assert "kubernetes_apt_key" in text
    assert "Release.key" not in text
