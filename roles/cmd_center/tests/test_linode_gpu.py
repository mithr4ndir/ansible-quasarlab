"""Tests for the Linode GPU scripts. No network, no 1Password, no real VMs."""
import os
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

import pytest

FILES = Path(__file__).resolve().parents[1] / "files" / "linode_gpu"
sys.path.insert(0, str(FILES))

import linode_gpu_job as job  # noqa: E402
import linode_gpu_watch as w  # noqa: E402


def vm(age=60, expires=3600):
    now = time.time()  # not at import: a full suite can load this long before running it
    return {"id": 1, "label": "gpujob-x", "tags": [job.TAG, f"expires-{int(now + expires)}"],
            "created": time.strftime("%Y-%m-%dT%H:%M:%S", time.gmtime(now - age))}


class Watch(unittest.TestCase):
    def setUp(self):
        d = tempfile.TemporaryDirectory(); self.addCleanup(d.cleanup)
        self.dir = Path(d.name); self.prom = self.dir / "linode_gpu.prom"
        p = mock.patch.object(w, "PROM_FILE", self.prom); p.start(); self.addCleanup(p.stop)

    def check(self, ours, jobs, last=None):
        with mock.patch.object(job, "ours", side_effect=ours), \
                mock.patch.object(w, "running_jobs", return_value=jobs):
            last = w.check_once(last or {})
        lines = [l.split() for l in self.prom.read_text().splitlines() if not l.startswith("#")]
        return last, {k: int(v) for k, v in lines}

    def test_nothing_running(self):
        _, m = self.check([[]], 0)
        self.assertEqual((m["linode_gpu_vms"], m["linode_gpu_orphan_vms"], m["linode_gpu_watch_success"]), (0, 0, 1))

    def test_normal_job_is_not_an_orphan(self):
        _, m = self.check([[vm()]], 1)
        self.assertEqual((m["linode_gpu_vms"], m["linode_gpu_orphan_vms"], m["linode_gpu_expired_vms"]), (1, 0, 0))

    def test_killed_job_leaves_orphan(self):
        _, m = self.check([[vm(age=900)]], 0)
        self.assertEqual(m["linode_gpu_orphan_vms"], 1)
        self.assertAlmostEqual(m["linode_gpu_oldest_vm_age_seconds"], 900, delta=5)

    def test_one_job_does_not_hide_second_vm(self):
        self.assertEqual(self.check([[vm(), vm()]], 1)[1]["linode_gpu_orphan_vms"], 1)

    def test_expired(self):
        self.assertEqual(self.check([[vm(expires=-60)]], 1)[1]["linode_gpu_expired_vms"], 1)

    def test_api_failure_keeps_last_counts(self):
        last, _ = self.check([[vm()]], 0)
        for err in (job.ApiError(500, "x"), OSError("down"), job.ApiError(0, "garbled")):
            last, m = self.check([err], 0, last)
            self.assertEqual((m["linode_gpu_orphan_vms"], m["linode_gpu_watch_success"]), (1, 0))

    def test_only_a_linode_server_error_counts_as_an_outage(self):
        for err, want in ((job.ApiError(502, "x"), 1), (job.ApiError(500, "x"), 1), (job.ApiError(401, "x"), 0),
                          (job.ApiError(429, "x"), 0), (job.ApiError(0, "garbled"), 0), (OSError("down"), 0)):
            self.assertEqual(self.check([err], 0)[1]["linode_gpu_api_outage"], want, err)
        self.assertEqual(self.check([[]], 0)[1]["linode_gpu_api_outage"], 0)

    def test_failure_on_first_check_reports_failure_not_zero(self):
        _, m = self.check([OSError("down")], 0)
        self.assertEqual(m["linode_gpu_watch_success"], 0)
        self.assertNotIn("linode_gpu_vms", m)

    def test_file_is_readable_and_no_temp_left(self):
        self.check([[]], 0)
        self.assertEqual(self.prom.stat().st_mode & 0o777, 0o644)
        self.assertEqual([p.name for p in self.dir.iterdir()], ["linode_gpu.prom"])

    def test_counts_only_real_runs(self):
        cmds = {"10": ["python3", "-u", "linode_gpu_job.py", "run", "--plan", "ada"],
                "11": ["python3", "/x/linode_gpu_job.py", "list"],
                "12": ["bash", "-c", "python3 linode_gpu_job.py run --plan ada"],
                "13": ["vim", "linode_gpu_job.py"], "self": ["linode_gpu_job.py", "run"]}
        proc = self.dir / "proc"
        for pid, args in cmds.items():
            (proc / pid).mkdir(parents=True); (proc / pid / "cmdline").write_bytes(("\0".join(args) + "\0").encode())
        (proc / "14").mkdir()
        self.assertEqual(w.running_jobs(proc), 1)


