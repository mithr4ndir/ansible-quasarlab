#!/usr/bin/env python3
"""Run one job on a throwaway Linode, then DELETE the Linode so billing stops.

  export LINODE_TOKEN=...      # scope: linodes:read_write. Never put it on the VM.

  linode_gpu_job.py check                               # where is the plan available?
  linode_gpu_job.py run --plan nano     --region us-mia --job ./job
  linode_gpu_job.py run --plan blackwell --region XX    --job ./job --max-hours 3
  linode_gpu_job.py list                                # VMs made by this tool
  linode_gpu_job.py reap                                # delete any past their deadline
  linode_gpu_job.py reap --all                          # delete every VM made by this tool

The job folder must contain run.sh. Anything it writes to ./output is copied
back to ./results/<vm-name>/ before the VM is deleted.

Two independent safeguards:
  1. `run` always deletes the VM on success, failure, timeout, Ctrl-C or SIGTERM,
     then polls the API until the VM is really gone.
  2. `reap`, on a timer on a DIFFERENT machine, catches what (1) cannot: a power
     cut or kill -9. The deadline is stored as a tag on the VM itself.
"""
import argparse
import http.client
import json
import os
import re
import secrets
import signal
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request

API = os.environ.get("LINODE_API", "https://api.linode.com/v4")
# SECURITY: every request carries the token, so never send it unencrypted off this
# host or to a file:// URL. Plain http is only for the fake API in the tests.
if not re.match(r"https://[^/@]+(/|$)|http://127\.0\.0\.1:\d+(/|$)", API):
    sys.exit("LINODE_API must be https, or http://127.0.0.1:<port> for tests.")
TAG = "gpu-job-ephemeral"
PLANS = {
    "nano": "g6-nanode-1",                          # pennies: tests the plumbing
    "ada": "g2-gpu-rtx4000a1-s",                    # $0.52/hr, 20 GB
    "blackwell": "g3-gpu-rtxpro6000-blackwell-1",   # $3.00/hr, 96 GB
}
POLL = float(os.environ.get("LINODE_POLL", "10"))
COPY_TRIES = 3
COPY_TIMEOUT = 1200
# Time past --max-hours before `reap` may delete a VM: every results copy attempt,
# plus 30 min for a slow boot and teardown.
REAP_GRACE = COPY_TRIES * COPY_TIMEOUT + 1800


# `reap` exit code for "Linode's API is down, try again later" (EX_TEMPFAIL).
API_DOWN = 75


class ApiError(Exception):
    def __init__(self, code, body):
        super().__init__(f"API {code}: {body}")
        self.code = code

    @property
    def outage(self):
        """Linode answered that it cannot serve requests: nothing to fix on our side."""
        return 500 <= self.code <= 599


def log(msg):
    print(time.strftime("%H:%M:%S"), msg, flush=True)


