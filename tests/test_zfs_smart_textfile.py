"""A failing disk must still produce metrics.

`smartctl` reports a failed overall-health check by setting bit 3 of its exit
status, while still printing the health and attribute data. The exporter used to
guard the call with `|| continue`, so it skipped precisely the disks it exists to
catch, and its own `smart_device_health 0` branch was unreachable: the metric
could only ever be 1 or absent. A drive that silently stops being reported looks
identical to a healthy one on a dashboard, which matters here because the tank
pool has three drives actively dropping off the SATA bus.
"""

from __future__ import annotations

import os
import subprocess
import textwrap
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory

REPO = Path(__file__).resolve().parents[1]
SCRIPT = REPO / "roles" / "truenas" / "files" / "zfs-smart-textfile.sh"

FAILING = """\
smartctl 7.4 2023-08-01 r5530 [x86_64-linux] (local build)

Device Model:     Inland IB24AK 1TB
Serial Number:    VE1R9204ABCD
SMART support is: Enabled

SMART overall-health self-assessment test result: FAILED!
Drive failure expected in less than 24 hours.

ID# ATTRIBUTE_NAME          FLAG     VALUE WORST THRESH TYPE      UPDATED  WHEN_FAILED RAW_VALUE
  9 Power_On_Hours          0x0032   099   099   000    Old_age   Always       -       4211
5 Reallocated_Sector_Ct     0x0033   001   001   036    Pre-fail  Always   FAILING_NOW  1288
194 Temperature_Celsius     0x0022   065   045   000    Old_age   Always       -       41
199 CRC_Error_Count         0x003e   200   200   000    Old_age   Always       -       7
"""

# smartctl exit bit 2 (4): "some SMART or other ATA command to the disk failed".
# It still prints the banner and identity block, so stdout is non-empty while
# carrying no overall-health line and no attribute table.
PARTIAL = """\
smartctl 7.4 2023-08-01 r5530 [x86_64-linux] (local build)

Device Model:     Inland IB24AK 1TB
Serial Number:    VE1R9204ABCD

Read SMART Data failed: scsi error badly formed scsi parameters
"""

# SCSI/SAS wording. These also appear as /dev/sdX.
SCSI_OK = """\
smartctl 7.4 2023-08-01 r5530 [x86_64-linux] (local build)

Device Model:     SEAGATE ST4000NM0023
Serial Number:    Z1Z3ABCD
SMART support is: Enabled

SMART Health Status: OK

ID# ATTRIBUTE_NAME          FLAG     VALUE WORST THRESH TYPE      UPDATED  WHEN_FAILED RAW_VALUE
  9 Power_On_Hours          0x0032   099   099   000    Old_age   Always       -       8100
"""

# Exit bit 3 set while the printed line still says PASSED. The bit is
# authoritative, so health must be 0 regardless of the text.
CONTRADICTORY = FAILING.replace(
    "SMART overall-health self-assessment test result: FAILED!",
    "SMART overall-health self-assessment test result: PASSED",
)

# Exit bit 2 set while the health verdict and attributes DID arrive: one ATA
# subcommand failed, the rest succeeded. This is the case Codex raised against
# #209, and the one that distinguishes skipping on bit 2 from not skipping.
PARTIAL_WITH_VERDICT = """\
smartctl 7.4 2023-08-01 r5530 [x86_64-linux] (local build)

Device Model:     Inland IB24AK 1TB
Serial Number:    VE1R9204ABCD
SMART support is: Enabled

SMART overall-health self-assessment test result: PASSED

ID# ATTRIBUTE_NAME          FLAG     VALUE WORST THRESH TYPE      UPDATED  WHEN_FAILED RAW_VALUE
  9 Power_On_Hours          0x0032   099   099   000    Old_age   Always       -       4211
199 CRC_Error_Count         0x003e   200   200   000    Old_age   Always       -       3

Read SMART Error Log failed: scsi error badly formed scsi parameters
"""

HEALTHY = FAILING.replace(
    "SMART overall-health self-assessment test result: FAILED!",
    "SMART overall-health self-assessment test result: PASSED",
).replace("Serial Number:    VE1R9204ABCD", "Serial Number:    VE1R9004WXYZ")


def samples(out: str, metric: str) -> list[str]:
    """Sample lines for a metric, ignoring `# HELP`/`# TYPE` headers.

    Asserting with `metric in out` is vacuous here: the script prints every
    HELP/TYPE header unconditionally before the device loop, so the bare name
    is present even when the disk was skipped entirely.
    """
    return [l for l in out.splitlines() if l.startswith(f"{metric}{{")]


