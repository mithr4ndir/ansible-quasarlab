"""The TrueNAS 25.x patch for freenas-proxmox 2.4.0 FreeNAS.pm.

The role installs the stock module and then applies this patch. These tests
apply it to the stock 2.4.0-1 file with GNU patch, the tool ansible.posix.patch
runs, and check the result is the hot patch that was live on both nodes on
2026-12-14 (md5 afdf5bcd...), that it is idempotent, and that the plugin's
version parse now selects the v2.0 API for 25.x version strings.
"""
from __future__ import annotations

import hashlib
import re
import shutil
import subprocess
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[1]
ROLE = ROOT / "roles/pve/freenas_iscsi"
PATCH = ROLE / "files/FreeNAS.pm-truenas-25.patch"
STOCK = ROOT / "tests/fixtures/freenas_proxmox/FreeNAS.pm-2.4.0-1"
STOCK_MD5 = "7b25888cb7c03ca8ccaa634423508010"
LIVE_MD5 = "afdf5bcdfd8352df18f6a6d8bfce1fec"

needs_patch = pytest.mark.skipif(shutil.which("patch") is None, reason="GNU patch not installed")
needs_perl = pytest.mark.skipif(shutil.which("perl") is None, reason="perl not installed")


def md5(path: Path) -> str:
    return hashlib.md5(path.read_bytes()).hexdigest()


def run_patch(target: Path, *args: str) -> subprocess.CompletedProcess:
    with PATCH.open("rb") as fh:
        return subprocess.run(["patch", "-s", *args, str(target)], stdin=fh, capture_output=True)


@pytest.fixture
def patched(tmp_path: Path) -> Path:
    target = tmp_path / "FreeNAS.pm"
    shutil.copy(STOCK, target)
    assert run_patch(target).returncode == 0
    return target


def test_fixture_is_the_stock_module():
    assert md5(STOCK) == STOCK_MD5


@needs_patch
def test_patch_yields_the_live_hot_patch(patched: Path):
    assert md5(patched) == LIVE_MD5


@needs_patch
def test_patched_file_counts_as_applied(patched: Path):
    # ansible.posix.patch treats a clean reverse dry run as "already applied".
    assert run_patch(patched, "--dry-run", "-R").returncode == 0
    # And a forward apply on the patched file must not succeed silently.
    assert run_patch(patched, "--dry-run", "-N").returncode != 0


@needs_patch
def test_stock_file_is_not_counted_as_applied(tmp_path: Path):
    target = tmp_path / "FreeNAS.pm"
    shutil.copy(STOCK, target)
    assert run_patch(target, "--dry-run", "-R").returncode != 0


VERSION_PARSE = r"""
my ($result) = @ARGV;
my ($product_name, $truenas_version, $truenas_release_type) = (undef, undef, "Production");
%s
my $api = (defined($truenas_version) && $truenas_version >= 11030100) ? "v2.0" : "v1.0";
print "$product_name $api " . ($truenas_version // "undef") . "\n";
"""


def version_block(text: str) -> str:
    start = text.index("        if ($result =~ /^(TrueNAS|FreeNAS)-")
    end = text.index('syslog("error", (caller(0))[3] . " : Could not parse')
    end = text.index("}", end) + 1
    return text[start:end].replace("syslog(", "0 && syslog(")


def parse(path: Path, version: str) -> str:
    script = VERSION_PARSE % version_block(path.read_text())
    out = subprocess.run(["perl", "-e", script, version], capture_output=True, text=True, check=True)
    return out.stdout.strip()


@needs_patch
@needs_perl
@pytest.mark.parametrize(
    "version,expected",
    [
        ("TrueNAS-25.04.2.6", "TrueNAS v2.0 25040206"),
        ("TrueNAS-25.10.8", "TrueNAS v2.0 25100800"),
        ("TrueNAS-13.0-U6.8", "TrueNAS v2.0 13000608"),
        ("TrueNAS-SCALE-24.10.2", "TrueNAS-SCALE v2.0 24100200"),
    ],
)
def test_patched_parse_selects_v2(patched: Path, version: str, expected: str):
    assert parse(patched, version) == expected


@needs_perl
def test_stock_parse_falls_back_to_v1_on_25x():
    # The defect: stock 2.4.0 cannot parse a 25.x version and stays on v1.0.
    assert parse(STOCK, "TrueNAS-25.10.8") == "Unknown v1.0 undef"


def test_patched_probe_uses_v2_api(patched: Path):
    assert "my $apiping = '/api/v2.0/system/version';" in patched.read_text()


def test_role_installs_without_overwriting_then_patches():
    tasks = yaml.safe_load((ROLE / "tasks/plugin_v2.yml").read_text())
    names = [t.get("name") for t in tasks]
    install = tasks[names.index("Install FreeNAS.pm LunCmd module")]
    patch = tasks[names.index("Patch FreeNAS.pm for the TrueNAS 25.x API")]
    assert names.index("Patch FreeNAS.pm for the TrueNAS 25.x API") > names.index("Install FreeNAS.pm LunCmd module")
    # Without force: false the copy reverts the patch every hourly run.
    assert install["ansible.builtin.copy"]["force"] is False
    assert patch["ansible.posix.patch"] == {
        "src": "FreeNAS.pm-truenas-25.patch",
        "dest": "{{ freenas_module_dest }}",
    }
    assert patch["notify"] == "Restart PVE services"