def api(method, path, body=None):
    token = os.environ.get("LINODE_TOKEN")
    if not token:
        sys.exit("Set LINODE_TOKEN first.")
    req = urllib.request.Request(
        API + path, method=method,
        data=json.dumps(body).encode() if body is not None else None,
        headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json"})
    try:
        # The scheme and host are restricted where API is defined.
        with urllib.request.urlopen(req, timeout=30) as r:  # nosemgrep: python.lang.security.audit.dynamic-urllib-use-detected.dynamic-urllib-use-detected
            reply = json.loads(r.read() or b"{}")
    except urllib.error.HTTPError as e:
        try:
            detail = e.read().decode(errors="replace")[:500]
        except (OSError, http.client.HTTPException):
            detail = "(error body unreadable)"
        raise ApiError(e.code, detail) from None
    except (ValueError, http.client.HTTPException) as e:
        # Cut-off or non-JSON reply. The request may or may not have taken effect,
        # so callers must treat it as "unknown", never as success.
        raise ApiError(0, f"unreadable reply ({type(e).__name__})") from None
    if not isinstance(reply, dict):
        raise ApiError(0, "unexpected reply shape")
    return reply


def pages(path):
    page = 1
    while True:
        d = api("GET", f"{path}?page={page}&page_size=100")
        if not isinstance(d.get("data"), list):
            raise ApiError(0, "list reply has no data")
        yield from d["data"]
        if page >= d.get("pages", 1):
            return
        page += 1


def ours():
    return [v for v in pages("/linode/instances") if TAG in v.get("tags", [])]


def deadline(vm):
    for t in vm.get("tags", []):
        m = re.fullmatch(r"expires-(\d+)", t)
        if m:
            return int(m.group(1))
    return 0  # tagged as ours but no deadline: treat as expired


def destroy(vm_id, tries=30):
    """Delete, then prove it by polling for a 404. True only if really gone."""
    for n in range(tries):
        try:
            api("DELETE", f"/linode/instances/{vm_id}")
        except ApiError as e:
            if e.code != 404:
                log(f"delete attempt {n + 1} failed: {e}")
        except OSError as e:
            log(f"delete attempt {n + 1}, network problem: {e}")
        time.sleep(POLL)
        try:
            api("GET", f"/linode/instances/{vm_id}")
        except ApiError as e:
            if e.code == 404:
                log(f"VERIFIED: VM {vm_id} no longer exists.")
                return True
        except OSError:
            pass
    log(f"!!! VM {vm_id} MAY STILL BE RUNNING AND BILLING. "
        "Delete it now at https://cloud.linode.com/linodes")
    return False


def cleanup(label, vm_id):
    """Find by label too: a create call can time out yet still make a VM."""
    ids = {vm_id} if vm_id else set()
    listed = False
    # If the create reply was lost, the VM may take a moment to be listed.
    for _ in range(1 if vm_id else 6):
        try:
            ids |= {v["id"] for v in ours() if v["label"] == label}
            listed = True
            if ids:
                break
        except (ApiError, OSError) as e:
            log(f"could not list VMs: {e}")
        time.sleep(POLL)
    if not ids and not listed:
        log(f"!!! Could not check whether {label} exists. IT MAY BE RUNNING AND BILLING. "
            "Check https://cloud.linode.com/linodes")
        return False
    if not ids:
        log(f"No VM named {label} was found.")
        return True
    return all([destroy(i) for i in ids])


def run(a):
    job = os.path.abspath(a.job)
    if not os.path.isfile(os.path.join(job, "run.sh")):
        sys.exit(f"{job}/run.sh not found")
    pub = open(os.path.expanduser(a.ssh_key + ".pub")).read().strip()
    label = f"gpujob-{time.strftime('%m%d-%H%M%S')}-{secrets.token_hex(2)}"
    expires = int(time.time() + a.max_hours * 3600 + REAP_GRACE)
    results = os.path.abspath(os.path.join("results", label))
    body = {"type": PLANS.get(a.plan, a.plan), "region": a.region, "image": a.image,
            "label": label, "tags": [TAG, f"expires-{expires}"], "booted": True,
            "root_pass": secrets.token_urlsafe(40), "authorized_keys": [pub]}
    if a.firewall_id:
        body["firewall_id"] = a.firewall_id

    def stop(sig, _):
        raise KeyboardInterrupt(f"signal {sig}")
    for s in (signal.SIGTERM, signal.SIGHUP, signal.SIGINT):
        signal.signal(s, stop)

    vm_id, rc, started = None, 1, time.time()
    try:
        log(f"Creating {label} ({body['type']}, {a.region})")
        vm = api("POST", "/linode/instances", body)
        vm_id = vm["id"]
        ip = vm["ipv4"][0]
        log(f"VM {vm_id} at {ip}")
        rc = remote(a, ip, job, results)
    except KeyboardInterrupt as e:
        log(f"Interrupted ({e}).")
        rc = 130
    except Exception as e:  # anything at all: must still reach the exit 99 check below
        log(f"Failed: {type(e).__name__}: {e}")
    finally:
        # A second Ctrl-C must not be able to skip the delete.
        for s in (signal.SIGTERM, signal.SIGHUP, signal.SIGINT):
            signal.signal(s, signal.SIG_IGN)
        gone = cleanup(label, vm_id)
        log(f"Elapsed {(time.time() - started) / 60:.1f} min "
            "(billing rounds up to the full hour).")
    log(f"Job exit code {rc}. Results, if any: {results}")
    sys.exit(rc if gone else 99)


def remote(a, ip, job, results):
    with tempfile.TemporaryDirectory() as tmp:
        opts = ["-i", os.path.expanduser(a.ssh_key), "-o", "BatchMode=yes",
                "-o", "StrictHostKeyChecking=accept-new",
                "-o", f"UserKnownHostsFile={tmp}/known_hosts",
                "-o", "ConnectTimeout=10", "-o", "ServerAliveInterval=30",
                "-o", "ServerAliveCountMax=10"]
        host = f"root@{ip}"
        end = time.time() + a.max_hours * 3600

        for _ in range(60):
            if subprocess.run(["ssh", *opts, host, "true"], capture_output=True,
                              stdin=subprocess.DEVNULL, timeout=60).returncode == 0:
                break
            time.sleep(POLL)
        else:
            raise RuntimeError("VM never accepted SSH")
        log("Connected. Copying job up.")
        subprocess.run(["scp", "-q", "-r", *opts, job, f"{host}:/root/job"],
                       check=True, timeout=max(1, end - time.time()))
        try:
            log(f"Running run.sh (limit {a.max_hours} h)")
            rc = subprocess.run(
                ["ssh", *opts, host, "cd /root/job && mkdir -p output && bash run.sh"],
                stdin=subprocess.DEVNULL, timeout=max(1, end - time.time())).returncode
        except subprocess.TimeoutExpired:
            log("Hit the time limit.")
            rc = 124
        # Fetch even after failure or timeout, so logs and partial work survive.
        os.makedirs(results, exist_ok=True)
        for n in range(COPY_TRIES):
            try:
                if subprocess.run(["scp", "-q", "-r", *opts, f"{host}:/root/job/output",
                                   results], timeout=COPY_TIMEOUT).returncode == 0:
                    return rc
            except subprocess.TimeoutExpired:
                pass
            log(f"copying results, attempt {n + 1} failed")
        log("Could not copy results back. Deleting the VM anyway.")
        return rc or 98


def check(a):
    for name, plan in PLANS.items():
        if name == "nano":
            continue
        rows = [r for r in pages("/regions/availability") if r["plan"] == plan]
        ok = sorted(r["region"] for r in rows if r["available"])
        log(f"{name} ({plan}): " + (", ".join(ok) if ok else "no region shows it available"))
    log("Listed is not the same as approved: limited plans can still refuse your account.")


def show(a):
    vms = ours()
    for v in vms:
        left = (deadline(v) - time.time()) / 60
        log(f"{v['id']} {v['label']} {v['type']} {v['status']} deadline in {left:.0f} min")
    if not vms:
        log("None. Nothing from this tool is billing.")


def reap(a):
    try:
        vms = ours()
    except ApiError as e:
        if not e.outage:
            raise
        # Only for the list. A VM known to be due that cannot be deleted is exit 99.
        log(f"Linode's API is down, nothing was checked: {e}")
        sys.exit(API_DOWN)
    due = [v for v in vms if a.all or deadline(v) < time.time()]
    if not due:
        log("Nothing to reap.")
    ok = True
    for v in due:
        log(f"Reaping {v['id']} {v['label']}")
        ok = destroy(v["id"]) and ok
    sys.exit(0 if ok else 99)


def main():
    p = argparse.ArgumentParser(description=__doc__,
                                formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = p.add_subparsers(dest="cmd", required=True)
    sub.add_parser("check").set_defaults(fn=check)
    sub.add_parser("list").set_defaults(fn=show)
    q = sub.add_parser("reap")
    q.add_argument("--all", action="store_true")
    q.set_defaults(fn=reap)
    r = sub.add_parser("run")
    r.add_argument("--plan", required=True, help="nano, ada, blackwell, or a Linode type ID")
    r.add_argument("--region", required=True)
    r.add_argument("--job", required=True)
    r.add_argument("--max-hours", type=float, default=1.0)
    r.add_argument("--image", default="linode/ubuntu24.04")
    r.add_argument("--ssh-key", default="~/.ssh/id_ed25519")
    r.add_argument("--firewall-id", type=int)
    r.set_defaults(fn=run)
    a = p.parse_args()
    a.fn(a)


if __name__ == "__main__":
    main()
