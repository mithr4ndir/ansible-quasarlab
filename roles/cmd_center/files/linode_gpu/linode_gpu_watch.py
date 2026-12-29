#!/usr/bin/env python3
"""Export Prometheus metrics about VMs made by linode_gpu_job.py, so a forgotten one alerts.

Runs as a long-lived service: LINODE_TOKEN is read once from the environment and only
ever held in memory. This program is read-only. It never creates or deletes anything.
"""
import calendar
import os
import signal
import sys
import tempfile
import time
from pathlib import Path

import linode_gpu_job as job

PROM_FILE = Path(os.environ.get("WATCH_PROM_FILE", "/var/lib/node_exporter/textfiles/linode_gpu.prom"))
INTERVAL = float(os.environ.get("WATCH_INTERVAL", "300"))
HELP = {
    "vms": "Linodes tagged as made by linode_gpu_job.py.",
    "orphan_vms": "Tagged Linodes beyond the number of job runs alive on this host.",
    "expired_vms": "Tagged Linodes past their delete-by time.",
    "oldest_vm_age_seconds": "Age of the oldest tagged Linode.",
}


def running_jobs(proc: Path = Path("/proc")) -> int:
    """Count live `linode_gpu_job.py run` processes."""
    count = 0
    for d in proc.iterdir():
        if not d.name.isdigit():
            continue
        try:
            args = (d / "cmdline").read_bytes().decode(errors="replace").split("\0")
        except OSError:
            continue  # the process ended while we were looking
        # The script must be its own argument, so shells and editors that merely
        # mention the name do not count.
        for i, arg in enumerate(args[:-1]):
            if os.path.basename(arg) == "linode_gpu_job.py" and args[i + 1] == "run":
                count += 1
                break
    return count


def created_at(vm: dict) -> float:
    return calendar.timegm(time.strptime(vm["created"], "%Y-%m-%dT%H:%M:%S"))


def measure(vms: list, jobs: int, now: float) -> dict:
    return {
        "vms": len(vms),
        "orphan_vms": max(0, len(vms) - jobs),
        "expired_vms": sum(job.deadline(v) < now for v in vms),
        "oldest_vm_age_seconds": max((int(now - created_at(v)) for v in vms), default=0),
    }


def render(values: dict, ok: bool, outage: bool, now: float) -> str:
    rows = [(k, HELP[k], v) for k, v in values.items()]
    rows += [("watch_success", "1 if the last Linode API check worked.", int(ok)),
             ("api_outage", "1 if the last check failed because Linode answered with a server error.", int(outage)),
             ("watch_timestamp_seconds", "Unix time of the last check.", int(now))]
    return "".join(f"# HELP linode_gpu_{k} {h}\n# TYPE linode_gpu_{k} gauge\nlinode_gpu_{k} {v}\n"
                   for k, h, v in rows)


def write_atomic(path: Path, text: str) -> None:
    fd, tmp = tempfile.mkstemp(prefix=f".{path.name}.", dir=path.parent)
    try:
        with os.fdopen(fd, "w") as f:
            f.write(text)
        os.chmod(tmp, 0o644)  # node_exporter runs as another user
        os.replace(tmp, path)
    except BaseException:
        os.unlink(tmp)
        raise


def check_once(last: dict) -> dict:
    """Publish one reading. On an API failure keep the last known counts, so a
    leftover-VM alert cannot clear itself just because Linode is unreachable."""
    now, ok, outage = time.time(), True, False
    try:
        # Jobs are counted first: a job that starts in between must not hide a VM.
        jobs = running_jobs()
        last = measure(job.ours(), jobs, now)
    except (job.ApiError, OSError, KeyError, TypeError, ValueError) as e:
        ok = False
        outage = isinstance(e, job.ApiError) and e.outage
        job.log(f"check failed: {type(e).__name__}: {e}")
    write_atomic(PROM_FILE, render(last, ok, outage, now))
    return last


def main() -> None:
    if not os.environ.get("LINODE_TOKEN"):
        sys.exit("LINODE_TOKEN is not set")
    signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))
    last: dict = {}
    while True:
        last = check_once(last)
        if "--once" in sys.argv[1:]:
            return
        time.sleep(INTERVAL)


if __name__ == "__main__":
    main()