class Harness:
    """Runs the real script against a stub smartctl and fake device nodes."""

    def __init__(self, tmp: str, stdout: str, exit_code: int):
        self.tmp = Path(tmp)
        bin_dir = self.tmp / "bin"
        dev_dir = self.tmp / "dev"
        self.out_dir = self.tmp / "out"
        for d in (bin_dir, dev_dir, self.out_dir):
            d.mkdir(parents=True, exist_ok=True)
        (dev_dir / "sda").touch()

        smartctl = bin_dir / "smartctl"
        smartctl.write_text(
            textwrap.dedent(
                f"""\
                #!/bin/sh
                cat <<'SMARTOUT'
                {textwrap.indent(stdout, '                ').lstrip()}
                SMARTOUT
                exit {exit_code}
                """
            ).replace("\n                ", "\n")
        )
        smartctl.chmod(0o755)
        # zpool is absent on the test host; stub it so the pool loop is a no-op.
        zpool = bin_dir / "zpool"
        zpool.write_text("#!/bin/sh\nexit 0\n")
        zpool.chmod(0o755)

        self.env = dict(os.environ)
        self.env["PATH"] = f"{bin_dir}:{self.env['PATH']}"
        self.env["TEXTFILE_DIR"] = str(self.out_dir)
        self.env["SMART_DEV_GLOB"] = f"{dev_dir}/sd?"

    def run(self) -> str:
        proc = subprocess.run(
            ["bash", str(SCRIPT)], env=self.env, capture_output=True, text=True, timeout=60
        )
        assert proc.returncode == 0, f"script failed: {proc.stderr}"
        written = self.out_dir / "zfs_smart.prom"
        assert written.exists(), (
            f"nothing written to the configured TEXTFILE_DIR; stderr: {proc.stderr}"
        )
        return written.read_text()


class FailingDiskTests(unittest.TestCase):
    def test_failing_disk_reports_health_zero(self):
        """exit bit 3 set (8) plus real output: the disk must NOT be skipped."""
        with TemporaryDirectory() as tmp:
            out = Harness(tmp, FAILING, 8).run()
        health = samples(out, "smart_device_health")
        self.assertTrue(
            health,
            "the failing disk produced no health SAMPLE, so a dying drive is "
            "indistinguishable from a healthy one",
        )
        self.assertTrue(
            all(l.endswith(" 0") for l in health), f"expected health 0, got {health}"
        )

    def test_failing_disk_still_reports_attributes(self):
        with TemporaryDirectory() as tmp:
            out = Harness(tmp, FAILING, 8).run()
        for metric in (
            "smart_reallocated_sector_count",
            "smart_power_on_hours",
            "smart_crc_error_count",
        ):
            with self.subTest(metric=metric):
                self.assertTrue(
                    samples(out, metric),
                    f"{metric} has no sample line; the failing disk was skipped",
                )


class UnreachableDeviceTests(unittest.TestCase):
    def test_open_failure_is_reported_not_silent(self):
        """bit 1 (2) with no output: nothing to parse, but say so explicitly."""
        with TemporaryDirectory() as tmp:
            out = Harness(tmp, "", 2).run()
        ok = samples(out, "smart_scrape_ok")
        self.assertTrue(ok, "an unreadable device emitted no collect_ok sample")
        self.assertTrue(
            all(l.endswith(" 0") for l in ok),
            f"a device we could not read must report scrape_ok 0, got {ok}",
        )
        self.assertNotIn(
            "smart_device_health{", out,
            "must not invent a health value for a device that never answered",
        )


class HealthyDiskTests(unittest.TestCase):
    def test_healthy_disk_still_reports_one(self):
        """Guard against 'fixing' the bug by reporting 0 for everything."""
        with TemporaryDirectory() as tmp:
            out = Harness(tmp, HEALTHY, 0).run()
        health = samples(out, "smart_device_health")
        self.assertTrue(health, "healthy disk emitted no health sample")
        self.assertTrue(
            all(l.endswith(" 1") for l in health), f"expected health 1, got {health}"
        )


