"""Blacklisted security updates must be reported separately.

unattended_upgrades_pending_security counts every upgradable package from a
-security pocket, including the ones on the host's Package-Blacklist, which
unattended-upgrades will never install by design. On the load balancers
haproxy is blacklisted, so SecurityUpdatesPending fired on nginx1/nginx2 for
weeks (observed 2026-11-14 to 2026-12-08) and carried no signal. The collector
now also writes unattended_upgrades_pending_security_held, the subset that
matches the blacklist, so the alert can subtract it.

These tests render the real template and run it against a stub `apt`.
"""

from __future__ import annotations

import os
import re
import shlex
import stat
import subprocess
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory

import jinja2

REPO = Path(__file__).resolve().parents[1]
TEMPLATE = REPO / "roles" / "unattended_upgrades" / "templates" / "update-metrics.sh.j2"

# Shape copied from nginx1 on 2026-12-08 (`apt list --upgradable`).
HAPROXY = "haproxy/noble-updates,noble-security 2.8.30-0ubuntu0.24.04.2 amd64 [upgradable from: 2.8.16-0ubuntu0.24.04.3]"
HAPROXY_DOC = "haproxy-doc/noble-updates,noble-security 2.8.30-0ubuntu0.24.04.2 all [upgradable from: 2.8.16-0ubuntu0.24.04.3]"
OPENSSL = "openssl/noble-updates,noble-security 3.0.13-0ubuntu3.7 amd64 [upgradable from: 3.0.13-0ubuntu3.6]"
KERNEL = "linux-image-6.8.0-90-generic/noble-updates,noble-security 6.8.0-90.91 amd64 [upgradable from: 6.8.0-88.89]"
UPDATES_ONLY = "curl/noble-updates 8.5.0-2ubuntu10.7 amd64 [upgradable from: 8.5.0-2ubuntu10.6]"


def render(blacklist: list[str], textfile_dir: Path) -> str:
    env = jinja2.Environment(undefined=jinja2.StrictUndefined, keep_trailing_newline=True)
    env.filters["quote"] = shlex.quote  # Ansible's quote filter is shlex.quote
    template = env.from_string(TEMPLATE.read_text())
    return template.render(unattended_upgrades_blacklist=blacklist, node_exporter_textfile_dir=str(textfile_dir))


def run_collector(blacklist: list[str], upgradable: list[str]) -> dict[str, str]:
    with TemporaryDirectory() as tmp:
        tmp_path = Path(tmp)
        textfiles = tmp_path / "textfiles"
        bindir = tmp_path / "bin"
        bindir.mkdir()
        listing = "\n".join(["Listing...", *upgradable]) + "\n"
        apt = bindir / "apt"
        apt.write_text("#!/usr/bin/env bash\ncat <<'EOF'\n" + listing + "EOF\n")
        apt.chmod(apt.stat().st_mode | stat.S_IEXEC)
        script = tmp_path / "update-metrics.sh"
        script.write_text(render(blacklist, textfiles))
        env = {**os.environ, "PATH": f"{bindir}:{os.environ['PATH']}"}
        subprocess.run(["bash", str(script)], check=True, env=env, capture_output=True, text=True)
        prom = (textfiles / "unattended_upgrades.prom").read_text()
    return dict(re.findall(r"^(\w+) (\S+)$", prom, flags=re.MULTILINE))


class HeldSecurityUpdates(unittest.TestCase):
    def test_blacklisted_package_is_counted_as_held(self) -> None:
        metrics = run_collector(["haproxy", "keepalived"], [HAPROXY])
        self.assertEqual(metrics["unattended_upgrades_pending_security"], "1")
        self.assertEqual(metrics["unattended_upgrades_pending_security_held"], "1")

    def test_glob_entry_matches_like_unattended_upgrades(self) -> None:
        metrics = run_collector(["linux-image-*", "linux-headers-*"], [KERNEL, OPENSSL])
        self.assertEqual(metrics["unattended_upgrades_pending_security"], "2")
        self.assertEqual(metrics["unattended_upgrades_pending_security_held"], "1")

    def test_exact_entry_does_not_match_a_longer_name(self) -> None:
        metrics = run_collector(["haproxy"], [HAPROXY_DOC])
        self.assertEqual(metrics["unattended_upgrades_pending_security_held"], "0")

    def test_unblacklisted_update_still_counts_as_actionable(self) -> None:
        metrics = run_collector(["haproxy"], [OPENSSL])
        self.assertEqual(metrics["unattended_upgrades_pending_security"], "1")
        self.assertEqual(metrics["unattended_upgrades_pending_security_held"], "0")

    def test_empty_blacklist_and_non_security_updates(self) -> None:
        metrics = run_collector([], [UPDATES_ONLY])
        self.assertEqual(metrics["unattended_upgrades_pending_security"], "0")
        self.assertEqual(metrics["unattended_upgrades_pending_security_held"], "0")
        self.assertEqual(metrics["apt_upgrades_pending_total"], "1")

    def test_nothing_upgradable(self) -> None:
        metrics = run_collector(["haproxy"], [])
        self.assertEqual(metrics["unattended_upgrades_pending_security"], "0")
        self.assertEqual(metrics["unattended_upgrades_pending_security_held"], "0")


if __name__ == "__main__":
    unittest.main()
