"""Exercise linode_gpu_job.py against a fake Linode API with fake ssh/scp.

A plain script, run by test_linode_gpu.py. Exits non-zero if any case fails.
"""
import json, os, re, signal, subprocess, sys, tempfile, threading, time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

HERE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "files", "linode_gpu")
S = {}


def reset(**kw):
    S.clear()
    S.update(vms={}, next=100, fail_deletes=0, lose_create=False, refuse=False, deletes=0,
             garble={}, tags=[], **{})
    S.update(kw)


class H(BaseHTTPRequestHandler):
    def log_message(self, *a): pass

    def out(self, code, obj):
        b = json.dumps(obj).encode()
        self.send_response(code); self.send_header("Content-Length", str(len(b)))
        self.end_headers(); self.wfile.write(b)

    def garbled(self, kind):
        """Send a broken 200 reply, S["garble"][kind] times: not JSON, then cut short."""
        n = S["garble"].get(kind, 0)
        if n <= 0: return False
        S["garble"][kind] = n - 1
        b = b"<html>gateway</html>" if n % 2 else b'{"id": '
        self.send_response(200); self.send_header("Content-Length", str(len(b) + (0 if n % 2 else 50)))
        self.end_headers(); self.wfile.write(b); self.close_connection = True
        return True

    def vid(self):
        m = re.match(r"/linode/instances/(\d+)", self.path)
        return int(m.group(1)) if m else None

    def do_GET(self):
        i = self.vid()
        if self.garbled("get" if i else "list"): return
        if i: return self.out(200, S["vms"][i]) if i in S["vms"] else self.out(404, {})
        self.out(200, {"data": list(S["vms"].values()), "pages": 1})

    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        if S["refuse"]: return self.out(400, {"errors": [{"reason": "no access to plan"}]})
        i = S["next"]; S["next"] += 1
        S["vms"][i] = dict(id=i, label=body["label"], tags=body["tags"], type=body["type"],
                           status="running", ipv4=["192.0.2.1"])
        S["tags"] = body["tags"]
        if self.garbled("create"): return
        if S["lose_create"]:
            self.connection.close(); return
        self.out(200, S["vms"][i])

    def do_DELETE(self):
        S["deletes"] += 1
        if self.garbled("delete"): return
        if S["fail_deletes"] > 0:
            S["fail_deletes"] -= 1; return self.out(500, {})
        S["vms"].pop(self.vid(), None); self.out(200, {})


srv = ThreadingHTTPServer(("127.0.0.1", 0), H)
threading.Thread(target=srv.serve_forever, daemon=True).start()
tmp = tempfile.mkdtemp()
os.makedirs(f"{tmp}/bin"); os.makedirs(f"{tmp}/job")
open(f"{tmp}/job/run.sh", "w").write("true\n")
open(f"{tmp}/key.pub", "w").write("ssh-ed25519 AAAA test\n")
open(f"{tmp}/bin/ssh", "w").write(
    '#!/bin/bash\nfor l; do :; done\n[ "$l" = true ] && exit 0\nexec bash -c "$FAKE_JOB"\n')
open(f"{tmp}/bin/scp", "w").write("#!/bin/bash\nexit ${FAKE_SCP:-0}\n")
# Stand-in programs must be executable. Owner only, in a private temp directory.
for f in ("ssh", "scp"):
    os.chmod(f"{tmp}/bin/{f}", 0o700)  # nosemgrep: python.lang.security.audit.insecure-file-permissions.insecure-file-permissions


def start(args, job="exit 0"):
    env = dict(os.environ, LINODE_API=f"http://127.0.0.1:{srv.server_port}", LINODE_TOKEN="x",
               LINODE_POLL="0.1", FAKE_JOB=job, PATH=f"{tmp}/bin:" + os.environ["PATH"])
    return subprocess.Popen([sys.executable, f"{HERE}/linode_gpu_job.py", *args], cwd=tmp,
                            env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)