class ConfiguredDirectoryTests(unittest.TestCase):
    def test_script_honours_the_configured_textfile_dir(self):
        """The role's truenas_textfile_dir must reach the script, or the
        documented override produces no metrics."""
        with TemporaryDirectory() as tmp:
            h = Harness(tmp, HEALTHY, 0)
            h.run()
            self.assertTrue((h.out_dir / "zfs_smart.prom").exists())

    def test_service_unit_passes_the_configured_dir(self):
        unit = (REPO / "roles" / "truenas" / "templates"
                / "zfs-smart-textfile.service.j2").read_text()
        self.assertIn(
            "TEXTFILE_DIR={{ truenas_textfile_dir }}", unit,
            "the service must pass truenas_textfile_dir through, since the script "
            "is copied verbatim from files/ and cannot template it",
        )


class PartialOutputTests(unittest.TestCase):
    """Exit bit 2: output present, health data absent.

    Reported by Codex on #211. Non-empty stdout is not proof of a successful
    collection, and claiming success here would recreate the original silent
    hole: a disk whose SMART commands are failing would look collected and
    simply have no health sample, which nothing alerts on.
    """

    def test_partial_output_is_not_a_successful_collection(self):
        with TemporaryDirectory() as tmp:
            out = Harness(tmp, PARTIAL, 4).run()
        ok = samples(out, "smart_scrape_ok")
        self.assertTrue(ok, "no collect_ok sample emitted at all")
        self.assertTrue(
            all(l.endswith(" 0") for l in ok),
            f"banner-only output must not count as a usable scrape, got {ok}",
        )

    def test_partial_output_invents_no_health_value(self):
        with TemporaryDirectory() as tmp:
            out = Harness(tmp, PARTIAL, 4).run()
        self.assertFalse(
            samples(out, "smart_device_health"),
            "must not report a health value when the health line is absent",
        )

    def test_partial_output_does_not_claim_smart_is_disabled(self):
        """An unreadable support line is unknown, not 'SMART is off'."""
        with TemporaryDirectory() as tmp:
            out = Harness(tmp, PARTIAL, 4).run()
        self.assertFalse(
            samples(out, "smart_enabled"),
            "claimed smart_enabled 0 when the support line could not be read",
        )


class ExitBitAuthorityTests(unittest.TestCase):
    """Exit bit 3 outranks the printed wording.

    Taken from the sibling PR #209, which trusts the bitmask rather than the
    text because the wording differs between ATA and SCSI. A disk can report
    DISK FAILING in its exit status while the parsed line still reads PASSED.
    """

    def test_bit_three_wins_over_a_passed_line(self):
        with TemporaryDirectory() as tmp:
            out = Harness(tmp, CONTRADICTORY, 8).run()
        health = samples(out, "smart_device_health")
        self.assertTrue(health, "no health sample emitted")
        self.assertTrue(
            all(l.endswith(" 0") for l in health),
            f"exit bit 3 says DISK FAILING; the printed PASSED must not win: {health}",
        )

    def test_bit_three_counts_as_a_successful_collection(self):
        """We did get a verdict, so this is not a collection failure."""
        with TemporaryDirectory() as tmp:
            out = Harness(tmp, CONTRADICTORY, 8).run()
        ok = samples(out, "smart_scrape_ok")
        self.assertTrue(all(l.endswith(" 1") for l in ok), f"expected scrape_ok 1, got {ok}")


class ScsiWordingTests(unittest.TestCase):
    def test_scsi_health_status_ok_is_healthy(self):
        """A SAS disk must not look like a permanent collection failure."""
        with TemporaryDirectory() as tmp:
            out = Harness(tmp, SCSI_OK, 0).run()
        health = samples(out, "smart_device_health")
        self.assertTrue(health, "SCSI wording produced no health sample at all")
        self.assertTrue(
            all(l.endswith(" 1") for l in health), f"expected health 1, got {health}"
        )
        ok = samples(out, "smart_scrape_ok")
        self.assertTrue(
            all(l.endswith(" 1") for l in ok),
            f"SCSI disk wrongly reported as a failed collection: {ok}",
        )