def test_teardown_cases():
    r = subprocess.run([sys.executable, "-B", str(Path(__file__).with_name("linode_gpu_teardown_check.py"))],
                       capture_output=True, text=True, timeout=120)
    assert r.returncode == 0 and "ALL PASSED" in r.stdout, r.stdout + r.stderr


def reap(ours, gone=True):
    """Exit code of `reap`, with the API answers given."""
    with mock.patch.object(job, "ours", side_effect=ours), mock.patch.object(job, "destroy", return_value=gone), \
            mock.patch.object(sys, "argv", ["linode_gpu_job.py", "reap"]), pytest.raises(SystemExit) as e:
        job.main()
    return e.value.code


def test_reap_tells_a_linode_outage_from_a_real_failure():
    assert reap([[]]) == 0
    assert reap([job.ApiError(502, "x")]) == job.API_DOWN == 75
    assert reap([[vm(expires=-60)]], gone=False) == 99
    for err in (job.ApiError(401, "bad token"), job.ApiError(0, "garbled"), OSError("no network")):
        with pytest.raises(type(err)), mock.patch.object(job, "ours", side_effect=err), \
                mock.patch.object(sys, "argv", ["linode_gpu_job.py", "reap"]):
            job.main()


def run_list(api):
    env = dict(os.environ, LINODE_TOKEN="tok-123", LINODE_API=api)
    return subprocess.run([sys.executable, "-B", str(FILES / "linode_gpu_job.py"), "list"],
                          env=env, capture_output=True, text=True, timeout=20)


def test_token_is_never_sent_to_an_unsafe_api_address():
    for api in ("file:///etc", "http://example.invalid/v4", "http://127.0.0.1.example.invalid:80/",
                "http://127.0.0.1:80@example.invalid/", "https://api.linode.com@example.invalid/", "ftp://x/", ""):
        r = run_list(api)
        assert r.returncode == 1 and "LINODE_API must be https" in r.stderr, (api, r.stderr)


def start_watch(tmp_path, killswitch=1, remaining="900", token="tok-123", op_err=""):
    """Run the start script with a fake op, kill switch and watcher."""
    lib, home, app = tmp_path / "lib", tmp_path / "bin", tmp_path / "app"
    for d in (lib, home, app):
        d.mkdir()
    (lib / "op-killswitch.sh").write_text(
        f"OP_PREFLIGHT_MIN_REMAINING=50\nop_killswitch_is_active() {{ return {killswitch}; }}\n"
        f"op_preflight_remaining() {{ echo '{remaining}'; }}\n"
        f"op_killswitch_scan_file() {{ cat \"$1\" > {tmp_path}/scanned; }}\n")
    (home / "op").write_text(f"#!/bin/bash\necho \"$@\" >> {tmp_path}/op-calls\necho '{op_err}' >&2\nprintf '%s' '{token}'\n")
    (home / "op").chmod(0o755)
    (app / "linode-gpu-watch.sh").write_text((FILES / "linode-gpu-watch.sh").read_text())
    (app / "linode_gpu_watch.py").write_text(
        "import os, sys\nprint(os.environ['LINODE_TOKEN'], 'OP_SERVICE_ACCOUNT_TOKEN' in os.environ, len(sys.argv))\n")
    (tmp_path / "sa").write_text("sa-token")
    r = subprocess.run(["bash", str(app / "linode-gpu-watch.sh")], capture_output=True, text=True, timeout=20, env={
        "PATH": f"{home}:{os.environ['PATH']}", "HOME": str(tmp_path), "LINODE_GPU_OP_LIB_DIR": str(lib),
        "LINODE_GPU_TOKEN_REF": "op://v/i/f", "LINODE_GPU_OP_TOKEN_FILE": str(tmp_path / "sa")})
    calls = tmp_path / "op-calls"
    return r, calls.read_text().splitlines() if calls.exists() else []


def test_start_reads_once_and_passes_token_by_environment_only(tmp_path):
    r, calls = start_watch(tmp_path)
    assert (r.returncode, calls) == (0, ["read op://v/i/f"])
    # The watcher gets the Linode token, not the 1Password one, and no arguments.
    assert r.stdout.split() == ["tok-123", "False", "1"]


def test_start_makes_no_read_when_killswitch_active_or_quota_low(tmp_path):
    for i, kw in enumerate(({"killswitch": 0}, {"remaining": "50"}, {"remaining": ""})):
        d = tmp_path / str(i)
        d.mkdir()
        r, calls = start_watch(d, **kw)
        assert (r.returncode, calls, r.stdout) == (1, [], ""), kw


def test_failed_read_reports_rate_limit_to_the_killswitch(tmp_path):
    r, _ = start_watch(tmp_path, token="", op_err="Too many requests")
    assert r.returncode == 1
    assert "Too many requests" in (tmp_path / "scanned").read_text()