RUN = ["run", "--plan", "blackwell", "--region", "xx", "--job", f"{tmp}/job", "--ssh-key", f"{tmp}/key"]
bad = 0


def verify(name, p, rc, left=0):
    global bad
    out = p.communicate(timeout=60)[0]
    ok = p.returncode == rc and len(S["vms"]) == left
    bad += not ok
    print(("PASS" if ok else "FAIL"), name, f"| exit {p.returncode}, VMs left {len(S['vms'])}")
    if not ok: print(out)


def wait_vm():
    while not S["vms"]: time.sleep(.05)
    time.sleep(.6)


reset(); verify("job succeeds", start(RUN), 0)
reset(); verify("job fails", start(RUN, "exit 7"), 7)
reset(); verify("job exceeds time limit", start(RUN + ["--max-hours", "0.0004"], "exec sleep 30"), 124)
reset(); p = start(RUN, "exec sleep 5"); wait_vm(); p.send_signal(signal.SIGINT); verify("Ctrl-C mid-job", p, 130)
reset(); p = start(RUN, "exec sleep 5"); wait_vm(); p.send_signal(signal.SIGTERM); verify("SIGTERM mid-job", p, 130)
reset(fail_deletes=3); p = start(RUN, "exec sleep 5"); wait_vm(); p.send_signal(signal.SIGINT); time.sleep(.15)
p.send_signal(signal.SIGINT); verify("second Ctrl-C during delete", p, 130)
reset(fail_deletes=4); verify("delete errors 4 times first", start(RUN), 0)
reset(lose_create=True); verify("create reply lost, VM exists", start(RUN), 1)
reset(refuse=True); verify("plan refused", start(RUN), 1)
os.environ["FAKE_SCP"] = "1"; reset(); verify("upload fails", start(RUN), 1); del os.environ["FAKE_SCP"]
reset(fail_deletes=999); verify("delete never works -> loud exit 99", start(RUN), 99, left=1)

# Broken API replies must never end the delete loop early or hide a leftover VM.
reset(garble={"delete": 4}); verify("garbled delete replies are retried", start(RUN), 0)
reset(garble={"get": 4}); verify("garbled status replies are not proof of deletion", start(RUN), 0)
reset(garble={"create": 1}); verify("garbled create reply, VM exists", start(RUN), 1)
reset(garble={"create": 2}); verify("cut-off create reply, VM exists", start(RUN), 1)
reset(garble={"delete": 999}); verify("garbled deletes forever -> loud exit 99", start(RUN), 99, left=1)
reset(lose_create=True, garble={"list": 999}); verify("create lost and list broken -> loud exit 99", start(RUN), 99, left=1)

# The reaper must not fire while results may still be copying (3 tries x 20 min).
reset(); t0 = time.time(); verify("run for deadline check", start(RUN + ["--max-hours", "2"]), 0)
slack = int(next(t for t in S["tags"] if t.startswith("expires-"))[8:]) - t0 - 2 * 3600
ok = 80 * 60 <= slack <= 100 * 60; bad += not ok
print("PASS" if ok else "FAIL", f"reaper deadline covers boot and copying | {slack / 60:.0f} min slack")

reset(); p = start(RUN, "exec sleep 3"); wait_vm(); p.kill(); p.wait(); verify("kill -9 leaves VM; early reap spares it", start(["reap"]), 0, left=1)
for v in S["vms"].values(): v["tags"] = [t if not t.startswith("expires") else "expires-1" for t in v["tags"]]
S["vms"][1] = dict(id=1, label="my-real-server", tags=["prod"], type="g6", status="running", ipv4=["192.0.2.9"])
verify("reap after deadline, unrelated server untouched", start(["reap"]), 0, left=1)
assert 1 in S["vms"]
print("ALL PASSED" if not bad else f"{bad} FAILED"); sys.exit(bool(bad))