class Bit2WithVerdictTests(unittest.TestCase):
    """Bit 2 must not discard a disk whose health verdict arrived.

    smartctl sets bit 2 for "some SMART or ATA command failed", which includes a
    single subcommand such as the error-log read failing while the overall-health
    check and the attribute table both came back fine. Treating bit 2 as fatal
    drops that disk entirely, which is a smaller instance of the very drop this
    exporter was fixed for. Reported by Codex against #209 and merged unaddressed.
    """

    def test_a_disk_with_a_verdict_is_not_discarded(self):
        with TemporaryDirectory() as tmp:
            out = Harness(tmp, PARTIAL_WITH_VERDICT, 4).run()
        health = samples(out, "smart_device_health")
        self.assertTrue(
            health,
            "bit 2 discarded a disk whose overall-health verdict was present; "
            "one failed subcommand must not cost us the whole device",
        )
        self.assertTrue(
            all(l.endswith(" 1") for l in health), f"expected health 1, got {health}"
        )

    def test_its_attributes_survive_too(self):
        with TemporaryDirectory() as tmp:
            out = Harness(tmp, PARTIAL_WITH_VERDICT, 4).run()
        for metric in ("smart_power_on_hours", "smart_crc_error_count"):
            with self.subTest(metric=metric):
                self.assertTrue(
                    samples(out, metric),
                    f"{metric} lost because bit 2 skipped the device",
                )

    def test_it_counts_as_a_usable_scrape(self):
        with TemporaryDirectory() as tmp:
            out = Harness(tmp, PARTIAL_WITH_VERDICT, 4).run()
        ok = samples(out, "smart_scrape_ok")
        self.assertTrue(all(l.endswith(" 1") for l in ok), f"expected scrape_ok 1, got {ok}")

    def test_the_device_is_counted_in_devices_total(self):
        """smart_devices_total drives the SmartDevicesNone alert, so a disk we
        can read must be counted even when a subcommand failed."""
        with TemporaryDirectory() as tmp:
            out = Harness(tmp, PARTIAL_WITH_VERDICT, 4).run()
        total = [l for l in out.splitlines() if l.startswith("smart_devices_total")]
        self.assertTrue(total, "no smart_devices_total emitted")
        self.assertTrue(
            all(l.split()[-1] == "1" for l in total),
            f"readable disk not counted: {total}",
        )


# WD Blue SA510 4TB, firmware 530400WD, as tank's sdf/sdg/sdh report it on
# 2026-12-17. tank was created 2025-01-17 with all eight SSDs and nothing has
# been replaced or attached since (zpool history); every drive has 21 to 26
# power cycles and the Inland power-on hours (15.1k to 16.8k) match the pool's
# age, yet the WD drives claim 1,393 to 1,748 hours. Their power-on counter is
# wrong, so it is labelled reliable="false" rather than shown as a fact.
WD_SA510 = """\
smartctl 7.4 2023-08-01 r5530 [x86_64-linux] (local build)

Device Model:     WD Blue SA510 2.5 4TB
Serial Number:    24411P800123
Firmware Version: 530400WD
SMART support is: Enabled

SMART overall-health self-assessment test result: PASSED

ID# ATTRIBUTE_NAME          FLAG     VALUE WORST THRESH TYPE      UPDATED  WHEN_FAILED RAW_VALUE
  5 Reallocated_Sector_Ct   0x0032   100   100   000    Old_age   Always       -       0
  9 Power_On_Hours          0x0032   100   100   000    Old_age   Always       -       1451
194 Temperature_Celsius     0x0022   100   100   000    Old_age   Always       -       36 (Min/Max 23/106)
199 UDMA_CRC_Error_Count    0x0032   100   100   000    Old_age   Always       -       0
"""

INLAND_OK = FAILING.replace("FAILED!", "PASSED").replace("FAILING_NOW", "    -      ")


class WdSa510PowerOnHoursTests(unittest.TestCase):
    def test_wd_sa510_power_on_hours_is_marked_unreliable(self):
        with TemporaryDirectory() as tmp:
            out = Harness(tmp, WD_SA510, 0).run()
        poh = samples(out, "smart_power_on_hours")
        self.assertEqual(len(poh), 1, poh)
        self.assertIn('reliable="false"', poh[0])
        self.assertTrue(poh[0].endswith(" 1451"), poh[0])

    def test_other_models_keep_an_unlabelled_power_on_hours(self):
        with TemporaryDirectory() as tmp:
            out = Harness(tmp, INLAND_OK, 0).run()
        poh = samples(out, "smart_power_on_hours")
        self.assertEqual(len(poh), 1, poh)
        self.assertNotIn("reliable=", poh[0])

    def test_only_power_on_hours_carries_the_label(self):
        with TemporaryDirectory() as tmp:
            out = Harness(tmp, WD_SA510, 0).run()
        for metric in ("smart_device_health", "smart_temperature_celsius", "smart_crc_error_count"):
            with self.subTest(metric=metric):
                lines = samples(out, metric)
                self.assertTrue(lines)
                self.assertNotIn("reliable=", lines[0])
